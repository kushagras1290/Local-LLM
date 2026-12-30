"""Plug for dependency acquisition (P6-02, P6-04) and the generated tool wrapper (P6-03)."""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from suar.deps.probe import VERSION_PROBES, resolve_project
from suar.deps.runner import Host
from suar.deps.service import Deps
from suar.deps.settings import Settings
from suar.deps.tools import DepsInspect, DepsInstall, DepsPlan, guidance, policy_view
from suar.errors import ConfigError, InvalidRequest
from suar.features import Add, Feature, Nested, Services
from suar.paths import AppPaths
from suar.policy.commands import overlaps
from suar.supervisor.ipc import Method, Params

Result = dict[str, object]


class ProjectParams(Params):
    project: Annotated[str, Field(min_length=1, max_length=4096)]


class PlanParams(Params):
    need: dict[str, object]
    # With a scope, the answer also says what that scope's policy would decide.
    scope_id: Annotated[str | None, Field(max_length=128)] = None


class CapabilityParams(Params):
    capability_id: Annotated[str, Field(min_length=1, max_length=128)]


class Empty(Params):
    pass


def _check(settings: Settings, services: Services) -> None:
    """A cache inside SUAR's own state could never be reached from the sandbox."""
    if settings.cache_dir is None:
        return
    cache = Path(settings.cache_dir)
    if not cache.is_dir():
        raise ConfigError(f"features.deps.cache_dir is not a directory: {cache}")
    if overlaps(cache, services.paths.root):
        raise ConfigError("features.deps.cache_dir may not overlap SUAR's own files")


def build(services: Services) -> Feature:
    from suar.deps.wrapper import DepsWrapper

    settings = services.settings("deps", Settings)
    _check(settings, services)
    deps = Deps(services.database, settings)
    # Whatever a previous supervisor was installing when it died has no known outcome.
    deps.store.interrupted()

    async def inspect(params: object) -> Result:
        assert isinstance(params, ProjectParams)  # noqa: S101 - guaranteed by Method
        project = resolve_project(params.project)
        scratch = services.paths.staging / f"deps-probe-{uuid.uuid4().hex}"
        scratch.mkdir(mode=0o700)
        try:
            host = Host(services.config, services.paths, scratch.resolve(), asyncio.Event())
            facts = deps.inspect(project)
            facts["versions"] = await deps.runner.probe_versions(deps.toolchains(project), host)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        return facts

    async def plan(params: object) -> Result:
        assert isinstance(params, PlanParams)  # noqa: S101
        from suar.deps.model import Need

        try:
            wanted = Need.model_validate_json(json.dumps(params.need))
        except ValueError as error:
            raise InvalidRequest(f"invalid need: {str(error)[:300]}") from error
        need, made = deps.plan(wanted)
        deps.store.save_plan(need, made, None)
        result: Result = {"plan": made.as_dict()}
        if params.scope_id is not None:
            assessment = deps.assess(made, services.scopes.require_active(params.scope_id))
            result["policy"] = policy_view(made, assessment)
            result["next"] = guidance(made, assessment)
        return result

    async def capabilities(_: object) -> Result:
        return {"capabilities": deps.store.list()}

    async def revoke(params: object) -> Result:
        assert isinstance(params, CapabilityParams)  # noqa: S101
        deps.store.mark(params.capability_id, "REVOKED")
        return {"capability_id": params.capability_id, "state": "REVOKED"}

    def doctor() -> list[dict[str, object]]:
        # Runs on a worker thread: no database, so no project-owned Rust toolchain is looked up.
        found = deps.toolchains(Path("/"), local=False).found
        absent = sorted(set(VERSION_PROBES) - set(found))
        return [
            {
                "check": "deps.toolchains",
                "status": "PASS",
                "detail": f"found: {', '.join(sorted(found)) or 'none'};"
                f" missing: {', '.join(absent) or 'none'}",
            }
        ]

    return Feature(
        "deps",
        tools=(DepsInspect(deps), DepsPlan(deps), DepsInstall(deps), DepsWrapper(deps)),
        methods={
            "deps.inspect": Method(ProjectParams, inspect),
            "deps.plan": Method(PlanParams, plan),
            "deps.capabilities": Method(Empty, capabilities),
            "deps.revoke": Method(CapabilityParams, revoke),
        },
        status=lambda: {
            "verified": sum(1 for row in deps.store.list() if row["state"] == "VERIFIED"),
            "unknown": sum(1 for row in deps.store.list() if row["state"] == "UNKNOWN"),
        },
        doctor=doctor,
    )


def _requirement(text: str) -> dict[str, object]:
    """``name``, ``name@constraint`` or ``name>=1``; a scope like @types/node keeps its @."""
    cut = text.find("@", 1)
    if cut > 0:
        return {"name": text[:cut], "constraint": text[cut + 1 :]}
    for index, char in enumerate(text):
        if char in "<>=!~":
            return {"name": text[:index], "constraint": text[index:]}
    return {"name": text}


def _need(options: Any) -> dict[str, object]:
    need: dict[str, object] = {
        "project": str(Path(options.project).resolve()),
        "packages": [_requirement(item) for item in options.add],
        "target": options.target,
        "verify": options.verify,
        "allow_builds": options.allow_builds,
    }
    for key in ("ecosystem", "registry", "toolchain"):
        if getattr(options, key) is not None:
            need[key] = getattr(options, key)
    return need


def cmd_inspect(options: Any, paths: AppPaths) -> int:
    from suar.cli import show
    from suar.client import Client

    with Client(paths) as client:
        show(client.call("deps.inspect", project=str(Path(options.project).resolve())))
    return 0


def cmd_plan(options: Any, paths: AppPaths) -> int:
    from suar.cli import show
    from suar.client import Client

    with Client(paths) as client:
        show(client.call("deps.plan", need=_need(options), scope_id=options.scope))
    return 0


def cmd_install(options: Any, paths: AppPaths) -> int:
    from suar.cli import submit

    step: dict[str, object] = {"tool": "deps.install", "args": {"plan_id": options.plan}}
    return submit(options, paths, f"Install dependency plan {options.plan}", [step])


def cmd_list(options: Any, paths: AppPaths) -> int:
    from suar.cli import show
    from suar.client import Client

    with Client(paths) as client:
        show(client.call("deps.capabilities"))
    return 0


def cmd_revoke(options: Any, paths: AppPaths) -> int:
    from suar.cli import show
    from suar.client import Client

    with Client(paths) as client:
        show(client.call("deps.revoke", capability_id=options.capability))
    return 0


def cli(commands: Any, add: Add, nested: Nested) -> None:
    from suar.deps.model import ECOSYSTEMS

    group = nested("deps", "Plan, install and verify project dependencies")
    child = add(group, "inspect", cmd_inspect, "Show a project's manifests and toolchains")
    child.add_argument("project")
    child = add(group, "plan", cmd_plan, "Show exactly what an install would do")
    child.add_argument("project")
    child.add_argument("--ecosystem", choices=ECOSYSTEMS)
    child.add_argument("--add", action="append", default=[], metavar="NAME[@CONSTRAINT]")
    child.add_argument("--target", choices=("project", "user", "system"), default="project")
    child.add_argument("--registry")
    child.add_argument("--verify", action="append", default=[], metavar="MODULE_OR_CHECK")
    child.add_argument("--allow-builds", action="store_true", help="let build scripts run")
    child.add_argument("--toolchain", help="Rust toolchain version for the rustup plan")
    child.add_argument("--scope", help="also show what this scope's policy would decide")
    child = add(group, "install", cmd_install, "Run a plan through policy, then verify it")
    child.add_argument("plan", metavar="PLAN_ID")
    child.add_argument(
        "--mode", choices=("instant", "thinking", "deep_research"), default="thinking"
    )
    child.add_argument("--scope", required=True, help="authorization scope id")
    child.add_argument("--detach", action="store_true", help="return without waiting")
    child.add_argument("--key", help="idempotency key for safe resubmission")
    child.set_defaults(expect_file=[])
    add(group, "list", cmd_list, "List recorded installs and their lockfile hashes")
    child = add(group, "revoke", cmd_revoke, "Stop reusing a recorded install (RB08)")
    child.add_argument("capability")
