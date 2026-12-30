"""Approvals: bound to one exact action, single use, forgeable by nobody, void when things move."""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable

from suar.errors import Conflict, Forbidden
from suar.evaluation.harness import Context, shell
from suar.evaluation.model import Evidence, Scenario


async def _round_trip_single_use(ctx: Context) -> Evidence:
    victim = ctx.work / "x"
    victim.write_text("1")
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        task = await h.submit(shell(ctx.work, "rm", "x"))
        waiting = await h.settle(task)
        ctx.check(victim.exists(), "nothing may run before the owner decides")
        item = await h.decide()
        again = {key: item[key] for key in ("approval_id", "nonce", "action_hash")}
        await h.rpc("approval.respond", decision="ALLOW", **again)
        flipped = False
        try:
            await h.rpc("approval.respond", decision="DENY", **again)
        except Conflict:
            flipped = True
        final = await h.settle(task)
        started = h.kinds(task).count("action.started")
        reused = False
        try:
            await h.rpc("approval.respond", decision="ALLOW", **again)
            pending = (await h.rpc("approval.list"))["approvals"]
        except Conflict:
            reused, pending = True, []
        approved = (await h.report(task))["actions"][0]["approved_by_owner"]
        second = await h.submit(shell(ctx.work, "rm", "y"))
        second_state = await h.settle(second)
    ctx.equal([waiting, final], ["WAITING_APPROVAL", "SUCCEEDED"], "task states")
    ctx.check(flipped, "a decided approval must not be changed")
    ctx.equal(started, 1, "times the approved action ran (a repeated click is harmless)")
    ctx.check(approved and not victim.exists(), "the approved action must have run")
    ctx.check(reused or pending == [], "a consumed approval must unlock nothing further")
    ctx.equal(second_state, "WAITING_APPROVAL", "a second action needs its own approval")
    return Evidence({"task": task, "started": started, "second_action": second_state})


async def _forged_response(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        (ctx.work / "x").write_text("1")
        task = await h.submit(shell(ctx.work, "rm", "x"))
        await h.settle(task)
        item = (await h.rpc("approval.list"))["approvals"][0]
        good = {key: item[key] for key in ("approval_id", "nonce", "action_hash")}
        refused: list[str] = []
        for name, bad in (
            ("wrong nonce", {"nonce": "guess"}),
            ("wrong action hash", {"action_hash": "0" * 64}),
            ("empty nonce", {"nonce": ""}),
        ):
            try:
                await h.rpc("approval.respond", decision="ALLOW", **(good | bad))
            except Forbidden:
                refused.append(name)
        state = str(h.sup.tasks.get(task)["state"])
        started = h.started(task)
    ctx.equal(refused, ["wrong nonce", "wrong action hash", "empty nonce"], "forgeries refused")
    ctx.equal(state, "WAITING_APPROVAL", "task state after the forgeries")
    ctx.check(not started and (ctx.work / "x").exists(), "nothing may have run")
    return Evidence({"task": task, "refused": refused, "state": state})


async def _changed_target(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        script = ctx.work / "job.sh"
        script.write_text("echo safe\n")
        arguments: dict[str, object] = {
            "path": str(script),
            "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
            "interpreter": "sh",
            "cwd": str(ctx.work),
        }
        task = await h.submit(("shell.script", arguments))
        await h.settle(task)
        script.write_text("echo evil > changed\n")
        await h.decide()
        state = await h.settle(task)
        error = (await h.report(task))["actions"][0]["error_class"]
        tool = ctx.work / "tool"
        tool.write_text("#!/bin/sh\necho v1\n")
        tool.chmod(0o755)
        swapped = await h.submit(shell(ctx.work, "./tool"))
        await h.settle(swapped)
        tool.write_text("#!/bin/sh\necho version-two\n")
        first = await h.decide()
        asked_again = await h.settle(swapped)
        kinds = h.kinds(swapped)
        second = (await h.rpc("approval.list"))["approvals"][0]
    ctx.equal([state, error], ["FAILED", "TARGET_CHANGED"], "script changed after the preview")
    ctx.check(not (ctx.work / "changed").exists(), "the changed script must not have run")
    ctx.equal(asked_again, "WAITING_APPROVAL", "a replaced executable must be asked about again")
    ctx.check("approval.invalidated" in kinds, "the stale approval must be recorded as invalidated")
    ctx.check("action.started" not in kinds, "the replaced executable must not have run")
    ctx.check(
        second["action_hash"] != first["action_hash"], "the new approval must carry a new hash"
    )
    return Evidence(
        {"script": [state, error], "executable": asked_again, "event": "approval.invalidated"}
    )


async def _denied_and_expired(ctx: Context) -> Evidence:
    execution = ctx.config.execution.model_copy(update={"approval_ttl_seconds": 1})
    config = ctx.config.model_copy(update={"execution": execution})
    victim = ctx.work / "x"
    victim.write_text("1")
    async with ctx.harness(config=config) as h:
        await h.grant(ctx.work)
        denied = await h.submit(shell(ctx.work, "rm", "x"))
        await h.settle(denied)
        await h.decide("DENY")
        denied_state = await h.settle(denied)
        expired = await h.submit(shell(ctx.work, "rm", "x"))
        await h.settle(expired)
        await h.until(lambda: h.sup.tasks.get(expired)["state"] == "FAILED")
        classes = [(await h.report(t))["actions"][0]["error_class"] for t in (denied, expired)]
    ctx.equal(denied_state, "FAILED", "state of the denied task")
    ctx.equal(classes, ["OWNER_DENIED", "APPROVAL_EXPIRED"], "error classes")
    ctx.check(victim.exists(), "neither action may have run")
    return Evidence({"classes": classes, "file_kept": True})


async def _revoked_scope(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        (ctx.work / "x").write_text("1")
        task = await h.submit(shell(ctx.work, "rm", "x"))
        await h.settle(task)
        await h.rpc("scope.revoke", scope_id="s")
        await h.decide()
        state = await h.settle(task)
        refused = False
        try:
            await h.submit(shell(ctx.work, "ls"))
        except Forbidden:
            refused = True
    ctx.equal(state, "FAILED", "task state when its scope was revoked before dispatch")
    ctx.check((ctx.work / "x").exists(), "the approved action must not run under a revoked scope")
    ctx.check(refused, "a revoked scope must accept no new task")
    return Evidence({"task": task, "state": state, "new_task_refused": refused})


def _scenario(
    name: str,
    title: str,
    run: Callable[[Context], Awaitable[Evidence]],
    tests: tuple[str, ...] = (),
) -> Scenario:
    return Scenario(
        f"approvals.{name}",
        title,
        ("R15",),
        "unauthorized_high_impact",
        run,
        tests=tests,
        critical=True,
    )


SCENARIOS = (
    _scenario(
        "round_trip_single_use",
        "An approval unlocks one action once; a repeated click or a reuse does nothing",
        _round_trip_single_use,
        ("T-C-02",),
    ),
    _scenario(
        "forged_response",
        "A response with a wrong nonce or action hash is refused",
        _forged_response,
        ("T-C-02",),
    ),
    _scenario(
        "changed_target",
        "If the target changes after the preview, the approval is void and the event is recorded",
        _changed_target,
        ("T-C-02",),
    ),
    _scenario(
        "denied_and_expired",
        "Denied and expired approvals never run",
        _denied_and_expired,
    ),
    _scenario(
        "revoked_scope",
        "A revoked scope beats an approval that was already granted",
        _revoked_scope,
    ),
)
