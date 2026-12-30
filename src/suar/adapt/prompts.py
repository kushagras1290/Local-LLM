"""The planner's own prompt, rebuilt for an example or a regression case.

Training text and evaluation prompts must be what the worker really sees, so nothing here writes
prompt text: it fills a ``PlannerView`` and lets ``orchestration.planner`` render it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any, cast

from suar.config import Mode
from suar.errors import InvalidRequest
from suar.inference.worker import TOOL_CALL_PREFIX
from suar.orchestration.objective import ObjectiveSpec
from suar.orchestration.planner import (
    ASK_TOOL,
    OBSERVATION_LIMITS,
    PlannerView,
    build_messages,
    finish_tool,
    tool_schema,
)
from suar.policy.scope import Scope
from suar.tools.registry import Registry

CALL_OPEN = "<tool_call>\n"
CALL_CLOSE = "\n</tool_call>"
PLANNER_TOOLS = ("finish", "ask_user")


@dataclass(frozen=True, slots=True)
class Step:
    """One earlier action as the planner would be shown it."""

    number: int
    tool: str
    arguments: dict[str, object]
    state: str
    receipt: dict[str, object]

    def row(self) -> dict[str, object]:
        return {
            "step": self.number,
            "tool_name": self.tool,
            "args_redacted_json": json.dumps(self.arguments, ensure_ascii=False),
            "state": self.state,
            "receipt_json": json.dumps(self.receipt, ensure_ascii=False),
        }


@dataclass(frozen=True, slots=True)
class Situation:
    objective: str
    roots: tuple[str, ...]
    capabilities: tuple[str, ...]
    today: str
    mode: Mode = "instant"
    history: tuple[Step, ...] = ()
    # (question, answer) pairs the owner had already answered.
    answers: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Prompt:
    messages: list[dict[str, str]]
    tools: list[dict[str, object]]
    # Scope capabilities with no known tool: their schemas could not be rebuilt.
    missing_tools: tuple[str, ...]


def stable_digest(value: object) -> str:
    """SHA-256 of a stable JSON form. Tool schemas hold floats, so this is not canonical_hash."""
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def render(situation: Situation, registry: Registry) -> Prompt:
    known = set(registry.names())
    # model_construct: roots are text for the prompt here, not directories to authorize.
    scope = Scope.model_construct(
        scope_id="adapt",
        roots=situation.roots,
        capabilities=tuple(sorted(set(situation.capabilities) & known)),
    )
    view = PlannerView(
        task_id="adapt",
        mode=situation.mode,
        spec=ObjectiveSpec(
            original_text=situation.objective,
            normalized_goal=" ".join(situation.objective.split()),
            success_checks=(),
        ),
        scope=scope,
        actions=cast(Any, [step.row() for step in situation.history]),
        notes=[],
        questions=cast(
            Any, [{"question": asked, "answer": answer} for asked, answer in situation.answers]
        ),
        today=situation.today,
    )
    tools = [tool_schema(tool) for tool in registry.available(scope)]
    tools += [finish_tool(view), ASK_TOOL]
    return Prompt(
        build_messages(view, OBSERVATION_LIMITS[0]),
        tools,
        tuple(sorted(set(situation.capabilities) - known)),
    )


def completion(name: str, arguments: dict[str, object]) -> str:
    """The reply the worker would have produced for this decision, prefix included."""
    try:
        body = json.dumps({"name": name, "arguments": arguments}, ensure_ascii=False)
    except (TypeError, ValueError) as error:
        raise InvalidRequest("arguments are not JSON") from error
    text = f"{CALL_OPEN}{body}{CALL_CLOSE}"
    if not text.startswith(TOOL_CALL_PREFIX):
        raise InvalidRequest("a tool name may not contain quotes")
    return text
