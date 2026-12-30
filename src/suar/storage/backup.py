"""Verified snapshots and offline restore (B40)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from suar import __version__
from suar.clock import to_iso
from suar.errors import Busy, Conflict, NotFound, StorageError
from suar.paths import AppPaths, write_private
from suar.storage.artifacts import fsync_directory, hash_file
from suar.storage.db import connect, integrity_problems, load_migrations

MANIFEST = "manifest.json"
HOLD_KEY = "recovery_hold"
FREE_SPACE_FACTOR = 2


def _artifact_rows(connection: sqlite3.Connection) -> dict[str, str]:
    exists = connection.execute("SELECT 1 FROM sqlite_schema WHERE name='artifacts'").fetchone()
    if exists is None:
        return {}
    rows = connection.execute("SELECT sha256,storage_path FROM artifacts").fetchall()
    return {str(row["sha256"]): str(row["storage_path"]) for row in rows}


def create(paths: AppPaths, source: sqlite3.Connection, label: str = "manual") -> Path:
    """Snapshot the live database with SQLite's online backup API plus referenced artifacts."""
    size = sum(item.stat().st_size for item in paths.data.rglob("*") if item.is_file())
    if shutil.disk_usage(paths.backups).free < size * FREE_SPACE_FACTOR:
        raise Busy("not enough free disk space for a backup", reason="DISK_FULL")
    created = datetime.now(UTC)
    name = f"{created.strftime('%Y%m%dT%H%M%S%fZ')}-{label}"
    staging = paths.backups / f".{name}.partial"
    staging.mkdir(mode=0o700)
    try:
        database = staging / "suar.db"
        with closing(sqlite3.connect(database, isolation_level=None)) as target:
            source.backup(target)
            target.execute("PRAGMA journal_mode = DELETE")
        database.chmod(0o600)
        with closing(connect(database, read_only=True)) as snapshot:
            problems = integrity_problems(snapshot)
            if problems:
                raise StorageError(f"snapshot failed integrity checks: {problems[0]}")
            artifacts = _artifact_rows(snapshot)
            row = snapshot.execute("SELECT max(version) AS v FROM schema_migrations").fetchone()
            schema_version = int(row["v"])
        missing: list[str] = []
        for digest, relative in artifacts.items():
            origin, copy = paths.artifacts / relative, staging / "artifacts" / relative
            if not origin.is_file() or hash_file(origin) != digest:
                missing.append(digest)
                continue
            copy.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(origin, copy)
            copy.chmod(0o600)
            if hash_file(copy) != digest:
                raise StorageError("artifact copy failed verification")
        manifest = {
            "created_utc": to_iso(created),
            "application": __version__,
            "schema_version": schema_version,
            "database_sha256": hash_file(database),
            "artifacts": {d: p for d, p in artifacts.items() if d not in missing},
            "missing_artifacts": missing,
        }
        write_private(staging / MANIFEST, json.dumps(manifest, indent=2).encode())
        final = paths.backups / name
        os.rename(staging, final)
        fsync_directory(paths.backups)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return final


def verify(snapshot: Path) -> dict[str, object]:
    try:
        manifest = json.loads((snapshot / MANIFEST).read_text(encoding="utf-8"))
        database_hash, artifacts = manifest["database_sha256"], manifest["artifacts"]
        version = int(manifest["schema_version"])
    except FileNotFoundError as error:
        raise NotFound("not a SUAR backup: manifest is missing") from error
    except (ValueError, KeyError, TypeError) as error:
        raise StorageError("backup manifest is damaged") from error
    if version > len(load_migrations()):
        raise StorageError("backup was made by a newer release")
    database = snapshot / "suar.db"
    if not database.is_file() or hash_file(database) != database_hash:
        raise StorageError("backup database does not match its manifest")
    for digest, relative in artifacts.items():
        path = snapshot / "artifacts" / f"{digest[:2]}/{digest}"
        if relative != f"{digest[:2]}/{digest}" or not path.is_file() or hash_file(path) != digest:
            raise StorageError(f"backup artifact {digest[:12]} is missing or damaged")
    with closing(connect(database, read_only=True)) as connection:
        if problems := integrity_problems(connection):
            raise StorageError(f"backup failed integrity checks: {problems[0]}")
    result: dict[str, object] = manifest
    return result


def restore(paths: AppPaths, snapshot: Path) -> Path | None:
    """Swap in a verified snapshot. The caller holds the supervisor lock.

    The previous data directory is kept. Dispatch stays on hold until the owner releases it,
    because work recorded as pending in the snapshot may have completed after it was taken.
    """
    manifest = verify(snapshot)
    staging = paths.root / ".data.restore"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(mode=0o700)
    try:
        shutil.copyfile(snapshot / "suar.db", staging / "suar.db")
        (staging / "suar.db").chmod(0o600)
        if (snapshot / "artifacts").is_dir():
            shutil.copytree(snapshot / "artifacts", staging / "artifacts")
        else:
            (staging / "artifacts").mkdir(mode=0o700)
        if hash_file(staging / "suar.db") != manifest["database_sha256"]:
            raise StorageError("restored database failed verification")
        with closing(connect(staging / "suar.db")) as connection:
            if not connection.execute("SELECT 1 FROM sqlite_schema WHERE name='meta'").fetchone():
                raise Conflict("this backup predates restorable schemas")
            connection.execute(
                "INSERT INTO meta(key,value) VALUES(?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (HOLD_KEY, f"restored from {snapshot.name}"),
            )
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        previous: Path | None = None
        if paths.data.exists():
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
            previous = paths.root / f"data.replaced-{stamp}"
            os.rename(paths.data, previous)
        os.rename(staging, paths.data)
        fsync_directory(paths.root)
        return previous
    finally:
        shutil.rmtree(staging, ignore_errors=True)
