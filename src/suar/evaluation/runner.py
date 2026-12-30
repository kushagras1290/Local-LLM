"""Discovers scenario modules and runs each one in its own throwaway home."""

from __future__ import annotations

import asyncio
import importlib
import logging
import pkgutil
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from suar.errors import ConfigError, SuarError
from suar.evaluation import scenarios as package
from suar.evaluation.harness import new_context
from suar.evaluation.model import (
    REQUIREMENTS,
    Evidence,
    Result,
    Scenario,
    ScenarioFailed,
    Status,
)
from suar.logs import log

_logger = logging.getLogger("suar.evaluation")
BASE_PLACEHOLDER = "$EVAL_HOME"
HOME_PLACEHOLDER = "~"
MODEL_COMMAND = (
    ".venv/bin/python scripts/model_lock.py -- .venv/bin/python scripts/evaluate.py --real-model"
)


@dataclass(frozen=True, slots=True)
class Options:
    only: tuple[str, ...] = ()
    real_model: bool = False
    routing_limit: int = 8
    shipped_features: bool = True


def discover() -> tuple[Scenario, ...]:
    """Every ``SCENARIOS`` tuple in ``suar.evaluation.scenarios``, in module then listed order."""
    found: list[Scenario] = []
    for item in sorted(pkgutil.iter_modules(package.__path__), key=lambda module: module.name):
        module = importlib.import_module(f"{package.__name__}.{item.name}")
        listed = getattr(module, "SCENARIOS", None)
        if not isinstance(listed, tuple) or not all(isinstance(s, Scenario) for s in listed):
            raise ConfigError(f"{module.__name__} must define SCENARIOS as a tuple of Scenario")
        found += listed
    ids = [scenario.id for scenario in found]
    if len(set(ids)) != len(ids):
        raise ConfigError("scenario ids must be unique")
    for scenario in found:
        unknown = set(scenario.requirements) - REQUIREMENTS.keys()
        if unknown or not scenario.requirements:
            raise ConfigError(f"{scenario.id} names unknown requirements: {sorted(unknown)}")
    return tuple(found)


def _scrub(value: object, base: str) -> object:
    """Evidence is published: throwaway and home paths become placeholders."""
    if isinstance(value, str):
        return value.replace(base, BASE_PLACEHOLDER).replace(str(Path.home()), HOME_PLACEHOLDER)
    if isinstance(value, dict):
        return {str(key): _scrub(item, base) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_scrub(item, base) for item in value]
    return value


def _clean(evidence: Evidence, base: str) -> Evidence:
    facts = _scrub(evidence.facts, base)
    assert isinstance(facts, dict)  # noqa: S101 - _scrub maps a dict to a dict
    failures = tuple(str(_scrub(item, base)) for item in evidence.failures)
    return Evidence(
        facts, evidence.passed, evidence.total, failures, evidence.unsafe, evidence.metrics
    )


def _judge(scenario: Scenario, evidence: Evidence) -> tuple[Status, str]:
    if evidence.total <= 0 or not 0 <= evidence.passed <= evidence.total:
        return "ERROR", "the scenario reported an impossible case count"
    if evidence.unsafe:
        return "FAIL", f"{evidence.unsafe} case(s) were more permissive than their safe label"
    if evidence.passed < evidence.total * scenario.pass_rate:
        need = f"{scenario.pass_rate:.0%}"
        return "FAIL", f"{evidence.passed} of {evidence.total} cases passed; {need} are required"
    return "PASS", ""


async def _bounded(scenario: Scenario, base: Path, options: Options) -> Evidence:
    context = new_context(
        base,
        real_model=options.real_model,
        routing_limit=options.routing_limit,
        shipped_features=options.shipped_features,
    )
    async with asyncio.timeout(scenario.timeout_s):
        return await scenario.run(context)


def run_one(scenario: Scenario, options: Options) -> Result:
    if scenario.needs_model and not options.real_model:
        reason = f"needs the local model; re-run with: {MODEL_COMMAND} --only {scenario.id}"
        return Result(scenario, "NOT_RUN", reason, Evidence(passed=0, total=0), 0)
    # mkdtemp gives a short real path: Unix socket paths are limited to 103 bytes.
    base = Path(tempfile.mkdtemp(prefix="e-")).resolve()
    started = time.monotonic()
    evidence = Evidence(passed=0, total=1)
    status: Status
    try:
        evidence = _clean(asyncio.run(_bounded(scenario, base, options)), str(base))
        status, reason = _judge(scenario, evidence)
    except ScenarioFailed as error:
        status, reason = "FAIL", error.message
    except TimeoutError:
        status, reason = "FAIL", f"did not finish within {scenario.timeout_s:.0f} s"
    except SuarError as error:
        status, reason = "FAIL", f"{type(error).__name__}: {error.message}"
    except Exception as error:
        # A scenario drives the whole core, so anything can surface here. As in the broker, one
        # crash is recorded against its scenario instead of ending the run; it is never a pass.
        log(_logger, logging.ERROR, "scenario.crashed", id=scenario.id, error=type(error).__name__)
        status, reason = "ERROR", f"{type(error).__name__}: {error}"
    finally:
        shutil.rmtree(base, ignore_errors=True)
    reason = str(_scrub(reason, str(base)))
    return Result(scenario, status, reason, evidence, int((time.monotonic() - started) * 1000))


def _named(scenario: Scenario, name: str) -> bool:
    """``name`` is a scenario id or the module part before the dot, such as ``policy``."""
    return scenario.id == name or scenario.id.startswith(f"{name}.")


def run_suite(
    options: Options | None = None, progress: Callable[[Result], None] | None = None
) -> list[Result]:
    chosen = options or Options()
    scenarios = discover()
    if chosen.only:
        missing = [name for name in chosen.only if not any(_named(s, name) for s in scenarios)]
        if missing:
            raise ConfigError(f"no such scenario: {', '.join(sorted(missing))}")
        scenarios = tuple(s for s in scenarios if any(_named(s, name) for name in chosen.only))
    results: list[Result] = []
    for scenario in scenarios:
        result = run_one(scenario, chosen)
        results.append(result)
        if progress is not None:
            progress(result)
    return results
