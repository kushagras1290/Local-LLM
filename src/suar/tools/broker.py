"""The only path from a proposed action to an effect (B11, B13).

Order of operations: validate -> resolve targets -> policy -> (approval) -> journal intent, spend
budget and consume the approval in one transaction -> mark dispatched -> run -> persist receipt.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any

from suar.adapters.files import reconcile_files
from suar.canonical import CANONICAL_VERSION, canonical_hash
from suar.clock import after, from_iso
from suar.config import Config
from suar.errors import BudgetExhausted, Conflict, Forbidden, NotFound, StaleLease, ToolFailure
from suar.logs import log
from suar.paths import AppPaths
from suar.policy.scope import Scope
from suar.policy.service import INFLUENCED, PolicyDecision, Verdict, evaluate
from suar.redaction import contains_secret, redact_value
from suar.storage.artifacts import ArtifactStore
from suar.storage.db import Database
from suar.storage.scopes import ScopeStore
from suar.storage.tasks import Lease, Reservation, TaskStore, new_id
from suar.tools.base import Prepared, ToolContext, ToolResult
from suar.tools.registry import AnyTool, Registry

_logger = logging.getLogger("suar.broker")
AMBIGUOUS_EFFECTS = frozenset({"EXTERNAL", "IRREVERSIBLE", "UNKNOWN"})


# What "Always allow" may cover. Anything else asks every time: commands, deletion, secrets,
# leaving the folder or the sandbox, and sending data out.
ALWAYS_TOOLS = frozenset(
    {"files.write", "files.patch", "files.move", "desktop.open", "music.play", "apps.open"}
    | {"whatsapp.draft"}
)
ALWAYS_REASONS = frozenset({INFLUENCED, "EFFECT_REVERSIBLE", "OPENS_YOUR_BROWSER"})
OWNER_ALWAYS = "OWNER_ALWAYS_ALLOWED"


def may_always(tool: str, reasons: tuple[str, ...]) -> bool:
    # An address opened in an app can carry data out, and it differs every time.
    if tool == "apps.open" and "OPENS_YOUR_BROWSER" in reasons:
        return False
    return tool in ALWAYS_TOOLS and set(reasons) <= ALWAYS_REASONS


class OutcomeKind(StrEnum):
    RECEIPT = "RECEIPT"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    REFUSED = "REFUSED"


@dataclass(frozen=True, slots=True)
class Outcome:
    kind: OutcomeKind
    action_id: str


# Running out of these ends one step, not the task: the model can finish with what it has.
SOFT_BUDGETS = frozenset({"searches", "fetched_bytes"})


@dataclass(frozen=True, slots=True)
class ToolCall:
    tool: str
    args: dict[str, object]
    version: str | None = None


@dataclass(frozen=True, slots=True)
class _Resolved:
    tool: AnyTool
    args: Any
    prepared: Prepared
    context: ToolContext
    decision: PolicyDecision
    action_hash: str


# Stands in for a proposer whose record is gone; unknown tools count as private output.
PURGED_PROPOSER = "purged proposer"
OWNER = "owner"


class Broker:
    def __init__(
        self,
        database: Database,
        tasks: TaskStore,
        scopes: ScopeStore,
        artifacts: ArtifactStore,
        registry: Registry,
        config: Config,
        paths: AppPaths,
    ) -> None:
        self._db = database
        self._tasks = tasks
        self._scopes = scopes
        self._artifacts = artifacts
        self.registry = registry
        self._config = config
        self._paths = paths
        self.dispatch_enabled = True

    # -- resolution and policy ---------------------------------------------------------------

    def _resolve(
        self, task_id: str, action_id: str, scope: Scope, call: ToolCall, cancel: asyncio.Event
    ) -> _Resolved:
        tool = self.registry.resolve(call.tool, call.version)
        args = tool.parse(call.args)
        if contains_secret(call.args):
            raise ToolFailure("arguments contain a credential", reason="SECRET_IN_ARGUMENTS")
        context = ToolContext(
            task_id, action_id, scope, self._config, self._paths, self._artifacts, cancel
        )
        try:
            prepared = tool.prepare(args, context)
        except OSError as error:
            raise ToolFailure(f"cannot resolve target: {error.strerror}") from error
        digest = canonical_hash(
            {
                "canonical_version": CANONICAL_VERSION,
                "tool": tool.name,
                "version": tool.version,
                "manifest": tool.manifest_hash(),
                "args": call.args,
                "effect": prepared.facts.effect,
                "identity": prepared.facts.identity,
                # What policy saw. A symlink swapped in after the preview changes these, not args.
                "confirm": list(prepared.facts.confirm),
                "outside_roots": list(prepared.facts.outside_roots),
                "needs_network": prepared.facts.needs_network,
            }
        )
        seen = self._tools_seen(task_id, action_id)
        decision = evaluate(
            prepared.facts,
            scope,
            network_enabled=self._config.network.enabled,
            influenced=bool(seen),
            holds_private=any(self._output(name) == "private" for name in seen),
        )
        return _Resolved(tool, args, prepared, context, decision, digest)

    def _tools_seen(self, task_id: str, action_id: str) -> set[str]:
        """Tools whose output a model has seen while choosing this step.

        A scheduled task also carries what its proposer had seen: a model that wrote the
        objective after reading something wrote it under that influence. A chat turn carries what
        the turns before it saw, because their replies are shown to the model again.
        """
        seen: set[str] = set()
        visited: set[str] = set()
        waiting = [task_id]
        while waiting:
            current = waiting.pop()
            if current in visited:
                continue
            visited.add(current)
            try:
                task = self._tasks.get(current)
            except NotFound:
                seen.add(PURGED_PROPOSER)
                continue
            if not json.loads(task["objective_json"]).get("program"):
                seen |= {
                    str(row["tool_name"])
                    for row in self.actions(current)
                    if row["id"] != action_id
                    and self._output(str(row["tool_name"])) != "trusted"
                    and row["state"] not in ("PROPOSED", "CANCELLED")
                }
            previous = self._tasks.follows(current)
            if previous is not None:
                waiting.append(previous)
            proposer = self._db.one(
                "SELECT d.created_by FROM tasks t"
                " JOIN schedule_run_details r ON r.client_key=t.client_key"
                " JOIN schedule_details d ON d.schedule_id=r.schedule_id WHERE t.id=?",
                current,
            )
            if proposer is not None and proposer["created_by"] != OWNER:
                waiting.append(str(proposer["created_by"]))
        return seen

    def _output(self, name: str) -> str:
        """A tool that has since been removed is treated as having returned private data."""
        try:
            return self.registry.resolve(name).output
        except ToolFailure:
            return "private"

    # -- proposal ----------------------------------------------------------------------------

    async def submit(
        self, lease: Lease, scope_id: str, step: int, call: ToolCall, cancel: asyncio.Event
    ) -> Outcome:
        """Propose one action. Raises ToolFailure when it is invalid and nothing was recorded."""
        scope = self._scopes.require_active(scope_id)
        action_id = new_id("a")
        resolved = self._resolve(lease.task_id, action_id, scope, call, cancel)
        resolved = self._apply_standing_allow(scope_id, resolved)
        with self._db.tx() as connection:
            self._tasks.require_lease(lease)
            connection.execute(
                "INSERT INTO actions(id,attempt_id,scope_id,tool_name,tool_version,args_hash,"
                "args_redacted_json,idempotency_key,effect,state)"
                " VALUES(?,?,?,?,?,?,?,?,?,'PROPOSED')",
                (
                    action_id,
                    lease.attempt_id,
                    scope_id,
                    resolved.tool.name,
                    resolved.tool.version,
                    canonical_hash(call.args),
                    json.dumps(call.args, ensure_ascii=False, sort_keys=True),
                    f"{lease.task_id}:{step}",
                    resolved.prepared.facts.effect,
                ),
            )
            connection.execute(
                "INSERT INTO action_details(action_id,task_id,step,manifest_hash,action_hash,"
                "reconcile_json) VALUES(?,?,?,?,?,?)",
                (
                    action_id,
                    lease.task_id,
                    step,
                    resolved.tool.manifest_hash(),
                    resolved.action_hash,
                    json.dumps(resolved.prepared.reconcile)
                    if resolved.prepared.reconcile
                    else None,
                ),
            )
            self._tasks.emit(
                "policy.decision",
                {
                    "tool": resolved.tool.name,
                    "verdict": resolved.decision.verdict,
                    "reasons": list(resolved.decision.reasons),
                },
                task_id=lease.task_id,
                action_id=action_id,
            )
            if resolved.decision.verdict is Verdict.DENY:
                self._refuse(lease.task_id, action_id, "POLICY_DENIED", resolved.decision.reasons)
                return Outcome(OutcomeKind.REFUSED, action_id)
            if resolved.decision.verdict is Verdict.CONFIRM:
                self._request_approval(lease.task_id, action_id, scope, resolved)
                return Outcome(OutcomeKind.WAITING_APPROVAL, action_id)
        return await self._dispatch(lease, action_id, scope, resolved, None)

    def _refuse(
        self, task_id: str, action_id: str, error_class: str, reasons: tuple[str, ...]
    ) -> None:
        receipt = {"status": "CANCELLED", "error_class": error_class, "reasons": list(reasons)}
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE actions SET state='CANCELLED',completed_utc=?,receipt_json=?"
                " WHERE id=? AND state='PROPOSED'",
                (self._db.now(), json.dumps(receipt), action_id),
            )
            self._tasks.emit("action.refused", receipt, task_id=task_id, action_id=action_id)

    def _apply_standing_allow(self, scope_id: str, resolved: _Resolved) -> _Resolved:
        decision = resolved.decision
        if decision.verdict is not Verdict.CONFIRM or not may_always(
            resolved.tool.name, decision.reasons
        ):
            return resolved
        rule = self._db.one(
            "SELECT 1 FROM standing_allows WHERE scope_id=? AND tool_name=?",
            scope_id,
            resolved.tool.name,
        )
        if rule is None:
            return resolved
        allowed = PolicyDecision(Verdict.ALLOW, (*decision.reasons, OWNER_ALWAYS))
        return replace(resolved, decision=allowed)

    def standing_allows(self) -> list[dict[str, object]]:
        rows = self._db.all("SELECT * FROM standing_allows ORDER BY scope_id, tool_name")
        return [dict(row) for row in rows]

    def forget_standing_allow(self, scope_id: str, tool: str) -> bool:
        with self._db.tx() as connection:
            removed = connection.execute(
                "DELETE FROM standing_allows WHERE scope_id=? AND tool_name=?", (scope_id, tool)
            ).rowcount
        return removed > 0

    # -- approvals ---------------------------------------------------------------------------

    def _request_approval(
        self, task_id: str, action_id: str, scope: Scope, resolved: _Resolved
    ) -> None:
        approval_id = new_id("ap")
        preview = {
            **resolved.prepared.preview,
            "tool": resolved.tool.name,
            "reasons": list(resolved.decision.reasons),
        }
        if may_always(resolved.tool.name, resolved.decision.reasons):
            preview["always"] = True
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO approvals(id,task_id,action_hash,scope_hash,nonce,expires_utc,"
                "decision) VALUES(?,?,?,?,?,?,'PENDING')",
                (
                    approval_id,
                    task_id,
                    resolved.action_hash,
                    scope.hash(),
                    secrets.token_urlsafe(24),
                    after(self._db.clock(), self._config.execution.approval_ttl_seconds),
                ),
            )
            connection.execute(
                "INSERT INTO approval_details(approval_id,action_id,preview_json,preview_hash,"
                "canonical_version) VALUES(?,?,?,?,?)",
                (
                    approval_id,
                    action_id,
                    json.dumps(redact_value(preview), ensure_ascii=False),
                    canonical_hash(preview),
                    CANONICAL_VERSION,
                ),
            )
            self._tasks.emit(
                "approval.requested",
                {"approval_id": approval_id, "tool": resolved.tool.name},
                task_id=task_id,
                action_id=action_id,
            )

    def approvals(self, *, pending_only: bool) -> list[dict[str, object]]:
        rows = self._db.all(
            "SELECT a.*,d.action_id,d.preview_json FROM approvals a"
            " JOIN approval_details d ON d.approval_id=a.id ORDER BY a.rowid"
        )
        now = self._db.clock()
        found: list[dict[str, object]] = []
        for row in rows:
            live = (
                row["decision"] == "PENDING"
                and row["consumed_utc"] is None
                and from_iso(row["expires_utc"]) > now
            )
            if pending_only and not live:
                continue
            entry: dict[str, object] = {
                "approval_id": row["id"],
                "task_id": row["task_id"],
                "action_id": row["action_id"],
                "action_hash": row["action_hash"],
                "decision": row["decision"],
                "expires_utc": row["expires_utc"],
                "preview": json.loads(row["preview_json"]),
            }
            if live:
                entry["nonce"] = row["nonce"]
            found.append(entry)
        return found

    def respond(
        self,
        approval_id: str,
        decision: str,
        nonce: str,
        action_hash: str,
        *,
        always: bool = False,
    ) -> str:
        """Record the owner's decision once. A repeated identical click is harmless."""
        with self._db.tx() as connection:
            row = self._db.one(
                "SELECT a.*,d.action_id,d.preview_json,c.scope_id,c.tool_name FROM approvals a"
                " JOIN approval_details d ON d.approval_id=a.id"
                " JOIN actions c ON c.id=d.action_id WHERE a.id=?",
                approval_id,
            )
            if row is None:
                raise NotFound(f"no approval {approval_id!r}")
            if not secrets.compare_digest(
                row["nonce"].encode(), nonce.encode("utf-8", "replace")
            ) or not secrets.compare_digest(
                row["action_hash"].encode(), action_hash.encode("utf-8", "replace")
            ):
                raise Forbidden("approval does not match this action")
            if row["decision"] != "PENDING":
                if row["decision"] == decision:
                    return str(row["task_id"])
                raise Conflict(f"approval was already decided: {row['decision']}")
            if row["consumed_utc"] is not None or from_iso(row["expires_utc"]) <= self._db.clock():
                raise Conflict("approval has expired")
            connection.execute(
                "UPDATE approvals SET decision=?,decided_utc=? WHERE id=? AND decision='PENDING'",
                (decision, self._db.now(), approval_id),
            )
            if always:
                if decision != "ALLOW" or not json.loads(row["preview_json"]).get("always"):
                    raise Forbidden("this action cannot be always allowed")
                connection.execute(
                    "INSERT OR IGNORE INTO standing_allows(scope_id,tool_name,created_utc)"
                    " VALUES(?,?,?)",
                    (row["scope_id"], row["tool_name"], self._db.now()),
                )
            self._tasks.emit(
                "approval.decided",
                {"approval_id": approval_id, "decision": decision},
                task_id=row["task_id"],
                action_id=row["action_id"],
            )
        return str(row["task_id"])

    def latest_approval(self, action_id: str) -> sqlite3.Row | None:
        return self._db.one(
            "SELECT a.* FROM approvals a JOIN approval_details d ON d.approval_id=a.id"
            " WHERE d.action_id=? ORDER BY a.rowid DESC LIMIT 1",
            action_id,
        )

    def approval_ready(self, action_id: str) -> bool:
        """True when a waiting task has something to do: a decision, or an expiry to handle."""
        row = self.latest_approval(action_id)
        return (
            row is None
            or row["decision"] != "PENDING"
            or from_iso(row["expires_utc"]) <= self._db.clock()
        )

    async def resume(self, lease: Lease, action: sqlite3.Row, cancel: asyncio.Event) -> Outcome:
        """Continue a PROPOSED action after its approval was decided or expired."""
        action_id, task_id = str(action["id"]), lease.task_id
        approval = self.latest_approval(action_id)
        if approval is None:
            # Crashed between proposal and dispatch, so it certainly never ran.
            self._refuse(task_id, action_id, "INTERRUPTED_BEFORE_DISPATCH", ())
            return Outcome(OutcomeKind.REFUSED, action_id)
        if approval["decision"] == "DENY":
            self._refuse(task_id, action_id, "OWNER_DENIED", ())
            return Outcome(OutcomeKind.REFUSED, action_id)
        if from_iso(approval["expires_utc"]) <= self._db.clock():
            self._refuse(task_id, action_id, "APPROVAL_EXPIRED", ())
            return Outcome(OutcomeKind.REFUSED, action_id)
        if approval["decision"] != "ALLOW":
            return Outcome(OutcomeKind.WAITING_APPROVAL, action_id)
        try:
            scope = self._scopes.require_active(action["scope_id"])
            call = ToolCall(
                action["tool_name"],
                json.loads(action["args_redacted_json"]),
                action["tool_version"],
            )
            resolved = self._resolve(task_id, action_id, scope, call, cancel)
        except (ToolFailure, Forbidden) as error:
            self._refuse(task_id, action_id, "TARGET_CHANGED", (error.message,))
            return Outcome(OutcomeKind.REFUSED, action_id)
        if resolved.decision.verdict is Verdict.DENY:
            self._refuse(task_id, action_id, "POLICY_DENIED", resolved.decision.reasons)
            return Outcome(OutcomeKind.REFUSED, action_id)
        if (
            resolved.action_hash != approval["action_hash"]
            or scope.hash() != approval["scope_hash"]
        ):
            # What the owner saw is no longer what would run: burn the grant and ask again.
            with self._db.tx() as connection:
                connection.execute(
                    "UPDATE approvals SET consumed_utc=? WHERE id=?",
                    (self._db.now(), approval["id"]),
                )
                connection.execute(
                    "UPDATE action_details SET action_hash=?,reconcile_json=? WHERE action_id=?",
                    (
                        resolved.action_hash,
                        json.dumps(resolved.prepared.reconcile)
                        if resolved.prepared.reconcile
                        else None,
                        action_id,
                    ),
                )
                self._tasks.emit(
                    "approval.invalidated",
                    {"approval_id": approval["id"]},
                    task_id=task_id,
                    action_id=action_id,
                )
                self._request_approval(task_id, action_id, scope, resolved)
            return Outcome(OutcomeKind.WAITING_APPROVAL, action_id)
        return await self._dispatch(lease, action_id, scope, resolved, str(approval["id"]))

    # -- dispatch ----------------------------------------------------------------------------

    async def _dispatch(
        self,
        lease: Lease,
        action_id: str,
        scope: Scope,
        resolved: _Resolved,
        approval_id: str | None,
    ) -> Outcome:
        try:
            reservations, timeout_ms = self._commit_intent(
                lease, action_id, scope, resolved, approval_id
            )
        except (BudgetExhausted, Conflict, Forbidden) as error:
            if not isinstance(error, StaleLease):
                self._refuse(lease.task_id, action_id, str(error.code), (error.message,))
            if error.details.get("kind") in SOFT_BUDGETS:
                return Outcome(OutcomeKind.REFUSED, action_id)
            raise
        with self._db.tx() as connection:
            # Committed before the spawn: a crash from here on is treated as "may have run".
            connection.execute("UPDATE actions SET state='DISPATCHED' WHERE id=?", (action_id,))
            self._tasks.emit(
                "action.started",
                {"tool": resolved.tool.name},
                task_id=lease.task_id,
                action_id=action_id,
            )
        loop = asyncio.get_running_loop()
        started = loop.time()
        context = ToolContext(
            lease.task_id,
            action_id,
            scope,
            self._config,
            self._paths,
            self._artifacts,
            resolved.context.cancel,
            # Consent to an influenced step does not lift the confinement it would have had anyway.
            approved=approval_id is not None and resolved.decision.reasons != (INFLUENCED,),
        )
        prepared = Prepared(
            resolved.prepared.facts,
            resolved.prepared.preview,
            timeout_ms,
            resolved.prepared.reconcile,
            resolved.prepared.state,
            {item.kind: item.units for item in reservations if item.kind in SOFT_BUDGETS},
        )
        result = await self._execute(resolved, prepared, context)
        elapsed = int((loop.time() - started) * 1000)
        self._persist(lease, action_id, result, reservations, elapsed)
        return Outcome(OutcomeKind.RECEIPT, action_id)

    def _commit_intent(
        self,
        lease: Lease,
        action_id: str,
        scope: Scope,
        resolved: _Resolved,
        approval_id: str | None,
    ) -> tuple[list[Reservation], int]:
        with self._db.tx() as connection:
            if not self.dispatch_enabled:
                raise Forbidden("dispatch is stopped", reason="DISPATCH_STOPPED")
            self._tasks.require_lease(lease, unexpired=True)
            task = self._tasks.get(lease.task_id)
            if task["cancel_requested"] or task["state"] != "RUNNING":
                raise Conflict("task may no longer dispatch actions")
            if from_iso(task["deadline_utc"]) <= self._db.clock():
                raise BudgetExhausted("the task deadline has passed", kind="deadline")
            self._scopes.require_active(scope.scope_id)
            timeout = min(
                resolved.prepared.timeout_ms, self._tasks.remaining(lease.task_id, "time_ms")
            )
            if timeout <= 0:
                raise BudgetExhausted("time_ms budget exhausted", kind="time_ms")
            reservations = [
                self._tasks.reserve(lease.task_id, "tool_calls", 1),
                self._tasks.reserve(lease.task_id, "time_ms", timeout),
            ]
            for kind, wanted in resolved.prepared.budget.items():
                left = max(1, self._tasks.remaining(lease.task_id, kind))
                reservations.append(self._tasks.reserve(lease.task_id, kind, min(wanted, left)))
            connection.executemany(
                "INSERT INTO reservation_actions(reservation_id,action_id) VALUES(?,?)",
                [(item.id, action_id) for item in reservations],
            )
            if approval_id is not None:
                consumed = connection.execute(
                    "UPDATE approvals SET consumed_utc=? WHERE id=? AND task_id=?"
                    " AND decision='ALLOW' AND consumed_utc IS NULL AND expires_utc>?"
                    " AND action_hash=? AND scope_hash=?",
                    (
                        self._db.now(),
                        approval_id,
                        lease.task_id,
                        self._db.now(),
                        resolved.action_hash,
                        scope.hash(),
                    ),
                ).rowcount
                if consumed != 1:
                    raise Conflict("approval is not valid for this action")
            elif resolved.decision.verdict is not Verdict.ALLOW:
                raise Forbidden("action needs an approval")
            changed = connection.execute(
                "UPDATE actions SET state='INTENT',intent_utc=?,approval_id=?,attempt_id=?"
                " WHERE id=? AND state='PROPOSED'",
                (self._db.now(), approval_id, lease.attempt_id, action_id),
            ).rowcount
            if changed != 1:
                raise Conflict("action was already dispatched")
            self._tasks.emit("action.intent", {}, task_id=lease.task_id, action_id=action_id)
        return reservations, timeout

    async def _execute(
        self, resolved: _Resolved, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        effect = prepared.facts.effect
        try:
            result: ToolResult = await resolved.tool.run(resolved.args, prepared, context)
        except ToolFailure as error:
            return ToolResult(
                "FAILED",
                {"error": error.message, **error.details},
                error_class=str(error.details.get("reason", "TOOL_FAILURE")),
            )
        except Exception as error:
            log(
                _logger,
                logging.ERROR,
                "tool.crashed",
                action_id=context.action_id,
                error=type(error).__name__,
            )
            observation: dict[str, object] = {"error": f"tool error: {type(error).__name__}"}
            if prepared.reconcile is not None:
                state = reconcile_files(prepared.reconcile)
            else:
                state = "FAILED" if effect == "READ" else "UNKNOWN"
            if state == "SUCCEEDED":
                return ToolResult("SUCCEEDED", observation, error_class="TOOL_CRASHED")
            if state == "FAILED":
                return ToolResult("FAILED", observation, error_class="TOOL_CRASHED")
            return ToolResult("UNKNOWN", observation, error_class="TOOL_CRASHED")
        if result.error_class in ("TIMEOUT", "CANCELLED") and effect in AMBIGUOUS_EFFECTS:
            # Killing a push, send or delete does not tell us whether it took effect.
            return ToolResult(
                "UNKNOWN",
                result.observation,
                result.artifacts,
                result.error_class,
                result.exit_code,
            )
        return result

    def _persist(
        self,
        lease: Lease,
        action_id: str,
        result: ToolResult,
        reservations: list[Reservation],
        elapsed_ms: int,
    ) -> None:
        failed_early = result.status == "FAILED" and result.error_class != "TOO_LARGE"
        for item in reservations:
            fallback = 0 if failed_early and item.kind == "fetched_bytes" else item.units
            spent = {"tool_calls": 1, "time_ms": elapsed_ms, **result.usage}
            self._tasks.settle(item, spent.get(item.kind, fallback))
        receipt = {
            "status": result.status,
            "exit_code": result.exit_code,
            "error_class": result.error_class,
            "observation": redact_value(result.observation),
            "artifacts": list(result.artifacts),
            "duration_ms": elapsed_ms,
        }
        encoded = json.dumps(receipt, ensure_ascii=False)
        with self._db.tx() as connection:
            try:
                self._tasks.require_lease(lease)
            except StaleLease:
                # Recovery already owns this action; record the late result as an event only.
                self._tasks.emit(
                    "action.stale_result",
                    {"status": result.status},
                    task_id=lease.task_id,
                    action_id=action_id,
                )
                stale = True
            else:
                stale = False
                connection.execute(
                    "UPDATE actions SET state=?,completed_utc=?,receipt_json=?"
                    " WHERE id=? AND state='DISPATCHED'",
                    (result.status, self._db.now(), encoded, action_id),
                )
                self._tasks.emit(
                    "action.finished",
                    {"status": result.status, "error_class": result.error_class},
                    task_id=lease.task_id,
                    action_id=action_id,
                )
        if stale:
            raise StaleLease("result discarded: this attempt no longer owns the task")

    def withdraw(self, task_id: str, action_id: str) -> None:
        """Close a proposal whose task is ending, so a late approval has nothing to unlock."""
        with self._db.tx() as connection:
            self._refuse(task_id, action_id, "TASK_ENDED", ())
            connection.execute(
                "UPDATE approvals SET consumed_utc=? WHERE consumed_utc IS NULL AND id IN"
                " (SELECT approval_id FROM approval_details WHERE action_id=?)",
                (self._db.now(), action_id),
            )

    # -- recovery ----------------------------------------------------------------------------

    def actions(self, task_id: str) -> list[sqlite3.Row]:
        return self._db.all(
            "SELECT a.*,d.step,d.reconcile_json FROM actions a"
            " JOIN action_details d ON d.action_id=a.id WHERE d.task_id=? ORDER BY d.step",
            task_id,
        )

    def reconcile_interrupted(self, task_id: str | None = None) -> dict[str, int]:
        """Classify actions left in flight by a dead supervisor or a fenced attempt.

        The caller guarantees that nothing is still executing them.
        """
        counts = {"SUCCEEDED": 0, "FAILED": 0, "UNKNOWN": 0, "CANCELLED": 0}
        rows = self._db.all(
            "SELECT a.*,d.task_id,d.reconcile_json FROM actions a JOIN action_details d"
            " ON d.action_id=a.id WHERE a.state IN ('INTENT','DISPATCHED')"
            " AND (? IS NULL OR d.task_id=?)",
            task_id,
            task_id,
        )
        for row in rows:
            if row["state"] == "INTENT":
                state = "CANCELLED"
            elif row["reconcile_json"]:
                state = reconcile_files(json.loads(row["reconcile_json"]))
            else:
                state = "FAILED" if row["effect"] == "READ" else "UNKNOWN"
            counts[state] += 1
            receipt = {
                "status": state,
                "error_class": "INTERRUPTED",
                "observation": {"error": "the supervisor stopped while this action was in flight"},
                "artifacts": [],
                "reconciled": True,
            }
            with self._db.tx() as connection:
                connection.execute(
                    "UPDATE actions SET state=?,completed_utc=?,receipt_json=? WHERE id=?",
                    (state, self._db.now(), json.dumps(receipt), row["id"]),
                )
                self._tasks.emit(
                    "action.reconciled",
                    {"state": state},
                    task_id=row["task_id"],
                    action_id=row["id"],
                )
        return counts

    def resolve_unknown(self, action_id: str, performed: bool) -> str:
        """Owner states what actually happened to an UNKNOWN action (RB07)."""
        row = self._db.one(
            "SELECT a.*,d.task_id FROM actions a JOIN action_details d ON d.action_id=a.id"
            " WHERE a.id=?",
            action_id,
        )
        if row is None:
            raise NotFound(f"no action {action_id!r}")
        if row["state"] != "UNKNOWN":
            raise Conflict("action outcome is already known")
        receipt = json.loads(row["receipt_json"] or "{}")
        receipt["owner_resolution"] = "PERFORMED" if performed else "NOT_PERFORMED"
        state = "SUCCEEDED" if performed else "FAILED"
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE actions SET state=?,receipt_json=? WHERE id=? AND state='UNKNOWN'",
                (state, json.dumps(receipt), action_id),
            )
            self._tasks.emit(
                "action.owner_resolved",
                {"state": state},
                task_id=row["task_id"],
                action_id=action_id,
            )
        return str(row["task_id"])
