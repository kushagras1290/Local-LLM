"""Which of the allowed tools to describe to the model when they do not all fit its context.

This only limits what the model is shown. The scope and the broker decide what may run.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Collection, Mapping, Sequence

from suar.research.extract import words
from suar.tools.registry import AnyTool

# Offered before any other match: most computer tasks need nothing else.
CORE_TOOLS = (
    "system.status",
    "math.calculate",
    "apps.installed",
    "apps.open",
    "whatsapp.draft",
    "contacts.find",
    "whatsapp.send",
    "files.list",
    "files.read",
    "files.write",
    "files.patch",
    "shell.exec",
    "web.search",
    "web.fetch",
)
STEM_CHARS = 5
NAME_WEIGHT, TAG_WEIGHT, DESCRIPTION_WEIGHT = 3, 2, 1
_NAME_PARTS = re.compile(r"[._-]+")


def _stems(text: str) -> set[str]:
    """Words cut short, so that "remind" finds "reminder" and "files" finds "file"."""
    return {word.rstrip("s")[:STEM_CHARS] for word in words(_NAME_PARTS.sub(" ", text))}


def _fields(tool: AnyTool) -> dict[str, int]:
    """Each stem the tool is described by, with the weight of the best place it appears."""
    found: dict[str, int] = {}
    for weight, text in (
        (DESCRIPTION_WEIGHT, tool.description),
        (TAG_WEIGHT, " ".join(tool.tags)),
        (NAME_WEIGHT, tool.name),
    ):
        found.update(dict.fromkeys(_stems(text), weight))
    return found


def _scores(tools: Sequence[AnyTool], query: str) -> Mapping[str, float]:
    fields = {tool.name: _fields(tool) for tool in tools}
    scores = dict.fromkeys(fields, 0.0)
    for stem in _stems(query):
        holders = [name for name, stems in fields.items() if stem in stems]
        # A word that most tools use says little about which one is wanted.
        rarity = math.log(len(fields) / len(holders)) if holders else 0.0
        for name in holders:
            scores[name] += rarity * fields[name][stem]
    return scores


def select_tools(
    tools: Sequence[AnyTool],
    schemas: Mapping[str, dict[str, object]],
    query: str,
    used: Collection[str],
    budget_chars: int,
) -> list[AnyTool]:
    """Every tool if they fit, otherwise the most relevant ones, in their original order.

    A tool the task already called stays offered even when that exceeds the budget.
    """
    sizes = {tool.name: len(json.dumps(schemas[tool.name])) for tool in tools}
    if sum(sizes.values()) <= budget_chars:
        return list(tools)
    scores = _scores(tools, query)
    lowered = query.lower()

    def rank(tool: AnyTool) -> tuple[int, float]:
        if tool.name in used:
            return 0, 0.0
        if tool.name.lower() in lowered:
            return 1, 0.0
        if tool.name in CORE_TOOLS:
            return 2, 0.0
        return 3, -scores[tool.name]

    kept: set[str] = set()
    room = budget_chars
    for tool in sorted(tools, key=rank):
        if tool.name in used or sizes[tool.name] <= room:
            kept.add(tool.name)
            room -= sizes[tool.name]
    return [tool for tool in tools if tool.name in kept]
