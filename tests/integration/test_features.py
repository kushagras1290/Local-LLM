"""The plug-in seam: a feature adds tools, methods, jobs and notes without touching the core."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

import pytest
from pydantic import BaseModel, ConfigDict

from conftest import Harness, call
from suar import features
from suar.config import Config
from suar.errors import ConfigError
from suar.features import Feature, Services
from suar.paths import AppPaths
from suar.policy.service import Facts
from suar.supervisor.ipc import Method, Params
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult

Run = Callable[[Any], Any]


class NoArguments(Arguments):
    pass


class Greeting(Tool[NoArguments]):
    name = "demo.greet"
    description = "Say hello."
    effect_class = "READ"
    example: ClassVar[dict[str, object]] = {}
    arguments = NoArguments

    def prepare(self, args: NoArguments, context: ToolContext) -> Prepared:
        return Prepared(Facts(self.name, "READ"), {"summary": "Say hello"}, self.timeout_ms)

    async def run(self, args: NoArguments, prepared: Prepared, context: ToolContext) -> ToolResult:
        return ToolResult("SUCCEEDED", {"text": "hello"})


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    greeting: str = "hi"


class Empty(Params):
    pass


def demo(seen: dict[str, Any]) -> features.Builder:
    def build(services: Services) -> Feature:
        settings = services.settings("demo", Settings)

        async def ticker() -> None:
            seen["job"] = "started"
            await asyncio.Event().wait()

        async def stop() -> None:
            seen["stopped"] = True

        async def hello(_: object) -> dict[str, object]:
            queued = await services.submit(
                client_key="demo-key-1", objective="queued by a feature", scope_id="s"
            )
            return {"greeting": settings.greeting, "queued": queued["task_id"]}

        return Feature(
            "demo",
            tools=(Greeting(),),
            methods={"demo.hello": Method(Empty, hello)},
            jobs=(ticker,),
            stop=stop,
            on_event=lambda: seen.__setitem__("events", seen.get("events", 0) + 1),
            context=lambda task, objective: [f"prefers tea ({objective})"],
            status=lambda: {"ready": True},
            doctor=lambda: [
                {"check": "demo", "status": "OK", "detail": "fine"},
                {"check": "demo.broken", "status": "PROBLEM", "detail": "bad"},
            ],
        )

    return build


def test_a_feature_plugs_in_without_core_changes(
    config: Config, paths: AppPaths, run: Run, work: Path
) -> None:
    seen: dict[str, Any] = {}
    chosen = config.model_copy(update={"features": {"demo": {"greeting": "namaste"}}})

    async def scenario() -> None:
        replies = (call("demo.greet"), call("finish", summary="Greeted.", evidence=[1]))
        async with Harness(chosen, paths, *replies, features=[demo(seen)]) as h:
            await h.grant(work)
            assert "demo.greet" in h.sup.broker.registry.names()
            task = await h.submit(program=[], objective="say hello")
            assert await h.settle(task) == "SUCCEEDED"
            assert "prefers tea (say hello)" in str(h.model.seen[0])
            reply = await h.rpc("demo.hello")
            assert reply["greeting"] == "namaste"
            assert h.sup.tasks.get(reply["queued"])["scope_id"] == "s"
            status = await h.rpc("system.status")
            assert status["features"] == {"demo": {"ready": True}}
            doctor = await h.rpc("system.doctor")
            assert {"check": "demo", "status": "OK", "detail": "fine"} in doctor["checks"]
            broken = {"check": "demo.broken", "status": "PROBLEM", "detail": "bad"}
            assert broken in doctor["checks"]
            assert doctor["healthy"] is False
            assert seen["job"] == "started" and seen["events"] > 0
        assert seen["stopped"]

    run(scenario())


def test_feature_settings_are_validated_at_startup(config: Config, paths: AppPaths) -> None:
    wrong = config.model_copy(update={"features": {"demo": {"greeting": 5}}})
    with pytest.raises(ConfigError, match=r"features\.demo\.greeting"):
        Harness(wrong, paths, features=[demo({})])


def test_a_feature_cannot_replace_a_core_method(config: Config, paths: AppPaths) -> None:
    async def nothing(_: object) -> dict[str, object]:
        return {}

    def build(services: Services) -> Feature:
        return Feature("bad", methods={"system.stop": Method(Empty, nothing)})

    with pytest.raises(ConfigError, match="redefines"):
        Harness(config, paths, features=[build])


def test_shipped_features_load_and_register_commands() -> None:
    from suar.cli import build_parser

    assert all(callable(build) for build in features.builders())
    assert build_parser().prog == "suar"
