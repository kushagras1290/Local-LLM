"""Plug for the browser tools (P3-03): pages that need JavaScript, in a confined browser."""

from __future__ import annotations

import os
from typing import Annotated, Any

from pydantic import Field

from suar.adapters.sandbox import SANDBOX_EXEC
from suar.browser.launch import find_chromium
from suar.browser.manager import Sessions
from suar.browser.settings import BrowserSettings
from suar.browser.tools import (
    BrowserClick,
    BrowserFind,
    BrowserOpen,
    BrowserRead,
    BrowserScreenshot,
    BrowserType,
)
from suar.client import Client
from suar.errors import ToolFailure
from suar.features import Add, Feature, Nested, Services
from suar.paths import AppPaths
from suar.supervisor.ipc import Method, Params


class _Empty(Params):
    pass


class _TaskId(Params):
    task_id: Annotated[str, Field(min_length=1, max_length=128)]


def doctor(settings: BrowserSettings) -> list[dict[str, object]]:
    try:
        chromium = find_chromium(settings.browsers())
    except ToolFailure as error:
        return [{"check": "browser", "status": "FAIL", "detail": error.message}]
    if not os.access(SANDBOX_EXEC, os.X_OK):
        detail = f"{SANDBOX_EXEC} is missing; the browser is never started unconfined"
        return [{"check": "browser", "status": "FAIL", "detail": detail}]
    return [{"check": "browser", "status": "PASS", "detail": f"confined Chromium at {chromium}"}]


def feature(services: Services, sessions: Sessions) -> Feature:
    async def listing(_: object) -> dict[str, object]:
        return sessions.summary()

    async def close(params: Any) -> dict[str, object]:
        open_before = sessions.peek(params.task_id) is not None
        await sessions.close(params.task_id, "OWNER_CLOSED")
        return {"closed": open_before}

    tools = (BrowserOpen, BrowserRead, BrowserFind, BrowserClick, BrowserType, BrowserScreenshot)
    return Feature(
        "browser",
        tools=tuple(tool(sessions, services.research, services.database) for tool in tools),
        methods={
            "browser.sessions": Method(_Empty, listing),
            "browser.close": Method(_TaskId, close),
        },
        jobs=(sessions.watch,),
        stop=sessions.close_all,
        on_event=sessions.notify,
        status=sessions.summary,
        doctor=lambda: doctor(sessions.settings),
    )


def build(services: Services) -> Feature:
    settings = services.settings("browser", BrowserSettings)
    return feature(services, Sessions(settings, services.paths, services.tasks))


def cli(commands: Any, add: Add, nested: Nested) -> None:
    def sessions(options: Any, paths: AppPaths) -> int:
        with Client(paths) as client:
            for row in client.call("browser.sessions")["sessions"]:
                print(f"{row['task_id']}  idle {row['idle_seconds']}s  {row['url']}")  # noqa: T201
        return 0

    def close(options: Any, paths: AppPaths) -> int:
        with Client(paths) as client:
            closed = client.call("browser.close", task_id=options.task_id)["closed"]
        print("closed" if closed else "that task has no open browser")  # noqa: T201
        return 0

    group = nested("browser", "Browser sessions of running tasks")
    add(group, "list", sessions, "Show which tasks have a browser open")
    add(group, "close", close, "Close a task's browser now").add_argument("task_id")
