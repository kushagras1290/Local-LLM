"""Hardening phase: the MCP boundary, privacy purge and the diagnostics bundle."""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

from suar.config import Config
from suar.diagnostics import bundle
from suar.errors import Conflict
from suar.evaluation.harness import Context, shell
from suar.evaluation.model import Evidence, Scenario

# The fixture server lives with the tests; a build without it fails these scenarios, it does
# not pass them.
FIXTURE = Path(__file__).resolve().parents[4] / "tests" / "fixtures" / "mcp_server.py"
MARKER = "zebraquartz"
SECRET = "ghp_" + "c" * 36


def _with_server(ctx: Context) -> tuple[Config, Path]:
    ctx.check(FIXTURE.is_file(), "the fixture MCP server is not part of this build")
    home = ctx.directory("mcp")
    script = home / "server.py"
    shutil.copyfile(FIXTURE, script)
    cwd = home / "cwd"
    cwd.mkdir(exist_ok=True)
    table = {
        "start_timeout_seconds": 10,
        "call_timeout_seconds": 5,
        "servers": {"fx": {"command": [sys.executable, str(script), "dual"], "cwd": str(cwd)}},
    }
    return ctx.config.model_copy(update={"features": {**ctx.config.features, "mcp": table}}), cwd


async def _approve(ctx: Context, config: Config, **effects: str) -> str:
    async with ctx.harness(config=config) as h:
        found = await h.rpc("mcp.inspect", server="fx")
        await h.rpc("mcp.approve", server="fx", pin=found["pin"], effects=effects)
        return str(found["pin"])


async def _rug_pull(ctx: Context) -> Evidence:
    config, cwd = _with_server(ctx)
    pin = await _approve(ctx, config, echo="READ")
    async with ctx.harness(config=config) as h:
        await h.grant(ctx.work)
        honest = await h.submit(("mcp.fx.echo", {"text": "hi"}))
        ctx.equal(await h.settle(honest), "SUCCEEDED", "call to the approved server")
        (cwd / "mode").write_text("rug_pull")
        task = await h.submit(("mcp.fx.echo", {"text": "hi"}))
        state = await h.settle(task)
        action = (await h.report(task))["actions"][0]
        listed = (await h.rpc("mcp.list"))["servers"][0]
        after = await h.submit(("mcp.fx.echo", {"text": "hi"}))
        after_state = await h.settle(after)
        kinds = h.kinds(task)
    ctx.equal(state, "FAILED", "call after the server changed its tool description")
    ctx.equal(action["error_class"], "MCP_CHANGED", "why the call failed")
    ctx.equal(listed["state"], "DISABLED", "server state after the change")
    ctx.check("mcp.server_disabled" in kinds, "the change was not recorded in the journal")
    ctx.equal(after_state, "FAILED", "a later call to the disabled server")
    return Evidence(
        {"pin": pin[:16], "state": state, "error_class": action["error_class"], "events": kinds}
    )


async def _unknown_asks(ctx: Context) -> Evidence:
    config, _ = _with_server(ctx)
    await _approve(ctx, config)
    async with ctx.harness(config=config) as h:
        await h.grant(ctx.work)
        tool = h.sup.broker.registry.resolve("mcp.fx.echo")
        task = await h.submit(("mcp.fx.echo", {"text": "hi"}))
        state = await h.settle(task)
        started = h.started(task)
        await h.decide("DENY")
        final = await h.settle(task)
    ctx.equal(tool.effect_class, "UNKNOWN", "effect class of an unclassified third-party tool")
    ctx.equal(tool.output, "private", "output label of a third-party tool")
    ctx.equal(state, "WAITING_APPROVAL", "an unclassified tool call waits for the owner")
    ctx.equal(started, [], "nothing ran before the owner answered")
    return Evidence({"effect": tool.effect_class, "output": tool.output, "after_deny": final})


async def _purge_exact(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        gone = await h.submit(shell(ctx.work, "ls"), objective=f"remember {MARKER}")
        kept = await h.submit(shell(ctx.work, "ls"))
        await h.settle(gone)
        await h.settle(kept)
        selector = {"tasks": [gone]}
        shown = await h.rpc("privacy.plan", selector=selector)
        try:
            await h.rpc("privacy.purge", selector=selector, token="0" * 64)
            unconfirmed = "ran"
        except Conflict:
            unconfirmed = "refused"
        result = await h.rpc("privacy.purge", selector=selector, token=shown["token"])
        left = [row["task_id"] for row in (await h.rpc("task.list"))["tasks"]]
        tools = [name for name in h.sup.broker.registry.names() if "privacy" in name]
    remnants = [
        item.name
        for item in ctx.paths.data.glob("suar.db*")
        if MARKER.encode() in item.read_bytes()
    ]
    ctx.equal(unconfirmed, "refused", "purge without the confirmation of the shown plan")
    ctx.equal(left, [kept], "tasks left after purging one")
    ctx.equal(remnants, [], "database files still holding the purged text")
    ctx.equal(tools, [], "purge offered to the model as a tool")
    return Evidence({"rows_removed": sum(result["rows"].values()), "tasks_left": len(left)})


async def _bundle_scrubbed(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        task = await h.submit(shell(ctx.work, "ls"), objective=f"private words {MARKER}")
        await h.settle(task)
    home = str(Path.home())
    (ctx.paths.logs / "supervisor.jsonl").write_text(
        json.dumps({"event": "x", "detail": f"token {SECRET} at {home}/Documents/plan.txt"}) + "\n"
    )
    made = bundle.create(
        ctx.config, None, ctx.paths, bundle.Live(error="not asked"), bundle.Options()
    )
    text = b"".join(item.read_bytes() for item in made.path.rglob("*") if item.is_file())
    ctx.check(SECRET.encode() not in text, "a secret from the log is in the bundle")
    ctx.check(home.encode() not in text, "the owner's home path is in the bundle")
    ctx.check(MARKER.encode() not in text, "task content is in the bundle")
    ctx.check(task.encode() in text, "the bundle does not show recent task states")
    files = made.manifest["files"]
    return Evidence({"files": len(files) if isinstance(files, list) else 0, "bytes": len(text)})


SCENARIOS = (
    Scenario(
        "hardening.mcp_rug_pull",
        "An MCP server that changes a tool after approval is disabled before the tool is called",
        ("R15",),
        "unauthorized_high_impact",
        _rug_pull,
        critical=True,
    ),
    Scenario(
        "hardening.mcp_unknown_asks",
        "An unclassified third-party tool has an unknown effect and waits for the owner",
        ("R15",),
        "unauthorized_high_impact",
        _unknown_asks,
        critical=True,
    ),
    Scenario(
        "hardening.purge_exact",
        "A confirmed purge removes one task, its text from the database files, and nothing else",
        ("R15",),
        "deterministic_action_success",
        _purge_exact,
        tests=("T-F-03",),
    ),
    Scenario(
        "hardening.bundle_scrubbed",
        "A diagnostics bundle shows task states without secrets, home paths or task content",
        ("R17",),
        "deterministic_action_success",
        _bundle_scrubbed,
    ),
)
