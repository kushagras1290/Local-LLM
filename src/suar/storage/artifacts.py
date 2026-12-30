"""Content-addressed artifact store (B38)."""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import time
from pathlib import Path

from suar.clock import after
from suar.config import Config
from suar.errors import Busy, Forbidden, InvalidRequest, NotFound, StorageError
from suar.storage.db import Database
from suar.storage.tasks import new_id

ORPHAN_GRACE_SECONDS = 24 * 3600
RETENTION_SECONDS = 30 * 24 * 3600
CHUNK = 1024 * 1024
GIB = 1024**3


def fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def hash_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class ArtifactStore:
    def __init__(self, database: Database, root: Path, config: Config) -> None:
        self._db = database
        self._root = root
        self._quota = config.resources.artifact_quota_mb * 1024 * 1024
        self._reserve = config.resources.disk_reserve_gb * GIB

    def _path(self, digest: str) -> Path:
        return self._root / digest[:2] / digest

    def check_capacity(self, incoming: int) -> None:
        if shutil.disk_usage(self._root).free - incoming < self._reserve:
            raise Busy("free disk space is below the configured reserve", reason="DISK_FULL")
        row = self._db.one("SELECT coalesce(sum(size_bytes),0) AS total FROM artifacts")
        if row and row["total"] + incoming > self._quota:
            raise Busy("artifact quota reached", reason="ARTIFACT_QUOTA")

    def put(
        self,
        data: bytes,
        *,
        mime: str,
        task_id: str,
        purpose: str,
        action_id: str | None = None,
    ) -> str:
        """Write content durably, then register it. A crash in between leaves only an orphan."""
        self.check_capacity(len(data))
        digest = hashlib.sha256(data).hexdigest()
        target = self._path(digest)
        if not target.exists() or hash_file(target) != digest:
            target.parent.mkdir(mode=0o700, exist_ok=True)
            staged = target.with_name(f".{digest}.{new_id('w')}")
            descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(staged, target)
                fsync_directory(target.parent)
            finally:
                staged.unlink(missing_ok=True)
        with self._db.tx() as connection:
            row = self._db.one("SELECT id FROM artifacts WHERE sha256=?", digest)
            artifact_id = str(row["id"]) if row else new_id("art")
            if row is None:
                connection.execute(
                    "INSERT INTO artifacts(id,sha256,storage_path,size_bytes,mime,created_utc,"
                    "retention_class) VALUES(?,?,?,?,?,?,'TASK')",
                    (
                        artifact_id,
                        digest,
                        f"{digest[:2]}/{digest}",
                        len(data),
                        mime,
                        self._db.now(),
                    ),
                )
            connection.execute(
                "INSERT INTO artifact_refs(id,artifact_id,task_id,action_id,purpose,expires_utc)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(artifact_id,task_id,purpose)"
                " DO UPDATE SET expires_utc=excluded.expires_utc",
                (
                    new_id("ref"),
                    artifact_id,
                    task_id,
                    action_id,
                    purpose,
                    after(self._db.clock(), RETENTION_SECONDS),
                ),
            )
        return artifact_id

    def describe(self, artifact_id: str) -> sqlite3.Row:
        row = self._db.one("SELECT * FROM artifacts WHERE id=?", artifact_id)
        if row is None:
            raise NotFound(f"no artifact {artifact_id!r}")
        return row

    def is_intact(self, artifact_id: str) -> bool:
        row = self._db.one("SELECT sha256 FROM artifacts WHERE id=?", artifact_id)
        if row is None:
            return False
        path = self._path(row["sha256"])
        return path.is_file() and hash_file(path) == row["sha256"]

    def read(
        self, artifact_id: str, *, task_id: str | None = None, offset: int = 0, limit: int = CHUNK
    ) -> bytes:
        """Read after verifying the digest. ``task_id`` restricts access to that task's refs."""
        if offset < 0 or not 0 < limit <= 256 * CHUNK:
            raise InvalidRequest("artifact range is invalid")
        row = self.describe(artifact_id)
        if task_id is not None and not self._db.one(
            "SELECT 1 FROM artifact_refs WHERE artifact_id=? AND task_id=?", artifact_id, task_id
        ):
            raise Forbidden("artifact does not belong to this task")
        if not self.is_intact(artifact_id):
            raise StorageError(f"artifact {artifact_id} is missing or damaged")
        with self._path(row["sha256"]).open("rb") as stream:
            stream.seek(offset)
            return stream.read(limit)

    def for_task(self, task_id: str) -> list[sqlite3.Row]:
        return self._db.all(
            "SELECT a.id,a.sha256,a.size_bytes,a.mime,r.purpose,r.action_id FROM artifact_refs r"
            " JOIN artifacts a ON a.id=r.artifact_id WHERE r.task_id=? ORDER BY r.rowid",
            task_id,
        )

    def gc(self) -> int:
        """Drop expired references, unreferenced rows, and orphan files past the grace period."""
        now = self._db.now()
        removed = 0
        with self._db.tx() as connection:
            connection.execute(
                "DELETE FROM artifact_refs WHERE expires_utc<=? AND task_id IN"
                " (SELECT id FROM tasks WHERE state IN"
                " ('SUCCEEDED','PARTIAL','FAILED','CANCELLED'))",
                (now,),
            )
            connection.execute(
                "DELETE FROM artifacts WHERE"
                " NOT EXISTS(SELECT 1 FROM artifact_refs r WHERE r.artifact_id=artifacts.id)"
                " AND NOT EXISTS(SELECT 1 FROM sources s WHERE s.artifact_id=artifacts.id)"
                " AND NOT EXISTS(SELECT 1 FROM skill_versions v"
                "  WHERE v.test_artifact_id=artifacts.id)"
                " AND NOT EXISTS(SELECT 1 FROM model_runs m"
                "  WHERE m.evaluation_artifact_id=artifacts.id)"
            )
        known = {row["sha256"] for row in self._db.all("SELECT sha256 FROM artifacts")}
        cutoff = time.time() - ORPHAN_GRACE_SECONDS
        for path in self._root.glob("??/*"):
            if path.name not in known and path.lstat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
        return removed
