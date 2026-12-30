"""Plug-in seam (C04). A feature is one module in this package that defines ``build``.

Adding a capability means adding a module here, a package of its own beside it, and a numbered
migration if it stores anything. The core does not change.

    def build(services: Services) -> Feature: ...
    def cli(commands: Any, add: Add, nested: Nested) -> None: ...   # optional

Keep imports of large libraries inside functions: every ``suar`` command imports every feature.
"""

from __future__ import annotations

import importlib
import os
import pkgutil
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, ValidationError

from suar.config import Config
from suar.errors import ConfigError, ToolFailure
from suar.inference.client import InferenceClient
from suar.paths import AppPaths
from suar.research.service import Research
from suar.storage.artifacts import ArtifactStore
from suar.storage.db import Database
from suar.storage.scopes import ScopeStore
from suar.storage.tasks import TaskStore
from suar.supervisor.ipc import Method
from suar.tools.base import Tool

HELPERS_ENV: Final = "SUAR_HELPERS"
Job = Callable[[], Coroutine[Any, Any, None]]
Submit = Callable[..., Awaitable[dict[str, object]]]
Add = Callable[[Any, str, Callable[..., int], str], Any]
Nested = Callable[[str, str], Any]


@dataclass(frozen=True, slots=True)
class Services:
    """What a feature may build on. It gets no handle on policy, approvals or the broker."""

    config: Config
    paths: AppPaths
    database: Database
    tasks: TaskStore
    scopes: ScopeStore
    artifacts: ArtifactStore
    research: Research
    inference: InferenceClient
    # Queue a task exactly as the owner's client would: submit(client_key=..., objective=...,
    # scope_id=..., mode="instant", program=[...], checks=[...]). Policy applies as usual.
    submit: Submit

    def settings[M: BaseModel](self, name: str, model: type[M]) -> M:
        """This feature's ``[features.<name>]`` table, validated at startup."""
        try:
            return model.model_validate(self.config.features.get(name, {}))
        except ValidationError as error:
            first = error.errors(include_input=False, include_url=False)[0]
            where = ".".join(str(part) for part in first["loc"])
            raise ConfigError(f"features.{name}.{where}: {first['msg']}") from error


@dataclass(frozen=True, slots=True)
class Feature:
    name: str
    tools: tuple[Tool[Any], ...] = ()
    methods: Mapping[str, Method] = field(default_factory=dict)
    # Long-running loops, started with the supervisor and cancelled when it stops.
    jobs: tuple[Job, ...] = ()
    stop: Job | None = None
    # Called after any durable event. Read ``tasks.events_after`` from a cursor of your own.
    on_event: Callable[[], None] | None = None
    # Lines shown to the model with the objective: (task_id, objective) -> lines. Owner-written
    # text only. Anything that came from a file, a page or a tool must be returned by a tool,
    # so that policy knows the model has read it.
    context: Callable[[str, str], list[str]] | None = None
    daily: Callable[[], None] | None = None
    # True while the feature holds a live owner session (microphone, capture). The supervisor
    # then reports ACTIVE, so DORMANT always means that nothing is listening or recording.
    active: Callable[[], bool] | None = None
    status: Callable[[], dict[str, object]] | None = None
    # Rows of {"check", "status": "PASS"|"FAIL"|"SKIP", "detail"} for ``suar doctor``.
    doctor: Callable[[], list[dict[str, object]]] | None = None


Builder = Callable[[Services], Feature]


def _modules() -> list[Any]:
    names = sorted(item.name for item in pkgutil.iter_modules(__path__))
    return [importlib.import_module(f"{__name__}.{name}") for name in names]


def builders() -> list[Builder]:
    found: list[Builder] = []
    for module in _modules():
        build = getattr(module, "build", None)
        if build is None:
            raise ConfigError(f"{module.__name__} does not define build(services)")
        found.append(build)
    return found


def command_lines() -> list[Callable[[Any, Add, Nested], None]]:
    return [module.cli for module in _modules() if hasattr(module, "cli")]


def helper(name: str) -> Path:
    """A native helper built by ``scripts/build_helper.sh <name>``."""
    override = os.environ.get(HELPERS_ENV)
    folder = Path(override) if override else Path(__file__).resolve().parents[3] / "dist/helpers"
    path = folder / f"suar-{name}"
    if not os.access(path, os.X_OK):
        raise ToolFailure(
            f"the {name} helper is not built; run scripts/build_helper.sh {name}",
            reason="HELPER_MISSING",
        )
    return path
