"""The scheduling tools. Each one is an ordinary action: validated, policy-checked, journaled.

``schedule.propose`` is the only way a model can cause a schedule to exist, and it can only ask.
A schedule is standing authority, so the proposal needs the owner's approval of the exact
schedule every time, whatever the scope grants.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta
from typing import Annotated, ClassVar, Final, Literal

from pydantic import Field, ValidationError

from suar.clock import from_iso, to_iso
from suar.errors import SuarError, ToolFailure
from suar.features import Services
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.redaction import redact_value
from suar.research.net import normalize_url
from suar.research.search import host_of
from suar.schedule import rules
from suar.schedule.rules import ClockTime, Interval, Weekday
from suar.schedule.service import (
    PAGE_TOOL,
    PROPOSE_TOOL,
    REMIND_TOOL,
    REMINDER_CHARS,
    REMINDER_SCOPE,
    Scheduler,
    ScheduleSpec,
)
from suar.schedule.watch import Section, content_hash, difference, retry_after_seconds, sections
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult
from suar.tools.web import MAX_PAGE_BYTES, MIN_PAGE_BYTES, PASSAGES, egress_for

# Policy reason shown with the approval: no scope can grant this in advance.
STANDING_AUTHORITY: Final = "STANDING_AUTHORITY"
MAX_SOURCE_BYTES: Final = 8 * 1024 * 1024
MAX_BACKOFF_DOUBLINGS: Final = 16
PREVIEW_RUNS: Final = 3


class RemindArguments(Arguments):
    text: Annotated[str, Field(min_length=1, max_length=REMINDER_CHARS)]


class Remind(Tool[RemindArguments]):
    """Delivers a reminder as a task result. Needs no model, network or file."""

    name = REMIND_TOOL
    output = "trusted"
    description = "Deliver a reminder text to the owner now."
    tags = ("schedule", "read")
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = 5_000
    example: ClassVar[dict[str, object]] = {"text": "Call the dentist"}
    arguments = RemindArguments

    def __init__(self, scheduler: Scheduler, services: Services) -> None:
        self._store = scheduler.store
        self._db = services.database

    def prepare(self, args: RemindArguments, context: ToolContext) -> Prepared:
        return Prepared(
            facts=Facts(self.name, "READ", identity={"text": args.text}),
            preview={"summary": "Deliver a reminder", "text": args.text, "effect": "READ"},
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: RemindArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        occurrence = self._store.occurrence_of(context.task_id)
        observation: dict[str, object] = {"text": args.text, "delivered_utc": self._db.now()}
        if occurrence is not None:
            observation["due_utc"] = occurrence["occurrence_utc"]
            observation["schedule_id"] = occurrence["schedule_id"]
        return ToolResult("SUCCEEDED", observation)


class ProposeArguments(Arguments):
    text: Annotated[str, Field(min_length=1, max_length=2000)]
    action: Literal["remind", "run"] = "remind"
    at: Annotated[str, Field(min_length=1, max_length=40)] | None = None
    every_minutes: Annotated[int, Field(ge=1, le=527040)] | None = None
    daily: ClockTime | None = None
    weekdays: Annotated[tuple[Weekday, ...], Field(max_length=7)] = ()
    cron: Annotated[str, Field(min_length=9, max_length=rules.MAX_CRON_CHARS)] | None = None
    timezone: Annotated[str, Field(min_length=1, max_length=64)] | None = None


class Propose(Tool[ProposeArguments]):
    name = PROPOSE_TOOL
    output = "trusted"
    description = (
        "Ask the owner to create a schedule. Nothing is scheduled unless the owner approves it."
        " action remind delivers text as a reminder; action run starts a task with text as its"
        " objective, in this task's scope. Give exactly one of: at (2026-12-29 09:00,"
        " tomorrow 09:00, 09:00 or in 2h), every_minutes, daily (HH:MM, optionally with"
        " weekdays) or cron (five fields)."
    )
    tags = ("schedule", "write")
    effect_class: ClassVar[Effect] = "REVERSIBLE"
    timeout_ms = 10_000
    example: ClassVar[dict[str, object]] = {
        "text": "Call the dentist",
        "action": "remind",
        "at": "tomorrow 09:00",
    }
    arguments = ProposeArguments

    def __init__(self, scheduler: Scheduler, services: Services) -> None:
        self._scheduler = scheduler
        self._tasks = services.tasks

    def _rule(
        self, args: ProposeArguments, context: ToolContext, zone_name: str
    ) -> dict[str, object]:
        chosen = [
            n for n in ("at", "every_minutes", "daily", "cron") if getattr(args, n) is not None
        ]
        if len(chosen) != 1:
            raise ToolFailure(f"{self.name}: give exactly one of at, every_minutes, daily or cron")
        if args.weekdays and args.daily is None:
            raise ToolFailure(f"{self.name}: weekdays goes with daily")
        if args.at is not None:
            # "tomorrow" and "in 2h" count from when the owner asked, so the meaning is the same
            # at approval and at dispatch, however long the approval took.
            asked = from_iso(self._tasks.get(context.task_id)["created_utc"])
            return {"kind": "once", "at": rules.parse_when(args.at, asked, rules.zone(zone_name))}
        if args.every_minutes is not None:
            return {"kind": "interval", "seconds": args.every_minutes * 60}
        if args.daily is not None and args.weekdays:
            return {"kind": "weekly", "time": args.daily, "days": list(args.weekdays)}
        if args.daily is not None:
            return {"kind": "daily", "time": args.daily}
        return {"kind": "cron", "expr": str(args.cron)}

    def _spec(self, args: ProposeArguments, context: ToolContext) -> ScheduleSpec:
        zone_name = args.timezone or rules.local_zone_name()
        remind = args.action == "remind"
        try:
            return ScheduleSpec(
                objective=args.text,
                rule=self._rule(args, context, zone_name),
                kind="REMINDER" if remind else "TASK",
                # A reminder can only deliver text. A task gets this task's scope and mode:
                # the model cannot name more authority than it is running with.
                scope_id=REMINDER_SCOPE if remind else context.scope.scope_id,
                mode="instant" if remind else self._tasks.get(context.task_id)["mode"],
                timezone=zone_name,
            )
        except ValidationError as error:
            first = error.errors(include_input=False, include_url=False)[0]
            raise ToolFailure(f"{self.name}: {first['msg']}") from error

    def prepare(self, args: ProposeArguments, context: ToolContext) -> Prepared:
        try:
            spec = self._spec(args, context)
            plan = self._scheduler.plan(spec)
        except ToolFailure:
            raise
        except SuarError as error:
            raise ToolFailure(f"{self.name}: {error.message}") from error
        where = rules.zone(plan.zone_name)
        first_runs = [rules.local_text(moment, where) for moment in plan.upcoming(PREVIEW_RUNS)]
        return Prepared(
            facts=Facts(
                self.name,
                "REVERSIBLE",
                confirm=(STANDING_AUTHORITY,),
                identity={"schedule": plan.spec_hash},
            ),
            preview={
                "summary": "Create a schedule that keeps running until you delete it",
                "does": "remind you" if spec.kind == "REMINDER" else "start a task on its own",
                "text": args.text,
                "when": plan.rule.describe(),
                "timezone": plan.zone_name,
                "first_runs": first_runs,
                "scope": plan.scope_id,
                "mode": spec.mode,
                "effect": "REVERSIBLE",
                "undo": "suar schedule delete ID",
            },
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: ProposeArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        try:
            created = await self._scheduler.create(
                self._spec(args, context),
                created_by=context.task_id,
                # One action makes one schedule, however often its dispatch is repeated.
                key=f"action:{context.action_id}",
            )
        except ToolFailure:
            raise
        except SuarError as error:
            raise ToolFailure(error.message, reason="SCHEDULE_REJECTED") from error
        shown = ("schedule_id", "status", "when", "timezone", "next_local", "next_utc")
        return ToolResult("SUCCEEDED", {key: created[key] for key in shown})


class PageArguments(Arguments):
    url: Annotated[str, Field(min_length=8, max_length=2048)]


class WatchPage(Tool[PageArguments]):
    """F15: one check of a watched page, through the same guarded fetch as ``web.fetch``.

    The baseline belongs to the schedule whose run this task is, so no other task can move it.
    It changes only after the page was fetched and its text extracted.
    """

    name = PAGE_TOOL
    output = "public"
    description = (
        "Check a watched web page for changes. It only works as the check of a page watch the"
        " owner created; to read a page, use web.fetch."
    )
    tags = ("web", "read")
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = 40_000
    example: ClassVar[dict[str, object]] = {"url": "https://example.org/releases"}
    arguments = PageArguments

    def __init__(self, scheduler: Scheduler, services: Services) -> None:
        self._store = scheduler.store
        self._settings = scheduler.settings
        self._db = services.database
        self._tasks = services.tasks
        self._research = services.research
        self._artifacts = services.artifacts

    def prepare(self, args: PageArguments, context: ToolContext) -> Prepared:
        url = normalize_url(args.url)
        host = host_of(url)
        outside = not egress_for(context).allows_host(host)
        return Prepared(
            facts=Facts(
                self.name,
                "READ",
                forbidden=("HOST_NOT_ALLOWED",) if outside else (),
                needs_network=True,
                identity={"url": url},
            ),
            preview={
                "summary": "Check a watched page for changes",
                "url": url,
                "host": host,
                "effect": "READ",
            },
            timeout_ms=self.timeout_ms,
            budget={"fetched_bytes": MAX_PAGE_BYTES},
        )

    async def run(
        self, args: PageArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        url = normalize_url(args.url)
        occurrence = self._store.occurrence_of(context.task_id)
        watch = None if occurrence is None else self._store.watch(occurrence["schedule_id"])
        if occurrence is None or watch is None or watch["kind"] != "PAGE" or watch["target"] != url:
            raise ToolFailure(
                "this only runs as the check of a page watch the owner created",
                reason="NOT_A_WATCH",
            )
        schedule_id = str(occurrence["schedule_id"])
        wait = watch["not_before_utc"]
        if wait is not None and from_iso(wait) > self._db.clock():
            raise ToolFailure(f"waiting until {wait} before asking this site again", reason="WAIT")
        limit = prepared.budget["fetched_bytes"]
        if limit < MIN_PAGE_BYTES:
            raise ToolFailure("the task has used its download budget", reason="BUDGET_EXHAUSTED")
        try:
            page = await self._research.read_page(
                url,
                "",
                egress_for(context),
                task_id=context.task_id,
                action_id=context.action_id,
                max_bytes=limit,
                timeout_s=prepared.timeout_ms / 1000,
                passages=PASSAGES,
                cancel=context.cancel,
            )
            if page.get("stale"):
                # An old copy says nothing about the page today.
                raise ToolFailure("the page could not be reached", reason="NETWORK_FAILURE")
            parts = self._parts(context)
        except ToolFailure as error:
            if error.details.get("reason") != "CANCELLED":
                self._failed(occurrence, error)
            raise
        received = int(str(page.pop("received_bytes")))
        detail = self._compare(schedule_id, str(occurrence["occurrence_utc"]), parts, context)
        return ToolResult(
            "SUCCEEDED",
            {"text": _summary(detail, watch["baseline_utc"]), **detail, **page},
            usage={"fetched_bytes": received},
        )

    def _parts(self, context: ToolContext) -> list[Section]:
        """The stored text of the source this action cited, split for comparison."""
        source = self._db.one(
            "SELECT s.artifact_id FROM task_evidence t JOIN evidence e ON e.id=t.evidence_id"
            " JOIN sources s ON s.id=e.source_id WHERE t.task_id=? AND t.action_id=? LIMIT 1",
            context.task_id,
            context.action_id,
        )
        try:
            if source is None or source["artifact_id"] is None:
                raise ToolFailure("the page's text was not stored", reason="SOURCE_MISSING")
            text = self._artifacts.read(source["artifact_id"], limit=MAX_SOURCE_BYTES)
        except SuarError as error:
            if isinstance(error, ToolFailure):
                raise
            raise ToolFailure("the page's text is not readable", reason="SOURCE_MISSING") from error
        parts = sections(text.decode("utf-8", "replace"))
        if not parts:
            raise ToolFailure("the page has no text to compare", reason="NO_TEXT")
        return parts

    def _compare(
        self, schedule_id: str, occurrence_utc: str, parts: list[Section], context: ToolContext
    ) -> dict[str, object]:
        """Compare with the baseline and move it, with the finding, in one transaction.

        A crash after this point cannot lose a change: the finding is already in the history.
        """
        watch = self._store.watch(schedule_id)
        digest = content_hash(parts)
        known = watch["baseline_json"] if watch is not None else None
        previous: list[str] | None = json.loads(known) if known else None
        changed = previous is not None and watch is not None and watch["baseline_hash"] != digest
        detail: dict[str, object] = {"changed": changed}
        if previous is None:
            detail["first_check"] = True
        elif changed:
            detail |= difference(previous, parts)
        # Excerpts are page text: scrub them like any other stored observation.
        detail = {key: redact_value(value) for key, value in detail.items()}
        with self._db.tx():
            if previous is None or changed:
                hashes = [part for part, _ in parts]
                self._store.watch_baseline(schedule_id, digest, hashes, changed=changed)
            else:
                self._store.watch_checked(schedule_id)
            self._store.annotate(schedule_id, occurrence_utc, detail)
            if changed:
                self._tasks.emit(
                    "schedule.page_changed",
                    {"schedule_id": schedule_id, "occurrence_utc": occurrence_utc},
                    task_id=context.task_id,
                )
        return detail

    def _failed(self, occurrence: sqlite3.Row, error: ToolFailure) -> None:
        """Count the failure and decide when to ask again: what the site said, or back off.

        The first failure is tried again at the next check. Each one after it doubles the number
        of checks left out, counted from the occurrence so that a slow fetch changes nothing.
        """
        schedule_id = str(occurrence["schedule_id"])
        watch = self._store.watch(schedule_id)
        row = self._store.find(schedule_id)
        if watch is None or row is None:
            return
        now = self._db.clock()
        rule = rules.parse_rule(json.loads(row["recurrence_json"]))
        step = rule.seconds if isinstance(rule, Interval) else self._settings.min_page_watch_seconds
        ceiling = self._settings.max_backoff_seconds
        reason = str(error.details.get("reason", "TOOL_FAILURE"))
        left_out = 2 ** min(int(watch["failures"]), MAX_BACKOFF_DOUBLINGS) - 1
        if reason == "RATE_LIMITED":
            left_out = max(left_out, 1)
        left_out = min(left_out, ceiling // step)
        waits: list[datetime] = []
        if left_out:
            due = from_iso(occurrence["occurrence_utc"])
            waits.append(due + timedelta(seconds=step * (left_out + 1)))
        if asked := retry_after_seconds(error.details.get("retry_after"), now, ceiling):
            waits.append(now + timedelta(seconds=asked))
        self._store.watch_failed(schedule_id, reason, to_iso(max(waits)) if waits else None)


def _summary(detail: dict[str, object], baseline_utc: object) -> str:
    if detail.get("first_check"):
        return "First check: the page's current text is recorded. Later checks compare with it."
    if not detail["changed"]:
        return f"No change since {baseline_utc}."
    lines = [f"Changed since {baseline_utc}: {detail['added']} new or altered lines,"]
    lines[0] += f" {detail['removed']} gone."
    excerpts = detail.get("excerpts")
    if isinstance(excerpts, list):
        lines += [f"+ {excerpt}" for excerpt in excerpts]
    return "\n".join(lines)
