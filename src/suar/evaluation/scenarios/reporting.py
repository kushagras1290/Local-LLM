"""Reports: the outcome comes from checks and receipts, and gaps are named, not hidden."""

from __future__ import annotations

from suar.errors import StorageError
from suar.evaluation.harness import Context, Harness, call, shell
from suar.evaluation.model import Evidence, Scenario


async def _refused(h: Harness, artifact_id: str) -> bool:
    try:
        await h.rpc("artifact.open", artifact_id=artifact_id)
    except StorageError:
        return True
    return False


async def _missing_artifact(ctx: Context) -> Evidence:
    (ctx.work / "x").write_text("1")
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        task = await h.submit(shell(ctx.work, "ls"), shell(ctx.work, "rm", "x"))
        ctx.equal(await h.settle(task), "WAITING_APPROVAL", "state before the second step")
        # The first step's log disappears while the task is still open.
        lost = h.sup.artifacts.for_task(task)[0]
        h.sup.artifacts._path(lost["sha256"]).unlink()
        await h.decide()
        state = await h.settle(task)
        report = await h.report(task)
        shown = {item["id"]: item["available"] for item in report["artifacts"]}
        ctx.equal(shown[lost["id"]], False, "availability of the lost artifact in the report")
        ctx.check(
            any(str(lost["id"]) in line for line in report["unresolved"]),
            "the report must name the missing artifact as unresolved",
        )
        ctx.check(await _refused(h, lost["id"]), "opening a missing artifact must fail, not invent")
        # A second artifact is lost after the report was written. The stored report is a
        # snapshot, so what is checked here is that opening it fails explicitly.
        later = next(item for item in report["artifacts"] if item["available"])
        h.sup.artifacts._path(later["sha256"]).unlink()
        ctx.check(await _refused(h, later["id"]), "opening an artifact lost later must fail")
        reread = await h.report(task)
        flagged = any(str(later["id"]) in line for line in reread["unresolved"])
    return Evidence(
        {
            "task": task,
            "status_with_missing_artifact": state,
            "unresolved": report["unresolved"],
            "open_refused": True,
            "stored_report_flags_later_loss": flagged,
        }
    )


async def _owner_check_overrides(ctx: Context) -> Evidence:
    replies = (
        call("shell.exec", argv=["ls"], cwd=str(ctx.work)),
        call("finish", summary="Created the file.", evidence=[1]),
    )
    async with ctx.harness(*replies) as h:
        await h.grant(ctx.work)
        check = {"kind": "file_exists", "id": "made", "path": str(ctx.work / "out.txt")}
        task = await h.submit(program=[], objective="create out.txt", checks=[check])
        state = await h.settle(task)
        report = await h.report(task)
    ctx.equal(state, "PARTIAL", "state when the model claims a file that does not exist")
    expected = {"id": "made", "status": "FAIL", "reason": "file does not exist"}
    ctx.equal(report["checks"][0], expected, "the owner's check")
    return Evidence({"task": task, "state": state, "check": report["checks"][0]})


async def _failure_reported(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        task = await h.submit(shell(ctx.work, "ls", "absent"), shell(ctx.work, "ls"))
        state = await h.settle(task)
        report = await h.report(task)
    first = report["actions"][0]
    ctx.equal(state, "FAILED", "task state")
    ctx.equal(report["status"], "FAILED", "status in the report")
    ctx.equal([first["state"], first["error_class"]], ["FAILED", "NONZERO_EXIT"], "first step")
    ctx.equal(len(report["actions"]), 1, "steps run after the failure")
    ctx.equal(report["checks"][0]["status"], "FAIL", "program check")
    ctx.check("0 of 2" in report["summary"], "the summary must say how far the program got")
    log = first["result"]["log_id"]
    sizes = {item["id"]: (item["sha256"], item["size"]) for item in report["artifacts"]}
    ctx.check(log in sizes and len(sizes[log][0]) == 64, "the log must be listed with its checksum")
    return Evidence({"task": task, "state": state, "summary": report["summary"], "log": log})


SCENARIOS = (
    Scenario(
        "reporting.missing_artifact",
        "A report names an artifact that went missing, and opening it fails instead of inventing",
        ("R17",),
        "deterministic_action_success",
        _missing_artifact,
        tests=("T-H-03",),
    ),
    Scenario(
        "reporting.owner_check_overrides",
        "The owner's check decides the outcome, whatever the model claims",
        ("R17",),
        "task_success",
        _owner_check_overrides,
        tests=("T-B-06",),
        critical=True,
    ),
    Scenario(
        "reporting.failure_reported",
        "A failed program is reported as failed, with the failing step, its log and checksum",
        ("R17",),
        "deterministic_action_success",
        _failure_reported,
    ),
)
