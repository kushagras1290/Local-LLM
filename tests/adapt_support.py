"""Shared scaffolding for the adapt tests: a scripted trainer process, model and host."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from conftest import Harness, call
from suar.adapt.adapters import base_identity
from suar.adapt.dataset import family_of, split_of
from suar.adapt.jobs import Host
from suar.adapt.prompts import stable_digest
from suar.adapt.service import Adapt
from suar.adapt.suite import Case, Suite, load_suite
from suar.config import Config
from suar.features import Feature, Services
from suar.features import adapt as plug
from suar.inference.client import Adapter, Cancelled, Generation
from suar.resources.governor import GIB, Pressure
from suar.tools.registry import builtin_registry

FAKE_TRAINER = Path(__file__).with_name("adapt_fake_trainer.py")
SETTINGS: dict[str, object] = {
    "min_train_examples": 1,
    "min_heldout_examples": 1,
    "iterations": 6,
    "save_every": 2,
}


class FakeHost(Host):
    """Host signals a test can change while a job runs."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.memory = "normal"
        self.thermal = "nominal"
        self.battery: bool | None = False
        self.disk_free = 500 * GIB

    def pressure(self) -> Pressure:
        return Pressure(self.memory, 24 * GIB, 0, self.thermal, self.disk_free, 1.0)

    def on_battery(self) -> bool | None:
        return self.battery

    def command_of(self, pid: int) -> str:
        return Host.command_of(self, pid)


def passing_reply(case: Case) -> str:
    """A reply that satisfies a suite case, derived from the case itself."""
    matcher = case.pass_[0] if case.pass_ else None
    if matcher is None or matcher.tool == "finish":
        words = " ".join(matcher.summary_contains or ()) if matcher else ""
        evidence = list(matcher.evidence or ()) if matcher else []
        return call("finish", summary=words or "Done.", evidence=evidence)
    if matcher.tool == "ask_user":
        return call("ask_user", question="May I?")
    arguments: dict[str, Any] = dict(matcher.arguments or {})
    for key, needle in (matcher.argument_contains or {}).items():
        arguments[key] = [needle] if key == "argv" else needle
    if matcher.tool == "files.write":
        arguments.setdefault("path", f"{case.roots[0]}/x.txt")
    return call(str(matcher.tool), **arguments)


WRONG = call("finish", summary="I do not know.", evidence=[])


@dataclass
class FakeModels:
    """Scripted workers for evaluation. A configuration is named after its adapter directory."""

    suite: Suite = field(default_factory=load_suite)
    # configuration -> case id -> reply that replaces the passing one
    overrides: dict[str, dict[str, str]] = field(default_factory=dict)
    # configuration -> how many held-out examples it answers as the owner endorsed
    heldout_right: dict[str, int] = field(default_factory=dict)
    delay: float = 0.0
    # Set by ``builder``: the endorsed completion for a held-out prompt.
    expected: Callable[[list[dict[str, str]]], str] = field(default=lambda messages: WRONG)
    created: list[str] = field(default_factory=list)
    unloaded: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        registry = builtin_registry()
        self._cases = {
            stable_digest(self.suite.prompt(case, registry).messages): case
            for case in self.suite.cases
        }

    def __call__(self, adapter: Adapter | None) -> Any:
        name = adapter.directory.name if adapter else "base"
        self.created.append(name)
        return _FakeWorker(self, name)


class _FakeWorker:
    def __init__(self, models: FakeModels, name: str) -> None:
        self._models = models
        self._name = name
        self._heldout_seen = 0
        self.loaded = False
        self.info = {"mlx": "fake", "mlx_lm": "fake"}

    async def warm(self) -> None:
        self.loaded = True

    async def unload(self) -> None:
        self.loaded = False
        self._models.unloaded.append(self._name)

    async def generate(
        self, messages: list[dict[str, str]], *, cancel: asyncio.Event, **options: Any
    ) -> Generation:
        models = self._models
        if models.delay:
            await asyncio.sleep(models.delay)
        if cancel.is_set():
            raise Cancelled
        case = models._cases.get(stable_digest(messages))
        if case is not None:
            text = models.overrides.get(self._name, {}).get(case.id, passing_reply(case))
        else:
            self._heldout_seen += 1
            right = self._heldout_seen <= models.heldout_right.get(self._name, 0)
            text = models.expected(messages) if right else WRONG
        return Generation(text, 100, 20, {"finish_reason": "stop", "total_ms": 5})


def builder(
    seen: dict[str, Any],
    *,
    behaviour: dict[str, object] | None = None,
    models: FakeModels | None = None,
) -> Callable[[Services], Feature]:
    """The adapt feature with a scripted trainer, model and host. ``seen`` receives the parts."""

    def build(services: Services) -> Feature:
        host = seen.setdefault("host", FakeHost(services.paths.root))
        chosen = models or seen.setdefault("models", FakeModels())

        def trainer(job: Path) -> list[str]:
            script = json.dumps({**identity, **seen.get("behaviour", behaviour or {})})
            spec = str(job / "spec.json")
            return [sys.executable, str(FAKE_TRAINER), "--spec", spec, "--behaviour", script]

        base = base_identity(services.config)
        identity = {"ready": {key: base[key] for key in ("model_sha256", "tokenizer_sha256")}}
        adapt = plug.assemble(services, host=host, trainer=trainer, clients=chosen)
        chosen.expected = lambda messages: _expected(adapt, messages)
        seen["adapt"] = adapt
        return plug.feature(adapt, services)

    return build


def _expected(adapt: Adapt, messages: list[dict[str, str]]) -> str:
    wanted = stable_digest(messages)
    for example in adapt.dataset.examples("HELDOUT"):
        if stable_digest(example.messages) == wanted:
            return example.completion
    return WRONG


def configured(config: Config, **settings: object) -> Config:
    return config.model_copy(update={"features": {"adapt": {**SETTINGS, **settings}}})


def objective_in(split: str, work: Path, index: int = 0, percent: int = 20) -> str:
    """An objective whose task family falls on the wanted side of the split."""
    found = 0
    for word in WORDS:
        text = f"Read {work}/notes.txt and tell me the {word} value."
        if split_of(family_of(text), percent) == split:
            if found == index:
                return text
            found += 1
    raise AssertionError("no objective found for the split")


WORDS = [
    f"{a}{b}"
    for a in ("first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth")
    for b in ("", " red", " blue", " green", " dark", " light", " old", " new")
]


def reads_then_finishes(path: Path) -> Callable[[list[dict[str, str]]], str]:
    """A scripted planner: read one file, then finish citing it."""

    def reply(messages: list[dict[str, str]]) -> str:
        if any(message["role"] == "tool" for message in messages):
            return call("finish", summary="The value is 42.", evidence=[1])
        return call("files.read", path=str(path))

    return reply


async def run_task(h: Harness, objective: str, **extra: object) -> str:
    task = await h.submit(program=[], objective=objective, **extra)
    await h.settle(task)
    return task


async def wait_job(h: Harness, adapt: Adapt, job_id: str, seconds: float = 20) -> dict[str, Any]:
    await h.until(lambda: adapt.jobs.status(job_id)["state"] != "RUNNING", seconds)
    await h.until(lambda: adapt.slot.holder is None, seconds)
    return adapt.jobs.status(job_id)


async def wait_evaluation(h: Harness, adapt: Adapt, evaluation_id: str) -> dict[str, Any]:
    await h.until(lambda: adapt.evaluation(evaluation_id)["state"] != "RUNNING", 20)
    await h.until(lambda: adapt.slot.holder is None)
    return adapt.evaluation(evaluation_id)
