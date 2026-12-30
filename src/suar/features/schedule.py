"""Plug for scheduling (P8-03): persistent schedules, reminders, and file and page watches.

The owner manages schedules over IPC. A model can only ask for one, through
``schedule.propose``, which always waits for the owner's approval.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, Field

from suar.features import Add, Feature, Nested, Services
from suar.schedule.service import (
    MAX_HISTORY,
    MAX_PREVIEW,
    Result,
    Scheduler,
    ScheduleSpec,
    Settings,
)
from suar.schedule.tools import Propose, Remind, WatchPage
from suar.supervisor.ipc import Method, Params

Reference = Annotated[str, Field(min_length=1, max_length=128)]


class CreateParams(ScheduleSpec):
    # Asking twice with the same key gives the same schedule, so a retried request is safe.
    key: Annotated[str, Field(min_length=8, max_length=128)] | None = None


class ScheduleRef(Params):
    schedule: Reference


class ListParams(Params):
    include_deleted: bool = False


class HistoryParams(ScheduleRef):
    limit: Annotated[int, Field(ge=1, le=MAX_HISTORY)] = 50


class PreviewParams(Params):
    rule: dict[str, object]
    timezone: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    count: Annotated[int, Field(ge=1, le=MAX_PREVIEW)] = 5


def _methods(scheduler: Scheduler) -> dict[str, Method]:
    async def create(params: BaseModel) -> Result:
        assert isinstance(params, CreateParams)  # noqa: S101 - guaranteed by Method
        return await scheduler.create(params, key=params.key)

    async def listing(params: BaseModel) -> Result:
        assert isinstance(params, ListParams)  # noqa: S101
        return {"schedules": scheduler.list_all(include_deleted=params.include_deleted)}

    async def get(params: BaseModel) -> Result:
        assert isinstance(params, ScheduleRef)  # noqa: S101
        return scheduler.get(params.schedule)

    async def pause(params: BaseModel) -> Result:
        assert isinstance(params, ScheduleRef)  # noqa: S101
        return scheduler.pause(params.schedule)

    async def resume(params: BaseModel) -> Result:
        assert isinstance(params, ScheduleRef)  # noqa: S101
        return scheduler.resume(params.schedule)

    async def delete(params: BaseModel) -> Result:
        assert isinstance(params, ScheduleRef)  # noqa: S101
        return scheduler.delete(params.schedule)

    async def run_now(params: BaseModel) -> Result:
        assert isinstance(params, ScheduleRef)  # noqa: S101
        return await scheduler.run_now(params.schedule)

    async def history(params: BaseModel) -> Result:
        assert isinstance(params, HistoryParams)  # noqa: S101
        return scheduler.history(params.schedule, params.limit)

    async def preview(params: BaseModel) -> Result:
        assert isinstance(params, PreviewParams)  # noqa: S101
        return scheduler.preview(params.rule, params.timezone, params.count)

    return {
        "schedule.create": Method(CreateParams, create),
        "schedule.list": Method(ListParams, listing),
        "schedule.get": Method(ScheduleRef, get),
        "schedule.pause": Method(ScheduleRef, pause),
        "schedule.resume": Method(ScheduleRef, resume),
        "schedule.delete": Method(ScheduleRef, delete),
        "schedule.run_now": Method(ScheduleRef, run_now),
        "schedule.history": Method(HistoryParams, history),
        "schedule.preview": Method(PreviewParams, preview),
    }


def assemble(services: Services) -> tuple[Feature, Scheduler]:
    scheduler = Scheduler(services, services.settings("schedule", Settings))
    feature = Feature(
        "schedule",
        tools=(
            Remind(scheduler, services),
            Propose(scheduler, services),
            WatchPage(scheduler, services),
        ),
        methods=_methods(scheduler),
        jobs=(scheduler.run,),
        status=scheduler.status,
        doctor=scheduler.doctor,
    )
    return feature, scheduler


def build(services: Services) -> Feature:
    return assemble(services)[0]


def cli(commands: Any, add: Add, nested: Nested) -> None:
    from suar.schedule.commands import register

    register(commands, add, nested)
