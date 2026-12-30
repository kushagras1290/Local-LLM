"""Shared by the schedule tests: a real supervisor on a controlled clock."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from conftest import Harness
from suar.config import Config
from suar.features import Feature as Plug
from suar.features import Services, schedule
from suar.paths import AppPaths
from suar.schedule.service import Scheduler

Run = Callable[[Any], Any]
STATUS: list[object] = [{"tool": "system.status", "args": {}}]
NEW_YORK = "America/New_York"
KOLKATA = "Asia/Kolkata"


class Clock:
    """The supervisor's only source of time in these tests."""

    def __init__(self, start: datetime) -> None:
        self.moment = start

    def __call__(self) -> datetime:
        return self.moment

    def set(self, moment: datetime) -> None:
        self.moment = moment

    def advance(self, **amount: float) -> None:
        self.moment += timedelta(**amount)


def at(text: str, zone: str = "UTC") -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(zone)).astimezone(UTC)


class World:
    """A real supervisor on a controlled clock, with a handle on its scheduler."""

    def __init__(self, config: Config, paths: AppPaths, clock: Clock, *replies: Any) -> None:
        def plug(services: Services) -> Plug:
            feature, self.scheduler = schedule.assemble(services)
            return feature

        self.scheduler: Scheduler
        self.clock = clock
        self.h = Harness(config, paths, *replies, features=[plug])
        self.h.sup.database.clock = clock

    async def __aenter__(self) -> World:
        await self.h.sup.start()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.h.sup.stop()

    async def create(self, **request: object) -> dict[str, Any]:
        defaults: dict[str, object] = {"objective": "check the system", "timezone": "UTC"}
        if request.get("kind", "TASK") == "TASK":
            defaults |= {"scope_id": "s", "program": STATUS}
        # Not through Harness.rpc: its own first argument is called "name" too.
        method = self.h.sup._methods()["schedule.create"]
        result: dict[str, Any] = await method.handler(
            method.params.model_validate(defaults | request)
        )
        return result

    async def tick(self, moment: datetime | None = None) -> float | None:
        """Move the clock, let the scheduler act, and let what it queued finish."""
        if moment is not None:
            self.clock.set(moment)
        delay = await self.scheduler.tick()
        for task in self.tasks():
            await self.h.settle(task["id"])
        return delay

    def tasks(self) -> list[Any]:
        return self.h.sup.database.all(
            "SELECT * FROM tasks WHERE client_key LIKE 'sched:%' ORDER BY rowid"
        )

    async def runs(self, schedule_id: str) -> list[dict[str, Any]]:
        history = await self.h.rpc("schedule.history", schedule=schedule_id)
        return list(reversed(history["runs"]))

    async def view(self, schedule_id: str) -> dict[str, Any]:
        return await self.h.rpc("schedule.get", schedule=schedule_id)


Open = Callable[..., World]
