"""The resolver (B30 ``resolve``): from a need to one deterministic plan, reusing what is proven."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Final

from suar.deps.classify import Assessment, assess
from suar.deps.ecosystems import ADAPTERS, Context
from suar.deps.model import DepsFailure, Need, Plan
from suar.deps.probe import Toolchains, detect_ecosystem, discover, inspect_project, resolve_project
from suar.deps.runner import Runner, current_state_key
from suar.deps.settings import Settings
from suar.deps.store import DepStore
from suar.policy.scope import Scope
from suar.storage.db import Database

# Their verification compiles, which writes build output into the project.
BUILDING: Final = ("cargo", "swiftpm")


class Deps:
    def __init__(self, database: Database, settings: Settings) -> None:
        self.settings = settings
        self.store = DepStore(database)
        self.runner = Runner(settings, self.store)

    def owner_paths(self) -> tuple[str, ...]:
        """Directories the owner configured, which a plan may use without being "outside"."""
        folders = [
            item
            for entries in self.settings.registries.values()
            for item in entries
            if item.startswith("/")
        ]
        if self.settings.cache_dir is not None:
            folders.append(self.settings.cache_dir)
        return tuple(str(Path(item).resolve()) for item in folders)

    def toolchains(self, project: Path, *, local: bool = True) -> Toolchains:
        """``local`` off: for work that reaches beyond the project and so runs unconfined."""
        search = self.settings.search_path
        return discover(
            project,
            tuple(search) if search is not None else None,
            own_rust=local and self.store.owns_rust(str(project)),
        )

    def inspect(self, project: Path) -> dict[str, object]:
        facts = inspect_project(project, self.toolchains(project))
        facts["capabilities"] = [
            {key: row[key] for key in ("capability_id", "ecosystem", "state", "lock_sha256")}
            for row in self.store.list()
            if row["project"] == str(project)
        ][:20]
        return facts

    def normalize(self, need: Need) -> Need:
        project = resolve_project(need.project)
        ecosystem = need.ecosystem or detect_ecosystem(project)
        return need.model_copy(update={"project": str(project), "ecosystem": ecosystem})

    def plan(self, need: Need) -> tuple[Need, Plan]:
        """No side effects and no processes, so the same inputs always give the same plan."""
        need = self.normalize(need)
        project = Path(need.project)
        if need.ecosystem is None:
            raise DepsFailure("name the ecosystem")
        tools = self.toolchains(project, local=need.target == "project")
        context = Context(need, project, tools, self.settings)
        plan = ADAPTERS[need.ecosystem](context)
        return need, self._reuse(need, plan)

    def _reuse(self, need: Need, plan: Plan) -> Plan:
        """A verified install whose lockfile and manifests are unchanged is not repeated (F09)."""
        if plan.action != "install" or plan.target != "project":
            return plan
        record = self.store.verified(need)
        if record is None or record["state_key"] != current_state_key(plan):
            return plan
        if not all(Path(marker).exists() for marker in plan.markers):
            return plan
        return replace(
            plan,
            steps=tuple(step for step in plan.steps if step.phase == "verify"),
            hosts=(),
            writes=plan.writes if plan.ecosystem in BUILDING else (),
            confirm=(),
            reuse_of=str(record["id"]),
        )

    def assess(self, plan: Plan, scope: Scope) -> Assessment:
        return assess(plan, scope, self.owner_paths())
