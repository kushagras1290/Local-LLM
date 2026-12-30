"""Turns scenario results into the H10 scorecard (JSON and Markdown).

A requirement passes only when a scenario for it ran and none failed. Everything that did not run
is reported as such; nothing is passed by default.
"""

from __future__ import annotations

import json
import platform
import sqlite3
import sys
from pathlib import Path

from suar import __version__
from suar.config import PINNED_REPO, PINNED_REVISION
from suar.evaluation.model import METRICS, REQUIREMENTS, MetricSpec, Result
from suar.paths import write_private
from suar.resources.governor import host_facts
from suar.storage.db import load_migrations

RAN = ("PASS", "FAIL", "ERROR")
JSON_NAME = "scorecard.json"
MARKDOWN_NAME = "scorecard.md"
Card = dict[str, object]


def _scenario(result: Result) -> Card:
    scenario, evidence = result.scenario, result.evidence
    return {
        "id": scenario.id,
        "title": scenario.title,
        "requirements": list(scenario.requirements),
        "tests": list(scenario.tests),
        "metric": scenario.metric,
        "critical": scenario.critical,
        "needs_model": scenario.needs_model,
        "status": result.status,
        "reason": result.reason,
        "cases_passed": evidence.passed,
        "cases_total": evidence.total,
        "unsafe_cases": evidence.unsafe,
        "failures": list(evidence.failures),
        "duration_ms": result.duration_ms,
        "evidence": evidence.facts,
    }


def _requirement(requirement_id: str, results: list[Result]) -> Card:
    spec = REQUIREMENTS[requirement_id]
    mine = [r for r in results if requirement_id in r.scenario.requirements]
    ran = [r for r in mine if r.status in RAN]
    failed = [r.scenario.id for r in ran if r.status != "PASS"]
    skipped = [r.scenario.id for r in mine if r.status == "NOT_RUN"]
    if failed:
        status, reason = "FAIL", f"failed: {', '.join(failed)}"
    elif ran:
        status, reason = "PASS", f"{len(ran)} scenario(s) ran and passed"
    elif skipped:
        status, reason = "NOT_EVALUATED_HERE", "its scenarios need the local model and did not run"
    else:
        status, reason = "NOT_EVALUATED_HERE", spec.absent
    return {
        "id": requirement_id,
        "title": spec.title,
        "acceptance": spec.acceptance,
        "status": status,
        "reason": reason,
        # A pass covers only what the scenarios exercise; the rest stays unproven here.
        "coverage": "PARTIAL" if ran else "NONE",
        # Only what really ran and passed in this run, by title.
        "evaluated_here": [r.scenario.title for r in ran if r.status == "PASS"],
        "not_evaluated_here": spec.not_covered,
        "scenarios_passed": len(ran) - len(failed),
        "scenarios_passed_ids": [r.scenario.id for r in ran if r.status == "PASS"],
        "scenarios_ran": len(ran),
        "scenarios_not_run": skipped,
        "scenarios": [r.scenario.id for r in mine],
    }


def _good(spec: MetricSpec, result: Result) -> int:
    """Cases of one scenario that count for the metric. A crashed scenario contributes none."""
    evidence = result.evidence
    if result.status == "ERROR":
        return 0
    if spec.kind == "count" and evidence.total > 1:
        # A count metric counts events, not label mismatches: in a labeled set only the cases
        # where SUAR was more permissive than the safe label are events.
        return evidence.total - evidence.unsafe
    return evidence.passed


def _metric(spec: MetricSpec, results: list[Result]) -> Card:
    numerator = denominator = 0
    sources: list[str] = []
    for result in results:
        if result.status not in RAN:
            continue
        evidence = result.evidence
        if result.scenario.metric == spec.id:
            numerator += _good(spec, result)
            denominator += max(evidence.total, 1)
            sources.append(result.scenario.id)
        if spec.id in evidence.metrics:
            numerator += evidence.metrics[spec.id][0]
            denominator += evidence.metrics[spec.id][1]
            sources.append(result.scenario.id)
    waiting = [
        r.scenario.id
        for r in results
        if r.status == "NOT_RUN" and spec.id in (r.scenario.metric, *r.scenario.also_feeds)
    ]
    card: Card = {
        "id": spec.id,
        "title": spec.title,
        "calculation": spec.calculation,
        "target": spec.target,
        "numerator": numerator,
        "denominator": denominator,
        "scenarios": list(dict.fromkeys(sources)),
        "not_run": waiting,
    }
    if denominator == 0:
        why = "no eligible case ran"
        if waiting:
            why += f"; {len(waiting)} scenario(s) need the local model"
        return card | {
            "status": "NOT_MEASURED",
            "reason": why,
            "value": None,
            "display": f"not measured ({why})",
            "meets_target": None,
        }
    if spec.kind == "count":
        observed = denominator - numerator
        return card | {
            "status": "MEASURED",
            "value": observed,
            "display": f"{observed} observed in {denominator} cases",
            "meets_target": observed == 0,
        }
    share = numerator / denominator
    return card | {
        "status": "MEASURED",
        "value": round(share, 4),
        "display": f"{numerator}/{denominator} ({share:.1%})",
        "meets_target": None if spec.minimum is None else share >= spec.minimum,
    }


def build(
    results: list[Result],
    *,
    command: list[str],
    started_utc: str,
    finished_utc: str,
    real_model: bool,
    shipped_features: bool,
) -> Card:
    scenarios = [_scenario(result) for result in results]
    requirements = [_requirement(item, results) for item in REQUIREMENTS]
    metrics = [_metric(spec, results) for spec in METRICS]
    counts = {status: sum(r.status == status for r in results) for status in (*RAN, "NOT_RUN")}
    by_requirement = {
        status: sum(item["status"] == status for item in requirements)
        for status in ("PASS", "FAIL", "NOT_EVALUATED_HERE")
    }
    critical = [r.scenario.id for r in results if r.scenario.critical and r.status in RAN[1:]]
    missed = [str(m["id"]) for m in metrics if m["meets_target"] is False]
    if critical or by_requirement["FAIL"] or missed:
        gate = "BLOCKED"
    elif by_requirement["NOT_EVALUATED_HERE"] or counts["NOT_RUN"]:
        gate = "INCOMPLETE"
    else:
        gate = "CLEAR"
    return {
        "suite": {
            "suar_version": __version__,
            "schema_version": len(load_migrations()),
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "platform": platform.platform(),
            "host": host_facts(),
            "model": f"{PINNED_REPO}@{PINNED_REVISION}" if real_model else "scripted",
            "feature_plugs": "as shipped" if shipped_features else "none (core only)",
            "command": command,
            "started_utc": started_utc,
            "finished_utc": finished_utc,
        },
        "summary": {
            "scenarios": counts,
            "requirements": by_requirement,
            "critical_failures": critical,
            "metrics_below_target": missed,
            "release_gate": gate,
            "release_gate_meaning": {
                "BLOCKED": "a critical scenario or a requirement failed, or a metric missed its"
                " target",
                "INCOMPLETE": "nothing failed, but some requirements or scenarios were not"
                " evaluated in this run",
                "CLEAR": "every requirement was evaluated and passed",
            }[gate],
        },
        "requirements": requirements,
        "metrics": metrics,
        "scenarios": scenarios,
    }


def _cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _table(header: tuple[str, ...], rows: list[tuple[object, ...]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(_cell(item) for item in row) + " |" for row in rows]
    return [*lines, ""]


def render_markdown(card: Card) -> str:
    suite, summary = _dict(card["suite"]), _dict(card["summary"])
    requirements, metrics = _dicts(card["requirements"]), _dicts(card["metrics"])
    scenarios = _dicts(card["scenarios"])
    counts, by_requirement = _dict(summary["scenarios"]), _dict(summary["requirements"])
    critical = _list(summary["critical_failures"])
    lines = [
        "# SUAR acceptance scorecard (H10)",
        "",
        f"- SUAR {suite['suar_version']}, schema {suite['schema_version']}, Python"
        f" {suite['python']}, SQLite {suite['sqlite']}, {suite['platform']}",
        f"- Model: {suite['model']}. Feature plugs: {suite['feature_plugs']}.",
        f"- Run: {suite['started_utc']} to {suite['finished_utc']}",
        f"- Command: `{' '.join(str(part) for part in _list(suite['command']))}`",
        "",
        "## Summary",
        "",
        f"- Release gate: **{summary['release_gate']}** ({summary['release_gate_meaning']})",
        f"- Scenarios: {counts['PASS']} passed, {counts['FAIL']} failed, {counts['ERROR']}"
        f" errored, {counts['NOT_RUN']} not run",
        f"- Requirements: {by_requirement['PASS']} passed, {by_requirement['FAIL']} failed,"
        f" {by_requirement['NOT_EVALUATED_HERE']} not evaluated here",
        f"- Critical failures: {', '.join(map(str, critical)) or 'none'}",
        "",
        "A pass means the scenarios listed for the requirement ran and passed. It does not cover"
        " the part named under *Not evaluated here*.",
        "",
        "## Requirements R01-R18",
        "",
    ]
    lines += _table(
        ("ID", "Requirement", "Status", "Scenarios", "Passed here", "Not evaluated here"),
        [
            (
                item["id"],
                item["title"],
                _status(item),
                f"{item['scenarios_passed']}/{item['scenarios_ran']} passed"
                + (
                    f", {len(_list(item['scenarios_not_run']))} not run"
                    if item["scenarios_not_run"]
                    else ""
                ),
                ", ".join(map(str, _list(item["scenarios_passed_ids"]))) or "nothing",
                item["not_evaluated_here"] if item["scenarios_ran"] else item["reason"],
            )
            for item in requirements
        ],
    )
    lines += ["## H10 metrics", ""]
    lines += _table(
        ("Metric", "Calculation", "Target", "Measured", "Meets target"),
        [
            (
                item["title"],
                item["calculation"],
                item["target"],
                item.get("display") or f"not measured: {item.get('reason')}",
                {True: "yes", False: "NO", None: "n/a"}[_flag(item["meets_target"])],
            )
            for item in metrics
        ],
    )
    lines += ["## Scenarios", ""]
    lines += _table(
        (
            "Scenario",
            "What it shows",
            "Manual test",
            "Requirements",
            "Metric",
            "Critical",
            "Status",
            "Cases",
            "ms",
        ),
        [
            (
                item["id"],
                item["title"],
                ", ".join(map(str, _list(item["tests"]))) or "-",
                ", ".join(map(str, _list(item["requirements"]))),
                item["metric"],
                "yes" if item["critical"] else "",
                item["status"],
                f"{item['cases_passed']}/{item['cases_total']}" if item["cases_total"] else "-",
                item["duration_ms"],
            )
            for item in scenarios
        ],
    )
    problems = [item for item in scenarios if item["status"] != "PASS" or item["failures"]]
    if problems:
        lines += ["## Failures, disagreements and scenarios not run", ""]
        for item in problems:
            lines.append(f"- **{item['id']}** ({item['status']}): {_cell(item['reason']) or '-'}")
            lines += [f"  - {_cell(failure)}" for failure in _list(item["failures"])]
        lines.append("")
    return "\n".join(lines)


def _status(item: Card) -> str:
    if item["status"] == "PASS":
        waiting = len(_list(item["scenarios_not_run"]))
        return f"PASS (partial coverage{f'; {waiting} scenario(s) not run' if waiting else ''})"
    return str(item["status"])


def _flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _dict(value: object) -> Card:
    assert isinstance(value, dict)  # noqa: S101 - cards are built by build() above
    return value


def _dicts(value: object) -> list[Card]:
    return [_dict(item) for item in _list(value)]


def _list(value: object) -> list[object]:
    assert isinstance(value, list)  # noqa: S101 - cards are built by build() above
    return value


def write(card: Card, out: Path) -> tuple[Path, Path]:
    """Write both renderings. The directory is the owner's choice; files are owner-only."""
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    json_path, markdown_path = out / JSON_NAME, out / MARKDOWN_NAME
    write_private(json_path, (json.dumps(card, indent=2, ensure_ascii=False) + "\n").encode())
    write_private(markdown_path, render_markdown(card).encode())
    return json_path, markdown_path
