"""Rows for schedules, their occurrences and watch baselines. No decisions are made here."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Final

from suar.errors import Conflict, NotFound
from suar.storage.db import Database

ACTIVE: Final = "ACTIVE"
PAUSED: Final = "PAUSED"
STOPPED: Final = "STOPPED"
DONE: Final = "DONE"
DELETED: Final = "DELETED"
CLAIMED: Final = "CLAIMED"
ENQUEUED: Final = "ENQUEUED"
SKIPPED: Final = "SKIPPED"
KEY_PREFIX: Final = "sched"

_SCHEDULE = (
    "SELECT s.*,d.name,d.kind,d.mode,d.status,d.reason,d.grace_seconds,d.overlap,d.spec_hash,"
    "d.created_by,d.created_utc,d.updated_utc FROM schedules s"
    " JOIN schedule_details d ON d.schedule_id=s.id"
)
_RUN = (
    "SELECT r.schedule_id,r.occurrence_utc,r.task_id,r.state,d.client_key,d.origin,d.reason,"
    "d.missed,d.detail_json,d.recorded_utc,t.state AS task_state,"
    "EXISTS(SELECT 1 FROM actions a JOIN action_details x ON x.action_id=a.id"
    " WHERE x.task_id=r.task_id AND a.state='UNKNOWN') AS unknown"
    " FROM schedule_runs r JOIN schedule_run_details d"
    " ON d.schedule_id=r.schedule_id AND d.occurrence_utc=r.occurrence_utc"
    " LEFT JOIN tasks t ON t.id=r.task_id"
)
_OPEN_TASK = "t.state NOT IN ('SUCCEEDED','PARTIAL','FAILED','CANCELLED')"


def client_key(schedule_id: str, occurrence_utc: str) -> str:
    """The one name an occurrence has. Intake keeps a single task for it, whatever is retried."""
    return f"{KEY_PREFIX}:{schedule_id}:{occurrence_utc}"


@dataclass(frozen=True, slots=True)
class NewSchedule:
    id: str
    scope_id: str
    objective_json: str
    timezone: str
    recurrence_json: str
    next_utc: str
    misfire: str
    name: str
    kind: str
    mode: str
    grace_seconds: int
    overlap: str
    spec_hash: str
    created_by: str


class Store:
    def __init__(self, database: Database) -> None:
        self._db = database

    # -- schedules ---------------------------------------------------------------------------

    def insert(self, new: NewSchedule) -> None:
        now = self._db.now()
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO schedules(id,scope_id,objective_json,timezone,recurrence_json,"
                "next_utc,enabled,misfire) VALUES(?,?,?,?,?,?,1,?)",
                (
                    new.id,
                    new.scope_id,
                    new.objective_json,
                    new.timezone,
                    new.recurrence_json,
                    new.next_utc,
                    new.misfire,
                ),
            )
            connection.execute(
                "INSERT INTO schedule_details(schedule_id,name,kind,mode,status,grace_seconds,"
                "overlap,spec_hash,created_by,created_utc,updated_utc)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    new.id,
                    new.name,
                    new.kind,
                    new.mode,
                    ACTIVE,
                    new.grace_seconds,
                    new.overlap,
                    new.spec_hash,
                    new.created_by,
                    now,
                    now,
                ),
            )

    def find(self, schedule_id: str) -> sqlite3.Row | None:
        return self._db.one(f"{_SCHEDULE} WHERE s.id=?", schedule_id)

    def get(self, reference: str) -> sqlite3.Row:
        """By id, or by a name that only one live schedule has."""
        row = self.find(reference)
        if row is not None:
            return row
        named = self._db.all(
            f"{_SCHEDULE} WHERE d.name=? AND d.status<>?",
            reference,
            DELETED,
        )
        if len(named) > 1:
            raise Conflict(f"{len(named)} schedules are named {reference!r}; use the id")
        if not named:
            raise NotFound(f"no schedule {reference!r}")
        return named[0]

    def everything(self, *, include_deleted: bool) -> list[sqlite3.Row]:
        rows = self._db.all(f"{_SCHEDULE} ORDER BY d.created_utc,s.id")
        return [row for row in rows if include_deleted or row["status"] != DELETED]

    def count_live(self) -> int:
        row = self._db.one(
            "SELECT count(*) AS n FROM schedule_details WHERE status IN (?,?)", ACTIVE, PAUSED
        )
        return int(row["n"]) if row else 0

    def enabled(self) -> list[sqlite3.Row]:
        return self._db.all(f"{_SCHEDULE} WHERE s.enabled=1")

    def due(self, now: str) -> list[sqlite3.Row]:
        return self._db.all(
            f"{_SCHEDULE} WHERE s.enabled=1 AND s.next_utc<=? ORDER BY s.next_utc,s.id",
            now,
        )

    def next_due(self) -> str | None:
        row = self._db.one("SELECT min(next_utc) AS at FROM schedules WHERE enabled=1")
        return None if row is None or row["at"] is None else str(row["at"])

    def move(
        self,
        row: sqlite3.Row,
        next_utc: str | None,
        *,
        status: str | None = None,
        reason: str | None = None,
        recurrence_json: str | None = None,
    ) -> bool:
        """Set the next due time, and the status with it. False when the schedule has changed
        since ``row`` was read: the caller then drops what it was about to do."""
        live = status in (None, ACTIVE) and next_utc is not None
        with self._db.tx() as connection:
            changed = connection.execute(
                "UPDATE schedules SET next_utc=?,enabled=?,version=version+1,"
                "recurrence_json=coalesce(?,recurrence_json) WHERE id=? AND version=?",
                (next_utc, int(live), recurrence_json, row["id"], row["version"]),
            ).rowcount
            if changed != 1:
                return False
            if status is not None:
                connection.execute(
                    "UPDATE schedule_details SET status=?,reason=?,updated_utc=?"
                    " WHERE schedule_id=?",
                    (status, reason, self._db.now(), row["id"]),
                )
        return True

    # -- occurrences -------------------------------------------------------------------------

    def record(
        self,
        schedule_id: str,
        occurrence_utc: str,
        state: str,
        origin: str,
        *,
        reason: str | None = None,
        missed: int = 0,
        detail: dict[str, object] | None = None,
    ) -> bool:
        """Write an occurrence once. False when it already exists: it was decided before."""
        with self._db.tx() as connection:
            inserted = connection.execute(
                "INSERT OR IGNORE INTO schedule_runs(schedule_id,occurrence_utc,state)"
                " VALUES(?,?,?)",
                (schedule_id, occurrence_utc, state),
            ).rowcount
            if inserted != 1:
                return False
            connection.execute(
                "INSERT INTO schedule_run_details(schedule_id,occurrence_utc,client_key,origin,"
                "reason,missed,detail_json,recorded_utc) VALUES(?,?,?,?,?,?,?,?)",
                (
                    schedule_id,
                    occurrence_utc,
                    client_key(schedule_id, occurrence_utc),
                    origin,
                    reason,
                    missed,
                    json.dumps(detail, ensure_ascii=False) if detail else None,
                    self._db.now(),
                ),
            )
        return True

    def settle(
        self,
        schedule_id: str,
        occurrence_utc: str,
        state: str,
        *,
        task_id: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Close a claim: queued as ``task_id``, or skipped for ``reason``."""
        with self._db.tx() as connection:
            changed = connection.execute(
                "UPDATE schedule_runs SET state=?,task_id=?"
                " WHERE schedule_id=? AND occurrence_utc=? AND state=?",
                (state, task_id, schedule_id, occurrence_utc, CLAIMED),
            ).rowcount
            if changed == 1 and reason is not None:
                connection.execute(
                    "UPDATE schedule_run_details SET reason=?"
                    " WHERE schedule_id=? AND occurrence_utc=?",
                    (reason, schedule_id, occurrence_utc),
                )

    def annotate(self, schedule_id: str, occurrence_utc: str, detail: dict[str, object]) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE schedule_run_details SET detail_json=?"
                " WHERE schedule_id=? AND occurrence_utc=?",
                (json.dumps(detail, ensure_ascii=False), schedule_id, occurrence_utc),
            )

    def claims(self) -> list[sqlite3.Row]:
        return self._db.all(
            f"{_RUN} WHERE r.state=? ORDER BY r.occurrence_utc",
            CLAIMED,
        )

    def run(self, schedule_id: str, occurrence_utc: str) -> sqlite3.Row:
        row = self._db.one(
            f"{_RUN} WHERE r.schedule_id=? AND r.occurrence_utc=?",
            schedule_id,
            occurrence_utc,
        )
        if row is None:
            raise NotFound("no such occurrence")
        return row

    def runs(self, schedule_id: str, limit: int) -> list[sqlite3.Row]:
        return self._db.all(
            f"{_RUN} WHERE r.schedule_id=? ORDER BY r.occurrence_utc DESC LIMIT ?",
            schedule_id,
            limit,
        )

    def open_run(self, schedule_id: str) -> sqlite3.Row | None:
        """An occurrence of this schedule that has not finished, if there is one."""
        return self._db.one(
            f"{_RUN} WHERE r.schedule_id=? AND (r.state=? OR (r.state=? AND {_OPEN_TASK}))"
            " ORDER BY r.occurrence_utc DESC LIMIT 1",
            schedule_id,
            CLAIMED,
            ENQUEUED,
        )

    def occurrence_of(self, task_id: str) -> sqlite3.Row | None:
        """The occurrence a task was queued for. Joined on the key, which exists before the task
        does, so it holds even when a crash came between queueing and recording."""
        return self._db.one(
            "SELECT d.schedule_id,d.occurrence_utc,d.origin FROM tasks t"
            " JOIN schedule_run_details d ON d.client_key=t.client_key WHERE t.id=?",
            task_id,
        )

    def task_for(self, key: str) -> str | None:
        row = self._db.one("SELECT id FROM tasks WHERE client_key=?", key)
        return None if row is None else str(row["id"])

    # -- watches -----------------------------------------------------------------------------

    def add_watch(self, schedule_id: str, kind: str, target: str) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO schedule_watches(schedule_id,kind,target) VALUES(?,?,?)",
                (schedule_id, kind, target),
            )

    def watch(self, schedule_id: str) -> sqlite3.Row | None:
        return self._db.one("SELECT * FROM schedule_watches WHERE schedule_id=?", schedule_id)

    def watch_baseline(
        self, schedule_id: str, digest: str, baseline: object, *, changed: bool
    ) -> None:
        """A check that worked: remember what was seen and forget earlier failures."""
        now = self._db.now()
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE schedule_watches SET baseline_hash=?,baseline_json=?,baseline_utc=?,"
                "checked_utc=?,changed_utc=CASE WHEN ? THEN ? ELSE changed_utc END,failures=0,"
                "not_before_utc=NULL,last_error=NULL WHERE schedule_id=?",
                (digest, json.dumps(baseline), now, now, int(changed), now, schedule_id),
            )

    def watch_checked(self, schedule_id: str) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE schedule_watches SET checked_utc=?,failures=0,not_before_utc=NULL,"
                "last_error=NULL WHERE schedule_id=?",
                (self._db.now(), schedule_id),
            )

    def watch_failed(self, schedule_id: str, error: str, not_before_utc: str | None) -> int:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE schedule_watches SET failures=failures+1,last_error=?,not_before_utc=?,"
                "checked_utc=? WHERE schedule_id=?",
                (error[:300], not_before_utc, self._db.now(), schedule_id),
            )
        row = self.watch(schedule_id)
        return int(row["failures"]) if row else 0
