"""Purge rules for the tables other features added: nothing stays behind, nothing is refused."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from conftest import Harness

type Run = Callable[[Coroutine[Any, Any, None]], None]
type Build = Callable[..., Harness]

# Inserted in this order so that every reference has something to point at.
TASK_TABLES = (
    "skill_uses",
    "desktop_snapshots",
    "desktop_elements",
    "desktop_captures",
    "adapt_examples",
    "coding_runs",
    "coding_cycles",
    "dep_plans",
    "dep_capabilities",
)
SCOPE_TABLES = (
    "memory_trust",
    "memory_vectors",
    "schedule_details",
    "schedule_watches",
    "schedule_run_details",
)


def add(connection: sqlite3.Connection, table: str, **given: object) -> None:
    """One row with every required column filled; checks are off, references are not."""
    values = dict(given)
    for row in connection.execute(f"PRAGMA table_info({table})").fetchall():
        name, kind, required, default, key = row[1], row[2].upper(), row[3], row[4], row[5]
        if name in values or default is not None or not (required or key):
            continue
        if name.endswith("_json"):
            values[name] = "{}"
        elif kind == "TEXT":
            values[name] = "a" * 64
        else:
            values[name] = 1 if kind == "INTEGER" else 1.0 if kind == "REAL" else b"x"
    columns, marks = ",".join(values), ",".join("?" * len(values))
    connection.execute(f"INSERT INTO {table}({columns}) VALUES({marks})", tuple(values.values()))


def count(connection: sqlite3.Connection, table: str) -> int:
    return int(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0])


def test_a_scope_purge_reaches_every_feature_table(harness: Build, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work, scope_id="s")
            task = await h.submit(("files.write", {"path": str(work / "n.txt"), "content": "hi"}))
            assert await h.settle(task) == "SUCCEEDED"
            db = h.sup.database.connection
            action = db.execute("SELECT id FROM actions").fetchone()[0]
            workspace = h.sup.paths.root / "worktrees" / "run1"
            workspace.mkdir(parents=True)
            db.execute("PRAGMA ignore_check_constraints=ON")
            add(db, "skill_uses", action_id=action, task_id=task)
            add(db, "desktop_snapshots", id="ds", task_id=task, action_id=action)
            add(db, "desktop_elements", snapshot_id="ds")
            add(db, "desktop_captures", task_id=task, action_id=action)
            add(db, "adapt_examples", task_id=task)
            add(
                db,
                "coding_runs",
                id="cr",
                task_id=task,
                workspace=str(workspace),
                diff_artifact=None,
            )
            add(db, "coding_cycles", run_id="cr")
            add(db, "dep_plans", task_id=task)
            add(db, "dep_capabilities", task_id=task, action_id=action)
            add(db, "memories", id="m", scope_id="s")
            add(db, "memory_vectors", memory_id="m")
            add(db, "schedules", id="sc", scope_id="s")
            add(db, "schedule_details", schedule_id="sc")
            add(db, "schedule_watches", schedule_id="sc")
            add(db, "schedule_runs", schedule_id="sc", occurrence_utc="t", task_id=task)
            add(db, "schedule_run_details", schedule_id="sc", occurrence_utc="t")
            db.execute("PRAGMA ignore_check_constraints=OFF")
            db.commit()
            assert all(count(db, table) == 1 for table in TASK_TABLES + SCOPE_TABLES)

            plan = await h.rpc("privacy.plan", selector={"scope": "s"})
            done = await h.rpc("privacy.purge", selector={"scope": "s"}, token=plan["token"])

            left = {t: count(db, t) for t in TASK_TABLES + SCOPE_TABLES if count(db, t)}
            assert left == {}
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert not workspace.exists() and done["problems"] == []

    run(scenario())
