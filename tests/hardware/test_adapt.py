"""One small real adaptation pilot on the pinned model. Select with ``-m hardware``.

It trains a real LoRA adapter in the real sandboxed trainer process on a few dozen examples,
scores it against the base model with real generations, and takes it through activation and
rollback. The numbers are written to ``SUAR_ADAPT_PILOT_REPORT`` when that is set.

The test asserts the mechanics. Whether the adapter helps is a measurement: both outcomes of the
gate are accepted here and recorded.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import suar
from conftest import Harness, call
from suar.adapt.dataset import family_of, split_of
from suar.adapt.jobs import Host, trainer_command
from suar.adapt.service import Adapt
from suar.config import Config
from suar.errors import Conflict, ServiceUnavailable
from suar.features import Feature, Services
from suar.features import adapt as plug
from suar.inference.client import Adapter, Generation, MlxClient
from suar.paths import AppPaths
from suar.supervisor.service import Supervisor

pytestmark = [
    pytest.mark.hardware,
    pytest.mark.skipif(
        not Config(schema_version=1).model_directory().is_dir(),
        reason="the pinned model is not installed; run scripts/fetch_model.sh",
    ),
]

SOURCE = Path(suar.__file__).resolve().parents[1]
NAMES = (
    "atlas birch cobalt delta ember fjord garnet harbor indigo juniper kestrel lumen maple nimbus "
    "onyx pollen quartz raven sable tundra umber violet willow xenon yarrow zephyr amber basalt "
    "cedar dune echo flint glacier heron iris jasper kelp lotus mesa nova opal pine quill reef "
    "slate thistle urchin vertex wren yucca zinc"
).split()
# Two conventions of this owner that the base model cannot know: where a project's standup notes
# live, and where its notes folder is. (objective, tool, path below the root, train, held out)
CONVENTIONS = (
    ("Open the standup notes for project {name}.", "files.read", "projects/{name}/STANDUP.md", 16),
    ("Show the notes folder of project {name}.", "files.list", "projects/{name}/notes", 9),
)
HELDOUT_EACH = (4, 3)
PILOT: dict[str, object] = {
    "iterations": 30,
    "learning_rate": 0.00005,
    "save_every": 10,
    "max_sequence_tokens": 2048,
    "time_limit_seconds": 600,
    "evaluation_max_tokens": 160,
    # This Mac may be on battery when the pilot runs; the report records which it was.
    "allow_battery": True,
}


def in_tree(command: list[str]) -> list[str]:
    """Start the same module from this source tree.

    A child started with ``-I -m`` imports whatever the environment's editable install points
    at, which in a shared environment may be another checkout.
    """
    at = command.index("-m")
    boot = (
        f"import sys, runpy; sys.path.insert(0, {str(SOURCE)!r}); "
        f"runpy.run_module({command[at + 1]!r}, run_name='__main__')"
    )
    return [*command[:at], "-c", boot, *command[at + 2 :]]


class PilotClient(MlxClient):
    """The real worker, with a scripted planner while the example tasks are being made."""

    scripted: Callable[[list[dict[str, str]]], str] | None = None

    def _command(self, scratch: Path) -> list[str]:
        return in_tree(super()._command(scratch))

    async def generate(self, messages: list[dict[str, str]], **options: Any) -> Generation:
        if self.scripted is not None:
            return Generation(self.scripted(messages), 0, 0, {"finish_reason": "stop"})
        return await super().generate(messages, **options)


def decides(tool: str, path: Path) -> Callable[[list[dict[str, str]]], str]:
    def reply(messages: list[dict[str, str]]) -> str:
        if any(message["role"] == "tool" for message in messages):
            return call("finish", summary="Done.", evidence=[1])
        return call(tool, path=str(path))

    return reply


def chosen(work: Path) -> list[tuple[str, str, Path, str]]:
    """(objective, tool, path, split) for every example: fixed names, the feature's own split."""
    result = []
    for (objective, tool, relative, train), heldout in zip(CONVENTIONS, HELDOUT_EACH, strict=True):
        wanted = {"TRAIN": train, "HELDOUT": heldout}
        for name in NAMES:
            text = objective.format(name=name)
            split = split_of(family_of(text), 20)
            if wanted[split]:
                wanted[split] -= 1
                result.append((text, tool, work / relative.format(name=name), split))
        assert not any(wanted.values()), wanted
    return result


async def until(done: Callable[[], bool], seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.5)


def test_a_real_adapter_is_trained_evaluated_activated_and_rolled_back(
    config: Config, paths: AppPaths, work: Path
) -> None:
    seen: dict[str, Adapt] = {}
    measured: dict[str, Any] = {"settings": PILOT}

    def build(services: Services) -> Feature:
        def trainer(job: Path) -> list[str]:
            return in_tree(trainer_command(services.config, services.paths, job))

        def clients(adapter: Adapter | None) -> MlxClient:
            client = PilotClient(services.config, services.paths)
            client.adapter = lambda: adapter
            return client

        seen["adapt"] = plug.assemble(services, trainer=trainer, clients=clients)
        return plug.feature(seen["adapt"])

    async def generate(client: PilotClient, example: Any) -> dict[str, object]:
        reply = await client.generate(
            example.messages,
            tools=example.tools,
            thinking=False,
            max_tokens=160,
            think_tokens=0,
            cancel=asyncio.Event(),
        )
        return {
            "wanted": example.completion,
            "reply": reply.text,
            "adapter_sha256": client.info.get("adapter_sha256"),
        }

    async def scenario() -> None:
        pilot = config.model_copy(update={"features": {"adapt": PILOT}})
        client = PilotClient(pilot, paths)
        h = Harness(pilot, paths, "unused")
        h.sup = Supervisor(pilot, paths, inference=client, features=[build])
        async with h:
            adapt = seen["adapt"]
            await h.grant(work, capabilities=["files.read", "files.list"])
            measured["on_battery"] = Host(paths.root).on_battery()

            # -- the dataset: tasks the owner marks good, one at a time -------------------------
            for objective, tool, path, _split in chosen(work):
                if tool == "files.read":
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text("Yesterday: review. Today: release notes.\n")
                else:
                    path.mkdir(parents=True)
                    (path / "ideas.md").write_text("ideas\n")
                client.scripted = decides(tool, path)
                task = await h.submit(program=[], objective=objective)
                assert await h.settle(task) == "SUCCEEDED"
                await h.rpc("adapt.mark", task_id=task)
            client.scripted = None
            listed = await h.rpc("adapt.dataset.list")
            measured["dataset"] = {
                key: listed[key] for key in ("train", "heldout", "dataset_sha256")
            }
            assert listed["train"] == 25 and listed["heldout"] == 7

            # -- training: the real trainer process, under the real host signals ----------------
            started = time.monotonic()
            job = await h.rpc("adapt.train.start")
            with pytest.raises(ServiceUnavailable) as reserved:
                await client.warm()
            assert reserved.value.details["reason"] == "MODEL_RESERVED"
            await until(lambda: adapt.jobs.status(job["job_id"])["state"] != "RUNNING", 700)
            await until(lambda: adapt.slot.holder is None, 30)
            status = adapt.jobs.status(job["job_id"])
            measured["training"] = {"wall_seconds": round(time.monotonic() - started, 1), **status}
            assert status["state"] == "SUCCEEDED", status
            adapter_id = str(status["adapter_id"])
            manifest = (await h.rpc("adapt.show", adapter_id=adapter_id))["manifest"]
            measured["manifest"] = manifest
            metrics = manifest["metrics"]
            assert metrics["iterations"] == 30
            assert metrics["peak_memory_bytes"] < 12 * 1024**3
            assert adapt.adapters.active_id() == "base"  # training activates nothing

            # -- evaluation: both configurations answer the suite and the held-out examples -----
            started = time.monotonic()
            evaluation = await h.rpc("adapt.evaluate", adapter_id=adapter_id)
            identifier = evaluation["evaluation_id"]
            await until(lambda: adapt.evaluation(identifier)["state"] != "RUNNING", 1200)
            await until(lambda: adapt.slot.holder is None, 30)
            outcome = adapt.evaluation(identifier)
            measured["evaluation"] = {
                "wall_seconds": round(time.monotonic() - started, 1),
                **outcome,
            }
            assert outcome["state"] == "DONE", outcome
            assert adapt.adapters.active_id() == "base"  # a passing gate activates nothing either

            # -- activation and rollback --------------------------------------------------------
            example = adapt.dataset.examples("HELDOUT")[0]
            weights = manifest["files"]["adapters.safetensors"]["sha256"]
            if not outcome["passed"]:
                with pytest.raises(Conflict):
                    await h.rpc("adapt.activate", adapter_id=adapter_id)
                assert adapt.adapters.active_id() == "base"
                measured["round_trip"] = "not run: the gate rejected the candidate"
                return
            measured["before"] = await generate(client, example)
            assert measured["before"]["adapter_sha256"] is None
            activated = await h.rpc("adapt.activate", adapter_id=adapter_id)
            assert activated["active"] == adapter_id and not client.loaded
            measured["active"] = await generate(client, example)
            assert measured["active"]["adapter_sha256"] == weights
            # A whole task through the supervisor with the adapter loaded, on an unseen project.
            target = work / "projects" / "orchid" / "STANDUP.md"
            target.parent.mkdir(parents=True)
            target.write_text("Yesterday: planning. Today: the port is 48213.\n")
            task = await h.submit(
                program=[], objective="Open the standup notes for project orchid."
            )
            state = await h.settle(task, 120)
            report = await h.report(task) if state == "SUCCEEDED" else {}
            measured["task_with_adapter"] = {
                "state": state,
                "actions": [
                    [action["tool"], action.get("status")] for action in report.get("actions", [])
                ],
                "summary": report.get("summary"),
            }
            undone = await h.rpc("adapt.rollback")
            assert undone == {"rolled_back": adapter_id, "active": "base"}
            assert not client.loaded and adapt.adapters.resolve() is None
            measured["after"] = await generate(client, example)
            assert measured["after"]["adapter_sha256"] is None
            # The exact previous state: the same weights give the same greedy reply as before.
            assert measured["after"]["reply"] == measured["before"]["reply"]
            measured["round_trip"] = "done"
            await client.unload()

    try:
        asyncio.run(asyncio.wait_for(scenario(), 2400))
    finally:
        target = os.environ.get("SUAR_ADAPT_PILOT_REPORT")
        if target:
            Path(target).write_text(json.dumps(measured, indent=2, default=str) + "\n")
