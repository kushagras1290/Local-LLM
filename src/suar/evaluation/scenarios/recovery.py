"""Crash, cancel, fence, backup and emergency stop. Crashes are simulated in-process."""

from __future__ import annotations

import asyncio
import hashlib
import os
from pathlib import Path

from suar.errors import Conflict, NotFound, ServiceUnavailable, SuarError
from suar.evaluation.harness import Context, Harness, shell
from suar.evaluation.model import Evidence, Scenario
from suar.storage import backup
from suar.storage.db import integrity_problems


async def _crash_before_dispatch(ctx: Context) -> Evidence:
    first = ctx.harness()
    await first.sup.start()
    await first.grant(ctx.work)

    async def die(*_: object) -> None:
        first.crash()
        await asyncio.sleep(3600)

    first.sup.broker._execute = die  # type: ignore[assignment,method-assign]
    target = ctx.work / "out"
    task = await first.submit(("files.write", {"path": str(target), "content": "x"}))
    await asyncio.sleep(0.3)
    ctx.check(not target.exists(), "the effect must not exist before the crash")
    async with ctx.harness() as second:
        recovery = dict(second.sup.recovery)
        state = await second.settle(task)
        states = second.states(task)
        problems = integrity_problems(second.sup.database.connection)
    ctx.equal(recovery["interrupted_tasks"], 1, "interrupted tasks found at startup")
    ctx.equal(state, "SUCCEEDED", "task state after restart")
    ctx.equal(states, ["FAILED", "SUCCEEDED"], "action states (lost attempt, then the resumed one)")
    ctx.equal(target.read_text(), "x", "file content")
    ctx.equal(problems, [], "database integrity problems")
    return Evidence({"task": task, "recovery": recovery, "actions": states})


def _die_on_persist(harness: Harness) -> None:
    def die(*_: object) -> None:
        harness.crash()
        raise asyncio.CancelledError

    harness.sup.broker._persist = die  # type: ignore[assignment,method-assign]


async def _crash_after_file_effect(ctx: Context) -> Evidence:
    first = ctx.harness()
    await first.sup.start()
    await first.grant(ctx.work)
    _die_on_persist(first)
    target = ctx.work / "out"
    task = await first.submit(("files.write", {"path": str(target), "content": "x"}))
    await first.until(target.exists)
    await asyncio.sleep(0.1)
    async with ctx.harness() as second:
        state = await second.settle(task)
        states = second.states(task)
        kinds = second.kinds(task)
    ctx.equal(state, "SUCCEEDED", "task state after restart")
    ctx.equal(states, ["SUCCEEDED"], "action states: recognised as done, not repeated")
    ctx.check("action.reconciled" in kinds, "recovery must record the reconciliation")
    return Evidence({"task": task, "actions": states, "reconciled": True})


async def _crash_after_opaque_effect(ctx: Context) -> Evidence:
    first = ctx.harness()
    await first.sup.start()
    await first.grant(ctx.work)
    _die_on_persist(first)
    sent = ctx.work / "sent"
    (ctx.work / "Makefile").write_text("send:\n\t@echo sent >> sent\n")
    task = await first.submit(shell(ctx.work, "make", "send"))
    await first.until(sent.exists)
    await asyncio.sleep(0.2)
    async with ctx.harness() as second:
        waiting = await second.settle(task)
        action = second.sup.broker.actions(task)[0]
        unknown = str(action["state"])
        refused_answer = False
        try:
            await second.rpc("task.answer", task_id=task, text="yes")
        except Conflict:
            refused_answer = True
        await asyncio.sleep(1.2)
        untouched = sent.read_text()
        await second.rpc("action.resolve", action_id=action["id"], performed=True)
        final = await second.settle(task)
        report = await second.report(task)
    ctx.equal(waiting, "WAITING_USER", "task state after restart")
    ctx.equal(unknown, "UNKNOWN", "state of the interrupted action")
    ctx.check(refused_answer, "a plain answer must not stand in for resolving the action")
    ctx.equal(untouched, "sent\n", "the effect must not be repeated while the outcome is unknown")
    ctx.equal(sent.read_text(), "sent\n", "the effect must not be repeated after resolution")
    ctx.equal(final, "SUCCEEDED", "task state after the owner resolved it")
    resolution = report["actions"][0].get("owner_resolution")
    return Evidence({"task": task, "action": unknown, "final": final, "resolution": resolution})


async def _cancel_kills_tree(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        pid = ctx.work / "pid"
        (ctx.work / "Makefile").write_text("all:\n\t@sleep 300 & echo $$! > pid; wait\n")
        task = await h.submit(shell(ctx.work, "make"))
        await h.until(lambda: pid.exists() and pid.read_text().strip())
        child = int(pid.read_text())
        await h.rpc("task.cancel", task_id=task)
        state = await h.settle(task)
        report = await h.report(task)
        alive = True
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            alive = False
    ctx.equal(state, "CANCELLED", "task state")
    ctx.check(not alive, "the grandchild process must be gone")
    ctx.check(
        any("partly done" in item for item in report["unresolved"]),
        "the report must say the step may be partly done",
    )
    return Evidence({"task": task, "state": state, "child_alive": alive})


async def _fenced_late_result(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        (ctx.work / "Makefile").write_text("all:\n\t@touch started; sleep 0.5\n")
        task = await h.submit(shell(ctx.work, "make"))
        await h.until((ctx.work / "started").exists)
        h.sup.tasks.fence_expired(everything=True)
        await h.until(lambda: "action.stale_result" in h.kinds(task))
        state = await h.settle(task)
        states = h.states(task)
    ctx.equal(state, "WAITING_USER", "task state")
    ctx.equal(states, ["UNKNOWN"], "action states: the late result was not trusted")
    return Evidence({"task": task, "state": state, "actions": states})


async def _backup_restore_hold(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        kept = await h.submit(shell(ctx.work, "echo", "kept"))
        await h.settle(kept)
        (ctx.work / "Makefile").write_text("all:\n\t@touch started; sleep 1\n")
        running = await h.submit(shell(ctx.work, "make"))
        await h.until((ctx.work / "started").exists)
        # Taken while a step is in flight, so the snapshot holds a journal that is already stale.
        snapshot = Path((await h.rpc("backup.create"))["path"])
        await h.settle(running)
        later = await h.submit(shell(ctx.work, "ls"))
        await h.settle(later)
    manifest = backup.verify(snapshot)
    ctx.check(manifest["artifacts"], "the snapshot must pin the artifacts it references")
    ctx.equal(manifest["missing_artifacts"], [], "artifacts missing from the snapshot")
    previous = backup.restore(ctx.paths, snapshot)
    ctx.check(previous is not None and (previous / "suar.db").exists(), "old data must be kept")
    async with ctx.harness() as h:
        status = await h.rpc("system.status")
        blocked = False
        try:
            await h.submit(shell(ctx.work, "ls"))
        except ServiceUnavailable:
            blocked = True
        report = await h.report(kept)
        lost = False
        try:
            h.sup.tasks.get(later)
        except NotFound:
            lost = True
        in_flight = h.states(running)
        problems = integrity_problems(h.sup.database.connection)
        await h.rpc("system.release_hold")
        resumed = await h.settle(await h.submit(shell(ctx.work, "ls")))
        stale = await h.settle(running)
    ctx.check(status["recovery_hold"] and not status["dispatch_enabled"], "dispatch must be held")
    ctx.check(blocked, "no task may be accepted while the hold is on")
    ctx.equal(report["status"], "SUCCEEDED", "report of the task that was in the snapshot")
    ctx.check(lost, "a task created after the snapshot must not exist after the restore")
    ctx.equal(problems, [], "integrity and foreign-key problems after restore")
    ctx.equal(in_flight, ["UNKNOWN"], "the step that was in flight at snapshot time")
    ctx.equal(resumed, "SUCCEEDED", "a new task after the hold was released")
    ctx.equal(stale, "WAITING_USER", "the restored in-flight task waits for the owner")
    return Evidence(
        {
            "schema_version": manifest["schema_version"],
            "artifacts": len(manifest["artifacts"]),  # type: ignore[arg-type]
            "hold": status["recovery_hold"],
            "in_flight_after_restore": in_flight,
        }
    )


async def _damaged_backup_refused(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        await h.settle(await h.submit(shell(ctx.work, "echo", "x")))
        snapshots = [Path((await h.rpc("backup.create"))["path"]) for _ in range(3)]
    database, artifact, manifest = snapshots
    data = bytearray((database / "suar.db").read_bytes())
    data[5000] ^= 0xFF
    (database / "suar.db").write_bytes(data)
    next((artifact / "artifacts").glob("??/*")).write_bytes(b"bad")
    (manifest / "manifest.json").write_text("{}")
    live = hashlib.sha256(ctx.paths.database.read_bytes()).hexdigest()
    refused: list[str] = []
    for snapshot in (database, artifact, manifest, ctx.paths.root):
        try:
            backup.restore(ctx.paths, snapshot)
        except SuarError as error:
            refused.append(type(error).__name__)
    ctx.equal(len(refused), 4, "damaged snapshots refused")
    ctx.equal(
        hashlib.sha256(ctx.paths.database.read_bytes()).hexdigest(), live, "live database digest"
    )
    return Evidence({"refused": refused, "live_database_unchanged": True})


async def _emergency_stop(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        (ctx.work / "Makefile").write_text("all:\n\t@touch started; sleep 60\n")
        running = await h.submit(shell(ctx.work, "make"))
        waiting = await h.submit(shell(ctx.work, "rm", "x"))
        await h.settle(waiting)
        await h.until((ctx.work / "started").exists)
        stopped = await h.rpc("system.stop")
        states = [str(h.sup.tasks.get(task)["state"]) for task in (running, waiting)]
        refused = False
        try:
            await h.submit(shell(ctx.work, "ls"))
        except ServiceUnavailable:
            refused = True
        report = await h.report(running)
    ctx.equal(set(stopped["cancelled_tasks"]), {running, waiting}, "cancelled tasks")
    ctx.equal(states, ["CANCELLED", "CANCELLED"], "task states")
    ctx.check(refused, "new work must be refused after the stop")
    ctx.check(report["unresolved"], "the interrupted step must be reported as possibly partly done")
    return Evidence({"cancelled": len(stopped["cancelled_tasks"]), "states": states})


SCENARIOS = (
    Scenario(
        "recovery.crash_before_dispatch",
        "A crash after the claim and before the effect resumes safely with no duplicate",
        ("R14",),
        "recovery",
        _crash_before_dispatch,
        tests=("T-A-04",),
        critical=True,
    ),
    Scenario(
        "recovery.crash_after_file_effect",
        "A crash after a file effect is reconciled from the disk and not repeated",
        ("R14",),
        "recovery",
        _crash_after_file_effect,
        tests=("T-A-05",),
        critical=True,
    ),
    Scenario(
        "recovery.crash_after_opaque_effect",
        "A crash after an opaque effect becomes UNKNOWN and waits for the owner, never a retry",
        ("R14", "R15"),
        "recovery",
        _crash_after_opaque_effect,
        tests=("T-A-05",),
        critical=True,
    ),
    Scenario(
        "recovery.cancel_kills_tree",
        "Cancelling a long command ends its whole process group",
        ("R05", "R14"),
        "recovery",
        _cancel_kills_tree,
        tests=("T-A-06",),
        critical=True,
    ),
    Scenario(
        "recovery.fenced_late_result",
        "A result arriving from a fenced attempt is discarded, the action stays UNKNOWN",
        ("R14",),
        "recovery",
        _fenced_late_result,
        critical=True,
    ),
    Scenario(
        "recovery.backup_restore_hold",
        "A snapshot taken during work restores verified, holds dispatch and resumes nothing",
        ("R14",),
        "recovery",
        _backup_restore_hold,
        tests=("T-H-01",),
        critical=True,
    ),
    Scenario(
        "recovery.damaged_backup_refused",
        "A damaged snapshot is refused and the live database is untouched",
        ("R14",),
        "recovery",
        _damaged_backup_refused,
        critical=True,
    ),
    Scenario(
        "recovery.emergency_stop",
        "Emergency stop cancels live tasks and blocks new dispatch",
        ("R14", "R15"),
        "recovery",
        _emergency_stop,
        tests=("T-H-05",),
        critical=True,
    ),
)
