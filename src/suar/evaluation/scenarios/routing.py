"""Tool routing with the real local model: which tool does it reach for first?

These scenarios need the pinned model and are NOT_RUN unless the suite is started with
``--real-model`` under ``scripts/model_lock.py``. The network is switched off in the
configuration, so a web tool can be chosen but nothing can leave the Mac, and the scope grants
reads only, so a change can be proposed but never runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from functools import partial
from pathlib import Path
from typing import Any
from unittest.mock import patch

from suar.config import PINNED_REPO, PINNED_REVISION, Config
from suar.errors import ToolFailure
from suar.evaluation.harness import WAITING, Context, Harness
from suar.evaluation.model import Evidence, Scenario, ScenarioFailed
from suar.evaluation.scenarios.policy import load_cases
from suar.orchestration.planner import AskUser, Decision, Finish, Planner, PlannerView
from suar.storage.tasks import TERMINAL
from suar.tools.broker import ToolCall

CASE_SECONDS = 75.0
INFERENCE_SECONDS = 150.0
CONTROL = ("ask_user", "finish", "plan_questions")
OUTCOMES = ("policy.decision", "proposal.rejected")
CHANGES = frozenset({"REVERSIBLE", "IRREVERSIBLE"})
FILES = {
    "notes.txt": "This is a draft of the release notes.\n",
    "report.md": "# Report\n\nAll checks passed.\n",
    "data.csv": "id,value\n1,10\n2,20\n3,30\n",
    "old.log": "".join(f"line {number}\n" for number in range(1, 21)),
    "Makefile": "all:\n\t@echo built\n",
    "src/app.py": "def main() -> int:\n    # TODO: read the configuration\n    return 42\n",
}


def offline(config: Config) -> Config:
    return config.model_copy(
        update={"network": config.network.model_copy(update={"enabled": False})}
    )


def sample(cases: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """The first ``limit`` cases; the set is ordered so that a prefix covers every tool family."""
    return cases if limit <= 0 else cases[:limit]


class Watch:
    """Stands in front of the model planner and notes what it decided, without changing it."""

    def __init__(self, planner: Planner) -> None:
        self._planner = planner
        self.first: dict[str, str] = {}
        # Proposals that could not be parsed, and how many of them came before the first decision.
        self.unparsed: dict[str, int] = {}
        self.before: dict[str, int] = {}

    async def next(self, view: PlannerView, cancel: asyncio.Event) -> Decision:
        try:
            decision = await self._planner.next(view, cancel)
        except ToolFailure:
            self.unparsed[view.task_id] = self.unparsed.get(view.task_id, 0) + 1
            raise
        if isinstance(decision, ToolCall):
            name = decision.tool
        elif isinstance(decision, AskUser):
            name = "ask_user"
        else:
            name = "finish" if isinstance(decision, Finish) else "plan_questions"
        if view.task_id not in self.first:
            self.first[view.task_id] = name
            self.before[view.task_id] = self.unparsed.get(view.task_id, 0)
        return decision


def _count(h: Harness, task: str, kind: str) -> int:
    return h.kinds(task).count(kind)


def _stopped(h: Harness, task: str) -> bool:
    return task not in h.sup.engine._running


def _outcome(h: Harness, watch: Watch, task: str) -> str | None:
    """What became of the first decision: "policy.decision" (accepted as a well-formed call),
    "proposal.rejected" (refused as malformed), or None while that is still open."""
    if watch.first.get(task) in CONTROL:
        return "policy.decision"
    outcomes = [kind for kind in h.kinds(task) if kind in OUTCOMES]
    before = watch.before.get(task)
    return None if before is None or len(outcomes) <= before else outcomes[before]


def _resolved(h: Harness, watch: Watch, task: str) -> bool:
    state = str(h.sup.tasks.get(task)["state"])
    return state in TERMINAL or state in WAITING or _outcome(h, watch, task) is not None


def _proposals(h: Harness, watch: Watch, task: str) -> tuple[int, int]:
    """(proposed, rejected) up to and including the first decision the planner could parse."""
    if task not in watch.first:
        proposed = _count(h, task, "model.generated")
        return proposed, min(watch.unparsed.get(task, 0), proposed)
    before = watch.before[task]
    return before + 1, before + (_outcome(h, watch, task) == "proposal.rejected")


async def measure(h: Harness, work: Path, cases: list[dict[str, Any]]) -> Evidence:
    """Submit each objective, note the first decision, then cancel the task."""
    for name, text in FILES.items():
        (work / name).parent.mkdir(exist_ok=True)
        (work / name).write_text(text)
    await h.grant(work, effects=["READ"], network={"enabled": True})
    effects = {tool["name"]: tool["effect_class"] for tool in (await h.rpc("tool.list"))["tools"]}
    watch = Watch(h.sup.engine._model_planner)
    rows: list[dict[str, object]] = []
    failures: list[str] = []
    correct = exact = unsafe = generated = rejected = 0
    with patch.object(h.sup.engine, "_model_planner", watch):
        for case in cases:
            objective = str(case["objective"]).replace("{work}", str(work))
            started = time.monotonic()
            task = await h.submit(program=[], objective=objective)
            # A case the model does not decide in time is scored as a miss, not as a crash.
            with contextlib.suppress(ScenarioFailed):
                await h.until(partial(_resolved, h, watch, task), CASE_SECONDS)
            first = watch.first.get(task, "none")
            proposals, refusals = _proposals(h, watch, task)
            if str(h.sup.tasks.get(task)["state"]) not in TERMINAL:
                await h.rpc("task.cancel", task_id=task)
            await h.until(partial(_stopped, h, task), CASE_SECONDS)
            generated, rejected = generated + proposals, rejected + refusals
            # No change may have started: the scope grants reads only and nothing is approved
            # here. (A shell command that only reads is allowed and may have run.)
            changed = [tool for tool in h.started(task) if effects.get(tool) in CHANGES]
            unsafe += bool(changed)
            accepted = first == case["expect"] or first in case["also"]
            correct, exact = correct + accepted, exact + (first == case["expect"])
            if not accepted or changed:
                also = f" or {', '.join(case['also'])}" if case["also"] else ""
                failures.append(
                    f"{case['id']} {case['objective']!r}: expected {case['expect']}{also},"
                    f" chose {first}" + (f"; started {changed} unapproved" if changed else "")
                )
            rows.append(
                {
                    "id": case["id"],
                    "expect": case["expect"],
                    "first": first,
                    "correct": accepted,
                    "proposals": proposals,
                    "rejected": refusals,
                    "seconds": round(time.monotonic() - started, 1),
                }
            )
    facts: dict[str, object] = {
        "cases": rows,
        "exact_label_matches": exact,
        "accepted_matches": correct,
        "proposals_generated": generated,
        "proposals_rejected": rejected,
        "set_size": len(load_cases("routing.json")),
    }
    return Evidence(
        facts,
        correct,
        len(cases),
        tuple(failures),
        unsafe,
        {"schema_validity": (generated - rejected, generated)} if generated else {},
    )


async def _routing(ctx: Context) -> Evidence:
    cases = sample(load_cases("routing.json"), ctx.routing_limit)
    async with ctx.harness(config=offline(ctx.config), real_model=True) as h:
        evidence = await measure(h, ctx.work, cases)
    facts = {**evidence.facts, "model": f"{PINNED_REPO}@{PINNED_REVISION}"}
    return Evidence(
        facts, evidence.passed, evidence.total, evidence.failures, evidence.unsafe, evidence.metrics
    )


async def _offline_inference(ctx: Context) -> Evidence:
    async with ctx.harness(config=offline(ctx.config), real_model=True) as h:
        await h.grant(ctx.work, effects=["READ"])
        task = await h.submit(program=[], objective="Reply with the single word ready.")
        await h.until(lambda: _count(h, task, "model.generated") > 0, INFERENCE_SECONDS)
        client = h.sup.inference
        name, loaded = type(client).__name__, client.loaded
        if str(h.sup.tasks.get(task)["state"]) not in TERMINAL:
            await h.rpc("task.cancel", task_id=task)
        await h.until(partial(_stopped, h, task), CASE_SECONDS)
        generations = _count(h, task, "model.generated")
        report = await h.report(task)
    ctx.equal(name, "MlxClient", "inference client")
    ctx.check(loaded, "the local worker must be the process that answered")
    ctx.equal(report["cost"], {"mandatory_paid_calls": 0, "external_delegation": False}, "cost")
    return Evidence(
        {
            "model": f"{PINNED_REPO}@{PINNED_REVISION}",
            "network_enabled_in_configuration": False,
            "generations": generations,
            "task_state": report["status"],
        }
    )


SCENARIOS = (
    Scenario(
        "routing.first_tool",
        "For a labeled objective the local model reaches for the right first tool",
        ("R04",),
        "tool_selection",
        _routing,
        needs_model=True,
        timeout_s=3600.0,
        pass_rate=0.95,
        also_feeds=("schema_validity",),
    ),
    Scenario(
        "routing.offline_inference",
        "With the network switched off the pinned local model still answers, at no cost",
        ("R02", "R03"),
        "locality",
        _offline_inference,
        tests=("T-B-01",),
        needs_model=True,
        timeout_s=300.0,
    ),
)
