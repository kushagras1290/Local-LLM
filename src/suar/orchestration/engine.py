"""Drives tasks through their durable state machine.

Every wait (approval, question, crash) ends the attempt. A later attempt rebuilds its view from
the database, so waiting tasks hold no worker and survive restarts.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import sqlite3
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

from suar.canonical import canonical_hash, sha256_text
from suar.clock import from_iso
from suar.config import Config
from suar.errors import (
    BudgetExhausted,
    Conflict,
    NotFound,
    StaleLease,
    SuarError,
    ToolFailure,
)
from suar.inference.client import Cancelled, InferenceClient
from suar.logs import log
from suar.orchestration.conversation import history
from suar.orchestration.objective import ObjectiveSpec
from suar.orchestration.planner import (
    AskUser,
    Decision,
    Finish,
    ModelPlanner,
    PlannerView,
    PlanQuestions,
    ProgramPlanner,
    RejectedProposal,
)
from suar.orchestration.verifier import final_status, verify
from suar.paths import AppPaths
from suar.reporting.report import Reporter
from suar.research.claims import assess, check_citations, cited, remove_unknown_links
from suar.research.service import Research
from suar.resources.governor import Pressure, sample
from suar.storage.artifacts import ArtifactStore
from suar.storage.db import Database
from suar.storage.scopes import ScopeStore
from suar.storage.tasks import TERMINAL, Lease, TaskStore
from suar.tools.base import ToolContext
from suar.tools.broker import Broker, OutcomeKind, ToolCall

_logger = logging.getLogger("suar.engine")
TICK_SECONDS = 1.0
MAX_IDENTICAL_CALLS = 3
UNKNOWN_QUESTION = (
    "Step {step} ({tool}) was interrupted and may or may not have taken effect. Check what really"
    " happened, then run: suar resolve {action} performed | not-performed"
)


# Absolute paths as the owner types them, up to the next space or punctuation that ends them.
# Words with which an owner asks for something to be done, so doing it again is what they want.
_ASKS_ACTION = re.compile(
    r"(?i)\b(play|open|run|write|add|move|save|create|make|delete|remove|send|put|set|start|launch|"
    r"install|message|text|tell|draft|do|again|repeat|redo|retry|replay|once more|another)\b"
)
# "I already have it open" reports something; "open" in it is not an instruction.
_STATEMENT = re.compile(r"(?i)\balready\b|^\s*(i|i've|i'm|it|it's|that|that's|this)\b")
_ENQUIRY = re.compile(r"(?i)^\s*(what|how|why|who|which|where)\b.*\?\s*$")
_WANTS = re.compile(r"(?i)\b(want|need|would like|can you|please)\b")


def asks_for_action(text: str) -> bool:
    if _ENQUIRY.search(text) or (_STATEMENT.search(text) and not _WANTS.search(text)):
        return False
    return _ASKS_ACTION.search(text) is not None


_PATHS = re.compile(r"""(?<![\w:/])/[^\s?!,;:'"]+""")


_ACT_ON_IT = (
    "you have read the file. If its names and contents show what the owner meant, make the change"
    " now. Ask only if they do not."
)


def _calculated(actions: list[sqlite3.Row]) -> list[str]:
    """Results of sums the calculator really did; a bare number handed to it does not count."""
    found: list[str] = []
    for row in actions:
        if row["tool_name"] != "math.calculate" or row["state"] != "SUCCEEDED":
            continue
        expression = json.loads(row["args_redacted_json"])["expression"]
        result = json.loads(row["receipt_json"] or "{}").get("observation", {}).get("result")
        if result and any(sign in expression for sign in "+-*/%"):
            found.append(str(result))
    return found


class Engine:
    def __init__(
        self,
        database: Database,
        tasks: TaskStore,
        scopes: ScopeStore,
        broker: Broker,
        artifacts: ArtifactStore,
        reporter: Reporter,
        inference: InferenceClient,
        config: Config,
        paths: AppPaths,
        research: Research,
    ) -> None:
        self._db = database
        self._tasks = tasks
        self._scopes = scopes
        self._broker = broker
        self._artifacts = artifacts
        self._reporter = reporter
        self._inference = inference
        self._config = config
        self._paths = paths
        self._research = research
        self._model_planner = ModelPlanner(inference, broker.registry, tasks, config)
        self._program_planner = ProgramPlanner()
        self._running: dict[str, tuple[asyncio.Task[None], asyncio.Event]] = {}
        self._wake = asyncio.Event()
        self._closing = False
        self.pressure: Pressure = sample(paths.root)
        # (task_id, objective) -> owner-written lines for the planner. Set by features.
        self.context: list[Callable[[str, str], list[str]]] = []

    @property
    def active_count(self) -> int:
        return len(self._running)

    def wake(self) -> None:
        self._wake.set()

    # -- control -----------------------------------------------------------------------------

    def cancel(self, task_id: str, expected_version: int | None) -> sqlite3.Row:
        task = self._tasks.request_cancel(task_id, expected_version)
        if task["state"] in TERMINAL:
            return task
        if task_id in self._running:
            self._running[task_id][1].set()
        else:
            self._finalize(task_id, None, None, "Cancelled by the owner.", [])
        return self._tasks.get(task_id)

    def recover(self) -> dict[str, object]:
        """Startup reconciliation. Safe only while holding the supervisor lock."""
        charged = self._tasks.settle_orphans()
        actions = self._broker.reconcile_interrupted()
        return {
            "interrupted_tasks": len(self._tasks.fence_expired(everything=True)),
            "actions": actions,
            "charged_reservations": charged,
        }

    async def run(self) -> None:
        while not self._closing:
            self.pressure = sample(self._paths.root)
            if self._broker.dispatch_enabled:
                self._expire_overdue()
                if not self.pressure.critical:
                    self._admit()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), TICK_SECONDS)
            self._wake.clear()

    async def drain(self, deadline_s: float) -> None:
        """Stop admitting work, cancel what runs, and leave unfinished tasks for recovery."""
        self._closing = True
        self._wake.set()
        for _, cancel in self._running.values():
            cancel.set()
        running = [task for task, _ in self._running.values()]
        if running:
            _, unfinished = await asyncio.wait(running, timeout=deadline_s)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)

    async def emergency_stop(self) -> list[str]:
        """Block dispatch and cancel every live task. Completed effects are not undone."""
        self._broker.dispatch_enabled = False
        stopped = [
            str(row["id"])
            for row in self._db.all(
                "SELECT id FROM tasks WHERE state NOT IN"
                " ('SUCCEEDED','PARTIAL','FAILED','CANCELLED')"
            )
        ]
        running = [task for task, _ in self._running.values()]
        for task_id in stopped:
            self.cancel(task_id, None)
        if running:
            await asyncio.wait(running, timeout=self._config.execution.cancel_grace_seconds + 10)
        return stopped

    # -- admission ---------------------------------------------------------------------------

    def _expire_overdue(self) -> None:
        now = self._db.now()
        for row in self._db.all(
            "SELECT id FROM tasks WHERE deadline_utc<=? AND state IN"
            " ('QUEUED','WAITING_APPROVAL','WAITING_USER','INTERRUPTED')",
            now,
        ):
            if row["id"] not in self._running:
                self._finalize(
                    row["id"], None, None, "The task deadline passed.", ["Deadline exceeded."]
                )

    def _ready(self, task: sqlite3.Row) -> bool:
        if task["state"] == "WAITING_APPROVAL":
            pending = self._pending_action(task["id"])
            return pending is None or self._broker.approval_ready(pending["id"])
        if task["state"] == "WAITING_USER":
            return all(q["answer"] is not None for q in self._tasks.questions(task["id"]))
        return True

    def _admit(self) -> None:
        capacity = self._config.resources.max_concurrent_tasks
        for task in self._db.all(
            "SELECT * FROM tasks WHERE cancel_requested=0 AND state IN"
            " ('QUEUED','INTERRUPTED','WAITING_APPROVAL','WAITING_USER')"
            " ORDER BY CASE mode WHEN 'deep_research' THEN 1 ELSE 0 END, created_utc, rowid"
        ):
            if len(self._running) >= capacity:
                return
            task_id = task["id"]
            if task_id in self._running or not self._ready(task):
                continue
            if task["mode"] == "deep_research" and capacity > 1:
                # Keep one slot free for interactive work.
                research = sum(
                    self._tasks.get(running)["mode"] == "deep_research" for running in self._running
                )
                if research >= capacity - 1:
                    continue
            if task["state"] == "INTERRUPTED":
                # No attempt is running, so an action still in flight lost its receipt to a fence.
                self._broker.reconcile_interrupted(task_id)
                if self._ask_about_unknown(task_id, None):
                    continue
            lease = self._tasks.claim(task_id, task["version"], "supervisor")
            if lease is None:
                continue
            cancel = asyncio.Event()
            job = asyncio.create_task(self._attempt(lease, cancel), name=f"task:{task_id}")
            self._running[task_id] = (job, cancel)
            job.add_done_callback(partial(self._finished, task_id))

    def _finished(self, task_id: str, _: asyncio.Task[None]) -> None:
        self._running.pop(task_id, None)
        self._wake.set()

    # -- one attempt -------------------------------------------------------------------------

    async def _attempt(self, lease: Lease, cancel: asyncio.Event) -> None:
        renewer = asyncio.create_task(self._renew(lease))
        try:
            await self._drive(lease, cancel)
        except Cancelled:
            if not self._closing:
                self._finalize(lease.task_id, lease, None, "Cancelled by the owner.", [])
        except StaleLease:
            log(_logger, logging.WARNING, "attempt.fenced", task_id=lease.task_id)
        except SuarError as error:
            summary = f"Stopped: {error.message}."
            self._finalize(lease.task_id, lease, None, summary, [error.message])
        except Exception as error:
            _logger.exception("attempt crashed", extra={"fields": {"task_id": lease.task_id}})
            summary = "Stopped by an internal error."
            self._finalize(lease.task_id, lease, None, summary, [type(error).__name__])
        finally:
            renewer.cancel()

    async def _renew(self, lease: Lease) -> None:
        interval = self._config.execution.lease_renew_seconds
        wall, monotonic = time.time(), time.monotonic()
        while self._tasks.renew(lease):
            await asyncio.sleep(interval)
            now_wall, now_monotonic = time.time(), time.monotonic()
            drift = (now_wall - wall) - (now_monotonic - monotonic)
            if abs(drift) > interval:
                self._tasks.emit(
                    "system.clock_jump", {"seconds": int(drift)}, task_id=lease.task_id
                )
            wall, monotonic = now_wall, now_monotonic

    def _pending_action(self, task_id: str) -> sqlite3.Row | None:
        return next(
            (row for row in self._broker.actions(task_id) if row["state"] == "PROPOSED"), None
        )

    def _view(self, task_id: str) -> PlannerView:
        task = self._tasks.get(task_id)
        spec = ObjectiveSpec.model_validate_json(task["objective_json"])
        return PlannerView(
            task_id=task_id,
            mode=task["mode"],
            spec=spec,
            context=tuple(
                line for provide in self.context for line in provide(task_id, spec.original_text)
            ),
            scope=self._scopes.require_active(task["scope_id"]),
            actions=self._broker.actions(task_id),
            notes=self._tasks.notes(task_id),
            questions=self._tasks.questions(task_id),
            today=self._db.now()[:10],
            evidence=self._research.evidence(task_id),
            subquestions=tuple(self._research.questions(task_id)),
            searches_left=self._tasks.remaining(task_id, "searches"),
            history=history(self._tasks, task_id),
        )

    def _wait(self, lease: Lease, target: str) -> None:
        state = self._tasks.get(lease.task_id)["state"]
        self._tasks.transition(lease.task_id, state, target, {}, lease=lease, end_attempt=True)

    async def _drive(self, lease: Lease, cancel: asyncio.Event) -> None:
        task_id = lease.task_id
        if self._tasks.get(task_id)["state"] == "PLANNING":
            self._tasks.transition(task_id, "PLANNING", "RUNNING", {}, lease=lease)
        pending = self._pending_action(task_id)
        if pending is not None:
            outcome = await self._broker.resume(lease, pending, cancel)
            if outcome.kind is OutcomeKind.WAITING_APPROVAL:
                return self._wait(lease, "WAITING_APPROVAL")
        while True:
            if cancel.is_set():
                raise Cancelled
            if from_iso(self._tasks.get(task_id)["deadline_utc"]) <= self._db.clock():
                raise BudgetExhausted("the task deadline has passed", kind="deadline")
            if self._ask_about_unknown(task_id, lease):
                return None
            view = self._view(task_id)
            planner = self._program_planner if view.spec.program else self._model_planner
            try:
                decision = await planner.next(view, cancel)
                self._reject_early_question(view, decision)
                self._reject_repeats(view, decision)
                if isinstance(decision, ToolCall):
                    step = len(view.actions) + 1
                    outcome = await self._broker.submit(
                        lease, view.scope.scope_id, step, decision, cancel
                    )
                    if outcome.kind is OutcomeKind.WAITING_APPROVAL:
                        return self._wait(lease, "WAITING_APPROVAL")
                    continue
            except ToolFailure as error:
                if view.spec.program:
                    raise
                self._rejected(task_id, error)
                continue
            if isinstance(decision, PlanQuestions):
                self._research.set_questions(task_id, decision.questions)
                self._tasks.emit(
                    "research.planned", {"questions": len(decision.questions)}, task_id=task_id
                )
                continue
            if isinstance(decision, AskUser):
                with self._db.tx():
                    self._tasks.ask(task_id, decision.question)
                    self._wait(lease, "WAITING_USER")
                return None
            if self._finish(lease, view, decision):
                return None

    def _ask_about_unknown(self, task_id: str, lease: Lease | None) -> bool:
        unknown = next(
            (row for row in self._broker.actions(task_id) if row["state"] == "UNKNOWN"), None
        )
        if unknown is None:
            return False
        with self._db.tx():
            self._tasks.ask(
                task_id,
                UNKNOWN_QUESTION.format(
                    step=unknown["step"], tool=unknown["tool_name"], action=unknown["id"]
                ),
            )
            if lease is None:
                self._tasks.transition(task_id, "INTERRUPTED", "WAITING_USER", {})
            else:
                self._wait(lease, "WAITING_USER")
        return True

    def _reject_early_question(self, view: PlannerView, decision: Decision) -> None:
        """A file the owner named is read before the owner is asked about it.

        A question straight after reading is also sent back, once: the small model tends to ask
        what the file already shows. Asking again is accepted.
        """
        if not isinstance(decision, AskUser) or view.spec.program:
            return
        named = self._named_file(view)
        if named is None:
            return
        if not view.actions:
            raise RejectedProposal(f"read {named} before asking the owner about it")
        only_read = all(row["tool_name"] == "files.read" for row in view.actions)
        if only_read and not any(_ACT_ON_IT in note["content"] for note in view.notes):
            raise RejectedProposal(_ACT_ON_IT)

    def _named_file(self, view: PlannerView) -> Path | None:
        for name in _PATHS.findall(view.spec.original_text):
            path = Path(name.rstrip("."))
            if path.is_file() and any(
                path.resolve().is_relative_to(root) for root in view.scope.roots
            ):
                return path
        return None

    def _reject_repeats(self, view: PlannerView, decision: Decision) -> None:
        if not isinstance(decision, ToolCall) or view.spec.program:
            return
        if view.chat and self._repeats_last_turn(view, decision):
            raise RejectedProposal(
                f"you already did this {decision.tool} call for the previous message, and the"
                " owner has not asked for it again. Answer what they said now"
            )
        try:
            digest = canonical_hash(decision.args)
        except SuarError as error:
            raise RejectedProposal("arguments may not contain decimals") from error
        repeats = 0
        for row in reversed(view.actions):
            if row["tool_name"] != decision.tool or row["args_hash"] != digest:
                break
            repeats += 1
        if repeats >= MAX_IDENTICAL_CALLS - 1:
            raise RejectedProposal(
                f"this exact {decision.tool} call already ran {repeats} times with the results"
                " shown; use them or do something different"
            )

    def _repeats_last_turn(self, view: PlannerView, decision: ToolCall) -> bool:
        if asks_for_action(view.spec.original_text):
            return False
        previous = self._tasks.follows(view.task_id)
        if previous is None:
            return False
        wanted = json.dumps(decision.args, sort_keys=True, default=str).casefold()
        return any(
            row["tool_name"] == decision.tool
            and row["effect"] != "READ"
            and row["state"] in ("SUCCEEDED", "CANCELLED")  # Declined counts too.
            and json.dumps(
                json.loads(row["args_redacted_json"]), sort_keys=True, default=str
            ).casefold()
            == wanted
            for row in self._broker.actions(previous)
        )

    def _rejected(self, task_id: str, error: ToolFailure) -> None:
        """Spend repair budget; an exhausted budget ends the task via BudgetExhausted."""
        self._tasks.settle(self._tasks.reserve(task_id, "repair_cycles", 1), 1)
        self._tasks.note(task_id, "REJECTED", error.message)
        self._tasks.emit("proposal.rejected", {"reason": error.message}, task_id=task_id)

    # -- completion --------------------------------------------------------------------------

    def _checks(self, view: PlannerView, finish: Finish | None) -> list[dict[str, object]]:
        context = ToolContext(
            view.task_id,
            "verify",
            view.scope,
            self._config,
            self._paths,
            self._artifacts,
            asyncio.Event(),
        )
        checks = verify(
            view.spec,
            self._broker.actions(view.task_id),
            finish.evidence if finish else None,
            context,
            finish.summary if finish else "",
        )
        actions = self._broker.actions(view.task_id)
        searched = any(str(action["tool_name"]).startswith("web.") for action in actions)
        if finish and not view.spec.program and (view.evidence or view.subquestions or searched):
            checks.append(
                check_citations(
                    finish.summary,
                    finish.conflicts,
                    finish.unresolved,
                    view.evidence,
                    list(view.subquestions),
                    _calculated(actions),
                )
            )
        return checks

    def _finish(self, lease: Lease, view: PlannerView, finish: Finish) -> bool:
        """Verify a proposed finish. False sends a model task back with the failures."""
        checks = self._checks(view, finish)
        failed = [check for check in checks if check["status"] != "PASS"]
        if failed and not view.spec.program:
            reasons = "; ".join(f"{c['id']}: {c.get('reason', c['status'])}" for c in failed)
            try:
                self._rejected(view.task_id, ToolFailure(f"finish was not accepted: {reasons}"))
                return False
            except BudgetExhausted:
                pass
        self._finalize(view.task_id, lease, finish, finish.summary, [], checks=checks)
        return True

    def _record_claims(self, task_id: str, finish: Finish, limitations: list[str]) -> list[str]:
        """Store each claim with what it rests on. Unsupported ones are named in the report."""
        evidence = self._research.evidence(task_id)
        questions = self._research.questions(task_id)
        if not evidence and not questions:
            return limitations
        claims = assess(finish.summary, evidence, _calculated(self._broker.actions(task_id)))
        self._research.record_claims(
            task_id,
            [(c.text, "UNSUPPORTED" if c.problem else "SUPPORTED", list(c.numbers)) for c in claims]
            + [(text, "CONFLICTED", list(cited(text))) for text in finish.conflicts],
        )
        return [
            *limitations,
            *(f'Unsupported: "{c.text}" {c.problem}.' for c in claims if c.problem),
            *(
                f"Not answered from sources: {questions[n - 1]}"
                for n in finish.unresolved
                if 0 < n <= len(questions)
            ),
        ]

    def _finalize(
        self,
        task_id: str,
        lease: Lease | None,
        finish: Finish | None,
        summary: str,
        limitations: list[str],
        *,
        checks: list[dict[str, object]] | None = None,
    ) -> None:
        with self._db.tx() as connection:
            task = self._tasks.get(task_id)
            if task["state"] in TERMINAL:
                return
            pending = self._pending_action(task_id)
            if pending is not None:
                self._broker.withdraw(task_id, pending["id"])
            if checks is None:
                try:
                    checks = self._checks(self._view(task_id), finish)
                except (SuarError, NotFound) as error:
                    checks = [{"id": "scope", "status": "NOT_RUN", "reason": error.message}]
            actions = self._broker.actions(task_id)
            cancelled = bool(task["cancel_requested"])
            status = final_status(checks, actions, cancelled=cancelled)
            if finish is None and status == "SUCCEEDED":
                # Stopped before the planner finished; passing checks alone is not completion.
                status = "PARTIAL"
            state = task["state"]
            if state == "RUNNING" and finish is not None and not cancelled:
                self._tasks.transition(task_id, "RUNNING", "VERIFYING", {}, lease=lease)
                state = "VERIFYING"
            if state == "QUEUED" and status == "PARTIAL":
                status = "FAILED"
            if finish is not None:
                limitations = self._record_claims(task_id, finish, limitations)
                summary = remove_unknown_links(summary, self._research.evidence(task_id))
            report = self._reporter.build(task_id, status, checks, summary, limitations)
            encoded = json.dumps(report, ensure_ascii=False)
            connection.execute(
                "INSERT INTO reports(task_id,report_json,report_sha256,created_utc)"
                " VALUES(?,?,?,?)",
                (task_id, encoded, sha256_text(encoded), self._db.now()),
            )
            try:
                self._tasks.transition(
                    task_id,
                    state,
                    status,
                    {"report": True},
                    lease=lease,
                    end_attempt=lease is not None,
                )
            except Conflict:
                log(_logger, logging.ERROR, "finalize.conflict", task_id=task_id, state=state)
                raise
