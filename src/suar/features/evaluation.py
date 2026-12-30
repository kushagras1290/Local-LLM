"""``suar evaluate``: run the acceptance scenarios and print or write the H10 scorecard.

The suite runs in this process against throwaway homes. It never opens the owner's SUAR home and
never talks to the running supervisor, so it adds nothing to the supervisor: no tool, no method.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from suar.features import Add, Feature, Nested, Services
from suar.paths import AppPaths

NAME = "evaluation"
DEFAULT_ROUTING_CASES = 8
EXIT_PASSED = 0
EXIT_BLOCKED = 1


def build(services: Services) -> Feature:
    return Feature(NAME)


def _write(text: str, stream: Any = None) -> None:
    from suar.cli import printable

    (stream or sys.stdout).write(printable(text) + "\n")


def _summary(card: dict[str, Any]) -> list[str]:
    summary = card["summary"]
    scenarios, requirements = summary["scenarios"], summary["requirements"]
    lines = [
        "",
        f"Scenarios:    {scenarios['PASS']} passed, {scenarios['FAIL']} failed,"
        f" {scenarios['ERROR']} errors, {scenarios['NOT_RUN']} not run",
        f"Requirements: {requirements['PASS']} passed, {requirements['FAIL']} failed,"
        f" {requirements['NOT_EVALUATED_HERE']} not evaluated here",
    ]
    for item in card["requirements"]:
        lines.append(f"  {item['id']:<4} {item['status']:<19} {item['reason']}")
    lines.append("H10 metrics:")
    for metric in card["metrics"]:
        lines.append(f"  {metric['title']:<34} {metric['display']:<24} target: {metric['target']}")
    lines.append(f"Release gate: {summary['release_gate']} ({summary['release_gate_meaning']})")
    return lines


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--out", metavar="DIR", help="write scorecard.json and scorecard.md here")
    parser.add_argument(
        "--only",
        nargs="+",
        action="extend",
        default=[],
        metavar="ID",
        help="scenario ids, or a module prefix such as 'policy'",
    )
    parser.add_argument(
        "--real-model",
        action="store_true",
        help="also run the scenarios that need the local model (start under scripts/model_lock.py)",
    )
    parser.add_argument(
        "--routing-limit",
        type=int,
        default=DEFAULT_ROUTING_CASES,
        metavar="N",
        help="how many tool-routing cases the real model answers (0 = all)",
    )
    parser.add_argument("--core-only", action="store_true", help="leave the feature plugs out")
    parser.add_argument("--list", action="store_true", help="list the scenarios and stop")
    parser.add_argument("--json", action="store_true", help="print the scorecard as JSON")


def evaluate(options: Any, command: Sequence[str]) -> int:
    """Run the suite. Exit code 1 means a scenario, a requirement or a metric failed."""
    from suar.clock import system_clock, to_iso
    from suar.evaluation import runner, scorecard
    from suar.evaluation.model import Result

    if options.list:
        for scenario in runner.discover():
            needs = " (needs the local model)" if scenario.needs_model else ""
            _write(
                f"{scenario.id:<40} {','.join(scenario.requirements):<12} {scenario.title}{needs}"
            )
        return EXIT_PASSED
    progress = sys.stderr if options.json else sys.stdout

    def show(result: Result) -> None:
        reason = f"  {result.reason}" if result.reason else ""
        took = f"{result.duration_ms / 1000:5.1f}s"
        _write(f"{result.status:<8}{took}  {result.scenario.id}{reason}", progress)
        progress.flush()

    chosen = runner.Options(
        only=tuple(options.only),
        real_model=options.real_model,
        routing_limit=options.routing_limit,
        shipped_features=not options.core_only,
    )
    # The scenarios provoke refusals and crashes on purpose; their warnings are not the owner's.
    root = logging.getLogger("suar")
    before = (root.level, root.propagate, list(root.handlers))
    root.handlers, root.propagate = [logging.NullHandler()], False
    started = to_iso(system_clock())
    try:
        results = runner.run_suite(chosen, show)
    finally:
        root.setLevel(before[0])
        root.propagate, root.handlers = before[1], before[2]
    card: dict[str, Any] = scorecard.build(
        results,
        command=[part.replace(str(Path.home()), "~") for part in command],
        started_utc=started,
        finished_utc=to_iso(system_clock()),
        real_model=options.real_model,
        shipped_features=not options.core_only,
    )
    if options.json:
        _write(json.dumps(card, indent=2, ensure_ascii=False))
    else:
        for line in _summary(card):
            _write(line)
    if options.out:
        for path in scorecard.write(card, Path(options.out).expanduser()):
            _write(f"wrote {path}", progress)
    return EXIT_BLOCKED if card["summary"]["release_gate"] == "BLOCKED" else EXIT_PASSED


def _cmd_evaluate(options: Any, paths: AppPaths) -> int:
    # ``paths`` is the owner's home; the suite must not use it.
    return evaluate(options, ["suar", "evaluate", *sys.argv[2:]])


def cli(commands: Any, add: Add, nested: Nested) -> None:
    text = "Run the acceptance scenarios in throwaway homes and show the H10 scorecard"
    add_arguments(add(commands, "evaluate", _cmd_evaluate, text))


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for ``scripts/evaluate.py``: the same command without the ``suar`` wrapper."""
    from suar.errors import SuarError

    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = argparse.ArgumentParser(prog="evaluate.py", description=__doc__)
    add_arguments(parser)
    try:
        return evaluate(parser.parse_args(arguments), ["scripts/evaluate.py", *arguments])
    except SuarError as error:
        _write(f"evaluate: {error.message}", sys.stderr)
        return 2
