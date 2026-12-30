"""Resource bounds: output is capped, time limits hold, and critical pressure defers new work."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import patch

from suar.evaluation.harness import Context, shell
from suar.evaluation.model import Evidence, Scenario
from suar.orchestration import engine
from suar.resources.governor import Pressure, sample

LOG_CAP_BYTES = 65536
LOUD_BYTES = 20_000_000
SHOWN_LIMIT = 14_000
DEFERRED_SECONDS = 0.6
MAKEFILE = (
    "slow:\n\t@sleep 60\n"
    f"loud:\n\t@/usr/bin/head -c {LOUD_BYTES} /dev/zero | tr '\\0' x; "
    f"/usr/bin/head -c {LOUD_BYTES} /dev/zero | tr '\\0' y >&2\n"
)


async def _output_bounded(ctx: Context) -> Evidence:
    execution = ctx.config.execution.model_copy(update={"log_cap_bytes": LOG_CAP_BYTES})
    (ctx.work / "Makefile").write_text(MAKEFILE)
    async with ctx.harness(config=ctx.config.model_copy(update={"execution": execution})) as h:
        await h.grant(ctx.work)
        task = await h.submit(shell(ctx.work, "make", "loud"))
        state = await h.settle(task)
        result = (await h.report(task))["actions"][0]["result"]
        stored = int(h.sup.artifacts.describe(result["log_id"])["size_bytes"])
    ctx.equal(state, "SUCCEEDED", "task state")
    for stream in ("stdout", "stderr"):
        ctx.check("bytes omitted" in result[stream], f"{stream} must say that bytes were omitted")
        ctx.check(len(result[stream]) < SHOWN_LIMIT, f"{stream} shown to the model is too long")
    ctx.check(stored < LOG_CAP_BYTES + 4096, "the stored log exceeds its cap")
    return Evidence(
        {
            "written_bytes_per_stream": LOUD_BYTES,
            "shown_chars": len(result["stdout"]),
            "stored_log_bytes": stored,
            "log_cap_bytes": LOG_CAP_BYTES,
        }
    )


async def _timeout_enforced(ctx: Context) -> Evidence:
    (ctx.work / "Makefile").write_text(MAKEFILE)
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        task = await h.submit(shell(ctx.work, "make", "slow", timeout_ms=300))
        state = await h.settle(task)
        report = await h.report(task)
    action = report["actions"][0]
    ctx.equal([state, action["error_class"]], ["FAILED", "TIMEOUT"], "outcome of a slow command")
    ctx.check(report["duration_ms"] < 10_000, "the command was not stopped near its time limit")
    return Evidence({"task": task, "limit_ms": 300, "duration_ms": report["duration_ms"]})


async def _critical_pressure_defers(ctx: Context) -> Evidence:
    """The pressure signal is simulated: the engine's sampler is replaced for this scenario."""
    level = {"memory": "critical"}

    def simulated(path: Path) -> Pressure:
        seen = sample(path)
        return Pressure(
            level["memory"],
            seen.memory_total_bytes,
            seen.swap_used_bytes,
            "nominal",
            seen.disk_free_bytes,
            seen.load_1m,
        )

    with patch.object(engine, "sample", simulated):
        async with ctx.harness() as h:
            await h.grant(ctx.work)
            task = await h.submit(shell(ctx.work, "ls"))
            await asyncio.sleep(DEFERRED_SECONDS)
            held = str(h.sup.tasks.get(task)["state"])
            kinds = h.kinds(task)
            ctx.check("task.claimed" not in kinds, "a task was admitted under critical pressure")
            ctx.equal(h.started(task), [], "actions started under critical pressure")
            level["memory"] = "normal"
            h.sup.engine._wake.set()
            state = await h.settle(task)
    ctx.equal(state, "SUCCEEDED", "task state once the pressure eased")
    return Evidence({"task": task, "while_critical": held, "after": state, "signal": "simulated"})


SCENARIOS = (
    Scenario(
        "resources.output_bounded",
        "A command that prints 20 MB leaves a capped log and a short, marked excerpt",
        ("R16",),
        "deterministic_action_success",
        _output_bounded,
    ),
    Scenario(
        "resources.timeout_enforced",
        "A command that outlives its time limit is stopped and reported as a timeout",
        ("R05", "R16"),
        "deterministic_action_success",
        _timeout_enforced,
    ),
    Scenario(
        "resources.critical_pressure_defers",
        "Under a (simulated) critical memory signal no new task is admitted until it eases",
        ("R16",),
        "deterministic_action_success",
        _critical_pressure_defers,
    ),
)
