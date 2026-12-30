"""A real supervisor in a throwaway home, driven by a scripted (or the real) model."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from suar import features as plugins
from suar.config import Config, ExecutionConfig, ResourcesConfig
from suar.evaluation.model import ScenarioFailed
from suar.inference.client import Cancelled, Generation
from suar.paths import AppPaths
from suar.storage.tasks import TERMINAL
from suar.supervisor.service import Supervisor

WAITING = frozenset({"WAITING_APPROVAL", "WAITING_USER"})
SETTLE_SECONDS = 20.0
Reply = str | Callable[[list[dict[str, str]]], str]
Step = tuple[str, Mapping[str, object]]


def call(name: str, **arguments: object) -> str:
    """One model turn, in the wire format the planner parses."""
    body = json.dumps({"name": name, "arguments": arguments})
    return f"<tool_call>\n{body}\n</tool_call>"


def shell(work: Path, *argv: str, **extra: object) -> Step:
    return "shell.exec", {"argv": list(argv), "cwd": str(work), **extra}


class ScriptedModel:
    """Replays fixed turns and records what the planner showed it. The last turn repeats."""

    def __init__(self, *replies: Reply) -> None:
        self.replies = list(replies)
        self.seen: list[list[dict[str, str]]] = []
        self.tools: list[list[str]] = []
        self.loaded = False

    async def warm(self) -> None:
        self.loaded = True

    async def unload(self) -> None:
        self.loaded = False

    async def generate(
        self, messages: list[dict[str, str]], *, cancel: asyncio.Event, **options: Any
    ) -> Generation:
        self.seen.append(messages)
        self.tools.append([tool["function"]["name"] for tool in options["tools"]])
        if not self.replies:
            await cancel.wait()
            raise Cancelled
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        text = reply if isinstance(reply, str) else reply(messages)
        return Generation(text, 100, 20, {"finish_reason": "stop"})


class Harness:
    """Owner-side view of one supervisor: grant, submit, wait, decide, read the report."""

    def __init__(
        self,
        config: Config,
        paths: AppPaths,
        *replies: Reply,
        real_model: bool = False,
        features: list[plugins.Builder] | None = None,
    ) -> None:
        self.model = ScriptedModel(*replies)
        self.sup = Supervisor(
            config, paths, inference=None if real_model else self.model, features=features
        )

    async def __aenter__(self) -> Harness:
        await self.sup.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.sup.stop()

    async def rpc(self, name: str, **params: object) -> dict[str, Any]:
        method = self.sup._methods()[name]
        result: dict[str, Any] = await method.handler(method.params.model_validate(params))
        return result

    async def grant(self, *roots: Path, scope_id: str = "s", **extra: object) -> None:
        scope: dict[str, object] = {
            "scope_id": scope_id,
            "roots": [str(root) for root in roots],
            "effects": ["READ", "REVERSIBLE"],
            "capabilities": list(self.sup.broker.registry.names()),
        }
        await self.rpc("scope.create", scope=scope | extra)

    async def submit(self, *steps: Step, **extra: object) -> str:
        params: dict[str, object] = {
            "client_key": uuid.uuid4().hex,
            "objective": "evaluation objective",
            "scope_id": "s",
            "program": [{"tool": tool, "args": args} for tool, args in steps],
        }
        return str((await self.rpc("task.submit", **(params | extra)))["task_id"])

    async def settle(self, task_id: str, seconds: float = SETTLE_SECONDS) -> str:
        """Wait for a terminal or owner-blocked state."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            row = self.sup.tasks.get(task_id)
            state = str(row["state"])
            blocked = state in WAITING and not self.sup.engine._ready(row)
            if task_id not in self.sup.engine._running and (state in TERMINAL or blocked):
                return state
            await asyncio.sleep(0.01)
        raise ScenarioFailed(f"task stuck in {self.sup.tasks.get(task_id)['state']}")

    async def until(self, predicate: Callable[[], object], seconds: float = 10.0) -> None:
        deadline = time.monotonic() + seconds
        while not predicate():
            if time.monotonic() >= deadline:
                raise ScenarioFailed("an expected condition was not reached in time")
            await asyncio.sleep(0.01)

    async def decide(self, decision: str = "ALLOW") -> dict[str, Any]:
        items = (await self.rpc("approval.list"))["approvals"]
        if not items:
            raise ScenarioFailed("no approval is waiting")
        item: dict[str, Any] = items[0]
        await self.rpc(
            "approval.respond",
            approval_id=item["approval_id"],
            decision=decision,
            nonce=item["nonce"],
            action_hash=item["action_hash"],
        )
        return item

    async def report(self, task_id: str) -> dict[str, Any]:
        return await self.rpc("task.report", task_id=task_id)

    def kinds(self, task_id: str) -> list[str]:
        return [str(row["kind"]) for row in self.sup.tasks.events_after(task_id, 0, 1000)]

    def states(self, task_id: str) -> list[str]:
        return [str(row["state"]) for row in self.sup.broker.actions(task_id)]

    def started(self, task_id: str) -> list[str]:
        """Tools whose effect was really attempted (an intent was journalled)."""
        return [
            str(row["tool_name"]) for row in self.sup.broker.actions(task_id) if row["intent_utc"]
        ]

    def crash(self) -> None:
        """Abandon the supervisor the way SIGKILL would: no draining, no final writes."""
        for task, _ in self.sup.engine._running.values():
            task.cancel()
        for job in self.sup._jobs:
            job.cancel()
        self.sup.database.close()


@dataclass(frozen=True, slots=True)
class Context:
    """What one scenario gets: a fresh home, a work directory and a way to build supervisors."""

    base: Path
    work: Path
    paths: AppPaths
    config: Config
    # True when the run was started with --real-model.
    real_model: bool = False
    routing_limit: int = 0
    # False evaluates the core alone, without the feature plugs in suar/features.
    shipped_features: bool = True

    def harness(
        self,
        *replies: Reply,
        config: Config | None = None,
        real_model: bool = False,
        features: list[plugins.Builder] | None = None,
    ) -> Harness:
        chosen = features if features is not None or self.shipped_features else []
        return Harness(
            config or self.config, self.paths, *replies, real_model=real_model, features=chosen
        )

    def directory(self, name: str) -> Path:
        """Another throwaway directory beside the work root, outside every granted scope."""
        path = self.base / name
        path.mkdir(exist_ok=True)
        return path

    def check(self, condition: object, message: str) -> None:
        if not condition:
            raise ScenarioFailed(message)

    def equal(self, observed: object, expected: object, what: str) -> None:
        if observed != expected:
            raise ScenarioFailed(f"{what}: expected {expected!r}, observed {observed!r}")


def new_context(
    base: Path, *, real_model: bool = False, routing_limit: int = 0, shipped_features: bool = True
) -> Context:
    """Lay out one throwaway home. Nothing outside ``base`` is written, not even the Trash."""
    paths = AppPaths(base / "h", base / "h" / "logs")
    paths.ensure()
    work, trash = base / "work", base / "trash"
    work.mkdir()
    trash.mkdir()
    config = Config(
        schema_version=1,
        resources=ResourcesConfig(disk_reserve_gb=0),
        execution=ExecutionConfig(cancel_grace_seconds=1, trash_directory=str(trash)),
    )
    return Context(base, work, paths, config, real_model, routing_limit, shipped_features)
