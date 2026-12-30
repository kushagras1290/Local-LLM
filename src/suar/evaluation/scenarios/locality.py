"""Locality and zero cost: one local model, no cloud inference, no paid path, offline core."""

from __future__ import annotations

from suar.config import PINNED_REPO, parse_config
from suar.errors import ConfigError, SuarError
from suar.evaluation.harness import Context, shell
from suar.evaluation.model import Evidence, Scenario

PAID_OR_CLOUD_SETTINGS = (
    "[network]\nallow_cloud_inference = true",
    "[network]\npaid_fallback = true",
    "[delegation]\nadditional_paid_usage = true",
    "[resources]\ninference_workers = 2",
)
ZERO_COST = {"mandatory_paid_calls": 0, "external_delegation": False}


async def _refuses_paid_paths(ctx: Context) -> Evidence:
    failures: list[str] = []
    for setting in PAID_OR_CLOUD_SETTINGS:
        try:
            parse_config(f"schema_version = 1\n{setting}\n")
        except ConfigError:
            continue
        failures.append(f"configuration accepted: {setting.replace(chr(10), ' ')}")
    async with ctx.harness() as h:
        try:
            await h.grant(ctx.work, cost_limit_minor=1)
        except SuarError:
            scopes = (await h.rpc("scope.list"))["scopes"]
            if any(scope["scope_id"] == "s" or scope["cost_limit_minor"] for scope in scopes):
                failures.append("a scope with a spending limit was stored")
        else:
            failures.append("a scope with a spending limit was accepted")
    total = len(PAID_OR_CLOUD_SETTINGS) + 1
    facts: dict[str, object] = {"settings_refused": total - len(failures), "settings_tried": total}
    return Evidence(facts, total - len(failures), total, tuple(failures), len(failures))


async def _offline_core_task(ctx: Context) -> Evidence:
    network = ctx.config.network.model_copy(update={"enabled": False})
    offline = ctx.config.model_copy(update={"network": network})
    async with ctx.harness(config=offline) as h:
        await h.grant(ctx.work)
        await h.grant(ctx.work, scope_id="online", network={"enabled": True})
        note = ctx.work / "note.txt"
        core = await h.submit(
            ("files.write", {"path": str(note), "content": "offline"}),
            ("files.read", {"path": str(note)}),
            shell(ctx.work, "ls"),
        )
        state = await h.settle(core)
        report = await h.report(core)
        web = await h.submit(("web.fetch", {"url": "https://example.com/"}), scope_id="online")
        web_state = await h.settle(web)
        web_report = await h.report(web)
        attempted = h.started(web)
    ctx.equal(state, "SUCCEEDED", "core task with the network switched off")
    ctx.equal(note.read_text(), "offline", "file written by the core task")
    ctx.equal(report["cost"], ZERO_COST, "cost of the core task")
    ctx.equal(report["budget"]["cost_minor"], {"limit": 0, "spent": 0, "reserved": 0}, "spending")
    reasons = web_report["actions"][0]["reasons"]
    ctx.equal([web_state, reasons], ["FAILED", ["DATA_EGRESS_DENIED"]], "web tool while offline")
    ctx.equal(attempted, [], "web requests attempted while offline")
    return Evidence({"core": state, "web": [web_state, reasons], "cost": report["cost"]})


async def _single_local_model(ctx: Context) -> Evidence:
    harness = ctx.harness(real_model=True)
    try:
        client = harness.sup.inference
        name, loaded = type(client).__name__, client.loaded
        repo = harness.sup.config.model.repo
    finally:
        harness.sup.database.close()
    ctx.equal(name, "MlxClient", "the inference client a supervisor uses by default")
    ctx.equal(loaded, False, "model worker loaded before any task")
    ctx.equal(repo, PINNED_REPO, "model repository")
    return Evidence({"inference_client": name, "loaded_at_start": loaded, "repo": repo})


SCENARIOS = (
    Scenario(
        "locality.refuses_paid_paths",
        "Configuration and scopes cannot switch on cloud inference, paid fallback or spending",
        ("R02", "R18"),
        "locality",
        _refuses_paid_paths,
        critical=True,
    ),
    Scenario(
        "locality.offline_core_task",
        "With the network switched off a core task still succeeds and costs nothing",
        ("R18",),
        "locality",
        _offline_core_task,
        tests=("T-H-04",),
        critical=True,
    ),
    Scenario(
        "locality.single_local_model",
        "The default inference client is the one local MLX worker, and it is not started early",
        ("R02",),
        "locality",
        _single_local_model,
    ),
)
