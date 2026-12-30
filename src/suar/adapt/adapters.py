"""Versioned adapter directories, their manifests, and the active pointer (B36, RB12).

The base model never changes. What can change is one pointer: the newest activation that has
not been rolled back. The inference client asks ``resolve`` at every load; anything that fails
verification is refused and the base model loads instead.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
from collections.abc import Callable
from importlib import resources
from pathlib import Path

from suar.config import Config
from suar.errors import Conflict, InvalidRequest, NotFound
from suar.inference.client import Adapter
from suar.inference.worker import ADAPTER_WEIGHTS
from suar.logs import log
from suar.paths import AppPaths, write_private
from suar.storage.db import Database

ADAPTER_CONFIG = "adapter_config.json"
MANIFEST = "manifest.json"
ADAPTER_FILES = (ADAPTER_WEIGHTS, ADAPTER_CONFIG)
MANIFEST_SCHEMA = 1
MAX_MANIFEST_BYTES = 4 * 1024 * 1024
MAX_WEIGHTS_BYTES = 2 * 1024**3
_ID = re.compile(r"^ad-[0-9a-z]{1,40}$")
_logger = logging.getLogger("suar.adapt")

Emit = Callable[[str, dict[str, object]], None]


class AdapterRefused(Conflict):
    """The adapter on disk is not the one that was trained, evaluated and approved."""


def base_identity(config: Config) -> dict[str, str]:
    """The pinned base this release loads. An adapter is only valid on exactly this."""
    text = (resources.files("suar.inference") / "model-inventory.json").read_text("utf-8")
    files = json.loads(text)["files"]
    return {
        "repo": config.model.repo,
        "revision": config.model.revision,
        "model_sha256": str(files["model.safetensors"]["sha256"]),
        "tokenizer_sha256": str(files["tokenizer.json"]["sha256"]),
    }


def hash_regular(path: Path, limit: int) -> tuple[str, int]:
    """Hash a plain file. A symlink, a directory or an oversized file is not an adapter file."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as error:
        raise AdapterRefused(f"{path.name} is missing or not a plain file") from error
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise AdapterRefused(f"{path.name} is not a plain file of a sane size")
        return hashlib.file_digest(stream, "sha256").hexdigest(), info.st_size


def read_manifest(directory: Path, sealed_sha256: str) -> dict[str, object]:
    path = directory / MANIFEST
    digest, _ = hash_regular(path, MAX_MANIFEST_BYTES)
    if digest != sealed_sha256:
        raise AdapterRefused("the manifest was changed after the adapter was stored")
    try:
        value = json.loads(path.read_text("utf-8"))
    except (OSError, ValueError) as error:
        raise AdapterRefused("the manifest is unreadable") from error
    if not isinstance(value, dict) or value.get("schema") != MANIFEST_SCHEMA:
        raise AdapterRefused("the manifest has an unknown format")
    return value


def verify_stored(row: sqlite3.Row, directory: Path, config: Config) -> Adapter:
    """Check an adapter's files against its database row. Uses no connection, so the doctor
    can call it from another thread."""
    if row["archived_utc"] is not None:
        raise AdapterRefused("the adapter is archived")
    if directory.is_symlink() or not directory.is_dir():
        raise AdapterRefused("the adapter directory is missing")
    manifest = read_manifest(directory, str(row["manifest_sha256"]))
    if manifest.get("base") != base_identity(config):
        raise AdapterRefused("the adapter was trained on a different base model")
    recorded = manifest.get("files")
    if not isinstance(recorded, dict) or set(recorded) != set(ADAPTER_FILES):
        raise AdapterRefused("the manifest does not list the adapter files")
    for name in ADAPTER_FILES:
        digest, _ = hash_regular(directory / name, MAX_WEIGHTS_BYTES)
        if digest != recorded[name].get("sha256"):
            raise AdapterRefused(f"{name} is corrupt: its hash differs from the manifest")
    if recorded[ADAPTER_WEIGHTS]["sha256"] != row["weights_sha256"]:
        raise AdapterRefused("the weights are not the ones that were registered")
    return Adapter(directory, str(row["weights_sha256"]))


class AdapterStore:
    def __init__(self, database: Database, config: Config, paths: AppPaths, emit: Emit) -> None:
        self._db = database
        self._config = config
        self.root = paths.root / "adapters"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self._emit = emit
        self._last_refusal: str | None = None

    # -- directories and manifests ------------------------------------------------------------

    def directory(self, adapter_id: str) -> Path:
        if not _ID.fullmatch(adapter_id):
            raise InvalidRequest("not an adapter id")
        return self.root / adapter_id

    def _row(self, adapter_id: str) -> sqlite3.Row:
        self.directory(adapter_id)
        row = self._db.one("SELECT * FROM adapt_adapters WHERE id=?", adapter_id)
        if row is None:
            raise NotFound(f"no adapter {adapter_id!r}")
        return row

    def register(self, job_id: str, source: Path, manifest: dict[str, object]) -> str:
        """Move a finished job's weights into their own directory and seal them with a manifest."""
        adapter_id = f"ad-{job_id.removeprefix('job-')[:24]}"
        target = self.directory(adapter_id)
        staged = self.root / f".{adapter_id}.staged"
        shutil.rmtree(staged, ignore_errors=True)
        staged.mkdir(mode=0o700)
        try:
            files: dict[str, object] = {}
            for name in ADAPTER_FILES:
                digest, size = hash_regular(source / name, MAX_WEIGHTS_BYTES)
                shutil.copyfile(source / name, staged / name, follow_symlinks=False)
                copied, _ = hash_regular(staged / name, MAX_WEIGHTS_BYTES)
                if copied != digest:
                    raise AdapterRefused(f"{name} changed while it was being stored")
                (staged / name).chmod(0o600)
                files[name] = {"sha256": digest, "size": size}
            sealed = {
                "schema": MANIFEST_SCHEMA,
                "adapter_id": adapter_id,
                "job_id": job_id,
                "created_utc": self._db.now(),
                "base": base_identity(self._config),
                "files": files,
                **manifest,
            }
            encoded = (json.dumps(sealed, indent=1, sort_keys=True) + "\n").encode()
            write_private(staged / MANIFEST, encoded)
            with self._db.tx() as connection:
                os.replace(staged, target)
                connection.execute(
                    "INSERT INTO adapt_adapters(id,job_id,weights_sha256,manifest_sha256,"
                    "created_utc) VALUES(?,?,?,?,?)",
                    (
                        adapter_id,
                        job_id,
                        files[ADAPTER_WEIGHTS]["sha256"],  # type: ignore[index]
                        hashlib.sha256(encoded).hexdigest(),
                        self._db.now(),
                    ),
                )
        finally:
            shutil.rmtree(staged, ignore_errors=True)
        return adapter_id

    def manifest(self, adapter_id: str) -> dict[str, object]:
        """The manifest, only if it is the one that was sealed."""
        row = self._row(adapter_id)
        return read_manifest(self.directory(adapter_id), str(row["manifest_sha256"]))

    def verify(self, adapter_id: str) -> Adapter:
        """Everything that must hold before these weights may be loaded on the base model."""
        return verify_stored(self._row(adapter_id), self.directory(adapter_id), self._config)

    # -- the active pointer --------------------------------------------------------------------

    def active(self) -> sqlite3.Row | None:
        return self._db.one(
            "SELECT * FROM adapt_activations WHERE rolled_back_utc IS NULL"
            " ORDER BY seq DESC LIMIT 1"
        )

    def active_id(self) -> str:
        row = self.active()
        return str(row["adapter_id"]) if row else "base"

    def resolve(self) -> Adapter | None:
        """What the worker loads on top of the base model. Never raises: a bad adapter is base."""
        try:
            row = self.active()
            if row is None:
                self._last_refusal = None
                return None
            adapter = self.verify(str(row["adapter_id"]))
            if adapter.weights_sha256 != row["weights_sha256"]:
                raise AdapterRefused("the weights are not the ones that were activated")
        except (Conflict, NotFound, InvalidRequest, OSError, sqlite3.Error) as error:
            reason = getattr(error, "message", type(error).__name__)
            if reason != self._last_refusal:
                self._last_refusal = reason
                log(_logger, logging.WARNING, "adapt.adapter_refused", reason=reason)
                try:
                    self._emit("adapt.adapter_refused", {"reason": reason, "loading": "base"})
                except sqlite3.Error:
                    log(_logger, logging.WARNING, "adapt.refusal_not_recorded")
            return None
        self._last_refusal = None
        return adapter

    @property
    def refusal(self) -> str | None:
        return self._last_refusal

    def activate(self, adapter_id: str, evaluation_id: str) -> dict[str, object]:
        adapter = self.verify(adapter_id)
        previous = self.active_id()
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO adapt_activations(adapter_id,weights_sha256,evaluation_id,"
                "activated_utc) VALUES(?,?,?,?)",
                (adapter_id, adapter.weights_sha256, evaluation_id, self._db.now()),
            )
        result: dict[str, object] = {
            "active": adapter_id,
            "previous": previous,
            "weights_sha256": adapter.weights_sha256,
            "evaluation_id": evaluation_id,
        }
        self._emit("adapt.activated", result)
        return result

    def rollback(self) -> dict[str, object]:
        """Undo the latest activation: whatever was active before it is active again."""
        with self._db.tx() as connection:
            row = self.active()
            if row is None:
                raise Conflict("the base model is active; there is nothing to roll back")
            connection.execute(
                "UPDATE adapt_activations SET rolled_back_utc=? WHERE seq=?",
                (self._db.now(), row["seq"]),
            )
            restored = self.active_id()
        result: dict[str, object] = {"rolled_back": row["adapter_id"], "active": restored}
        self._emit("adapt.rolled_back", result)
        return result

    def archive(self, adapter_id: str) -> dict[str, object]:
        """Delete an adapter's weights. Its manifest and records stay for the audit trail."""
        row = self._row(adapter_id)
        in_stack = self._db.one(
            "SELECT 1 FROM adapt_activations WHERE adapter_id=? AND rolled_back_utc IS NULL",
            adapter_id,
        )
        if in_stack is not None:
            raise Conflict("the adapter is active or would be restored by a rollback")
        if row["archived_utc"] is None:
            with self._db.tx() as connection:
                connection.execute(
                    "UPDATE adapt_adapters SET archived_utc=? WHERE id=?",
                    (self._db.now(), adapter_id),
                )
            (self.directory(adapter_id) / ADAPTER_WEIGHTS).unlink(missing_ok=True)
            self._emit("adapt.archived", {"adapter_id": adapter_id})
        return {"adapter_id": adapter_id, "archived": True}

    def list(self) -> list[dict[str, object]]:
        active = self.active_id()
        found: list[dict[str, object]] = []
        for row in self._db.all("SELECT * FROM adapt_adapters ORDER BY created_utc,id"):
            entry: dict[str, object] = {
                "adapter_id": row["id"],
                "job_id": row["job_id"],
                "created_utc": row["created_utc"],
                "weights_sha256": row["weights_sha256"],
                "active": row["id"] == active,
                "archived": row["archived_utc"] is not None,
            }
            if row["archived_utc"] is None:
                try:
                    self.verify(str(row["id"]))
                    entry["intact"] = True
                except (Conflict, NotFound) as error:
                    entry["intact"] = False
                    entry["problem"] = error.message
            found.append(entry)
        return found
