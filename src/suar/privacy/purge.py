"""Purge by task, scope or age, and the erasure of everything (RB13).

A purge runs once as a rehearsal and once for real. The rehearsal does the whole deletion in a
transaction, records what it removed and rolls back; its digest is the confirmation token. The
real run must reproduce that digest before it commits, so what is removed is exactly what the
owner was shown. Files are touched only after the commit.
"""

from __future__ import annotations

import json
import logging
import shutil
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from suar.canonical import canonical_hash
from suar.clock import to_iso
from suar.errors import Conflict, NotFound, StorageError
from suar.logs import log
from suar.paths import AppPaths
from suar.privacy import copies
from suar.privacy.holdings import HOLDINGS

LOGGER = logging.getLogger("suar.privacy")
TERMINAL = ("SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED")
HOLD_KEY = "incident_hold"
SHOWN_IDS = 20
MAX_TASKS = 500
Identifier = Annotated[str, Field(min_length=1, max_length=128)]

_TEMPORARY = (
    "CREATE TEMP TABLE IF NOT EXISTS purge_tasks(id TEXT PRIMARY KEY, since TEXT, until TEXT)",
    "CREATE TEMP TABLE IF NOT EXISTS purge_actions(id TEXT PRIMARY KEY)",
    "CREATE TEMP TABLE IF NOT EXISTS purge_scopes(id TEXT PRIMARY KEY)",
    "CREATE TEMP TABLE IF NOT EXISTS purge_evidence(id TEXT PRIMARY KEY)",
    "CREATE TEMP TABLE IF NOT EXISTS purge_sources(id TEXT PRIMARY KEY)",
    "CREATE TEMP TABLE IF NOT EXISTS purge_artifacts(id TEXT PRIMARY KEY)",
)
_TEMPORARY_NAMES = ("tasks", "actions", "scopes", "evidence", "sources", "artifacts")


class Selector(BaseModel):
    """Exactly one of: named tasks, one scope, or everything finished before a cutoff."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    tasks: Annotated[list[Identifier], Field(max_length=MAX_TASKS)] = []
    scope: Identifier | None = None
    older_than_days: Annotated[int, Field(ge=0, le=36500)] | None = None
    # Also delete backups, set-aside data folders and bundles that still hold these records.
    copies: bool = False

    @model_validator(mode="after")
    def _one_kind(self) -> Self:
        chosen = [bool(self.tasks), self.scope is not None, self.older_than_days is not None]
        if sum(chosen) != 1:
            raise ValueError("name tasks, or one scope, or an age: exactly one of them")
        return self

    @property
    def kind(self) -> str:
        return "tasks" if self.tasks else "scope" if self.scope is not None else "age"


@dataclass(slots=True)
class _Work:
    tasks: list[str] = field(default_factory=list)
    scopes: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    rows: dict[str, int] = field(default_factory=dict)
    detached: dict[str, int] = field(default_factory=dict)
    retained: dict[str, int] = field(default_factory=dict)
    files: list[str] = field(default_factory=list)
    workspaces: list[str] = field(default_factory=list)
    file_bytes: int = 0
    older: list[copies.Entry] = field(default_factory=list)
    logs: dict[str, int] = field(default_factory=dict)


def _tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")
    return {str(row[0]) for row in rows}


def held_back(connection: sqlite3.Connection) -> str | None:
    """The moment an incident hold was set, if one is in force."""
    if "meta" not in _tables(connection):
        return None
    row = connection.execute("SELECT value FROM meta WHERE key=?", (HOLD_KEY,)).fetchone()
    return str(row[0]) if row else None


def _select(connection: sqlite3.Connection, selector: Selector, now: datetime) -> str | None:
    """Fill temp.purge_tasks and temp.purge_scopes. Returns the cutoff for a purge by age."""
    marks = ",".join("?" for _ in TERMINAL)
    cutoff: str | None = None
    if selector.tasks:
        for task_id in dict.fromkeys(selector.tasks):
            row = connection.execute("SELECT state FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None:
                raise NotFound(f"there is no task {task_id}")
            if row[0] not in TERMINAL:
                raise Conflict(
                    f"task {task_id} is {row[0]}; cancel it and wait before purging it",
                    reason="TASK_ACTIVE",
                )
            connection.execute("INSERT INTO temp.purge_tasks(id) VALUES(?)", (task_id,))
    elif selector.scope is not None:
        if not connection.execute("SELECT 1 FROM scopes WHERE id=?", (selector.scope,)).fetchone():
            raise NotFound(f"there is no scope {selector.scope}")
        busy = connection.execute(
            f"SELECT count(*) FROM tasks WHERE scope_id=? AND state NOT IN ({marks})",  # noqa: S608
            (selector.scope, *TERMINAL),
        ).fetchone()[0]
        if busy:
            raise Conflict(
                f"{busy} task(s) in this scope are not finished; cancel them first",
                reason="TASK_ACTIVE",
            )
        connection.execute("INSERT INTO temp.purge_scopes(id) VALUES(?)", (selector.scope,))
        connection.execute(
            "INSERT INTO temp.purge_tasks(id) SELECT id FROM tasks WHERE scope_id=?",
            (selector.scope,),
        )
    else:
        assert selector.older_than_days is not None  # noqa: S101 - guaranteed by the validator
        cutoff = to_iso(now - timedelta(days=selector.older_than_days))
        connection.execute(
            "INSERT INTO temp.purge_tasks(id) SELECT id FROM tasks"  # noqa: S608
            f" WHERE state IN ({marks}) AND updated_utc<?",
            (*TERMINAL, cutoff),
        )
    connection.execute(
        "UPDATE temp.purge_tasks SET"
        " since=(SELECT created_utc FROM tasks t WHERE t.id=purge_tasks.id),"
        " until=(SELECT updated_utc FROM tasks t WHERE t.id=purge_tasks.id)"
    )
    connection.execute(
        "INSERT INTO temp.purge_actions(id) SELECT a.id FROM actions a JOIN attempts t"
        " ON t.id=a.attempt_id WHERE t.task_id IN (SELECT id FROM temp.purge_tasks)"
    )
    return cutoff


def _candidates(connection: sqlite3.Connection, cutoff: str | None) -> list[str]:
    """Shared rows these tasks used, noted before the references to them are gone.

    Returns the cache keys to drop: whatever was cached while a purged task ran (search queries
    are the owner's words), whatever belongs to a source that goes, and anything past the cutoff.
    """
    connection.execute(
        "INSERT OR IGNORE INTO temp.purge_evidence(id)"
        " SELECT evidence_id FROM task_evidence WHERE task_id IN (SELECT id FROM temp.purge_tasks)"
        " UNION SELECT ce.evidence_id FROM claim_evidence ce JOIN claims c ON c.id=ce.claim_id"
        " WHERE c.task_id IN (SELECT id FROM temp.purge_tasks)"
    )
    connection.execute(
        "INSERT OR IGNORE INTO temp.purge_sources(id)"
        " SELECT source_id FROM evidence WHERE id IN (SELECT id FROM temp.purge_evidence)"
        # Read during a purged task and never quoted: it belongs to nothing else.
        " UNION SELECT s.id FROM sources s WHERE"
        " NOT EXISTS(SELECT 1 FROM evidence e WHERE e.source_id=s.id)"
        " AND EXISTS(SELECT 1 FROM temp.purge_tasks p"
        "  WHERE s.retrieved_utc>=p.since AND s.retrieved_utc<=p.until)"
    )
    keys = connection.execute(
        "SELECT key FROM web_cache w WHERE"
        " w.source_id IN (SELECT id FROM temp.purge_sources)"
        " OR EXISTS(SELECT 1 FROM temp.purge_tasks p"
        "  WHERE w.stored_utc>=p.since AND w.stored_utc<=p.until)"
        " OR (? IS NOT NULL AND w.stored_utc<?)",
        (cutoff, cutoff),
    ).fetchall()
    if cutoff is not None:
        connection.execute(
            "INSERT OR IGNORE INTO temp.purge_sources(id) SELECT source_id FROM web_cache"
            " WHERE stored_utc<? AND source_id IS NOT NULL",
            (cutoff,),
        )
    connection.execute(
        "INSERT OR IGNORE INTO temp.purge_artifacts(id)"
        " SELECT artifact_id FROM artifact_refs WHERE task_id IN (SELECT id FROM temp.purge_tasks)"
        "  OR action_id IN (SELECT id FROM temp.purge_actions)"
        " UNION SELECT artifact_id FROM sources WHERE artifact_id IS NOT NULL"
        "  AND id IN (SELECT id FROM temp.purge_sources)"
        " UNION SELECT evaluation_artifact_id FROM model_runs"
        "  WHERE evaluation_artifact_id IS NOT NULL"
        "  AND task_id IN (SELECT id FROM temp.purge_tasks)"
        " UNION SELECT diff_artifact FROM coding_runs WHERE diff_artifact IS NOT NULL"
        "  AND task_id IN (SELECT id FROM temp.purge_tasks)"
        " UNION SELECT artifact_id FROM desktop_captures"
        "  WHERE task_id IN (SELECT id FROM temp.purge_tasks)"
    )
    return [str(row[0]) for row in keys]


def _delete_owned(connection: sqlite3.Connection, work: _Work, cutoff: str | None) -> None:
    """Rows that belong to the purged tasks and scopes, children before parents."""
    present = _tables(connection)
    for holding in HOLDINGS:
        if holding.table not in present:
            continue
        removed = 0
        # Table and column names below come from the HOLDINGS tuple in this package, never
        # from a caller; every value is bound.
        if holding.task and holding.detach:
            changed = connection.execute(
                f"UPDATE {holding.table} SET {holding.detach}=NULL WHERE {holding.task}"  # noqa: S608
            ).rowcount
            if changed:
                work.detached[holding.table] = changed
        elif holding.task:
            removed += connection.execute(
                f"DELETE FROM {holding.table} WHERE {holding.task}"  # noqa: S608
            ).rowcount
        if holding.scope:
            removed += connection.execute(
                f"DELETE FROM {holding.table} WHERE {holding.scope}"  # noqa: S608
            ).rowcount
        if cutoff is not None and holding.age and holding.kind == "task":
            removed += connection.execute(
                f"DELETE FROM {holding.table} WHERE task_id IS NULL"  # noqa: S608
                f" AND action_id IS NULL AND {holding.age}<?",
                (cutoff,),
            ).rowcount
        if removed:
            work.rows[holding.table] = removed


def _forget_media(connection: sqlite3.Connection, work: _Work, cutoff: str | None) -> None:
    """The media index is a cache that can be rebuilt: drop what the purged tasks put there.

    A file that also backs a source being kept stays, so the owner can still forget it by name.
    """
    going = (
        "SELECT s.id FROM temp.purge_sources s"
        " WHERE NOT EXISTS(SELECT 1 FROM evidence e WHERE e.source_id=s.id)"
        " AND NOT EXISTS(SELECT 1 FROM web_cache w WHERE w.source_id=s.id)"
    )
    removed = connection.execute(
        "DELETE FROM media_items WHERE"  # noqa: S608 - fixed fragment above, values bound
        f" (id IN (SELECT media_id FROM media_sources WHERE source_id IN ({going}))"
        "  OR EXISTS(SELECT 1 FROM temp.purge_tasks p"
        "   WHERE media_items.used_utc>=p.since AND media_items.used_utc<=p.until)"
        "  OR (? IS NOT NULL AND used_utc<?))"
        " AND NOT EXISTS(SELECT 1 FROM media_sources m WHERE m.media_id=media_items.id"
        f"  AND m.source_id NOT IN ({going}))",
        (cutoff, cutoff),
    ).rowcount
    if removed:
        work.rows["media_items"] = removed
    for table in ("media_spans", "media_sources"):
        connection.execute(f"DELETE FROM {table} WHERE source_id IN ({going})")  # noqa: S608


def _collect(
    connection: sqlite3.Connection, work: _Work, keys: list[str], cutoff: str | None
) -> None:
    """Shared rows, after the reference checks: gone only if nothing kept still uses them."""

    def counted(table: str, removed: int, noted: str) -> None:
        if removed:
            work.rows[table] = removed
        left = connection.execute(
            f"SELECT count(*) FROM {table} WHERE id IN (SELECT id FROM temp.{noted})"  # noqa: S608
        ).fetchone()[0]
        if left:
            work.retained[table] = int(left)

    removed = 0
    for key in keys:
        removed += connection.execute("DELETE FROM web_cache WHERE key=?", (key,)).rowcount
    if removed:
        work.rows["web_cache"] = removed
    removed = connection.execute(
        "DELETE FROM evidence WHERE id IN (SELECT id FROM temp.purge_evidence)"
        " AND NOT EXISTS(SELECT 1 FROM task_evidence t WHERE t.evidence_id=evidence.id)"
        " AND NOT EXISTS(SELECT 1 FROM claim_evidence c WHERE c.evidence_id=evidence.id)"
    ).rowcount
    counted("evidence", removed, "purge_evidence")
    _forget_media(connection, work, cutoff)
    removed = connection.execute(
        "DELETE FROM sources WHERE id IN (SELECT id FROM temp.purge_sources)"
        " AND NOT EXISTS(SELECT 1 FROM evidence e WHERE e.source_id=sources.id)"
        " AND NOT EXISTS(SELECT 1 FROM web_cache w WHERE w.source_id=sources.id)"
    ).rowcount
    counted("sources", removed, "purge_sources")
    unused = (
        " id IN (SELECT id FROM temp.purge_artifacts)"
        " AND NOT EXISTS(SELECT 1 FROM artifact_refs r WHERE r.artifact_id=artifacts.id)"
        " AND NOT EXISTS(SELECT 1 FROM sources s WHERE s.artifact_id=artifacts.id)"
        " AND NOT EXISTS(SELECT 1 FROM skill_versions v WHERE v.test_artifact_id=artifacts.id)"
        " AND NOT EXISTS(SELECT 1 FROM model_runs m WHERE m.evaluation_artifact_id=artifacts.id)"
        " AND NOT EXISTS(SELECT 1 FROM coding_runs c WHERE c.diff_artifact=artifacts.id)"
        " AND NOT EXISTS(SELECT 1 FROM desktop_captures d WHERE d.artifact_id=artifacts.id)"
    )
    gone = connection.execute(
        f"SELECT storage_path,size_bytes FROM artifacts WHERE{unused} ORDER BY storage_path"  # noqa: S608
    ).fetchall()
    work.files = [str(row[0]) for row in gone]
    work.file_bytes = sum(int(row[1]) for row in gone)
    removed = connection.execute(f"DELETE FROM artifacts WHERE{unused}").rowcount  # noqa: S608
    counted("artifacts", removed, "purge_artifacts")


def _shown(selector: Selector, work: _Work, cutoff: str | None) -> dict[str, Any]:
    return {
        "selector": selector.model_dump(mode="json"),
        "cutoff_utc": cutoff,
        "tasks": len(work.tasks),
        "task_ids": work.tasks[:SHOWN_IDS],
        "scopes": work.scopes,
        "rows": dict(sorted(work.rows.items())),
        "detached": work.detached,
        # Shared with a task that is kept: the row stays, only this task's reference went.
        "retained_shared": work.retained,
        "artifact_files": {"count": len(work.files), "bytes": work.file_bytes},
        "older_copies": work.older,
        "log_lines": work.logs,
    }


def _digest(selector: Selector, work: _Work, cutoff: str | None) -> str:
    doomed = [
        f"{entry['kind']}:{entry['name']}"
        for entry in work.older
        if selector.copies and copies.holds_something(entry)
    ]
    return canonical_hash(
        {
            "selector": selector.model_dump(mode="json"),
            "cutoff": cutoff if selector.kind != "age" else None,
            "tasks": work.tasks,
            "scopes": work.scopes,
            "rows": work.rows,
            "detached": work.detached,
            "retained": work.retained,
            "files": work.files,
            "copies": doomed,
        }
    )


def _rehearse(
    connection: sqlite3.Connection, paths: AppPaths, selector: Selector, now: datetime
) -> tuple[_Work, str | None]:
    """Everything a purge does to the database, inside the caller's open transaction."""
    work = _Work()
    for name in _TEMPORARY_NAMES:
        connection.execute(f"DELETE FROM temp.purge_{name}")  # noqa: S608 - fixed names above
    cutoff = _select(connection, selector, now)
    work.tasks = [
        str(r[0]) for r in connection.execute("SELECT id FROM temp.purge_tasks ORDER BY id")
    ]
    work.scopes = [str(r[0]) for r in connection.execute("SELECT id FROM temp.purge_scopes")]
    work.actions = [str(r[0]) for r in connection.execute("SELECT id FROM temp.purge_actions")]
    keys = _candidates(connection, cutoff)
    work.workspaces = [
        str(r[0])
        for r in connection.execute(
            "SELECT workspace FROM coding_runs"
            " WHERE task_id IN (SELECT id FROM temp.purge_tasks) ORDER BY id"
        )
    ]
    _delete_owned(connection, work, cutoff)
    _collect(connection, work, keys, cutoff)
    if work.rows.get("memories"):
        # The index keeps deleted text in old segments until it is rewritten.
        connection.execute("INSERT INTO memory_fts(memory_fts) VALUES('optimize')")
    tasks, scopes = frozenset(work.tasks), frozenset(work.scopes)
    work.older = copies.survey(paths, tasks, scopes)
    work.logs = copies.log_mentions(paths, tasks) if tasks else {"files": 0, "lines": 0}
    return work, cutoff


def _begin(connection: sqlite3.Connection) -> None:
    if connection.in_transaction:
        raise Conflict("the database is in the middle of another change; try again")
    since = held_back(connection)
    if since is not None:
        raise Conflict(
            f"an incident hold has been on since {since}; nothing is purged until it is lifted"
            " ('suar diagnose hold off')",
            reason="INCIDENT_HOLD",
        )
    for statement in _TEMPORARY:
        connection.execute(statement)
    # Overwrite freed pages with zeros, so removed text does not linger in the file.
    connection.execute("PRAGMA secure_delete = ON")
    connection.execute("BEGIN IMMEDIATE")


def _undeclared(error: sqlite3.IntegrityError) -> StorageError:
    """Some table still refers to the records: nothing was removed, and the fix is one line."""
    return StorageError(
        "nothing was removed: a table that refers to these records has no purge rule yet"
        f" (add it to suar/privacy/holdings.py before the table it refers to): {error}",
        reason="HOLDING_NOT_DECLARED",
    )


def plan(
    connection: sqlite3.Connection, paths: AppPaths, selector: Selector, now: datetime
) -> dict[str, Any]:
    """What a purge would remove. Changes nothing."""
    _begin(connection)
    try:
        work, cutoff = _rehearse(connection, paths, selector, now)
    except sqlite3.IntegrityError as error:
        raise _undeclared(error) from error
    finally:
        connection.execute("ROLLBACK")
    return {**_shown(selector, work, cutoff), "token": _digest(selector, work, cutoff)}


def _after_commit(
    connection: sqlite3.Connection, paths: AppPaths, selector: Selector, work: _Work, offline: bool
) -> dict[str, Any]:
    """File work. The records are already gone; a failure here is reported, not rolled back."""
    problems: list[str] = []
    files = 0
    for relative in work.files:
        target = paths.artifacts / relative
        if paths.artifacts.resolve() not in target.resolve().parents:
            problems.append(f"artifact path outside the store was left alone: {relative}")
            continue
        try:
            target.unlink(missing_ok=True)
            files += 1
        except OSError as error:
            problems.append(f"artifact file not removed: {relative} ({type(error).__name__})")
    for action_id in work.actions:
        shutil.rmtree(paths.staging / action_id, ignore_errors=True)
    worktrees = (paths.root / "worktrees").resolve()
    for workspace in work.workspaces:
        target = Path(workspace)
        if worktrees not in target.resolve().parents:
            problems.append("a coding workspace outside SUAR's folder was left alone")
            continue
        shutil.rmtree(target, ignore_errors=True)
    try:
        # Deleting zeroes the freed cells, but ordinary updates before the purge left stale
        # copies of the same text in the free space of live pages. Rebuilding the file drops
        # them; the checkpoint then empties the write-ahead log.
        connection.execute("VACUUM")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error as error:
        problems.append(f"database not compacted ({type(error).__name__})")
    removed_copies: list[str] = []
    if selector.copies:
        doomed = [entry for entry in work.older if copies.holds_something(entry)]
        try:
            removed_copies = copies.remove(paths, doomed)
        except OSError as error:
            problems.append(f"an older copy was not removed ({type(error).__name__})")
    scrubbed = 0
    if offline and work.tasks:
        try:
            scrubbed = copies.scrub_logs(paths, frozenset(work.tasks))
        except OSError as error:
            problems.append(f"logs not rewritten ({type(error).__name__})")
    tasks, scopes = frozenset(work.tasks), frozenset(work.scopes)
    remaining = [e for e in copies.survey(paths, tasks, scopes) if copies.holds_something(e)]
    return {
        "artifact_files_removed": files,
        "copies_removed": removed_copies,
        "copies_still_holding": remaining,
        "log_lines_removed": scrubbed,
        "log_lines_remaining": copies.log_mentions(paths, tasks)
        if tasks
        else {"files": 0, "lines": 0},
        "problems": problems,
    }


def purge(
    connection: sqlite3.Connection,
    paths: AppPaths,
    selector: Selector,
    token: str,
    now: datetime,
    *,
    offline: bool,
) -> dict[str, Any]:
    """Remove what ``plan`` showed. Refuses if it would now remove anything else."""
    _begin(connection)
    try:
        work, cutoff = _rehearse(connection, paths, selector, now)
        if _digest(selector, work, cutoff) != token:
            raise Conflict(
                "what would be removed has changed since it was shown; look at the plan again",
                reason="PLAN_CHANGED",
            )
        connection.execute(
            "INSERT INTO events(task_id,action_id,kind,created_utc,payload_json)"
            " VALUES(NULL,NULL,'privacy.purged',?,?)",
            (
                to_iso(now),
                # Counts only: the ids of purged tasks are not kept anywhere.
                json.dumps(
                    {
                        "by": selector.kind,
                        "tasks": len(work.tasks),
                        "rows": sum(work.rows.values()),
                    }
                ),
            ),
        )
    except sqlite3.IntegrityError as error:
        connection.execute("ROLLBACK")
        raise _undeclared(error) from error
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    connection.execute("COMMIT")
    log(
        LOGGER,
        logging.INFO,
        "privacy_purged",
        by=selector.kind,
        tasks=len(work.tasks),
        rows=sum(work.rows.values()),
    )
    return {
        **_shown(selector, work, cutoff),
        **_after_commit(connection, paths, selector, work, offline),
    }


# -- everything ---------------------------------------------------------------------------------


def everything_targets(paths: AppPaths) -> list[tuple[str, Path]]:
    """All of SUAR's stored data. The settings file and the run folder are not data."""
    targets = [
        ("data", paths.data),
        ("staging", paths.staging),
        ("backups", paths.backups),
        ("adapters", paths.root / "adapters"),
        ("worktrees", paths.root / "worktrees"),
        ("diagnostics", paths.root / copies.BUNDLES),
        ("restore-staging", paths.root / ".data.restore"),
        ("start-history", paths.crash_log),
    ]
    targets += [("replaced", item) for item in sorted(paths.root.glob(copies.REPLACED))]
    if paths.logs.is_dir() and not paths.logs.is_symlink():
        targets += [("logs", item) for item in sorted(paths.logs.iterdir())]
    return [(name, item) for name, item in targets if item.is_symlink() or item.exists()]


def everything_plan(paths: AppPaths) -> dict[str, Any]:
    listed: dict[str, dict[str, int]] = {}
    for name, item in everything_targets(paths):
        files, size = (0, 0) if item.is_symlink() else copies.tree_size(item)
        entry = listed.setdefault(name, {"files": 0, "bytes": 0})
        entry["files"] += files
        entry["bytes"] += size
    names = sorted(f"{name}:{item.name}" for name, item in everything_targets(paths))
    return {"folders": listed, "kept": ["config.toml", "run/"], "token": canonical_hash(names)}


def erase_everything(paths: AppPaths, token: str) -> dict[str, Any]:
    """Delete all stored data. The caller holds the supervisor lock."""
    shown = everything_plan(paths)
    if shown["token"] != token:
        raise Conflict(
            "what would be removed has changed since it was shown", reason="PLAN_CHANGED"
        )
    allowed = (paths.root.resolve(), paths.logs.resolve(), paths.run.resolve())
    targets = everything_targets(paths)
    # Decide everything before the first deletion: a refusal must not leave half an erasure.
    for _, item in targets:
        if item.parent.resolve() not in allowed:
            raise StorageError(f"refusing to delete outside SUAR's folders: {item.name}")
    for _, item in targets:
        copies.discard(item)
    left = [str(Path(item.name)) for _, item in everything_targets(paths)]
    return {"removed": shown["folders"], "kept": shown["kept"], "left_behind": left}
