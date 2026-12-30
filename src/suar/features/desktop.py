"""Desktop automation plug (P6-01): applications, Accessibility, one-shot screen capture.

It registers tools and owner commands only. There is no job and no event hook, so nothing here
can look at the screen or touch an application unless a tool call or the owner asked.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from suar.desktop.helper import Helper
from suar.desktop.service import Desktop
from suar.desktop.settings import DesktopSettings
from suar.desktop.tools import (
    DesktopApps,
    DesktopMenu,
    DesktopObserve,
    DesktopOpen,
    DesktopPress,
    DesktopScreenshot,
    DesktopSetValue,
)
from suar.features import Add, Feature, Nested, Services
from suar.paths import AppPaths
from suar.supervisor.ipc import Method, Params

NAME = "desktop"
PERMISSION_NAMES = {"accessibility": "accessibility", "screen-recording": "screen_recording"}


class Empty(Params):
    pass


class GrantParams(Params):
    permission: Literal["accessibility", "screen_recording"]
    again: bool = False


class CapturesParams(Params):
    limit: Annotated[int, Field(ge=1, le=500)] = 50


def assemble(services: Services, helper: Helper) -> Feature:
    desktop = Desktop(services, services.settings(NAME, DesktopSettings), helper)

    async def status(_: BaseModel) -> dict[str, object]:
        return await asyncio.to_thread(desktop.describe)

    async def grant(params: BaseModel) -> dict[str, object]:
        chosen = GrantParams.model_validate(params)
        return await desktop.prompt(chosen.permission, again=chosen.again)

    async def captures(params: BaseModel) -> dict[str, object]:
        return {"captures": desktop.captures(CapturesParams.model_validate(params).limit)}

    return Feature(
        NAME,
        tools=(
            DesktopApps(desktop),
            DesktopOpen(desktop),
            DesktopObserve(desktop),
            DesktopPress(desktop),
            DesktopSetValue(desktop),
            DesktopMenu(desktop),
            DesktopScreenshot(desktop),
        ),
        methods={
            "desktop.status": Method(Empty, status),
            "desktop.grant": Method(GrantParams, grant),
            "desktop.captures": Method(CapturesParams, captures),
        },
        daily=desktop.daily,
        status=desktop.status,
        doctor=desktop.doctor,
    )


def build(services: Services) -> Feature:
    return assemble(services, Helper(services.paths))


def _call(paths: AppPaths, method: str, **params: object) -> int:
    from suar.cli import show
    from suar.client import Client

    with Client(paths) as client:
        show(client.call(method, **params))
    return 0


def cmd_status(options: Any, paths: AppPaths) -> int:
    return _call(paths, "desktop.status")


def cmd_grant(options: Any, paths: AppPaths) -> int:
    permission = PERMISSION_NAMES[options.permission]
    return _call(paths, "desktop.grant", permission=permission, again=options.again)


def cmd_captures(options: Any, paths: AppPaths) -> int:
    return _call(paths, "desktop.captures", limit=options.limit)


def cli(commands: Any, add: Add, nested: Nested) -> None:
    group = nested(NAME, "Desktop automation: permissions and the record of screen captures")
    add(group, "status", cmd_status, "Show what macOS lets the desktop helper do")
    child = add(group, "grant", cmd_grant, "Ask macOS to show its permission prompt, once")
    child.add_argument("permission", choices=sorted(PERMISSION_NAMES))
    child.add_argument("--again", action="store_true", help="ask even if it was asked before")
    child = add(group, "captures", cmd_captures, "List every screen capture SUAR has taken")
    child.add_argument("--limit", type=int, default=50)
