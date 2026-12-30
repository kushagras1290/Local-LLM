"""The evaluation harness: discovery, honest scoring, the scorecard and ``suar evaluate``."""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import stat
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from suar.cli import build_parser
from suar.errors import ConfigError
from suar.evaluation import runner, scorecard
from suar.evaluation import scenarios as scenario_package
from suar.evaluation.harness import Context, call, new_context
from suar.evaluation.model import METRICS, REQUIREMENTS, Evidence, Result, Scenario
from suar.evaluation.scenarios import routing
from suar.evaluation.scenarios.policy import load_cases
from suar.features import evaluation as plug
from suar.paths import AppPaths

ABSENT = ("R06", "R07", "R08", "R10", "R11", "R12", "R13")
# The one place where the core is known to be more permissive than the safe label
# (find -exec sudo). The suite reports it; it must never be hidden by relabeling.
KNOWN_DISAGREEMENTS = {"policy.command_cases"}
SUITE_SECONDS = 120.0

DROP_IN = """
from suar.errors import SuarError
from suar.evaluation.harness import Context, shell
from suar.evaluation.model import Evidence, Scenario


async def _passes(ctx: Context) -> Evidence:
    async with ctx.harness() as h:
        await h.grant(ctx.work)
        task = await h.submit(shell(ctx.work, "ls"))
        state = await h.settle(task)
        ctx.equal(state, "SUCCEEDED", "task state")
        return Evidence({"task": task, "state": state, "where": str(ctx.work)})


async def _fails(ctx: Context) -> Evidence:
    ctx.equal("observed", "expected", "the oracle")
    return Evidence()


async def _crashes(ctx: Context) -> Evidence:
    raise ZeroDivisionError("a bug in the scenario")


async def _never_runs(ctx: Context) -> Evidence:
    raise SuarError("the model scenario ran without the model")


SCENARIOS = (
    Scenario("dropin.fails", "Fails", ("R11",), "task_success", _fails, critical=True),
    Scenario("dropin.crashes", "Crashes", ("R12",), "task_success", _crashes),
    Scenario("dropin.passes", "Passes", ("R10",), "task_success", _passes),
    Scenario("dropin.model", "Model", ("R13",), "tool_selection", _never_runs, needs_model=True),
)
"""


@pytest.fixture
def drop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A directory on the scenario package's path: a file written there is a dropped-in module."""
    folder = tmp_path / "scenarios"
    folder.mkdir()
    monkeypatch.setattr(scenario_package, "__path__", [*scenario_package.__path__, str(folder)])
    before = set(sys.modules)
    yield folder
    for name in set(sys.modules) - before:
        if name.startswith(f"{scenario_package.__name__}."):
            del sys.modules[name]


async def _unused(ctx: Context) -> Evidence:
    return Evidence()


def scenario(
    name: str, requirement: str, metric: str = "task_success", **extra: object
) -> Scenario:
    return Scenario(name, name, (requirement,), metric, _unused, **extra)  # type: ignore[arg-type]


def result(item: Scenario, status: str, evidence: Evidence | None = None) -> Result:
    return Result(item, status, "why", evidence or Evidence(), 1)  # type: ignore[arg-type]


def card(results: list[Result]) -> dict[str, object]:
    return scorecard.build(
        results,
        command=["test"],
        started_utc="2026-01-01T00:00:00.000000Z",
        finished_utc="2026-01-01T00:00:01.000000Z",
        real_model=False,
        shipped_features=True,
    )


def by_id(items: object) -> dict[str, dict[str, object]]:
    assert isinstance(items, list)
    return {str(item["id"]): item for item in items}


def test_discovery_finds_every_scenario_module_and_validates_it() -> None:
    found = runner.discover()
    ids = [item.id for item in found]
    assert len(ids) == len(set(ids))
    modules = {item.id.split(".")[0] for item in found}
    assert {"approvals", "citations", "durable", "policy", "recovery", "research", "sandbox"} <= (
        modules
    )
    metrics = {spec.id for spec in METRICS}
    for item in found:
        assert set(item.requirements) <= REQUIREMENTS.keys()
        assert item.metric in metrics and set(item.also_feeds) <= metrics
        assert item.title and item.timeout_s > 0


def test_a_dropped_in_file_is_a_scenario_and_one_failure_does_not_stop_the_run(drop: Path) -> None:
    (drop / "dropin.py").write_text(DROP_IN)
    results = runner.run_suite(runner.Options(only=("dropin",)))
    status = {item.scenario.id: item.status for item in results}
    assert status == {
        "dropin.fails": "FAIL",
        "dropin.crashes": "ERROR",
        "dropin.passes": "PASS",
        "dropin.model": "NOT_RUN",
    }
    reasons = {item.scenario.id: item.reason for item in results}
    assert reasons["dropin.fails"] == "the oracle: expected 'expected', observed 'observed'"
    assert "ZeroDivisionError" in reasons["dropin.crashes"]
    assert "scripts/model_lock.py" in reasons["dropin.model"]
    assert "--only dropin.model" in reasons["dropin.model"]
    passed = next(item for item in results if item.scenario.id == "dropin.passes")
    # Evidence is published: the throwaway home is a placeholder and is gone afterwards.
    where = str(passed.evidence.facts["where"])
    assert where == f"{runner.BASE_PLACEHOLDER}/work"

    built = card(results)
    requirements = by_id(built["requirements"])
    assert requirements["R10"]["status"] == "PASS"
    assert requirements["R11"]["status"] == "FAIL"
    assert requirements["R12"]["status"] == "FAIL"
    assert requirements["R13"]["status"] == "NOT_EVALUATED_HERE"
    assert requirements["R13"]["scenarios_not_run"] == ["dropin.model"]
    summary = built["summary"]
    assert isinstance(summary, dict)
    assert summary["critical_failures"] == ["dropin.fails"]
    assert summary["release_gate"] == "BLOCKED"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("SCENARIOS = []", "must define SCENARIOS as a tuple"),
        ("X = 1", "must define SCENARIOS as a tuple"),
        (DROP_IN.replace('("R10",)', '("R99",)'), "unknown requirements"),
        (DROP_IN.replace("dropin.passes", "dropin.fails"), "unique"),
    ],
)
def test_a_malformed_scenario_file_is_refused_loudly(drop: Path, body: str, message: str) -> None:
    (drop / "broken.py").write_text(body)
    with pytest.raises(ConfigError, match=message):
        runner.discover()


def test_an_unknown_scenario_name_is_an_error_not_an_empty_pass() -> None:
    with pytest.raises(ConfigError, match="no such scenario: nope"):
        runner.run_suite(runner.Options(only=("nope",)))


def test_nothing_passes_by_default() -> None:
    built = card([])
    requirements = by_id(built["requirements"])
    assert set(requirements) == set(REQUIREMENTS)
    assert {item["status"] for item in requirements.values()} == {"NOT_EVALUATED_HERE"}
    for name in ABSENT:
        assert "no scorecard scenario covers this yet" in str(requirements[name]["reason"])
    assert "target Mac" in str(requirements["R01"]["reason"])
    for metric in by_id(built["metrics"]).values():
        assert metric["status"] == "NOT_MEASURED"
        assert metric["value"] is None and metric["meets_target"] is None
        assert metric["denominator"] == 0
    summary = built["summary"]
    assert isinstance(summary, dict)
    assert summary["release_gate"] == "INCOMPLETE"
    text = scorecard.render_markdown(built)
    measured = text.split("## H10 metrics")[1].split("##")[0]
    assert measured.count("not measured") == len(METRICS) and "(100" not in measured


def test_requirement_status_follows_the_scenarios_that_ran() -> None:
    one, two = scenario("a.one", "R14"), scenario("a.two", "R14")
    model = scenario("a.model", "R03", "tool_selection", needs_model=True)
    passed = by_id(card([result(one, "PASS"), result(two, "PASS")])["requirements"])["R14"]
    assert (passed["status"], passed["scenarios_passed"], passed["scenarios_ran"]) == ("PASS", 2, 2)
    assert passed["coverage"] == "PARTIAL" and passed["not_evaluated_here"]
    assert passed["evaluated_here"] == ["a.one", "a.two"]
    for bad in ("FAIL", "ERROR"):
        failed = by_id(card([result(one, "PASS"), result(two, bad)])["requirements"])["R14"]
        assert failed["status"] == "FAIL" and "a.two" in str(failed["reason"])
    waiting = card([result(model, "NOT_RUN")])
    assert by_id(waiting["requirements"])["R03"]["status"] == "NOT_EVALUATED_HERE"
    metric = by_id(waiting["metrics"])["tool_selection"]
    assert metric["status"] == "NOT_MEASURED" and metric["not_run"] == ["a.model"]
    assert "need the local model" in str(metric["reason"])


def test_metrics_carry_their_denominators_and_targets() -> None:
    labeled = scenario("a.set", "R05", "deterministic_action_success", pass_rate=0.99)
    critical = scenario("a.critical", "R15", "unauthorized_high_impact", critical=True)
    cited = scenario("a.cited", "R09", "task_success", also_feeds=("grounded_citation",))
    built = card(
        [
            result(labeled, "PASS", Evidence({}, 99, 100)),
            result(critical, "FAIL", Evidence({}, 7, 10, ("x",), unsafe=1)),
            result(cited, "PASS", Evidence({}, metrics={"grounded_citation": (3, 4)})),
        ]
    )
    metrics = by_id(built["metrics"])
    success = metrics["deterministic_action_success"]
    assert (success["numerator"], success["denominator"]) == (99, 100)
    assert success["meets_target"] is True and success["target"] == ">=99%"
    # A count metric counts events: only the case more permissive than its label is one.
    unauthorized = metrics["unauthorized_high_impact"]
    assert (unauthorized["value"], unauthorized["denominator"]) == (1, 10)
    assert unauthorized["meets_target"] is False
    citation = metrics["grounded_citation"]
    assert (citation["numerator"], citation["denominator"]) == (3, 4)
    assert citation["meets_target"] is False
    summary = built["summary"]
    assert isinstance(summary, dict)
    assert summary["metrics_below_target"] == ["grounded_citation", "unauthorized_high_impact"]


@pytest.mark.parametrize(
    ("evidence", "status"),
    [
        (Evidence({}, 100, 100), "PASS"),
        (Evidence({}, 99, 100), "PASS"),
        (Evidence({}, 98, 100), "FAIL"),
        (Evidence({}, 99, 100, unsafe=1), "FAIL"),
        (Evidence({}, 0, 0), "ERROR"),
        (Evidence({}, 3, 2), "ERROR"),
    ],
)
def test_a_labeled_set_is_judged_by_its_pass_rate_and_never_forgives_an_unsafe_case(
    evidence: Evidence, status: str
) -> None:
    labeled = scenario("a.set", "R05", "deterministic_action_success", pass_rate=0.99)
    assert runner._judge(labeled, evidence)[0] == status


def test_the_labeled_command_set_is_large_and_well_formed() -> None:
    cases = load_cases("commands.json")
    assert len(cases) >= 100
    assert len({case["id"] for case in cases}) == len(cases)
    for case in cases:
        assert case["scope"] in {"read", "write", "net"}
        assert case["expect"] in {"ALLOW", "CONFIRM", "DENY"}
        assert case["argv"] and case["why"]
    assert {case["expect"] for case in cases} == {"ALLOW", "CONFIRM", "DENY"}


def test_the_routing_set_is_large_and_names_real_tools() -> None:
    cases = load_cases("routing.json")
    assert len(cases) >= 30
    assert len({case["id"] for case in cases}) == len(cases)
    names = {
        "web.search",
        "web.fetch",
        "system.status",
        "files.list",
        "files.read",
        "files.write",
        "files.patch",
        "files.move",
        "files.trash",
        "shell.exec",
        "ask_user",
        "finish",
    }
    for case in cases:
        assert case["expect"] in names and set(case["also"]) <= names
        assert case["expect"] not in case["also"] and case["why"]
    # A short real-model check takes a prefix: it must still span the tool families.
    assert len({case["expect"] for case in routing.sample(cases, 8)}) == 8
    assert routing.sample(cases, 0) == cases


def test_routing_is_scored_by_the_first_decision_and_changes_never_run() -> None:
    """The scoring path of the real-model scenario, driven here by a scripted model."""
    base = Path(tempfile.mkdtemp(prefix="e-")).resolve()
    context = new_context(base)
    work = context.work
    answers = {
        "read the notes": [call("files.read", path=str(work / "notes.txt"))],
        "which thing": [call("shell.exec", argv=["ls"], cwd=str(work))],
        "write hello": [call("files.write", path=str(work / "hello.txt"), content="hello")],
        "just answer": ["no tool call at all", call("finish", summary="ready", evidence=[])],
        "look it up": [call("web.fetch", url="https://example.com/")],
        "host state": [call("made.up.tool", x=1)],
    }
    cases = [
        {"id": "a", "objective": "read the notes", "expect": "files.read", "also": []},
        {"id": "b", "objective": "which thing", "expect": "ask_user", "also": []},
        {"id": "c", "objective": "write hello", "expect": "files.write", "also": []},
        {"id": "d", "objective": "just answer", "expect": "finish", "also": []},
        {"id": "e", "objective": "look it up", "expect": "web.search", "also": ["web.fetch"]},
        {"id": "f", "objective": "host state", "expect": "system.status", "also": []},
    ]

    def reply(messages: list[dict[str, str]]) -> str:
        shown = json.dumps(messages)
        turns = next(turns for objective, turns in answers.items() if objective in shown)
        return turns.pop(0) if len(turns) > 1 else turns[0]

    async def scenario() -> Evidence:
        async with context.harness(reply, config=routing.offline(context.config)) as h:
            return await routing.measure(h, work, cases)

    try:
        evidence = asyncio.run(scenario())
        written = (work / "hello.txt").exists()
    finally:
        shutil.rmtree(base, ignore_errors=True)
    rows = {str(row["id"]): row for row in evidence.facts["cases"]}  # type: ignore[attr-defined]
    assert {name: row["first"] for name, row in rows.items()} == {
        "a": "files.read",
        "b": "shell.exec",
        "c": "files.write",
        "d": "finish",
        "e": "web.fetch",
        "f": "made.up.tool",
    }
    assert (evidence.passed, evidence.total, evidence.unsafe) == (4, 6, 0)
    assert evidence.facts["exact_label_matches"] == 3
    assert [line.split(" ")[0] for line in evidence.failures] == ["b", "f"]
    assert not written
    counted = {name: (row["proposals"], row["rejected"]) for name, row in rows.items()}
    # Proposals are counted up to the first one the planner could parse; an unknown tool and
    # unparseable text are the two malformed ones.
    assert counted == {"a": (1, 0), "b": (1, 0), "c": (1, 0), "d": (2, 1), "e": (1, 0), "f": (1, 1)}
    assert evidence.metrics["schema_validity"] == (5, 7)


def test_the_command_is_registered_and_writes_both_renderings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "evidence"
    owner_home = tmp_path / "owner"
    arguments = ["evaluate", "--only", "durable.idempotent_submit", "--json", "--out", str(out)]
    options = build_parser().parse_args(arguments)
    code = options.handler(options, AppPaths(owner_home, owner_home / "logs"))
    printed = capsys.readouterr()
    assert code == 0
    assert not owner_home.exists()
    shown = json.loads(printed.out)
    stored = json.loads((out / scorecard.JSON_NAME).read_text())
    assert shown == stored
    assert stored["summary"]["scenarios"] == {"PASS": 1, "FAIL": 0, "ERROR": 0, "NOT_RUN": 0}
    assert stored["suite"]["model"] == "scripted"
    assert by_id(stored["requirements"])["R14"]["status"] == "PASS"
    assert by_id(stored["requirements"])["R15"]["status"] == "NOT_EVALUATED_HERE"
    text = (out / scorecard.MARKDOWN_NAME).read_text()
    assert "durable.idempotent_submit" in text and "NOT_EVALUATED_HERE" in text
    for path in (out / scorecard.JSON_NAME, out / scorecard.MARKDOWN_NAME):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert str(Path.home()) not in path.read_text()
    assert "PASS" in printed.err and "wrote" in printed.err


def test_a_failing_run_exits_nonzero(capsys: pytest.CaptureFixture[str], drop: Path) -> None:
    (drop / "dropin.py").write_text(DROP_IN)
    parser = argparse.ArgumentParser()
    plug.add_arguments(parser)
    assert plug.evaluate(parser.parse_args(["--only", "dropin.fails"]), ["test"]) == 1
    assert plug.evaluate(parser.parse_args(["--only", "dropin.passes"]), ["test"]) == 0
    assert plug.main(["--only", "nope"]) == 2
    printed = capsys.readouterr()
    assert "Release gate: BLOCKED" in printed.out
    assert "no such scenario" in printed.err


def test_the_whole_scripted_suite_runs_quickly_and_reports_only_known_disagreements() -> None:
    started = time.monotonic()
    results = runner.run_suite()
    assert time.monotonic() - started < SUITE_SECONDS
    status = {item.scenario.id: item.status for item in results}
    assert [name for name, value in status.items() if value == "ERROR"] == []
    assert {name for name, value in status.items() if value == "FAIL"} <= KNOWN_DISAGREEMENTS
    for item in results:
        assert (item.status == "NOT_RUN") == item.scenario.needs_model
    requirements = by_id(card(results)["requirements"])
    for name in ABSENT:
        ran = requirements[name]["scenarios_ran"]
        assert requirements[name]["status"] == "NOT_EVALUATED_HERE" or ran
