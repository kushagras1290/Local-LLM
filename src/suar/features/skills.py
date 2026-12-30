"""Skills (P5-03): quarantine, sandboxed tests, approval by hash, rollback and revocation.

The owner's commands live on the control socket, which no task can reach. A task gets three
tools: ``skill.run`` (approved skills only), ``skill.find`` and ``skill.propose`` (quarantine).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import sys
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from suar.adapters.sandbox import SANDBOX_EXEC
from suar.adapters.shell import INTERPRETERS, resolve_executable
from suar.errors import (
    Busy,
    Conflict,
    Forbidden,
    InvalidRequest,
    NotFound,
    SuarError,
    ToolFailure,
)
from suar.features import Add, Feature, Nested, Services
from suar.logs import log
from suar.paths import AppPaths
from suar.skills.manifest import HASH_PATTERN, SKILL_ID_PATTERN, VERSION_PATTERN
from suar.skills.match import note, rank
from suar.skills.package import Limits, read_directory
from suar.skills.registry import SkillRegistry
from suar.skills.runner import Runner
from suar.skills.tools import SkillFind, SkillPropose, SkillRun, candidates
from suar.supervisor.ipc import Method, Params

NAME = "skills"
_logger = logging.getLogger("suar.skills")
Options = argparse.Namespace
Result = dict[str, object]
SkillName = Annotated[str, Field(pattern=SKILL_ID_PATTERN)]
Version = Annotated[str, Field(pattern=VERSION_PATTERN)]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    max_files: Annotated[int, Field(ge=1, le=256)] = 64
    max_file_bytes: Annotated[int, Field(ge=1024, le=4 * 1024 * 1024)] = 256 * 1024
    max_package_bytes: Annotated[int, Field(ge=1024, le=8 * 1024 * 1024)] = 1024 * 1024
    # Proposals from tasks that may wait for review at once.
    max_quarantined: Annotated[int, Field(ge=1, le=200)] = 20
    max_run_seconds: Annotated[int, Field(ge=1, le=3600)] = 300
    test_seconds: Annotated[int, Field(ge=1, le=50)] = 20
    # One test command must answer before the command line stops waiting (60 s).
    test_budget_seconds: Annotated[int, Field(ge=1, le=50)] = 45
    # Matching skills named to the planner with each objective.
    shown: Annotated[int, Field(ge=0, le=5)] = 3


class AddParams(Params):
    directory: Annotated[str, Field(min_length=1, max_length=4096)]
    # The owner states that the text in this skill is their own.
    authored: bool = False


class Empty(Params):
    pass


class Chosen(Params):
    skill: SkillName
    version: Version | None = None


class TestParams(Chosen):
    network: bool = False


class ApproveParams(Params):
    skill: SkillName
    version: Version
    hash: Annotated[str, Field(pattern=HASH_PATTERN)]
    grant_new_permissions: bool = False


class RevokeParams(Chosen):
    reason: Annotated[str, Field(min_length=1, max_length=500)] = "revoked by the owner"
    stop_running: bool = True


class RemoveParams(Params):
    skill: SkillName
    version: Version


def build(services: Services) -> Feature:
    settings = services.settings(NAME, Settings)
    limits = Limits(settings.max_files, settings.max_file_bytes, settings.max_package_bytes)
    registry = SkillRegistry(
        services.database,
        services.tasks,
        services.artifacts,
        services.paths.artifacts,
        max_quarantined=settings.max_quarantined,
    )
    runner = Runner(services.config, services.paths)
    suspected = asyncio.Event()
    testing = asyncio.Lock()
    # A package altered while the supervisor was down must not survive the restart as ACTIVE.
    registry.audit()

    async def watch() -> None:
        """Turn a failed integrity check seen while preparing an action into a revocation."""
        while True:
            await suspected.wait()
            suspected.clear()
            try:
                registry.audit()
            except (SuarError, sqlite3.Error) as error:
                # The run was already refused; the sweep is retried daily and at the next start.
                log(_logger, logging.ERROR, "skills.audit_failed", error=type(error).__name__)

    async def add(params: BaseModel) -> Result:
        assert isinstance(params, AddParams)  # noqa: S101 - guaranteed by Method
        directory = Path(params.directory)
        if not directory.is_absolute():
            raise InvalidRequest("give the skill directory as an absolute path")
        # Bounded, but still file reads: keep them off the event loop.
        package = await asyncio.to_thread(read_directory, directory, limits)
        return registry.stage(
            package,
            source="owner" if params.authored else "external",
            provenance={"directory": params.directory},
        )

    async def listing(_: BaseModel) -> Result:
        return {"skills": registry.versions()}

    async def show(params: BaseModel) -> Result:
        assert isinstance(params, Chosen)  # noqa: S101
        return registry.describe(params.skill, params.version)

    async def test(params: BaseModel) -> Result:
        assert isinstance(params, TestParams)  # noqa: S101
        row = registry.pick(params.skill, params.version)
        if row["state"] == "REVOKED":
            raise Conflict("a revoked skill is not run, not even its tests")
        package = registry.verified(row["skill_id"], row["version"])
        declared = package.manifest.network.enabled
        if params.network and not declared:
            raise InvalidRequest("this skill does not declare network access")
        if testing.locked():
            raise Busy("another skill is being tested; try again when it has finished")
        async with testing:
            report = await runner.test(
                package,
                network=params.network and declared and services.config.network.enabled,
                per_test_s=settings.test_seconds,
                budget_s=settings.test_budget_seconds,
            )
        stored = registry.record_test(row["skill_id"], row["version"], package.hash, report)
        return {**stored, "report": report}

    async def approve(params: BaseModel) -> Result:
        assert isinstance(params, ApproveParams)  # noqa: S101
        return registry.approve(
            params.skill,
            params.version,
            params.hash,
            accept_new_permissions=params.grant_new_permissions,
        )

    async def revoke(params: BaseModel) -> Result:
        assert isinstance(params, RevokeParams)  # noqa: S101
        result = registry.revoke(params.skill, params.version, params.reason)
        stopped = runner.stop(params.skill, str(result["version"])) if params.stop_running else 0
        return {**result, "stopped_processes": stopped}

    async def rollback(params: BaseModel) -> Result:
        assert isinstance(params, Chosen)  # noqa: S101
        return registry.rollback(params.skill, params.version)

    async def remove(params: BaseModel) -> Result:
        assert isinstance(params, RemoveParams)  # noqa: S101
        return registry.remove(params.skill, params.version)

    async def uses(params: BaseModel) -> Result:
        assert isinstance(params, Chosen)  # noqa: S101
        found = registry.uses(params.skill, params.version)
        if not found and not registry.uses(params.skill, None):
            # A removed skill keeps its record; a name that never existed is an error.
            registry.pick(params.skill, None)
        return {"name": params.skill, "uses": found}

    def context(task_id: str, objective: str) -> list[str]:
        """Name a few matching approved skills, to tasks whose scope lets them run one."""
        if settings.shown == 0:
            return []
        try:
            scope = services.scopes.get(str(services.tasks.get(task_id)["scope_id"]))
        except NotFound, Forbidden:
            return []
        if "skill.run" not in scope.capabilities:
            return []
        return [note(item) for item in rank(objective, candidates(registry), settings.shown)]

    def daily() -> None:
        registry.audit()

    def doctor() -> list[dict[str, object]]:
        """Runs off the main thread, so it reads the last sweep rather than the database."""
        rows: list[dict[str, object]] = []
        tampered = registry.last_audit["tampered"]
        rows.append(
            {
                "check": "skills.integrity",
                "status": "FAIL" if tampered else "PASS",
                "detail": f"{registry.last_audit['checked']} stored versions checked"
                + (f"; revoked because their stored files changed: {tampered}" if tampered else ""),
            }
        )
        missing = []
        for name, program in INTERPRETERS.items():
            try:
                resolve_executable(program, Path("/"))
            except ToolFailure:
                missing.append(name)
        usable = os.access(SANDBOX_EXEC, os.X_OK)
        rows.append(
            {
                "check": "skills.runtime",
                "status": "PASS" if usable and not missing else "FAIL",
                "detail": f"sandbox {'present' if usable else 'missing'}; interpreters missing:"
                f" {', '.join(missing) or 'none'}",
            }
        )
        return rows

    return Feature(
        NAME,
        tools=(
            SkillRun(
                registry,
                runner,
                max_run_ms=settings.max_run_seconds * 1000,
                suspect=suspected.set,
            ),
            SkillFind(registry),
            SkillPropose(registry, limits),
        ),
        methods={
            "skill.add": Method(AddParams, add),
            "skill.list": Method(Empty, listing),
            "skill.show": Method(Chosen, show),
            "skill.test": Method(TestParams, test),
            "skill.approve": Method(ApproveParams, approve),
            "skill.revoke": Method(RevokeParams, revoke),
            "skill.rollback": Method(Chosen, rollback),
            "skill.remove": Method(RemoveParams, remove),
            "skill.uses": Method(Chosen, uses),
        },
        jobs=(watch,),
        context=context,
        daily=daily,
        status=lambda: {"versions": registry.counts()},
        doctor=doctor,
    )


# -- command line ----------------------------------------------------------------------------


def _say(text: str = "") -> None:
    from suar.cli import printable

    sys.stdout.write(printable(text) + "\n")


def _call(paths: AppPaths, method: str, **params: object) -> dict[str, Any]:
    from suar.client import Client

    with Client(paths) as client:
        return client.call(method, **params)


def _line(item: dict[str, Any]) -> str:
    tested = {None: "untested", True: "tests passed", False: "tests FAILED"}[item["tests_passed"]]
    return (
        f"{item['name']:<28} {item['version']:<9} {item['state']:<12} {item['effect']:<12}"
        f" {'net' if item['network'] else '-':<4} {item['source']:<9} {tested:<13} {item['hash']}"
    )


def _print(item: dict[str, Any]) -> None:
    _say(_line(item))
    if item["revoke_reason"]:
        _say(f"    revoked {item['revoked_utc']}: {item['revoke_reason']}")


def cmd_add(options: Options, paths: AppPaths) -> int:
    item = _call(
        paths, "skill.add", directory=str(Path(options.directory).resolve()), authored=options.mine
    )
    _say(_line(item))
    if not item["created"]:
        _say("This exact package was already stored; nothing changed.")
    _say(f"Review it with: suar skill show {item['name']} --version {item['version']}")
    return 0


def cmd_list(options: Options, paths: AppPaths) -> int:
    items = _call(paths, "skill.list")["skills"]
    for item in items:
        _print(item)
    if not items:
        _say("No skills are stored.")
    return 0


def _print_tests(report: dict[str, Any] | None) -> None:
    if report is None:
        _say("Tests: not run (or the evidence no longer verifies)")
        return
    network = "with network" if report["network"] else "no network"
    _say(f"Tests: {'PASSED' if report['passed'] else 'FAILED'} ({network}; {report['platform']})")
    for test in report["tests"]:
        _say(f"  {'ok  ' if test['passed'] else 'FAIL'} {test['name']}")
        for failure in test["failures"]:
            _say(f"       {failure}")


def cmd_show(options: Options, paths: AppPaths) -> int:
    from suar.cli import show

    item = _call(paths, "skill.show", skill=options.name, version=options.version)
    if options.json:
        show(item)
        return 0
    _print(item)
    if not item["intact"]:
        _say("TAMPERED: the stored files no longer match their hash. It has been revoked.")
        return 1
    _say(f"Description (written by its author): {item['manifest']['description']}")
    _say(f"Provenance: {item['source']} {json.dumps(item['provenance'])}")
    for key, value in item["permissions"].items():
        _say(f"  {key}: {value}")
    if item["new_permissions"]:
        _say(f"ASKS FOR MORE than {item['previous']}:")
        for extra in item["new_permissions"]:
            _say(f"  + {extra}")
    _print_tests(item["tests"])
    _say(f"Files ({item['size_bytes']} bytes):")
    for entry in item["files"]:
        _say(f"  {entry['sha256']}  {entry['size']:>8}  {entry['path']}")
    _say(f"Changes against {item['previous'] or 'nothing (first version)'}:")
    for entry in item["diff"]["files"]:
        _say(f"--- {entry['change']}: {entry['path']}")
        _say("(binary)" if entry.get("binary") else entry["diff"].rstrip("\n"))
        if entry.get("truncated"):
            _say("[diff cut short; see the full file]")
    if item["state"] == "VALIDATED":
        _say(f"\nApprove with: suar skill approve {item['name']} {item['version']} {item['hash']}")
    elif item["state"] == "QUARANTINED":
        _say(f"\nTest it with: suar skill test {item['name']} --version {item['version']}")
    return 0


def cmd_test(options: Options, paths: AppPaths) -> int:
    item = _call(
        paths, "skill.test", skill=options.name, version=options.version, network=options.network
    )
    _print_tests(item["report"])
    _say(_line(item))
    _say(f"Evidence: suar artifact {item['test_artifact_id']}")
    return 0 if item["report"]["passed"] else 1


def cmd_approve(options: Options, paths: AppPaths) -> int:
    item = _call(
        paths,
        "skill.approve",
        skill=options.name,
        version=options.version,
        hash=options.hash,
        grant_new_permissions=options.grant_new_permissions,
    )
    _say(_line(item))
    return 0


def _print_uses(uses: list[dict[str, Any]]) -> None:
    for use in uses:
        _say(
            f"  {use['used_utc']}  {use['task_id']} ({use['task_state']})  {use['action_id']}"
            f" ({use['action_state']}, {use['effect']})  {use['version']}  {use['objective']}"
        )
    if not uses:
        _say("  No task has run it.")


def cmd_revoke(options: Options, paths: AppPaths) -> int:
    item = _call(
        paths,
        "skill.revoke",
        skill=options.name,
        version=options.version,
        reason=options.reason,
        stop_running=not options.keep_running,
    )
    _say(_line(item))
    _say(
        f"Stopped {item['stopped_processes']} running process(es). Tasks and actions that used it:"
    )
    _print_uses(item["uses"])
    return 0


def cmd_rollback(options: Options, paths: AppPaths) -> int:
    _say(_line(_call(paths, "skill.rollback", skill=options.name, version=options.to)))
    return 0


def cmd_remove(options: Options, paths: AppPaths) -> int:
    item = _call(paths, "skill.remove", skill=options.name, version=options.version)
    _say(f"Removed {item['name']} {item['version']} ({item['hash']}).")
    return 0


def cmd_uses(options: Options, paths: AppPaths) -> int:
    _print_uses(_call(paths, "skill.uses", skill=options.name, version=options.version)["uses"])
    return 0


def cli(commands: Any, add: Add, nested: Nested) -> None:
    group = nested("skill", "Review, approve and revoke reusable skills")
    child = add(group, "add", cmd_add, "Store a skill directory in quarantine")
    child.add_argument("directory")
    child.add_argument(
        "--mine",
        action="store_true",
        help="you wrote this skill: its description may be shown to the planner as your note",
    )
    add(group, "list", cmd_list, "List every stored version")
    child = add(group, "show", cmd_show, "Show a version and what changed since the previous one")
    child.add_argument("name")
    child.add_argument("--version")
    child.add_argument("--json", action="store_true")
    child = add(group, "test", cmd_test, "Run a version's own tests in the sandbox")
    child.add_argument("name")
    child.add_argument("--version")
    child.add_argument("--network", action="store_true", help="allow its declared network use")
    child = add(group, "approve", cmd_approve, "Make exactly this hash the active version")
    child.add_argument("name")
    child.add_argument("version")
    child.add_argument("hash")
    child.add_argument(
        "--grant-new-permissions",
        action="store_true",
        help="accept that it may do more than the version it replaces",
    )
    child = add(group, "revoke", cmd_revoke, "Stop a version now and list what used it")
    child.add_argument("name")
    child.add_argument("--version")
    child.add_argument("--reason", default="revoked by the owner")
    child.add_argument("--keep-running", action="store_true", help="do not stop running processes")
    child = add(group, "rollback", cmd_rollback, "Reactivate an earlier approved version")
    child.add_argument("name")
    child.add_argument("--to", metavar="VERSION")
    child = add(group, "remove", cmd_remove, "Delete a version that is not active")
    child.add_argument("name")
    child.add_argument("version")
    child = add(group, "uses", cmd_uses, "List the tasks and actions that ran a skill")
    child.add_argument("name")
    child.add_argument("--version")
