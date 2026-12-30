"""Immutable registry of verified built-in tools (B10)."""

from __future__ import annotations

from typing import Any

from suar.adapters.files import FilesList, FilesMove, FilesPatch, FilesRead, FilesTrash, FilesWrite
from suar.adapters.shell import ShellExec, ShellScript
from suar.errors import ConfigError, ToolFailure
from suar.policy.scope import Scope
from suar.research.service import Research
from suar.tools.base import Tool
from suar.tools.system import SystemStatus
from suar.tools.web import WebFetch, WebSearch

AnyTool = Tool[Any]


class Registry:
    def __init__(self, tools: tuple[AnyTool, ...]) -> None:
        self._tools: dict[str, AnyTool] = {}
        for tool in tools:
            if tool.name in self._tools:
                raise ConfigError(f"duplicate tool {tool.name}")
            self._tools[tool.name] = tool

    def resolve(self, name: str, version: str | None = None) -> AnyTool:
        tool = self._tools.get(name)
        if tool is None:
            raise ToolFailure(f"unknown tool {name!r}", reason="UNKNOWN_TOOL")
        if version is not None and version != tool.version:
            raise ToolFailure(f"{name} {version} is not available", reason="UNKNOWN_TOOL")
        return tool

    def available(self, scope: Scope) -> list[AnyTool]:
        return [tool for name, tool in self._tools.items() if name in scope.capabilities]

    def names(self) -> tuple[str, ...]:
        return tuple(self._tools)

    def extended(self, tools: tuple[AnyTool, ...]) -> Registry:
        return Registry((*self._tools.values(), *tools))


def builtin_registry(research: Research | None = None) -> Registry:
    online: tuple[AnyTool, ...] = (WebSearch(research), WebFetch(research)) if research else ()
    return Registry(
        (
            *online,
            SystemStatus(),
            FilesList(),
            FilesRead(),
            FilesWrite(),
            FilesPatch(),
            FilesMove(),
            FilesTrash(),
            ShellExec(),
            ShellScript(),
        )
    )
