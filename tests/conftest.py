from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import time
import uuid
from collections.abc import Callable, Coroutine, Iterator
from pathlib import Path
from typing import Any

import pytest

from suar.config import Config, ExecutionConfig, ResourcesConfig
from suar.inference.client import Cancelled, Generation
from suar.paths import AppPaths
from suar.storage.tasks import TERMINAL
from suar.supervisor.service import Supervisor

WAITING = {"WAITING_APPROVAL", "WAITING_USER"}


@pytest.fixture
def base() -> Iterator[Path]:
    """A short real path: Unix socket paths are limited to 103 bytes."""
    path = Path(tempfile.mkdtemp(prefix="s-")).resolve()
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def paths(base: Path) -> AppPaths:
    result = AppPaths(base / "h", base / "h" / "logs")
    result.ensure()
    return result


@pytest.fixture
def work(base: Path) -> Path:
    path = base / "work"
    path.mkdir()
    return path


@pytest.fixture
def config(base: Path) -> Config:
    trash = base / "trash"
    trash.mkdir()
    return Config(
        schema_version=1,
        resources=ResourcesConfig(disk_reserve_gb=0),
        execution=ExecutionConfig(cancel_grace_seconds=1, trash_directory=str(trash)),
    )


def call(name: str, **arguments: object) -> str:
    body = json.dumps({"name": name, "arguments": arguments})
    return f"<tool_call>\n{body}\n</tool_call>"


Reply = str | Callable[[list[dict[str, str]]], str]


class FakeInference:
    """Scripted model. Records what it was shown."""

    def __init__(self, *replies: Reply) -> None:
        self.replies = list(replies)
        self.seen: list[list[dict[str, str]]] = []
        self.thinking: list[bool] = []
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
        self.thinking.append(options["thinking"])
        self.tools.append([tool["function"]["name"] for tool in options["tools"]])
        if not self.replies:
            await cancel.wait()
            raise Cancelled
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        text = reply if isinstance(reply, str) else reply(messages)
        return Generation(text, 100, 20, {"finish_reason": "stop"})


class Harness:
    def __init__(self, config: Config, paths: AppPaths, *replies: Reply, **options: Any) -> None:
        self.model = FakeInference(*replies)
        self.sup = Supervisor(config, paths, inference=self.model, **options)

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

    async def submit(self, *steps: tuple[str, dict[str, object]], **extra: object) -> str:
        params: dict[str, object] = {
            "client_key": uuid.uuid4().hex,
            "objective": "test objective",
            "scope_id": "s",
            "program": [{"tool": tool, "args": args} for tool, args in steps],
        }
        return str((await self.rpc("task.submit", **(params | extra)))["task_id"])

    async def settle(self, task_id: str, seconds: float = 20) -> str:
        """Wait for a terminal or owner-blocked state."""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            row = self.sup.tasks.get(task_id)
            state = str(row["state"])
            blocked = state in WAITING and not self.sup.engine._ready(row)
            if task_id not in self.sup.engine._running and (state in TERMINAL or blocked):
                return state
            await asyncio.sleep(0.01)
        raise AssertionError(f"task stuck in {self.sup.tasks.get(task_id)['state']}")

    async def until(self, predicate: Callable[[], object], seconds: float = 10) -> None:
        deadline = time.monotonic() + seconds
        while not predicate():
            assert time.monotonic() < deadline, "condition not reached"
            await asyncio.sleep(0.01)

    async def decide(self, decision: str = "ALLOW") -> dict[str, Any]:
        item: dict[str, Any] = (await self.rpc("approval.list"))["approvals"][0]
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
        return [row["kind"] for row in self.sup.tasks.events_after(task_id, 0, 1000)]

    def crash(self) -> None:
        """Abandon the supervisor the way SIGKILL would: no draining, no final writes."""
        for task, _ in self.sup.engine._running.values():
            task.cancel()
        for job in self.sup._jobs:
            job.cancel()
        self.sup.database.close()


@pytest.fixture
def harness(config: Config, paths: AppPaths) -> Callable[..., Harness]:
    def build(*replies: Reply, **options: Any) -> Harness:
        chosen = options.pop("config", config)
        return Harness(chosen, paths, *replies, **options)

    return build


@pytest.fixture
def run() -> Callable[[Coroutine[Any, Any, Any]], Any]:
    def runner(coroutine: Coroutine[Any, Any, Any]) -> Any:
        async def bounded() -> Any:
            async with asyncio.timeout(60):
                return await coroutine

        return asyncio.run(bounded())

    return runner


def shell(work: Path, *argv: str, **extra: object) -> tuple[str, dict[str, object]]:
    return "shell.exec", {"argv": list(argv), "cwd": str(work), **extra}
