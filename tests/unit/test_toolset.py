"""Tool selection when the allowed tools do not all fit the model's context."""

from __future__ import annotations

from typing import cast

from suar.orchestration.toolset import select_tools
from suar.tools.registry import AnyTool


class _Tool:
    def __init__(self, name: str, description: str, tags: tuple[str, ...] = ()) -> None:
        self.name, self.description, self.tags = name, description, tags


def _tools() -> list[AnyTool]:
    return cast(
        "list[AnyTool]",
        [
            _Tool("media.frames", "Take still frames from a video file.", ("media",)),
            _Tool("schedule.remind", "Set a reminder for later.", ("schedule",)),
            _Tool("files.read", "Read a text file.", ("filesystem",)),
            _Tool("desktop.press", "Press a button in an app window.", ("desktop",)),
        ],
    )


def _offered(query: str, budget: int, used: tuple[str, ...] = ()) -> list[str]:
    tools = _tools()
    # Every schema serialises to 100 characters.
    schemas: dict[str, dict[str, object]] = {tool.name: {"d": "x" * 91} for tool in tools}
    return [tool.name for tool in select_tools(tools, schemas, query, used, budget)]


def test_all_tools_are_offered_when_they_fit() -> None:
    assert _offered("anything", 400) == [tool.name for tool in _tools()]


def test_core_tools_then_the_best_match_in_registry_order() -> None:
    assert _offered("Remind me at noon to stretch", 200) == ["schedule.remind", "files.read"]
    assert _offered("Get frames of the holiday videos", 200) == ["media.frames", "files.read"]


def test_a_tool_that_was_named_or_already_used_stays_offered() -> None:
    assert _offered("Use desktop.press once", 100) == ["desktop.press"]
    assert _offered("Remind me", 100, used=("media.frames", "desktop.press")) == [
        "media.frames",
        "desktop.press",
    ]
