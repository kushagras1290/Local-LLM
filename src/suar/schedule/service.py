"""The scheduler (B35): which occurrence of which schedule is due, decided exactly once each.

Firing is two durable steps. The occurrence is claimed and the next due time advanced in one
transaction; then a task is queued under a key made from the schedule and the occurrence. A crash
between the two leaves a claim, which the next start queues under the same key. Intake keeps one
task per key, so an occurrence never runs twice and is not lost within its grace period.

A scheduled task is an ordinary task in the schedule's scope: intake, policy and approvals apply
to it exactly as if the owner had typed it at that moment.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Final, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from suar.canonical import canonical_hash, sha256_text
from suar.clock import from_iso, to_iso
from suar.config import Mode
from suar.errors import (
    Busy,
    Conflict,
    Forbidden,
    InvalidRequest,
    NotFound,
    ServiceUnavailable,
    SuarError,
)
from suar.features import Services
from suar.logs import log
from suar.orchestration.objective import MAX_OBJECTIVE_CHARS, compile_objective
from suar.policy.scope import Scope
from suar.redaction import contains_secret
from suar.research.net import Egress, FetchBlocked, normalize_url
from suar.research.search import host_of
from suar.schedule import rules
from suar.schedule.rules import Interval, Once, Rule, RuleError
from suar.schedule.store import (
    ACTIVE,
    CLAIMED,
    DELETED,
    DONE,
    ENQUEUED,
    PAUSED,
    SKIPPED,
    STOPPED,
    NewSchedule,
    Store,
    client_key,
)
from suar.schedule.watch import (
    MAX_NAMES,
    Snapshot,
    WatchFailure,
    changed_names,
    fingerprint,
    watched_path,
)
from suar.storage.tasks import new_id
from suar.supervisor.ipc import Params

_logger = logging.getLogger("suar.schedule")

REMINDER_SCOPE: Final = "scope-reminders"
REMIND_TOOL: Final = "schedule.remind"
# All a reminder needs: the right to hand the owner a text. Made with the first reminder.
REMINDER_GRANT: Final[dict[str, object]] = {
    "scope_id": REMINDER_SCOPE,
    "capabilities": [REMIND_TOOL],
}
PROPOSE_TOOL: Final = "schedule.propose"
PAGE_TOOL: Final = "schedule.watch_page"
REMINDER_CHARS: Final = 500
MISSED_CAP: Final = 1000
MAX_PREVIEW: Final = 10
MAX_HISTORY: Final = 500
MIN_DELAY_SECONDS: Final = 1.0
CHECKED_KEY: Final = "schedule.checked_utc"
CHECKPOINT: Final = timedelta(minutes=15)
# A step back smaller than this is a clock correction, not a change of date.
BACKWARD_TOLERANCE: Final = timedelta(seconds=2)
# Problems with one schedule's stored data. They stop that schedule, never the scheduler.
DATA_ERRORS: Final = (RuleError, ValueError, LookupError, ArithmeticError)
JOB_ERRORS: Final = (SuarError, sqlite3.Error, OSError, *DATA_ERRORS)
_TERMINAL_OUTCOME: Final = {"SUCCEEDED": "COMPLETE", "FAILED": "FAILED", "CANCELLED": "CANCELLED"}

Kind = Literal["TASK", "REMINDER", "FILE_WATCH", "PAGE_WATCH"]
Result = dict[str, object]


class Settings(BaseModel):
    """``[features.schedule]``."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    max_schedules: Annotated[int, Field(ge=1, le=10000)] = 200
    min_interval_seconds: Annotated[int, Field(ge=10, le=86400)] = 60
    min_file_watch_seconds: Annotated[int, Field(ge=10, le=86400)] = 60
    # Not below the page cache's freshness, or a check would only see the cached copy.
    min_page_watch_seconds: Annotated[int, Field(ge=600, le=86400)] = 900
    default_grace_seconds: Annotated[int, Field(ge=0, le=rules.MAX_INTERVAL_SECONDS)] = 86400
    # How late a run may start and still count as on time.
    on_time_seconds: Annotated[int, Field(ge=1, le=3600)] = 120
    # The longest the job sleeps while something is scheduled. Time asleep does not count
    # towards a timer, so this is how soon a wake or a clock change is noticed.
    max_sleep_seconds: Annotated[int, Field(ge=1, le=300)] = 30
    watch_max_files: Annotated[int, Field(ge=1, le=20000)] = 2000
    watch_timeout_seconds: Annotated[int, Field(ge=1, le=120)] = 10
    max_backoff_seconds: Annotated[int, Field(ge=600, le=7 * 86400)] = 86400


class ScheduleSpec(Params):
    """What the owner asks for. ``rule`` is one of the shapes in ``suar.schedule.rules``."""

    objective: Annotated[str, Field(min_length=1, max_length=MAX_OBJECTIVE_CHARS)]
    rule: dict[str, object]
    scope_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None
    kind: Kind = "TASK"
    name: Annotated[str, Field(max_length=80, pattern=r"^[^\x00-\x1f\x7f]*$")] = ""
    mode: Mode = "instant"
    timezone: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    misfire: Literal["COALESCE", "SKIP"] = "COALESCE"
    grace_seconds: Annotated[int, Field(ge=0, le=rules.MAX_INTERVAL_SECONDS)] | None = None
    overlap: Literal["SKIP", "ALLOW"] = "SKIP"
    program: Annotated[list[object], Field(max_length=100)] = Field(default_factory=list)
    checks: Annotated[list[object], Field(max_length=50)] = Field(default_factory=list)
    # FILE_WATCH: an absolute path inside the scope's roots. PAGE_WATCH: the page's URL.
    watch: Annotated[str, Field(min_length=1, max_length=2048)] | None = None


@dataclass(frozen=True, slots=True)
class Plan:
    """A request that passed every check, ready to store. Making one changes nothing."""

    spec: ScheduleSpec
    scope_id: str
    zone_name: str
    rule: Rule
    first: datetime
    objective: dict[str, object]
    target: str | None
    grace_seconds: int
    spec_hash: str

    def upcoming(self, count: int) -> list[datetime]:
        return _upcoming(self.rule, rules.zone(self.zone_name), self.first, count)


@dataclass(frozen=True, slots=True)
class _Due:
    row: sqlite3.Row
    occurrence: datetime
    # Occurrences before this one that were also due and will never run.
    earlier: int
    following: datetime | None
    now: datetime

    @property
    def id(self) -> str:
        return str(self.row["id"])

    @property
    def occurrence_utc(self) -> str:
        return to_iso(self.occurrence)

    @property
    def late_seconds(self) -> float:
        return (self.now - self.occurrence).total_seconds()


def _upcoming(rule: Rule, where: ZoneInfo, first: datetime, count: int) -> list[datetime]:
    found = [first]
    while len(found) < count:
        following = rule.next_after(found[-1], where)
        if following is None:
            break
        found.append(following)
    return found


def _outcome(run: sqlite3.Row) -> str:
    """Missed, skipped, launched, complete and unknown are different things (B35)."""
    if run["state"] == CLAIMED:
        return "CLAIMED"
    if run["state"] == SKIPPED:
        return "MISSED" if run["reason"] == "MISSED" else "SKIPPED"
    if run["unknown"]:
        return "UNKNOWN"
    state = str(run["task_state"])
    return _TERMINAL_OUTCOME.get(state, "PARTIAL" if state == "PARTIAL" else "LAUNCHED")


class Scheduler:
    def __init__(self, services: Services, settings: Settings) -> None:
        self._db = services.database
        self._tasks = services.tasks
        self._scopes = services.scopes
        self._submit = services.submit
        self._network = services.config.network.enabled
        self.settings = settings
        self.store = Store(services.database)
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._seen = self._db.clock()
        self._saved = self._seen
        self.ticks = 0
        self.alive = False
        self.last_error: str | None = None

    # -- creation ----------------------------------------------------------------------------

    def plan(self, spec: ScheduleSpec) -> Plan:
        """Check a request against the clock, the zone database and the scope as it is now."""
        now = self._db.clock()
        zone_name = spec.timezone or rules.local_zone_name()
        where = rules.zone(zone_name)
        rule = rules.parse_rule(spec.rule)
        scope_id = spec.scope_id or (REMINDER_SCOPE if spec.kind == "REMINDER" else None)
        if scope_id is None:
            raise InvalidRequest("name the scope the scheduled task runs in")
        if contains_secret(spec.name):
            raise InvalidRequest("the name contains a credential; remove it")
        scope = self._scope_for(spec.kind, scope_id)
        text, program, target = self._content(spec, scope, rule)
        checks = list(spec.checks)
        compile_objective(text, program=program, checks=checks)
        if isinstance(rule, Interval):
            if rule.seconds < self.settings.min_interval_seconds:
                raise RuleError(
                    f"an interval must be at least {self.settings.min_interval_seconds} seconds"
                )
            if rule.anchor_utc is None:
                rule = rule.anchored(now + timedelta(seconds=rule.seconds))
        first = rule.next_after(now, where)
        if first is None:
            raise RuleError(
                "that time has already passed"
                if isinstance(rule, Once)
                else "this rule never comes up"
            )
        watching = spec.kind in ("FILE_WATCH", "PAGE_WATCH")
        grace = (
            self.settings.default_grace_seconds
            if spec.grace_seconds is None
            else spec.grace_seconds
        )
        identity = {
            "objective": text,
            "program": program,
            "checks": checks,
            "kind": spec.kind,
            "mode": "instant" if spec.kind in ("REMINDER", "PAGE_WATCH") else spec.mode,
            "scope": scope_id,
            "timezone": zone_name,
            "rule": spec.rule,
            "misfire": "COALESCE" if watching else spec.misfire,
            "grace": grace,
            "overlap": spec.overlap,
            "watch": target,
        }
        return Plan(
            spec=spec,
            scope_id=scope_id,
            zone_name=zone_name,
            rule=rule,
            first=first,
            objective={"text": text, "program": program, "checks": checks},
            target=target,
            grace_seconds=grace,
            spec_hash=canonical_hash(identity),
        )

    def _reminders_missing(self, scope_id: str) -> bool:
        if scope_id != REMINDER_SCOPE:
            return False
        return self._db.one("SELECT 1 FROM scopes WHERE id=?", REMINDER_SCOPE) is None

    def _scope_for(self, kind: Kind, scope_id: str) -> Scope:
        """The scope as it is in force now. The reminders scope is made with the first
        reminder and never remade: once the owner revokes it, reminders stay stopped."""
        if kind == "REMINDER" and self._reminders_missing(scope_id):
            return Scope.model_validate(REMINDER_GRANT)
        return self._scopes.require_active(scope_id)

    def _content(
        self, spec: ScheduleSpec, scope: Scope, rule: Rule
    ) -> tuple[str, list[object], str | None]:
        """The objective text, the fixed steps and the watched target for each kind."""
        program = list(spec.program)
        if spec.kind in ("TASK", "REMINDER") and spec.watch is not None:
            raise InvalidRequest("watch is only for a file or page watch")
        if spec.kind == "REMINDER":
            if program or spec.checks:
                raise InvalidRequest("a reminder has no steps or checks")
            if len(spec.objective) > REMINDER_CHARS:
                raise InvalidRequest(f"a reminder is at most {REMINDER_CHARS} characters")
            self._granted(scope, REMIND_TOOL)
            step: dict[str, object] = {"tool": REMIND_TOOL, "args": {"text": spec.objective}}
            return f"Reminder: {spec.objective}", [step], None
        if spec.kind == "PAGE_WATCH":
            return spec.objective, *self._page(spec, scope, rule)
        for item in program:
            if isinstance(item, dict) and isinstance(item.get("tool"), str):
                self._granted(scope, item["tool"])
        if spec.kind == "TASK":
            return spec.objective, program, None
        if spec.watch is None:
            raise InvalidRequest("a file watch needs the path to watch")
        self._paced(rule, self.settings.min_file_watch_seconds)
        try:
            return spec.objective, program, str(watched_path(scope, spec.watch))
        except WatchFailure as error:
            raise InvalidRequest(error.message) from error

    def _page(self, spec: ScheduleSpec, scope: Scope, rule: Rule) -> tuple[list[object], str]:
        if spec.watch is None:
            raise InvalidRequest("a page watch needs the page's URL")
        if spec.program or spec.checks:
            raise InvalidRequest("a page watch has no steps or checks of its own")
        self._paced(rule, self.settings.min_page_watch_seconds)
        self._granted(scope, PAGE_TOOL)
        try:
            url = normalize_url(spec.watch)
        except FetchBlocked as error:
            raise InvalidRequest(f"this page cannot be watched: {error.message}") from error
        host = host_of(url)
        if not (self._network and scope.network.enabled):
            raise InvalidRequest(f"scope {scope.scope_id!r} does not allow the network")
        if not Egress(hosts=scope.network.hosts).allows_host(host):
            raise InvalidRequest(f"scope {scope.scope_id!r} does not allow the host {host}")
        return [{"tool": PAGE_TOOL, "args": {"url": url}}], url

    @staticmethod
    def _granted(scope: Scope, tool: str) -> None:
        if tool not in scope.capabilities:
            raise InvalidRequest(f"scope {scope.scope_id!r} does not grant {tool}")

    @staticmethod
    def _paced(rule: Rule, floor: int) -> None:
        if not isinstance(rule, Interval) or rule.seconds < floor:
            raise RuleError(f"a watch is checked on an interval of at least {floor} seconds")

    async def create(
        self, spec: ScheduleSpec, *, created_by: str = "owner", key: str | None = None
    ) -> Result:
        """Store a schedule. With ``key``, asking twice gives the same schedule back."""
        plan = self.plan(spec)
        schedule_id = f"sch-{sha256_text(f'schedule:{key}')[:32]}" if key else new_id("sch")
        baseline: Snapshot | None = None
        if spec.kind == "FILE_WATCH" and plan.target is not None:
            try:
                scope = self._scopes.require_active(plan.scope_id)
                baseline = await self._snapshot(scope, plan.target)
            except WatchFailure as error:
                raise InvalidRequest(error.message) from error
        existing = self.store.find(schedule_id)
        if existing is not None:
            if existing["spec_hash"] != plan.spec_hash:
                raise Conflict("this key was already used for a different schedule")
            return {**self._view(existing), "created": False}
        if self.store.count_live() >= self.settings.max_schedules:
            raise Conflict(
                f"there are already {self.settings.max_schedules} schedules; delete one first"
            )
        watching = spec.kind in ("FILE_WATCH", "PAGE_WATCH")
        instant = spec.kind in ("REMINDER", "PAGE_WATCH")
        with self._db.tx():
            if spec.kind == "REMINDER" and self._reminders_missing(plan.scope_id):
                self._scopes.create(REMINDER_GRANT)
            self.store.insert(
                NewSchedule(
                    id=schedule_id,
                    scope_id=plan.scope_id,
                    objective_json=json.dumps(plan.objective, ensure_ascii=False, sort_keys=True),
                    timezone=plan.zone_name,
                    recurrence_json=rules.rule_json(plan.rule),
                    next_utc=to_iso(plan.first),
                    misfire="COALESCE" if watching else spec.misfire,
                    name=spec.name or " ".join(spec.objective.split())[:60],
                    kind=spec.kind,
                    mode="instant" if instant else spec.mode,
                    grace_seconds=plan.grace_seconds,
                    overlap=spec.overlap,
                    spec_hash=plan.spec_hash,
                    created_by=created_by,
                )
            )
            if plan.target is not None:
                self.store.add_watch(
                    schedule_id, "FILE" if spec.kind == "FILE_WATCH" else "PAGE", plan.target
                )
            if baseline is not None:
                self.store.watch_baseline(
                    schedule_id, canonical_hash(baseline), baseline, changed=False
                )
            self._tasks.emit(
                "schedule.created",
                {"schedule_id": schedule_id, "kind": spec.kind, "created_by": created_by},
            )
        self._wake.set()
        return {**self._view(self.store.get(schedule_id)), "created": True}

    def preview(self, rule: dict[str, object], timezone: str | None, count: int) -> Result:
        """When a rule would run, without storing anything."""
        now = self._db.clock()
        zone_name = timezone or rules.local_zone_name()
        where = rules.zone(zone_name)
        parsed = rules.parse_rule(rule)
        if isinstance(parsed, Interval) and parsed.anchor_utc is None:
            parsed = parsed.anchored(now + timedelta(seconds=parsed.seconds))
        first = parsed.next_after(now, where)
        times = [] if first is None else _upcoming(parsed, where, first, min(count, MAX_PREVIEW))
        return {
            "timezone": zone_name,
            "when": parsed.describe(),
            "occurrences": [
                {"utc": to_iso(moment), "local": rules.local_text(moment, where)}
                for moment in times
            ],
        }

    # -- owner controls ----------------------------------------------------------------------

    def list_all(self, *, include_deleted: bool = False) -> list[Result]:
        rows = self.store.everything(include_deleted=include_deleted)
        return [self._view(row) for row in rows]

    def get(self, reference: str) -> Result:
        row = self.store.get(reference)
        view = self._view(row)
        if view["status"] == ACTIVE and row["next_utc"] is not None:
            where = self._zone(row)
            rule = rules.parse_rule(json.loads(row["recurrence_json"]))
            view["upcoming"] = [
                rules.local_text(moment, where)
                for moment in _upcoming(rule, where, from_iso(row["next_utc"]), 5)
            ]
        view["program"] = json.loads(row["objective_json"])["program"]
        return view

    def pause(self, reference: str) -> Result:
        row = self.store.get(reference)
        if row["status"] != ACTIVE:
            raise Conflict(f"the schedule is {row['status']}, not active")
        self._change(row, None, PAUSED, "paused by the owner", "schedule.paused")
        return self._view(self.store.get(row["id"]))

    def resume(self, reference: str) -> Result:
        """Start again from now. What was due during the pause is not run."""
        row = self.store.get(reference)
        if row["status"] == STOPPED:
            raise Forbidden(f"the schedule was stopped: {row['reason']}; make a new one")
        if row["status"] in (ACTIVE, PAUSED) and (problem := self._scope_problem(row["scope_id"])):
            # The owner's permission today decides, not the grant the schedule was made under.
            self._change(row, None, STOPPED, problem[1], "schedule.stopped")
            raise Forbidden(f"{problem[1]}; the schedule is stopped")
        if row["status"] != PAUSED:
            raise Conflict(f"the schedule is {row['status']}, not paused")
        rule = rules.parse_rule(json.loads(row["recurrence_json"]))
        following = rule.next_after(self._db.clock(), self._zone(row))
        if following is None:
            self._change(row, None, DONE, "its time passed while it was paused", "schedule.done")
        else:
            self._change(row, to_iso(following), ACTIVE, None, "schedule.resumed")
        return self._view(self.store.get(row["id"]))

    def delete(self, reference: str) -> Result:
        """Never runs again. The row and its history stay, so past runs can still be explained."""
        row = self.store.get(reference)
        if row["status"] != DELETED:
            self._change(row, None, DELETED, "deleted by the owner", "schedule.deleted")
        return self._view(self.store.get(row["id"]))

    def _change(
        self, row: sqlite3.Row, next_utc: str | None, status: str, reason: str | None, event: str
    ) -> None:
        with self._db.tx():
            if not self.store.move(row, next_utc, status=status, reason=reason):
                raise Conflict("the schedule changed at the same moment; try again")
            self._tasks.emit(event, {"schedule_id": row["id"], "reason": reason})
        self._wake.set()

    async def run_now(self, reference: str) -> Result:
        """One extra occurrence, now. It does not move the schedule's own next run."""
        async with self._lock:
            row = self.store.get(reference)
            if row["status"] == DELETED:
                raise Conflict("the schedule was deleted")
            if problem := self._scope_problem(row["scope_id"]):
                raise Forbidden(problem[1], reason=problem[0])
            if row["status"] == STOPPED:
                raise Forbidden(f"the schedule was stopped: {row['reason']}; make a new one")
            if row["overlap"] == "SKIP" and (busy := self.store.open_run(row["id"])):
                raise Conflict(
                    f"its previous run is still open ({busy['task_id'] or 'not queued yet'})"
                )
            occurrence = self._db.now()
            if not self.store.record(row["id"], occurrence, CLAIMED, "MANUAL"):
                raise Conflict("a run was already recorded for this instant; try again")
            await self._launch(row["id"], occurrence, manual=True)
            return self._run_view(self.store.run(row["id"], occurrence), self._zone(row))

    def history(self, reference: str, limit: int) -> Result:
        row = self.store.get(reference)
        where = self._zone(row)
        runs = self.store.runs(row["id"], min(limit, MAX_HISTORY))
        return {"schedule_id": row["id"], "runs": [self._run_view(run, where) for run in runs]}

    # -- views -------------------------------------------------------------------------------

    @staticmethod
    def _zone(row: sqlite3.Row) -> ZoneInfo:
        return rules.zone(str(row["timezone"]))

    def _scope_problem(self, scope_id: str) -> tuple[str, str] | None:
        try:
            self._scopes.require_active(scope_id)
        except Forbidden as error:
            return str(error.details.get("reason", "SCOPE_INVALID")), error.message
        except NotFound as error:
            return "SCOPE_MISSING", error.message
        return None

    def _view(self, row: sqlite3.Row) -> Result:
        status, reason = str(row["status"]), row["reason"]
        if status == ACTIVE and (problem := self._scope_problem(row["scope_id"])):
            # Shown at once; recorded when the next occurrence comes due and finds it so.
            status, reason = STOPPED, problem[1]
        try:
            where: ZoneInfo | None = self._zone(row)
            when = rules.parse_rule(json.loads(row["recurrence_json"])).describe()
        except DATA_ERRORS:
            where, when = None, "unreadable rule"
        running = status == ACTIVE and row["next_utc"] is not None and where is not None
        last = self.store.runs(row["id"], 1)
        watch = self.store.watch(row["id"])
        objective = json.loads(row["objective_json"])
        return {
            "schedule_id": row["id"],
            "name": row["name"],
            "kind": row["kind"],
            "objective": objective["text"],
            "steps": len(objective["program"]),
            "mode": row["mode"],
            "scope_id": row["scope_id"],
            "timezone": row["timezone"],
            "rule": json.loads(row["recurrence_json"]),
            "when": when,
            "misfire": row["misfire"],
            "grace_seconds": row["grace_seconds"],
            "overlap": row["overlap"],
            "status": status,
            "reason": reason,
            "next_utc": row["next_utc"] if running else None,
            "next_local": rules.local_text(from_iso(row["next_utc"]), where)
            if running and where is not None
            else None,
            "last_run": self._run_view(last[0], where) if last else None,
            "watch": None
            if watch is None
            else {
                "kind": watch["kind"],
                "target": watch["target"],
                "checked_utc": watch["checked_utc"],
                "changed_utc": watch["changed_utc"],
                "failures": watch["failures"],
                "last_error": watch["last_error"],
                "waiting_until_utc": watch["not_before_utc"],
            },
            "created_by": row["created_by"],
            "created_utc": row["created_utc"],
        }

    @staticmethod
    def _run_view(run: sqlite3.Row, where: ZoneInfo | None) -> Result:
        occurrence = from_iso(run["occurrence_utc"])
        return {
            "occurrence_utc": run["occurrence_utc"],
            "occurrence_local": rules.local_text(occurrence, where) if where else None,
            "origin": run["origin"],
            "outcome": _outcome(run),
            "reason": run["reason"],
            "missed_before": run["missed"],
            "task_id": run["task_id"],
            "task_state": run["task_state"],
            "detail": json.loads(run["detail_json"]) if run["detail_json"] else None,
            "recorded_utc": run["recorded_utc"],
        }

    def status(self) -> Result:
        return {
            "active": len(self.store.enabled()),
            "next_utc": self.store.next_due(),
            "unqueued_claims": len(self.store.claims()),
            "job": "running" if self.alive else "stopped",
            "last_error": self.last_error,
        }

    def doctor(self) -> list[Result]:
        """Runs on another thread, so it may not touch the database."""
        try:
            zone: Result = {"status": "PASS", "detail": rules.local_zone_name()}
        except RuleError as error:
            zone = {"status": "FAIL", "detail": error.message}
        job: Result = (
            {"status": "PASS", "detail": "sleeping until the next due time"}
            if self.alive
            else {"status": "FAIL", "detail": self.last_error or "the scheduler job is not running"}
        )
        return [{"check": "schedule zone", **zone}, {"check": "schedule job", **job}]

    # -- the job -----------------------------------------------------------------------------

    async def run(self) -> None:
        """Do what is due, then sleep until the next due time. Nothing is polled in between."""
        self.alive = True
        try:
            while True:
                await self._rest(await self._attempt())
        finally:
            self.alive = False

    async def _attempt(self) -> float | None:
        try:
            delay = await self.tick()
        except JOB_ERRORS as error:
            self.last_error = type(error).__name__
            log(_logger, logging.ERROR, "schedule.tick_failed", error=type(error).__name__)
            return float(self.settings.max_sleep_seconds)
        self.last_error = None
        return delay

    async def _rest(self, delay: float | None) -> None:
        """Wait for a change, the due time, or a clock that no longer agrees with the plan."""
        due_at = None if delay is None else self._db.clock() + timedelta(seconds=delay)
        while True:
            timeout: float | None = None
            if due_at is not None:
                left = (due_at - self._db.clock()).total_seconds()
                timeout = min(max(left, MIN_DELAY_SECONDS), self.settings.max_sleep_seconds)
            try:
                async with asyncio.timeout(timeout):
                    await self._wake.wait()
            except TimeoutError:
                now = self._db.clock()
                if self.needs_tick(now, due_at):
                    return
                self._checkpoint(now)
                continue
            self._wake.clear()
            return

    def needs_tick(self, now: datetime, due_at: datetime | None) -> bool:
        """True when the due time has come, however it came, or when the clock went back."""
        return (due_at is not None and now >= due_at) or now < self._seen - BACKWARD_TOLERANCE

    def _checkpoint(self, now: datetime) -> None:
        """Remember the time now and then, so a clock set back while stopped is noticed."""
        self._seen = now
        if now - self._saved >= CHECKPOINT:
            self._db.set_meta(CHECKED_KEY, to_iso(now))
            self._saved = now

    async def tick(self) -> float | None:
        """Handle everything due. Returns the seconds until the next due time, None for none."""
        async with self._lock:
            self.ticks += 1
            now = self._db.clock()
            self._notice_clock(now)
            retry = await self._reconcile(now)
            for row in self.store.due(to_iso(now)):
                try:
                    retry |= await self._evaluate(row, now)
                except DATA_ERRORS as error:
                    self._broken(row, error)
            following = self.store.next_due()
            waits = [float(self.settings.max_sleep_seconds)] if retry else []
            if following is not None:
                waits.append((from_iso(following) - self._db.clock()).total_seconds())
            return max(min(waits), MIN_DELAY_SECONDS) if waits else None

    def _notice_clock(self, now: datetime) -> None:
        # The saved time survives a restart; the one in memory is the more recent while running.
        saved = self._db.get_meta(CHECKED_KEY)
        previous = self._seen if saved is None else max(from_iso(saved), self._seen)
        if now < previous - BACKWARD_TOLERANCE:
            self._clock_went_back(now, previous)
        self._db.set_meta(CHECKED_KEY, to_iso(now))
        self._seen = self._saved = now

    def _clock_went_back(self, now: datetime, previous: datetime) -> None:
        """Plan again from the new time, so that nothing waits for a date that has moved away.

        An occurrence that already ran keeps its key, so planning it again cannot run it again.
        An interval starts a new grid: its old one lies in a future that may be far off.
        """
        for row in self.store.enabled():
            try:
                rule = rules.parse_rule(json.loads(row["recurrence_json"]))
                if isinstance(rule, Interval):
                    step = timedelta(seconds=rule.seconds)
                    if from_iso(row["next_utc"]) - now > step:
                        fresh = rule.anchored(now + step)
                        self.store.move(
                            row, fresh.anchor_utc, recurrence_json=rules.rule_json(fresh)
                        )
                    continue
                following = rule.next_after(now, self._zone(row))
                if following is not None and to_iso(following) < row["next_utc"]:
                    self.store.move(row, to_iso(following))
            except DATA_ERRORS as error:
                self._broken(row, error)
        seconds = int((previous - now).total_seconds())
        self._tasks.emit("schedule.clock_changed", {"seconds_back": seconds})
        log(_logger, logging.WARNING, "schedule.clock_went_back", seconds=seconds)

    def _broken(self, row: sqlite3.Row, error: BaseException) -> None:
        reason = f"could not be evaluated ({type(error).__name__})"
        fresh = self.store.find(row["id"])
        if fresh is not None and self.store.move(fresh, None, status=STOPPED, reason=reason):
            self._tasks.emit("schedule.stopped", {"schedule_id": row["id"], "reason": reason})
        log(_logger, logging.ERROR, "schedule.broken", schedule_id=row["id"], reason=reason)

    # -- one due schedule --------------------------------------------------------------------

    async def _evaluate(self, row: sqlite3.Row, now: datetime) -> bool:
        """Decide the single occurrence to act on. True means: come back soon and retry."""
        rule = rules.parse_rule(json.loads(row["recurrence_json"]))
        where = self._zone(row)
        first = from_iso(row["next_utc"])
        # After a long sleep many occurrences are due. Only the latest can run; never a burst.
        latest = max(rule.last_at_or_before(now, where, first) or first, first)
        watching = row["kind"] in ("FILE_WATCH", "PAGE_WATCH")
        earlier = 0 if watching else rule.count_between(first, latest, where, MISSED_CAP)
        due = _Due(row, latest, earlier, rule.next_after(latest, where), now)
        if problem := self._scope_problem(row["scope_id"]):
            self._stop(due, *problem)
            return False
        if row["kind"] == "FILE_WATCH":
            return await self._check_files(due)
        if row["kind"] == "PAGE_WATCH":
            if wait := self._asked_to_wait(due, rule, where):
                self.store.move(row, to_iso(wait))
                return False
        elif due.late_seconds > self._grace(row):
            self._skip(due, "MISSED")
            return False
        if row["overlap"] == "SKIP" and (busy := self.store.open_run(due.id)):
            self._skip(due, "OVERLAP", {"open_task": busy["task_id"]})
            return False
        late = bool(earlier) or due.late_seconds > self.settings.on_time_seconds
        if not self._claim(due, "LATE" if late else "DUE"):
            return False
        return await self._launch(due.id, due.occurrence_utc)

    def _grace(self, row: sqlite3.Row) -> float:
        """How late an occurrence may still start. A check for a change is never too late."""
        if row["kind"] in ("FILE_WATCH", "PAGE_WATCH"):
            return float("inf")
        if row["misfire"] == "COALESCE":
            return float(row["grace_seconds"])
        return float(self.settings.on_time_seconds)

    def _asked_to_wait(self, due: _Due, rule: Rule, where: ZoneInfo) -> datetime | None:
        """The first check a site's Retry-After or our own backoff allows, if that is later."""
        watch = self.store.watch(due.id)
        if watch is None or watch["not_before_utc"] is None:
            return None
        until = from_iso(watch["not_before_utc"])
        if until <= due.now:
            return None
        return rule.next_after(until - timedelta(microseconds=1), where)

    def _advance(self, due: _Due, done: str) -> bool:
        if due.following is None:
            return self.store.move(due.row, None, status=DONE, reason=done)
        return self.store.move(due.row, to_iso(due.following))

    def _claim(self, due: _Due, origin: str, detail: Result | None = None) -> bool:
        """Claim the occurrence and move on, atomically. False when there is nothing to queue:
        the schedule changed meanwhile, or this occurrence was decided before."""
        with self._db.tx():
            if not self._advance(due, "ran once"):
                return False
            return self.store.record(
                due.id, due.occurrence_utc, CLAIMED, origin, missed=due.earlier, detail=detail
            )

    def _skip(self, due: _Due, reason: str, detail: Result | None = None) -> None:
        with self._db.tx():
            if not self._advance(due, f"did not run ({reason.lower()})"):
                return
            origin = "LATE" if due.late_seconds > self.settings.on_time_seconds else "DUE"
            if self.store.record(
                due.id,
                due.occurrence_utc,
                SKIPPED,
                origin,
                reason=reason,
                missed=due.earlier,
                detail=detail,
            ):
                self._tasks.emit(
                    "schedule.skipped",
                    {
                        "schedule_id": due.id,
                        "occurrence_utc": due.occurrence_utc,
                        "reason": reason,
                        "missed_before": due.earlier,
                    },
                )

    def _stop(self, due: _Due, code: str, text: str) -> None:
        """The scope is gone: record why this occurrence did not run and run no more."""
        with self._db.tx():
            if not self.store.move(due.row, None, status=STOPPED, reason=text):
                return
            self.store.record(
                due.id, due.occurrence_utc, SKIPPED, "DUE", reason=code, missed=due.earlier
            )
            self._tasks.emit("schedule.stopped", {"schedule_id": due.id, "reason": code})
        log(_logger, logging.WARNING, "schedule.stopped", schedule_id=due.id, reason=code)

    # -- queueing ----------------------------------------------------------------------------

    async def _launch(self, schedule_id: str, occurrence_utc: str, *, manual: bool = False) -> bool:
        """Queue the task for a claimed occurrence. True means intake is closed: retry later."""
        row = self.store.find(schedule_id)
        if row is None:
            raise NotFound(f"no schedule {schedule_id!r}")
        objective = json.loads(row["objective_json"])
        try:
            task = await self._submit(
                client_key=client_key(schedule_id, occurrence_utc),
                objective=objective["text"],
                mode=row["mode"],
                scope_id=row["scope_id"],
                program=objective["program"],
                checks=objective["checks"],
            )
        except Forbidden as error:
            code = str(error.details.get("reason", "SCOPE_INVALID"))
            with self._db.tx():
                self.store.settle(schedule_id, occurrence_utc, SKIPPED, reason=code)
                if row["status"] == ACTIVE and self.store.move(
                    row, None, status=STOPPED, reason=error.message
                ):
                    self._tasks.emit("schedule.stopped", {"schedule_id": schedule_id})
            if manual:
                raise
            return False
        except (ServiceUnavailable, Busy) as error:
            if manual:
                self.store.settle(schedule_id, occurrence_utc, SKIPPED, reason="UNAVAILABLE")
                raise
            log(_logger, logging.INFO, "schedule.intake_closed", reason=error.message)
            return True
        except (SuarError, ValidationError) as error:
            message = error.message if isinstance(error, SuarError) else "the request is invalid"
            with self._db.tx():
                self.store.settle(schedule_id, occurrence_utc, SKIPPED, reason="REJECTED")
                self.store.annotate(schedule_id, occurrence_utc, {"error": message})
            if manual:
                raise InvalidRequest(message) from error
            return False
        task_id = str(task["task_id"])
        with self._db.tx():
            self.store.settle(schedule_id, occurrence_utc, ENQUEUED, task_id=task_id)
            self._tasks.emit(
                "schedule.launched",
                {"schedule_id": schedule_id, "occurrence_utc": occurrence_utc},
                task_id=task_id,
            )
        return False

    async def _reconcile(self, now: datetime) -> bool:
        """Finish claims that a crash, or closed intake, left without a task."""
        retry = False
        for claim in self.store.claims():
            schedule_id, occurrence = str(claim["schedule_id"]), str(claim["occurrence_utc"])
            if task_id := self.store.task_for(claim["client_key"]):
                # The task was queued and the process died before it could say so.
                self.store.settle(schedule_id, occurrence, ENQUEUED, task_id=task_id)
                continue
            row = self.store.find(schedule_id)
            asked = claim["origin"] == "MANUAL"
            status = None if row is None else str(row["status"])
            if row is None or status in (DELETED, STOPPED) or (status == PAUSED and not asked):
                self.store.settle(schedule_id, occurrence, SKIPPED, reason=status or DELETED)
            elif (now - from_iso(occurrence)).total_seconds() > self._grace(row):
                self.store.settle(schedule_id, occurrence, SKIPPED, reason="MISSED")
            else:
                retry |= await self._launch(schedule_id, occurrence)
        return retry

    # -- file watch --------------------------------------------------------------------------

    async def _snapshot(self, scope: Scope, target: str) -> Snapshot:
        path: Path = watched_path(scope, target)
        try:
            async with asyncio.timeout(self.settings.watch_timeout_seconds):
                return await asyncio.to_thread(fingerprint, path, self.settings.watch_max_files)
        except TimeoutError as error:
            raise WatchFailure("looking at the watched files took too long") from error

    async def _check_files(self, due: _Due) -> bool:
        """Compare file metadata with the baseline, and queue the objective when it differs."""
        watch = self.store.watch(due.id)
        if watch is None:
            raise LookupError("file watch without a target")
        try:
            scope = self._scopes.require_active(due.row["scope_id"])
            current = await self._snapshot(scope, str(watch["target"]))
        except (WatchFailure, Forbidden) as error:
            with self._db.tx():
                if self._advance(due, "ran once"):
                    self.store.watch_failed(due.id, error.message, None)
            return False
        previous: Snapshot | None = (
            json.loads(watch["baseline_json"]) if watch["baseline_json"] else None
        )
        if previous is None or current == previous:
            with self._db.tx():
                if self._advance(due, "ran once"):
                    if previous is None:
                        self.store.watch_baseline(
                            due.id, canonical_hash(current), current, changed=False
                        )
                    else:
                        self.store.watch_checked(due.id)
            return False
        if due.row["overlap"] == "SKIP" and self.store.open_run(due.id):
            # Keep the old baseline: the change is still there to find once that run ends.
            self._advance(due, "ran once")
            return False
        names = changed_names(previous, current)
        detail: Result = {"changed": names[:MAX_NAMES], "changed_count": len(names)}
        with self._db.tx():
            if not self._claim(due, "CHANGE", detail):
                return False
            self.store.watch_baseline(due.id, canonical_hash(current), current, changed=True)
        return await self._launch(due.id, due.occurrence_utc)
