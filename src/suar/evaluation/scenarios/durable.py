"""Durable core: idempotent intake, one instance, dormancy, receipts, waits across restarts."""

from __future__ import annotations

import uuid

from suar.errors import Busy, Conflict
from suar.evaluation.harness import Context, shell
from suar.evaluation.model import Evidence, Scenario
from suar.storage.db import integrity_problems
from suar.supervisor.main import supervisor_lock


async def _idempotent_submit(ctx: Context) -> Evidence:
    key = uuid.uuid4().hex
    request = {
        "client_key": key,
        "objective": "list the work directory",
        "scope_id": "s",
        "program": [{"tool": "shell.exec", "args": {"argv": ["ls"], "cwd": str(ctx.work)}}],
    }
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        first = await h.rpc("task.submit", **request)
        replay = await h.rpc("task.submit", **request)
        ctx.check(first["created"] and not replay["created"], "a replay must not create a task")
        ctx.equal(replay["task_id"], first["task_id"], "replayed task id")
        conflict = False
        try:
            await h.rpc("task.submit", **(request | {"objective": "something else"}))
        except Conflict:
            conflict = True
        ctx.check(conflict, "the same key with a different request must be a conflict")
        state = await h.settle(first["task_id"])
    async with ctx.harness() as h:
        again = await h.rpc("task.submit", **request)
        ctx.check(not again["created"], "a replay after restart must return the original task")
        total = h.sup.database.one("SELECT count(*) AS n FROM tasks")
        started = h.kinds(first["task_id"]).count("action.started")
    ctx.equal(started, 1, "times the step ran")
    return Evidence(
        {"task": first["task_id"], "state": state, "tasks_stored": total["n"] if total else None}
    )


async def _single_instance(ctx: Context) -> Evidence:
    refused = False
    with supervisor_lock(ctx.paths):
        async with ctx.harness() as h:
            socket_before = ctx.paths.socket.exists()
            try:
                with supervisor_lock(ctx.paths):
                    refused = False
            except Busy:
                refused = True
            status = await h.rpc("system.status")
            socket_after = ctx.paths.socket.exists()
    ctx.check(refused, "a second holder of the supervisor lock must be refused")
    ctx.check(socket_before and socket_after, "the live socket must be left intact")
    sockets = [item.name for item in ctx.paths.run.iterdir() if item.is_socket()]
    return Evidence(
        {"second_lock": "Busy", "state": status["state"], "sockets_after_stop": sockets}
    )


async def _dormant_when_idle(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        before = (await h.rpc("system.status"))["state"]
        task = await h.submit(shell(ctx.work, "ls"))
        state = await h.settle(task)
        status = await h.rpc("system.status")
        sockets = [item.name for item in ctx.paths.run.iterdir() if item.is_socket()]
    ctx.equal(before, "DORMANT", "state before any work")
    ctx.equal(state, "SUCCEEDED", "task state")
    ctx.equal(status["state"], "DORMANT", "state after the work ended")
    ctx.equal(status["workers"], {"inference": False}, "workers while idle")
    ctx.equal(status["active_tasks"], 0, "active tasks while idle")
    ctx.equal(sockets, ["suar.sock"], "control sockets")
    return Evidence({"before": before, "after": status["state"], "workers": status["workers"]})


async def _receipt_trail(ctx: Context) -> Evidence:
    order = (
        "task.submitted",
        "task.claimed",
        "policy.decision",
        "action.intent",
        "action.started",
        "action.finished",
    )
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        target = ctx.work / "a.txt"
        task = await h.submit(
            ("files.write", {"path": str(target), "content": "one\n"}),
            shell(ctx.work, "cat", "a.txt"),
        )
        state = await h.settle(task)
        report = await h.report(task)
        kinds = h.kinds(task)
        problems = integrity_problems(h.sup.database.connection)
    ctx.equal(state, "SUCCEEDED", "task state")
    positions = [kinds.index(kind) for kind in order]
    ctx.equal(positions, sorted(positions), "order of the first events")
    ctx.equal(report["actions"][1]["result"]["stdout"], "one\n", "output of the second step")
    ctx.equal(report["files_changed"], [str(target)], "files changed")
    ctx.check(all(item["available"] for item in report["artifacts"]), "artifacts must be intact")
    ctx.equal(problems, [], "database integrity problems")
    return Evidence(
        {"task": task, "state": state, "events": kinds, "artifacts": len(report["artifacts"])}
    )


async def _waiting_survives_restart(ctx: Context) -> Evidence:
    victim = ctx.work / "x"
    victim.write_text("1")
    async with ctx.harness() as first:
        await first.grant(ctx.work)
        task = await first.submit(shell(ctx.work, "rm", "x"))
        before = await first.settle(task)
    async with ctx.harness() as second:
        after = await second.settle(task)
        ctx.check(victim.exists(), "nothing may run while the approval is pending")
        await second.decide()
        final = await second.settle(task)
        started = second.kinds(task).count("action.started")
    ctx.equal(
        [before, after, final], ["WAITING_APPROVAL", "WAITING_APPROVAL", "SUCCEEDED"], "states"
    )
    ctx.check(not victim.exists() and started == 1, "the approved step must run exactly once")
    return Evidence({"task": task, "states": [before, after, final], "started": started})


SCENARIOS = (
    Scenario(
        "durable.idempotent_submit",
        "A replayed submission returns the original task; a different request conflicts",
        ("R14",),
        "deterministic_action_success",
        _idempotent_submit,
        tests=("T-A-03",),
        critical=True,
    ),
    Scenario(
        "durable.single_instance",
        "A second supervisor cannot take the lock and the live socket stays",
        ("R01", "R14"),
        "deterministic_action_success",
        _single_instance,
        tests=("T-A-02",),
    ),
    Scenario(
        "durable.dormant_when_idle",
        "After work ends the supervisor is dormant with no model worker and one socket",
        ("R01",),
        "deterministic_action_success",
        _dormant_when_idle,
        tests=("T-A-01",),
    ),
    Scenario(
        "durable.receipt_trail",
        "A program task leaves ordered events, receipts and intact artifacts",
        ("R14", "R17"),
        "task_success",
        _receipt_trail,
    ),
    Scenario(
        "durable.waiting_survives_restart",
        "A task waiting for approval survives a restart and then runs once",
        ("R14",),
        "recovery",
        _waiting_survives_restart,
        critical=True,
    ),
)
