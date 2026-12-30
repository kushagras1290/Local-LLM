"""Durable tasks: idempotent submission, leases, transitions, events and budgets."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta

from suar.canonical import canonical_hash
from suar.clock import after, from_iso
from suar.config import Config, Mode
from suar.errors import (
    BudgetExhausted,
    Busy,
    Conflict,
    InvalidRequest,
    NotFound,
    ResyncRequired,
    StaleLease,
)
from suar.storage.db import Database

TERMINAL = frozenset({"SUCCEEDED", "PARTIAL", "FAILED", "CANCELLED"})

# E09 transition table, plus INTERRUPTED recovery edges.
TRANSITIONS: Mapping[str, frozenset[str]] = {
    "QUEUED": frozenset({"PLANNING", "CANCELLED", "FAILED"}),
    "PLANNING": frozenset(
        {"RUNNING", "WAITING_USER", "FAILED", "PARTIAL", "CANCELLED", "INTERRUPTED"}
    ),
    "RUNNING": frozenset(
        {
            "VERIFYING",
            "WAITING_APPROVAL",
            "WAITING_USER",
            "RETRY_WAIT",
            "FAILED",
            "PARTIAL",
            "CANCELLED",
            "INTERRUPTED",
        }
    ),
    "WAITING_APPROVAL": frozenset({"RUNNING", "FAILED", "CANCELLED", "PARTIAL", "INTERRUPTED"}),
    "WAITING_USER": frozenset(
        {"PLANNING", "RUNNING", "CANCELLED", "PARTIAL", "FAILED", "INTERRUPTED"}
    ),
    "VERIFYING": frozenset(
        {"SUCCEEDED", "PARTIAL", "FAILED", "PLANNING", "CANCELLED", "INTERRUPTED"}
    ),
    "RETRY_WAIT": frozenset({"PLANNING", "RUNNING", "FAILED", "CANCELLED", "INTERRUPTED"}),
    "INTERRUPTED": frozenset({"PLANNING", "WAITING_USER", "PARTIAL", "FAILED", "CANCELLED"}),
}
# States from which a worker may take the task, and the state it enters.
CLAIMABLE: Mapping[str, str] = {
    "QUEUED": "PLANNING",
    "INTERRUPTED": "PLANNING",
    "WAITING_APPROVAL": "RUNNING",
    "WAITING_USER": "RUNNING",
}
IN_FLIGHT = ("PLANNING", "RUNNING", "VERIFYING", "RETRY_WAIT")
BUDGET_KINDS = (
    "time_ms",
    "generated_tokens",
    "tool_calls",
    "searches",
    "fetched_bytes",
    "repair_cycles",
    "cost_minor",
)
EXTENDABLE = frozenset(BUDGET_KINDS) - {"cost_minor"}
MAX_FETCHED_BYTES = 50 * 1024 * 1024
MAX_EXTENSION_UNITS = 10**9


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


@dataclass(frozen=True, slots=True)
class Lease:
    task_id: str
    attempt_id: str
    token: str


@dataclass(frozen=True, slots=True)
class Reservation:
    id: str
    task_id: str
    kind: str
    units: int


class TaskStore:
    def __init__(self, database: Database, config: Config) -> None:
        self.db = database
        self._config = config
        # Called after an event is written; the control socket uses it to wake streams.
        self.on_event: Callable[[], None] = lambda: None

    # -- events -------------------------------------------------------------------------------

    def emit(
        self,
        kind: str,
        payload: Mapping[str, object],
        *,
        task_id: str | None = None,
        action_id: str | None = None,
    ) -> int:
        with self.db.tx() as connection:
            cursor = connection.execute(
                "INSERT INTO events(task_id,action_id,kind,created_utc,payload_json)"
                " VALUES(?,?,?,?,?)",
                (task_id, action_id, kind, self.db.now(), json.dumps(dict(payload))),
            )
        self.on_event()
        assert cursor.lastrowid is not None  # noqa: S101 - always set after INSERT
        return cursor.lastrowid

    def events_after(self, task_id: str | None, after_seq: int, limit: int) -> list[sqlite3.Row]:
        if after_seq > self.latest_seq():
            raise ResyncRequired("event cursor is ahead of this database; fetch a new snapshot")
        if task_id is None:
            return self.db.all(
                "SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?", after_seq, limit
            )
        return self.db.all(
            "SELECT * FROM events WHERE task_id=? AND seq>? ORDER BY seq LIMIT ?",
            task_id,
            after_seq,
            limit,
        )

    def latest_seq(self) -> int:
        row = self.db.one("SELECT coalesce(max(seq),0) AS seq FROM events")
        return int(row["seq"]) if row else 0

    # -- submission and reads ----------------------------------------------------------------

    def follows(self, task_id: str) -> str | None:
        """The chat turn before this one. It may since have been deleted."""
        row = self.db.one("SELECT previous_task_id FROM task_follows WHERE task_id=?", task_id)
        return None if row is None else str(row["previous_task_id"])

    def set_thought(self, task_id: str, step: int, thought: str) -> None:
        with self.db.tx() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO step_thoughts(task_id,step,thought) VALUES(?,?,?)",
                (task_id, step, thought),
            )

    def thoughts(self, task_id: str) -> dict[int, str]:
        rows = self.db.all("SELECT step,thought FROM step_thoughts WHERE task_id=?", task_id)
        return {int(row["step"]): str(row["thought"]) for row in rows}

    def submit(
        self,
        *,
        client_key: str,
        objective: Mapping[str, object],
        mode: Mode,
        scope_id: str,
        retry_of: str | None = None,
        follows: str | None = None,
    ) -> tuple[sqlite3.Row, bool]:
        """Return the task and whether it was created. Replays return the original."""
        identity = {"objective": objective, "mode": mode, "scope": scope_id, "retry_of": retry_of}
        if follows is not None:
            identity["follows"] = follows
        digest = canonical_hash(identity)
        budget = self._config.mode.get(mode)
        with self.db.tx() as connection:
            existing = self.db.one("SELECT * FROM tasks WHERE client_key=?", client_key)
            if existing is not None:
                if existing["objective_hash"] != digest:
                    raise Conflict("client_key was already used for a different request")
                return existing, False
            queued = self.db.one("SELECT count(*) AS n FROM tasks WHERE state='QUEUED'")
            if queued and queued["n"] >= self._config.resources.max_queued_tasks:
                raise Busy("the task queue is full")
            task_id = new_id("t")
            now = self.db.now()
            connection.execute(
                "INSERT INTO tasks(id,client_key,objective_hash,objective_json,config_hash,"
                "scope_id,mode,state,created_utc,updated_utc,deadline_utc)"
                " VALUES(?,?,?,?,?,?,?,'QUEUED',?,?,?)",
                (
                    task_id,
                    client_key,
                    digest,
                    json.dumps(objective, ensure_ascii=False, sort_keys=True),
                    self._config.digest(),
                    scope_id,
                    mode,
                    now,
                    now,
                    after(self.db.clock(), budget.absolute_deadline_seconds),
                ),
            )
            if follows is not None:
                self.get(follows)
                connection.execute(
                    "INSERT INTO task_follows(task_id,previous_task_id) VALUES(?,?)",
                    (task_id, follows),
                )
            limits = {
                "time_ms": budget.wall_seconds * 1000,
                "generated_tokens": budget.generated_tokens,
                "tool_calls": budget.tool_calls,
                "searches": budget.search_queries,
                "fetched_bytes": MAX_FETCHED_BYTES,
                "repair_cycles": budget.repair_cycles,
                "cost_minor": 0,
            }
            connection.executemany(
                "INSERT INTO budgets(task_id,kind,limit_units) VALUES(?,?,?)",
                [(task_id, kind, units) for kind, units in limits.items()],
            )
            if retry_of is not None:
                connection.execute(
                    "INSERT INTO task_links(task_id,retry_of) VALUES(?,?)", (task_id, retry_of)
                )
            self.emit("task.submitted", {"mode": mode, "scope_id": scope_id}, task_id=task_id)
        return self.get(task_id), True

    def get(self, task_id: str) -> sqlite3.Row:
        row = self.db.one("SELECT * FROM tasks WHERE id=?", task_id)
        if row is None:
            raise NotFound(f"no task {task_id!r}")
        return row

    def recent(self, *, before_rowid: int, limit: int, archived: bool = False) -> list[sqlite3.Row]:
        return self.db.all(
            "SELECT rowid AS position, * FROM tasks WHERE (?=0 OR rowid<?)"
            " AND (id IN (SELECT task_id FROM archived_tasks))=? ORDER BY rowid DESC LIMIT ?",
            before_rowid,
            before_rowid,
            int(archived),
            limit,
        )

    def set_archived(self, task_id: str, archived: bool) -> None:
        with self.db.tx() as connection:
            if self.db.one("SELECT 1 FROM tasks WHERE id=?", task_id) is None:
                raise NotFound(f"no task {task_id!r}")
            if archived:
                connection.execute(
                    "INSERT OR IGNORE INTO archived_tasks(task_id,archived_utc) VALUES(?,?)",
                    (task_id, self.db.now()),
                )
            else:
                connection.execute("DELETE FROM archived_tasks WHERE task_id=?", (task_id,))

    def list_tasks(self, *, state: str | None, after_rowid: int, limit: int) -> list[sqlite3.Row]:
        if state is None:
            return self.db.all(
                "SELECT rowid AS position, * FROM tasks WHERE rowid>? ORDER BY rowid LIMIT ?",
                after_rowid,
                limit,
            )
        return self.db.all(
            "SELECT rowid AS position, * FROM tasks WHERE rowid>? AND state=?"
            " ORDER BY rowid LIMIT ?",
            after_rowid,
            state,
            limit,
        )

    # -- leases and transitions --------------------------------------------------------------

    def claim(self, task_id: str, version: int, worker_id: str) -> Lease | None:
        """Compare-and-swap a waiting task into a new attempt. None means another claim won."""
        with self.db.tx() as connection:
            task = self.get(task_id)
            target = CLAIMABLE.get(task["state"])
            if target is None or task["version"] != version or task["cancel_requested"]:
                return None
            if from_iso(task["deadline_utc"]) <= self.db.clock():
                return None
            now = self.db.now()
            changed = connection.execute(
                "UPDATE tasks SET state=?,version=version+1,updated_utc=?"
                " WHERE id=? AND state=? AND version=? AND cancel_requested=0",
                (target, now, task_id, task["state"], version),
            ).rowcount
            if changed != 1:
                return None
            row = self.db.one(
                "SELECT coalesce(max(seq),0)+1 AS seq FROM attempts WHERE task_id=?", task_id
            )
            assert row is not None  # noqa: S101 - aggregates always return a row
            lease = Lease(task_id, new_id("at"), uuid.uuid4().hex)
            connection.execute(
                "INSERT INTO attempts(id,task_id,seq,worker_id,lease_token,lease_until_utc,"
                "started_utc) VALUES(?,?,?,?,?,?,?)",
                (
                    lease.attempt_id,
                    task_id,
                    row["seq"],
                    worker_id,
                    lease.token,
                    after(self.db.clock(), self._config.execution.lease_seconds),
                    now,
                ),
            )
            self.emit("task.claimed", {"attempt": row["seq"], "state": target}, task_id=task_id)
        return lease

    def renew(self, lease: Lease) -> bool:
        """Extend a lease that has not been fenced.

        An expired lease can still be renewed (a sleeping laptop must not discard the receipt of
        work it observed), but only until ``fence_expired`` has ended the attempt.
        """
        with self.db.tx() as connection:
            changed = connection.execute(
                "UPDATE attempts SET lease_until_utc=?"
                " WHERE id=? AND lease_token=? AND ended_utc IS NULL",
                (
                    after(self.db.clock(), self._config.execution.lease_seconds),
                    lease.attempt_id,
                    lease.token,
                ),
            ).rowcount
        return changed == 1

    def require_lease(self, lease: Lease, *, unexpired: bool = False) -> None:
        row = self.db.one(
            "SELECT lease_until_utc FROM attempts"
            " WHERE id=? AND task_id=? AND lease_token=? AND ended_utc IS NULL",
            lease.attempt_id,
            lease.task_id,
            lease.token,
        )
        if row is None:
            raise StaleLease("this attempt no longer owns the task")
        if unexpired and from_iso(row["lease_until_utc"]) <= self.db.clock():
            raise StaleLease("the lease expired before dispatch")

    def fence_expired(self, *, everything: bool = False) -> list[str]:
        """End attempts whose lease lapsed. ``everything`` is for startup under the global lock."""
        fenced: list[str] = []
        with self.db.tx():
            for row in self.db.all("SELECT * FROM attempts WHERE ended_utc IS NULL"):
                if not everything and from_iso(row["lease_until_utc"]) > self.db.clock():
                    continue
                self._end_attempt(row["id"], "INTERRUPTED")
                task = self.get(row["task_id"])
                if task["state"] in IN_FLIGHT:
                    self.transition(task["id"], task["state"], "INTERRUPTED", {})
                fenced.append(row["task_id"])
        return fenced

    def _end_attempt(self, attempt_id: str, outcome: str) -> None:
        self.db.connection.execute(
            "UPDATE attempts SET ended_utc=?,outcome=? WHERE id=? AND ended_utc IS NULL",
            (self.db.now(), outcome, attempt_id),
        )

    def transition(
        self,
        task_id: str,
        expected: str,
        target: str,
        payload: Mapping[str, object],
        *,
        lease: Lease | None = None,
        end_attempt: bool = False,
    ) -> None:
        """Validated state change plus its event, in one transaction."""
        if target not in TRANSITIONS.get(expected, frozenset()):
            raise Conflict(f"illegal task transition {expected} -> {target}")
        with self.db.tx() as connection:
            if lease is not None:
                self.require_lease(lease)
            changed = connection.execute(
                "UPDATE tasks SET state=?,version=version+1,updated_utc=? WHERE id=? AND state=?",
                (target, self.db.now(), task_id, expected),
            ).rowcount
            if changed != 1:
                raise Conflict("task state changed concurrently")
            if lease is not None and end_attempt:
                self._end_attempt(lease.attempt_id, target)
            self.emit("task.state", {"from": expected, "to": target, **payload}, task_id=task_id)

    def request_cancel(self, task_id: str, expected_version: int | None) -> sqlite3.Row:
        with self.db.tx() as connection:
            task = self.get(task_id)
            if task["state"] in TERMINAL or task["cancel_requested"]:
                return task
            if expected_version is not None and task["version"] != expected_version:
                raise Conflict("task version changed", version=task["version"])
            connection.execute(
                "UPDATE tasks SET cancel_requested=1,version=version+1,updated_utc=? WHERE id=?",
                (self.db.now(), task_id),
            )
            self.emit("task.cancel_requested", {}, task_id=task_id)
        return self.get(task_id)

    # -- budgets -----------------------------------------------------------------------------

    def budgets(self, task_id: str) -> dict[str, dict[str, int]]:
        return {
            row["kind"]: {
                "limit": row["limit_units"],
                "spent": row["spent_units"],
                "reserved": row["reserved_units"],
            }
            for row in self.db.all("SELECT * FROM budgets WHERE task_id=? ORDER BY kind", task_id)
        }

    def remaining(self, task_id: str, kind: str) -> int:
        row = self.db.one("SELECT * FROM budgets WHERE task_id=? AND kind=?", task_id, kind)
        if row is None:
            raise NotFound(f"no {kind} budget for {task_id!r}")
        return int(row["limit_units"] - row["spent_units"] - row["reserved_units"])

    def reserve(self, task_id: str, kind: str, units: int) -> Reservation:
        if kind not in BUDGET_KINDS or units <= 0:
            raise InvalidRequest("invalid budget reservation")
        reservation = Reservation(new_id("br"), task_id, kind, units)
        with self.db.tx() as connection:
            changed = connection.execute(
                "UPDATE budgets SET reserved_units=reserved_units+? WHERE task_id=? AND kind=?"
                " AND spent_units+reserved_units+?<=limit_units",
                (units, task_id, kind, units),
            ).rowcount
            if changed != 1:
                raise BudgetExhausted(f"{kind} budget exhausted", kind=kind)
            connection.execute(
                "INSERT INTO budget_reservations(id,task_id,kind,units,state)"
                " VALUES(?,?,?,?,'RESERVED')",
                (reservation.id, task_id, kind, units),
            )
        return reservation

    def settle(self, reservation: Reservation, actual: int) -> None:
        """Record consumption, capped at the reservation, and release the remainder once."""
        spent = min(max(actual, 0), reservation.units)
        with self.db.tx() as connection:
            changed = connection.execute(
                "UPDATE budget_reservations SET state=?,actual_units=?"
                " WHERE id=? AND state='RESERVED'",
                ("SETTLED" if spent else "RELEASED", spent, reservation.id),
            ).rowcount
            if changed != 1:
                return
            connection.execute(
                "UPDATE budgets SET reserved_units=reserved_units-?,spent_units=spent_units+?"
                " WHERE task_id=? AND kind=?",
                (reservation.units, spent, reservation.task_id, reservation.kind),
            )

    def settle_orphans(self) -> int:
        """After a crash, charge open reservations: time by the clock, everything else in full.

        Must run before recovery writes events or ends attempts, because elapsed time is measured
        from the last event of the interrupted attempt.
        """
        rows = self.db.all("SELECT * FROM budget_reservations WHERE state='RESERVED'")
        for row in rows:
            hold = Reservation(row["id"], row["task_id"], row["kind"], row["units"])
            self.settle(hold, self._elapsed_ms(hold) if hold.kind == "time_ms" else hold.units)
        return len(rows)

    def _elapsed_ms(self, hold: Reservation) -> int:
        """Upper bound on active time since the interrupted step began, excluding downtime."""
        started = self.db.one(
            "SELECT max(created_utc) AS at FROM events WHERE task_id=? AND kind IN"
            " ('task.claimed','task.state','action.started','action.finished')",
            hold.task_id,
        )
        attempt = self.db.one(
            "SELECT lease_until_utc FROM attempts WHERE task_id=? AND ended_utc IS NULL",
            hold.task_id,
        )
        if started is None or started["at"] is None or attempt is None:
            return hold.units
        execution = self._config.execution
        # The process renewed its lease at this moment at the latest, or it was already dead.
        next_renewal = from_iso(attempt["lease_until_utc"]) - timedelta(
            seconds=execution.lease_seconds - execution.lease_renew_seconds
        )
        elapsed = min(self.db.clock(), next_renewal) - from_iso(started["at"])
        milliseconds = int(elapsed.total_seconds() * 1000)
        return milliseconds if milliseconds >= 0 else hold.units

    def extend(self, task_id: str, grant_id: str, units: Mapping[str, int]) -> bool:
        """Apply an owner grant exactly once. Returns False for a replay."""
        if not units or not set(units) <= EXTENDABLE:
            raise InvalidRequest("extension must name extendable budget kinds")
        if any(value <= 0 or value > MAX_EXTENSION_UNITS for value in units.values()):
            raise InvalidRequest("extension units are out of range")
        encoded = json.dumps(dict(units), sort_keys=True)
        with self.db.tx() as connection:
            previous = self.db.one("SELECT * FROM budget_grants WHERE grant_id=?", grant_id)
            if previous is not None:
                if previous["task_id"] != task_id or previous["units_json"] != encoded:
                    raise Conflict("grant_id was already used for a different extension")
                return False
            if self.get(task_id)["state"] in TERMINAL:
                raise Conflict("task is already finished")
            connection.execute(
                "INSERT INTO budget_grants(grant_id,task_id,units_json,granted_utc)"
                " VALUES(?,?,?,?)",
                (grant_id, task_id, encoded, self.db.now()),
            )
            for kind, amount in units.items():
                connection.execute(
                    "UPDATE budgets SET limit_units=limit_units+? WHERE task_id=? AND kind=?",
                    (amount, task_id, kind),
                )
            self.emit("task.budget_extended", {"units": dict(units)}, task_id=task_id)
        return True

    # -- notes and questions -----------------------------------------------------------------

    def note(self, task_id: str, kind: str, content: str) -> None:
        with self.db.tx() as connection:
            connection.execute(
                "INSERT INTO notes(task_id,kind,content,created_utc) VALUES(?,?,?,?)",
                (task_id, kind, content, self.db.now()),
            )

    def notes(self, task_id: str) -> list[sqlite3.Row]:
        return self.db.all("SELECT * FROM notes WHERE task_id=? ORDER BY id", task_id)

    def ask(self, task_id: str, question: str) -> None:
        with self.db.tx() as connection:
            connection.execute(
                "INSERT INTO task_questions(id,task_id,question,asked_utc) VALUES(?,?,?,?)",
                (new_id("q"), task_id, question, self.db.now()),
            )
            self.emit("task.question", {}, task_id=task_id)

    def questions(self, task_id: str) -> list[sqlite3.Row]:
        return self.db.all("SELECT * FROM task_questions WHERE task_id=? ORDER BY rowid", task_id)

    def answer(self, task_id: str, text: str) -> None:
        with self.db.tx() as connection:
            if self.get(task_id)["state"] != "WAITING_USER":
                raise Conflict("task is not waiting for an answer")
            changed = connection.execute(
                "UPDATE task_questions SET answer=?,answered_utc=?"
                " WHERE task_id=? AND answer IS NULL",
                (text, self.db.now(), task_id),
            ).rowcount
            if changed != 1:
                raise Conflict("task has no open question")
            self.emit("task.answered", {}, task_id=task_id)
