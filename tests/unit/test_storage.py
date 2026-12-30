from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta

import pytest

from suar.config import Config, ResourcesConfig
from suar.errors import (
    BudgetExhausted,
    Busy,
    Conflict,
    InvalidRequest,
    MigrationError,
    StaleLease,
    StorageError,
)
from suar.paths import AppPaths
from suar.storage.artifacts import ORPHAN_GRACE_SECONDS, ArtifactStore
from suar.storage.db import Database, Migration, connect, integrity_problems, load_migrations
from suar.storage.scopes import ScopeStore
from suar.storage.tasks import TERMINAL, TRANSITIONS, TaskStore


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


class Store:
    def __init__(self, paths: AppPaths, config: Config) -> None:
        self.clock = Clock()
        self.db = Database(paths.database, self.clock)
        self.db.migrate()
        self.tasks = TaskStore(self.db, config)
        self.scopes = ScopeStore(self.db)
        self.scopes.create({"scope_id": "s"})

    def submit(self, key: str = "key", **extra: object) -> str:
        return str(
            self.tasks.submit(
                client_key=key, objective={"o": key, **extra}, mode="instant", scope_id="s"
            )[0]["id"]
        )


@pytest.fixture
def store(paths: AppPaths, config: Config) -> Store:
    return Store(paths, config)


def test_submission_is_idempotent(store: Store) -> None:
    first = store.submit()
    assert store.submit() == first
    with pytest.raises(Conflict):
        store.submit(other=True)


def test_queue_limit_gives_a_retryable_error(paths: AppPaths) -> None:
    store = Store(paths, Config(schema_version=1, resources=ResourcesConfig(max_queued_tasks=1)))
    store.submit("one")
    with pytest.raises(Busy):
        store.submit("two")
    store.submit("one")


def test_only_one_claim_wins_across_connections(
    store: Store, paths: AppPaths, config: Config
) -> None:
    task = store.submit()
    other = TaskStore(Database(paths.database, store.clock), config)
    assert store.tasks.claim(task, 0, "a") is not None
    assert other.claim(task, 0, "b") is None


def test_cancelled_or_overdue_tasks_cannot_be_claimed(store: Store) -> None:
    task = store.submit("a")
    store.tasks.request_cancel(task, None)
    assert store.tasks.claim(task, store.tasks.get(task)["version"], "w") is None
    late = store.submit("b")
    store.clock.now += timedelta(days=2)
    assert store.tasks.claim(late, 0, "w") is None


def test_expired_lease_is_fenced_and_cannot_write(store: Store) -> None:
    task = store.submit()
    lease = store.tasks.claim(task, 0, "w")
    assert lease
    store.clock.now += timedelta(seconds=31)
    with pytest.raises(StaleLease):
        store.tasks.require_lease(lease, unexpired=True)
    assert store.tasks.renew(lease)
    store.tasks.require_lease(lease, unexpired=True)
    store.clock.now += timedelta(seconds=31)
    assert store.tasks.fence_expired() == [task]
    assert store.tasks.get(task)["state"] == "INTERRUPTED"
    assert not store.tasks.renew(lease)
    with pytest.raises(StaleLease):
        store.tasks.transition(task, "INTERRUPTED", "PLANNING", {}, lease=lease)
    assert store.tasks.claim(task, store.tasks.get(task)["version"], "w2") is not None


def test_transition_table_is_enforced(store: Store) -> None:
    task = store.submit()
    for state in ("RUNNING", "SUCCEEDED", "VERIFYING"):
        with pytest.raises(Conflict):
            store.tasks.transition(task, "QUEUED", state, {})
    with pytest.raises(Conflict):
        store.tasks.transition(task, "PLANNING", "RUNNING", {})
    assert not TERMINAL & set(TRANSITIONS)


def test_terminal_tasks_are_immutable_in_sql(store: Store) -> None:
    task = store.submit()
    store.tasks.transition(task, "QUEUED", "FAILED", {})
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        store.db.connection.execute("UPDATE tasks SET state='QUEUED' WHERE id=?", (task,))


def test_budget_reservation_settlement_and_exhaustion(store: Store) -> None:
    task = store.submit()
    hold = store.tasks.reserve(task, "tool_calls", 4)
    with pytest.raises(BudgetExhausted):
        store.tasks.reserve(task, "tool_calls", 2)
    store.tasks.settle(hold, 1)
    store.tasks.settle(hold, 4)
    assert store.tasks.budgets(task)["tool_calls"] == {"limit": 5, "spent": 1, "reserved": 0}
    with pytest.raises(BudgetExhausted):
        store.tasks.reserve(task, "cost_minor", 1)
    store.tasks.reserve(task, "tool_calls", 3)
    assert store.tasks.settle_orphans() == 1
    assert store.tasks.remaining(task, "tool_calls") == 1


def test_crash_charges_elapsed_time_but_not_downtime(store: Store) -> None:
    origin = store.db.clock()
    for later, expected in ((2, 2_000), (86_400, 10_000), (-60, 20_000)):
        store.db.clock = lambda: origin
        task = store.submit(f"key{later}")
        assert store.tasks.claim(task, store.tasks.get(task)["version"], "w")
        store.tasks.reserve(task, "time_ms", 20_000)
        store.db.clock = lambda later=later: origin + timedelta(seconds=later)
        assert store.tasks.settle_orphans() == 1
        assert store.tasks.budgets(task)["time_ms"]["spent"] == expected


def test_budget_extension_applies_once(store: Store) -> None:
    task = store.submit()
    assert store.tasks.extend(task, "grant-0001", {"tool_calls": 3})
    assert not store.tasks.extend(task, "grant-0001", {"tool_calls": 3})
    assert store.tasks.remaining(task, "tool_calls") == 8
    with pytest.raises(Conflict):
        store.tasks.extend(task, "grant-0001", {"tool_calls": 4})
    for units in ({"cost_minor": 1}, {}, {"tool_calls": -1}, {"nope": 1}):
        with pytest.raises(InvalidRequest):
            store.tasks.extend(task, "grant-0002", units)


def _insert_action(db: Database, key: str, approval: str | None = None) -> None:
    db.connection.execute(
        "INSERT INTO actions VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,NULL,NULL)",
        (key, "at", "s", "t", "1", "0" * 64, "{}", key, "READ", "INTENT", approval),
    )


def test_schema_invariants_from_e08(store: Store) -> None:
    task = store.submit()
    run = store.db.connection.execute
    attempt = "INSERT INTO attempts(id,task_id,seq,started_utc) VALUES(?,?,?,'x')"
    run(attempt, ("at", task, 1))
    approval = "INSERT INTO approvals VALUES('ap',?,?,?,'n','x','ALLOW',NULL,NULL)"
    run(approval, (task, "0" * 64, "0" * 64))
    _insert_action(store.db, "a1", "ap")
    skill = "INSERT INTO skill_versions VALUES('k',?,?,'ACTIVE','{}',NULL,'x')"
    run(skill, ("1", "0" * 64))
    failures = [
        lambda: run(attempt, ("at2", task, 2)),
        lambda: run("UPDATE budgets SET spent_units=limit_units+1"),
        lambda: _insert_action(store.db, "a1"),
        lambda: _insert_action(store.db, "a2", "ap"),
        lambda: run(skill, ("2", "0" * 64)),
        lambda: run("UPDATE tasks SET scope_id='missing'"),
    ]
    for attempt_violation in failures:
        with pytest.raises(sqlite3.IntegrityError):
            attempt_violation()
    memory = "INSERT INTO memories VALUES(?,'s','fact',?,'{}',1.0,NULL,?,'x',NULL)"
    run(memory, ("m1", "blue heron", "ACTIVE"))
    run(memory, ("m2", "blue whale", "SUGGESTED"))
    found = store.db.all("SELECT memory_id FROM memory_fts WHERE memory_fts MATCH 'blue'")
    assert [row["memory_id"] for row in found] == ["m1"]
    run("UPDATE memories SET state='SUPERSEDED' WHERE id='m1'")
    assert not store.db.all("SELECT memory_id FROM memory_fts WHERE memory_fts MATCH 'blue'")
    assert integrity_problems(store.db.connection) == []


def test_failed_migration_leaves_the_old_schema(store: Store) -> None:
    current = load_migrations()
    broken = Migration(len(current) + 1, "bad.sql", "CREATE TABLE fresh(x);\nSELECT nope;\n")
    seen: list[int] = []
    with pytest.raises(MigrationError):
        store.db.migrate((*current, broken), before_upgrade=seen.append)
    assert seen == [len(current)] and store.db.schema_version() == len(current)
    assert store.db.one("SELECT 1 FROM sqlite_schema WHERE name='fresh'") is None


def test_edited_or_newer_schemas_are_refused(store: Store) -> None:
    current = load_migrations()
    edited = (Migration(1, "x", "-- changed\n"), *current[1:])
    with pytest.raises(MigrationError, match="checksum"):
        store.db.migrate(edited)
    with pytest.raises(MigrationError, match="newer"):
        store.db.migrate(current[:-1])


def test_artifacts(store: Store, paths: AppPaths, config: Config) -> None:
    artifacts = ArtifactStore(store.db, paths.artifacts, config)
    task = store.submit()
    first = artifacts.put(b"data", mime="text/plain", task_id=task, purpose="log")
    assert artifacts.put(b"data", mime="text/plain", task_id=task, purpose="copy") == first
    assert artifacts.read(first, task_id=task) == b"data"
    with pytest.raises(Exception, match="belong"):
        artifacts.read(first, task_id="someone-else")
    row = artifacts.describe(first)
    file = paths.artifacts / row["storage_path"]
    assert file.stat().st_mode & 0o777 == 0o600
    file.write_bytes(b"tampered")
    assert not artifacts.is_intact(first)
    with pytest.raises(StorageError):
        artifacts.read(first)


def test_gc_keeps_recent_orphans_and_live_references(
    store: Store, paths: AppPaths, config: Config
) -> None:
    artifacts = ArtifactStore(store.db, paths.artifacts, config)
    task = store.submit()
    kept = artifacts.put(b"kept", mime="text/plain", task_id=task, purpose="log")
    orphans = [paths.artifacts / "aa" / name for name in ("new", "old")]
    orphans[0].parent.mkdir(exist_ok=True)
    for orphan in orphans:
        orphan.write_bytes(b"x")
    old = time.time() - ORPHAN_GRACE_SECONDS - 60
    os.utime(orphans[1], (old, old))
    assert artifacts.gc() == 1
    assert orphans[0].exists() and not orphans[1].exists()
    store.clock.now += timedelta(days=31)
    artifacts.gc()
    assert artifacts.is_intact(kept)
    store.tasks.transition(task, "QUEUED", "FAILED", {})
    artifacts.gc()
    assert not artifacts.is_intact(kept)


def test_stored_scope_tampering_is_detected(store: Store) -> None:
    store.db.connection.execute(
        "UPDATE scopes SET scope_json=json_set(scope_json,'$.capabilities[0]','shell.exec')"
    )
    with pytest.raises(Exception, match="hash"):
        store.scopes.get("s")


def test_database_file_is_private(store: Store, paths: AppPaths) -> None:
    assert paths.database.stat().st_mode & 0o777 == 0o600
    with connect(paths.database, read_only=True) as reader, pytest.raises(sqlite3.OperationalError):
        reader.execute("DELETE FROM tasks")
    assert json.loads(store.db.all("SELECT scope_json FROM scopes")[0][0])["scope_id"] == "s"
