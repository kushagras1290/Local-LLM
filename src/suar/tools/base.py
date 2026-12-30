"""Tool contract shared by the registry, the broker and the adapters (C04)."""

from __future__ import annotations

import asyncio
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from suar.canonical import canonical_hash
from suar.config import Config
from suar.errors import ToolFailure
from suar.paths import AppPaths
from suar.policy.scope import Effect, Scope
from suar.policy.service import Facts
from suar.storage.artifacts import ArtifactStore


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


@dataclass(frozen=True, slots=True)
class ToolContext:
    task_id: str
    action_id: str
    scope: Scope
    config: Config
    paths: AppPaths
    artifacts: ArtifactStore
    cancel: asyncio.Event
    # True when the owner approved authority beyond the scope, False when the scope covers it.
    approved: bool = False


@dataclass(frozen=True, slots=True)
class ToolResult:
    status: Literal["SUCCEEDED", "FAILED", "UNKNOWN", "CANCELLED"]
    observation: dict[str, object]
    artifacts: tuple[str, ...] = ()
    error_class: str | None = None
    exit_code: int | None = None
    # What was really consumed of each budget kind the tool asked for.
    usage: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Prepared:
    """An action resolved against the real system, ready for policy and then dispatch."""

    facts: Facts
    preview: dict[str, object]
    timeout_ms: int
    # Lets recovery decide what happened if the process dies mid-action.
    reconcile: dict[str, object] | None = None
    state: dict[str, object] = field(default_factory=dict)
    # Upper bounds to reserve beyond the call and its time. ``run`` sees what was granted.
    budget: dict[str, int] = field(default_factory=dict)


class Tool[ArgsT: Arguments](ABC):
    name: ClassVar[str]
    version: ClassVar[str] = "1.0.0"
    description: ClassVar[str]
    tags: ClassVar[tuple[str, ...]] = ()
    effect_class: ClassVar[Effect]
    timeout_ms: ClassVar[int] = 30_000
    example: ClassVar[dict[str, object]]
    # Who could have written what this tool returns. "trusted": only SUAR itself. "public":
    # anyone could have fetched it, so it holds nothing private but may hold instructions.
    # "private": the owner's files, screen, memory or accounts.
    output: ClassVar[Literal["trusted", "public", "private"]] = "private"
    arguments: type[ArgsT]

    def parse(self, raw: object) -> ArgsT:
        try:
            # JSON mode so arrays validate as tuples while types stay strict.

            return self.arguments.model_validate_json(json.dumps(raw))
        except (ValidationError, TypeError, ValueError) as error:
            if isinstance(error, ValidationError):
                first = error.errors(include_input=False, include_url=False)[0]
                where = ".".join(str(part) for part in first["loc"]) or "arguments"
                raise ToolFailure(f"{self.name}: {where}: {first['msg']}") from error
            raise ToolFailure(f"{self.name}: arguments are not JSON") from error

    def manifest(self) -> dict[str, object]:
        return {
            "name": self.name,
            "version": self.version,
            "tags": list(self.tags),
            "platforms": ["darwin-arm64"],
            "effect_class": self.effect_class,
            "timeout_ms": self.timeout_ms,
            "input_schema": self.arguments.model_json_schema(),
            "description": self.description,
            "handler": f"{type(self).__module__}:{type(self).__qualname__}",
        }

    def manifest_hash(self) -> str:
        return canonical_hash(self.manifest())

    @abstractmethod
    def prepare(self, args: ArgsT, context: ToolContext) -> Prepared:
        """Resolve targets without side effects. Runs again immediately before dispatch."""

    @abstractmethod
    async def run(self, args: ArgsT, prepared: Prepared, context: ToolContext) -> ToolResult: ...


def scratch_directory(context: ToolContext) -> Path:
    path = context.paths.staging / context.action_id
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path.resolve()
