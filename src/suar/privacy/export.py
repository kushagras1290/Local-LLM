"""Export everything SUAR holds to a private folder the owner names (RB13).

Read-only: it works while the supervisor runs or is stopped, and reads the database in one
snapshot. Secrets are not exported: stored text passes ``suar.redaction`` again, single-use
credentials are left out, and the control token is never copied.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import stat
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import Any

from suar import __version__
from suar.clock import to_iso
from suar.errors import Conflict, InvalidRequest, StorageError
from suar.paths import AppPaths
from suar.privacy import copies
from suar.privacy.holdings import FOLDERS, INTERNAL, declared
from suar.redaction import redact, redact_value
from suar.reporting.report import render_markdown
from suar.storage.db import connect

CHUNK = 1024 * 1024
MAX_LOG_BYTES = 64 * 1024 * 1024
SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.\-]{0,127}$")
NOT_INCLUDED = (
    "run/token: the control credential is never exported",
    "backups, set-aside data folders and diagnostics bundles: older copies of the same records;"
    " they are listed under older_copies and can be copied as they are",
    "staging: scratch space of running actions",
    "model files and tools: not data about you",
    "files SUAR wrote into your own folders, and files it moved to the Trash: they are yours and"
    " are where the task reports say",
)


def inventory(paths: AppPaths) -> dict[str, Any]:
    """What SUAR holds right now: rows per table, bytes per folder, older copies."""
    tables: list[dict[str, object]] = []
    undeclared: list[str] = []
    if paths.database.exists():
        try:
            with closing(connect(paths.database, read_only=True)) as connection:
                known = declared()
                for name in _table_names(connection):
                    rows = connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]  # noqa: S608
                    holding = known.get(name)
                    if holding is None:
                        undeclared.append(name)
                    tables.append(
                        {
                            "table": name,
                            "rows": int(rows),
                            "kind": holding.kind if holding else "undeclared",
                            "what": holding.what if holding else "not described by any feature",
                        }
                    )
        except sqlite3.Error as error:
            raise StorageError(f"the database cannot be read: {type(error).__name__}") from error
    folders: list[dict[str, object]] = []
    for folder in FOLDERS:
        if folder.where == "logs":
            found = [paths.logs]
        elif "*" in folder.where:
            found = sorted(paths.root.glob(folder.where))
        else:
            found = [paths.root / folder.where]
        files = size = 0
        for item in found:
            if item.exists() and not item.is_symlink():
                counted = copies.tree_size(item)
                files, size = files + counted[0], size + counted[1]
        folders.append(
            {
                "folder": folder.name,
                "what": folder.what,
                "files": files,
                "bytes": size,
                "exported": folder.exported,
                "on_purge": folder.note,
            }
        )
    return {
        "tables": tables,
        "undeclared_tables": undeclared,
        "folders": folders,
        "older_copies": copies.survey(paths, frozenset(), frozenset()),
    }


def _table_names(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute(
        "SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"
    ).fetchall()
    names = [str(row[0]) for row in rows if not INTERNAL.match(str(row[0]))]
    known = declared()
    return [name for name in names if name not in known or known[name].kind != "derived"]


class _Writer:
    """Creates owner-only files under the export folder and remembers their hashes."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.files: dict[str, dict[str, object]] = {}

    def folder(self, relative: str) -> None:
        current = self.root
        for part in Path(relative).parts:
            current = current / part
            current.mkdir(mode=0o700, exist_ok=True)

    def write(self, relative: str, chunks: object) -> str:
        """Write an iterable of byte chunks to a new file. Returns its sha256."""
        target = self.root / relative
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        digest, size = hashlib.sha256(), 0
        with os.fdopen(os.open(target, flags, 0o600), "wb") as stream:
            for chunk in chunks:  # type: ignore[attr-defined]
                stream.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        self.files[relative] = {"sha256": digest.hexdigest(), "bytes": size}
        return digest.hexdigest()


def _plain(column: str, value: object) -> object:
    if isinstance(value, bytes):
        return {"base64": base64.b64encode(value).decode("ascii")}
    if isinstance(value, str) and column.endswith("_json"):
        try:
            return redact_value(json.loads(value))
        except ValueError:
            return redact(value)
    return redact(value) if isinstance(value, str) else value


def _rows(
    connection: sqlite3.Connection, table: str, withheld: tuple[str, ...]
) -> tuple[list[bytes], int]:
    cursor = connection.execute(f'SELECT * FROM "{table}"')  # noqa: S608 - name from sqlite_schema
    columns = [item[0] for item in cursor.description]
    lines: list[bytes] = []
    for row in cursor:
        record = {
            column: _plain(column, row[column]) for column in columns if column not in withheld
        }
        lines.append(json.dumps(record, ensure_ascii=False, sort_keys=True).encode() + b"\n")
    return lines, len(lines)


def _read_regular(path: Path, limit: int | None = None) -> bytes | None:
    """A regular file's bytes without following a link; None for anything else."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or (limit is not None and info.st_size > limit):
            return None
        return stream.read()


def _destination(paths: AppPaths, wanted: Path) -> Path:
    target = wanted.expanduser()
    if not target.is_absolute():
        target = Path.cwd() / target
    if target.is_symlink():
        raise InvalidRequest("the export folder must not be a symbolic link")
    resolved = target.resolve()
    for own in (paths.root.resolve(), paths.logs.resolve()):
        if resolved == own or own in resolved.parents:
            raise InvalidRequest("choose a folder outside SUAR's own folders")
    if target.exists():
        if not target.is_dir() or any(target.iterdir()):
            raise Conflict("the export folder must be new or empty; nothing was written")
    else:
        target.mkdir(mode=0o700, parents=True)
    target.chmod(0o700)
    return target


def _database(connection: sqlite3.Connection, out: _Writer, manifest: dict[str, object]) -> None:
    known = declared()
    tables: dict[str, int] = {}
    withheld: dict[str, list[str]] = {}
    out.folder("database")
    for name in _table_names(connection):
        holding = known.get(name)
        skip = holding.withheld if holding else ()
        lines, count = _rows(connection, name, skip)
        out.write(f"database/{name}.jsonl", lines)
        tables[name] = count
        if skip:
            withheld[name] = list(skip)
    manifest["tables"] = tables
    manifest["withheld_columns"] = withheld
    manifest["undeclared_tables"] = [name for name in tables if name not in known]
    row = connection.execute("SELECT max(version) FROM schema_migrations").fetchone()
    manifest["schema_version"] = int(row[0]) if row and row[0] is not None else 0


def _artifacts(
    connection: sqlite3.Connection, paths: AppPaths, out: _Writer, manifest: dict[str, object]
) -> None:
    damaged: list[str] = []
    copied = 0
    for row in connection.execute("SELECT sha256,storage_path FROM artifacts ORDER BY sha256"):
        digest, relative = str(row["sha256"]), str(row["storage_path"])
        data = _read_regular(paths.artifacts / relative)
        if relative != f"{digest[:2]}/{digest}" or data is None:
            damaged.append(digest)
            continue
        out.folder(f"artifacts/{digest[:2]}")
        if out.write(f"artifacts/{relative}", [data]) != digest:
            damaged.append(digest)
            continue
        copied += 1
    manifest["artifact_files"] = copied
    manifest["damaged_or_missing_artifacts"] = damaged


def _reports(connection: sqlite3.Connection, out: _Writer) -> None:
    out.folder("reports")
    for row in connection.execute("SELECT task_id,report_json FROM reports ORDER BY task_id"):
        task_id = str(row["task_id"])
        if not SAFE_NAME.match(task_id):
            continue
        try:
            text = render_markdown(json.loads(row["report_json"]))
        except KeyError, TypeError, ValueError, AttributeError:
            continue  # the record itself is in database/reports.jsonl either way
        out.write(f"reports/{task_id}.md", [redact(text).encode()])


def _loose_files(paths: AppPaths, out: _Writer, logs: bool) -> None:
    settings = _read_regular(paths.config_file, CHUNK)
    if settings is not None:
        out.folder("config")
        out.write("config/config.toml", [redact(settings.decode("utf-8", "replace")).encode()])
    if not logs or not paths.logs.is_dir() or paths.logs.is_symlink():
        return
    out.folder("logs")
    for item in sorted(paths.logs.iterdir()):
        data = _read_regular(item, MAX_LOG_BYTES)
        if data is not None and SAFE_NAME.match(item.name):
            out.write(f"logs/{item.name}", [redact(data.decode("utf-8", "replace")).encode()])


def export(paths: AppPaths, wanted: Path, now: datetime, *, logs: bool = True) -> dict[str, Any]:
    """Write the export and return its manifest (also stored as manifest.json)."""
    target = _destination(paths, wanted)
    out = _Writer(target)
    manifest: dict[str, Any] = {
        "created_utc": to_iso(now),
        "application": __version__,
        "what": "everything SUAR holds about your tasks, with secrets removed",
        "not_included": list(NOT_INCLUDED),
        "older_copies": copies.survey(paths, frozenset(), frozenset()),
        "notes": [
            "stored text was passed through the secret filter again; a secret in an unusual"
            " format can still be present, and artifact files are copied byte for byte",
            "tables are JSON Lines, one record per line; columns ending in _json are expanded",
        ],
    }
    if paths.database.exists():
        try:
            with closing(connect(paths.database, read_only=True)) as connection:
                connection.execute("BEGIN")  # one snapshot for every table
                _database(connection, out, manifest)
                _artifacts(connection, paths, out, manifest)
                _reports(connection, out)
                connection.execute("ROLLBACK")
        except sqlite3.Error as error:
            raise StorageError(f"the database cannot be read: {type(error).__name__}") from error
    else:
        manifest["tables"] = {}
        manifest["notes"] = [*manifest["notes"], "there is no task database yet"]
    _loose_files(paths, out, logs)
    manifest["files"] = out.files
    out.write("manifest.json", [json.dumps(manifest, indent=2, ensure_ascii=False).encode()])
    return {**manifest, "path": str(target)}


def verify(folder: Path) -> list[str]:
    """Problems found comparing an export with its manifest; empty when it is intact."""
    try:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        files = dict(manifest["files"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        return [f"manifest unreadable: {type(error).__name__}"]
    problems: list[str] = []
    for relative, expected in files.items():
        data = _read_regular(folder / relative)
        if data is None:
            problems.append(f"missing: {relative}")
        elif hashlib.sha256(data).hexdigest() != expected["sha256"]:
            problems.append(f"changed: {relative}")
    listed = set(files) | {"manifest.json"}
    for item in sorted(folder.rglob("*")):
        if item.is_file() and str(item.relative_to(folder)) not in listed:
            problems.append(f"not in the manifest: {item.relative_to(folder)}")
    return problems
