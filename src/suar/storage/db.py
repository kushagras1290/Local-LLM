"""SQLite connection policy, transactions and the versioned migrator."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib import resources
from pathlib import Path

from suar.canonical import sha256_text
from suar.clock import Clock, system_clock, to_iso
from suar.errors import MigrationError, StorageError

# Earlier releases contain the WAL-reset corruption race (sqlite.org/releaselog/3_51_3.html).
MIN_SQLITE = (3, 51, 3)
BUSY_TIMEOUT_MS = 5000

_BOOTSTRAP = """CREATE TABLE IF NOT EXISTS schema_migrations (
version INTEGER PRIMARY KEY,
applied_utc TEXT NOT NULL,
checksum TEXT NOT NULL CHECK(length(checksum)=64)
)"""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return sha256_text(self.sql)


def load_migrations() -> tuple[Migration, ...]:
    folder = resources.files("suar.storage") / "migrations"
    found = [
        Migration(int(item.name.split("_", 1)[0]), item.name, item.read_text(encoding="utf-8"))
        for item in folder.iterdir()
        if item.name.endswith(".sql")
    ]
    found.sort(key=lambda migration: migration.version)
    if [migration.version for migration in found] != list(range(1, len(found) + 1)):
        raise MigrationError("migration files are missing or misnumbered")
    return tuple(found)


def _statements(sql: str) -> Iterator[str]:
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            yield buffer
            buffer = ""
    if buffer.strip():
        raise MigrationError("migration ends with an incomplete statement")


def connect(path: Path, *, read_only: bool = False) -> sqlite3.Connection:
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        raise StorageError(f"SQLite {sqlite3.sqlite_version} is too old; need 3.51.3 or later")
    uri = f"{path.absolute().as_uri()}{'?mode=ro' if read_only else ''}"
    connection = sqlite3.connect(
        uri, uri=True, isolation_level=None, timeout=BUSY_TIMEOUT_MS / 1000
    )
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
    if not read_only:
        mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if mode != "wal":
            connection.close()
            raise StorageError("the database volume does not support WAL")
        connection.execute("PRAGMA synchronous = FULL")
    return connection


def integrity_problems(connection: sqlite3.Connection) -> list[str]:
    problems = [
        str(row[0]) for row in connection.execute("PRAGMA integrity_check") if row[0] != "ok"
    ]
    problems += [
        f"foreign key violation in {row[0]}"
        for row in connection.execute("PRAGMA foreign_key_check")
    ]
    return problems


class Database:
    """The supervisor's single logical writer. Bound to the thread that opened it."""

    def __init__(self, path: Path, clock: Clock = system_clock) -> None:
        self.path = path
        self.clock = clock
        self.connection = connect(path)
        path.chmod(0o600)

    def close(self) -> None:
        self.connection.close()

    def now(self) -> str:
        return to_iso(self.clock())

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE transaction. Nested use joins the outer transaction."""
        if self.connection.in_transaction:
            yield self.connection
            return
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield self.connection
        except BaseException:
            if self.connection.in_transaction:
                self.connection.execute("ROLLBACK")
            raise
        self.connection.execute("COMMIT")

    def one(self, sql: str, *params: object) -> sqlite3.Row | None:
        row = self.connection.execute(sql, params).fetchone()
        assert row is None or isinstance(row, sqlite3.Row)  # noqa: S101 - narrows Any
        return row

    def all(self, sql: str, *params: object) -> list[sqlite3.Row]:
        return self.connection.execute(sql, params).fetchall()

    def schema_version(self) -> int:
        exists = self.one("SELECT 1 FROM sqlite_schema WHERE name='schema_migrations'")
        if exists is None:
            return 0
        row = self.one("SELECT coalesce(max(version),0) AS version FROM schema_migrations")
        return int(row["version"]) if row else 0

    def migrate(
        self,
        migrations: tuple[Migration, ...] | None = None,
        before_upgrade: Callable[[int], None] | None = None,
    ) -> int:
        """Apply pending migrations, each in its own transaction, verifying past checksums."""
        available = load_migrations() if migrations is None else migrations
        current = self.schema_version()
        if current > len(available):
            raise MigrationError(
                f"database schema {current} is newer than this release supports ({len(available)})"
            )
        if current:
            for row in self.all("SELECT version, checksum FROM schema_migrations ORDER BY version"):
                if available[row["version"] - 1].checksum != row["checksum"]:
                    raise MigrationError(f"checksum of applied migration {row['version']} changed")
        pending = available[current:]
        if pending and current and before_upgrade is not None:
            before_upgrade(current)
        for migration in pending:
            try:
                with self.tx() as connection:
                    connection.execute(_BOOTSTRAP)
                    for statement in _statements(migration.sql):
                        connection.execute(statement)
                    connection.execute(
                        "INSERT INTO schema_migrations(version,applied_utc,checksum) VALUES(?,?,?)",
                        (migration.version, self.now(), migration.checksum),
                    )
            except sqlite3.Error as error:
                raise MigrationError(f"migration {migration.name} failed: {error}") from error
        return len(available)

    def get_meta(self, key: str) -> str | None:
        row = self.one("SELECT value FROM meta WHERE key=?", key)
        return None if row is None else str(row["value"])

    def set_meta(self, key: str, value: str | None) -> None:
        with self.tx() as connection:
            if value is None:
                connection.execute("DELETE FROM meta WHERE key=?", (key,))
            else:
                connection.execute(
                    "INSERT INTO meta(key,value) VALUES(?,?)"
                    " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )
