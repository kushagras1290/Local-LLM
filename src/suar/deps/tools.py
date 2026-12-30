"""deps.inspect, deps.plan and deps.install: the only way a task acquires a dependency."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, ClassVar

from pydantic import Field

from suar.deps.classify import Assessment, preview
from suar.deps.model import PLAN_ID_HEX, PLAN_ID_PREFIX, DepsFailure, Need, Plan
from suar.deps.probe import resolve_project
from suar.deps.runner import Host
from suar.deps.service import Deps
from suar.policy.commands import is_within
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult, scratch_directory

PROBE_TIMEOUT_MS = 60_000
ProjectPath = Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^/[^\x00]*$")]


def outside(project: Path, context: ToolContext) -> tuple[str, ...]:
    return () if is_within(project, context.scope.roots) else (str(project),)


def policy_view(plan: Plan, assessment: Assessment) -> dict[str, object]:
    """What the owner's policy will say about this plan, told before anyone asks for it."""
    return {
        "effect": assessment.effect,
        "where": assessment.target,
        "refused": list(assessment.forbidden),
        "needs_approval": list(assessment.confirm)
        + (["OUTSIDE_SCOPE"] if assessment.outside_roots else []),
        "network": assessment.needs_network,
    }


def guidance(plan: Plan, assessment: Assessment) -> str:
    if plan.action == "blocked":
        return "This plan cannot run: " + " ".join(plan.blockers)
    if assessment.forbidden:
        return "Policy refuses this plan: " + ", ".join(assessment.forbidden)
    if plan.action == "reuse":
        return (
            "Already installed and verified with this exact lockfile; nothing to install."
            " deps.install with this plan_id only re-runs the check."
        )
    return "Call deps.install with this plan_id to run exactly these steps."


class InspectArguments(Arguments):
    project: ProjectPath


class DepsInspect(Tool[InspectArguments]):
    name = "deps.inspect"
    description = (
        "See what a project needs and what this Mac already has: manifests, lockfiles, installed"
        " toolchains with versions, missing ones, and dependencies SUAR already verified here."
    )
    tags = ("developer", "dependencies", "read")
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = PROBE_TIMEOUT_MS
    example: ClassVar[dict[str, object]] = {"project": "/authorized/root/app"}
    arguments = InspectArguments

    def __init__(self, deps: Deps) -> None:
        self._deps = deps

    def prepare(self, args: InspectArguments, context: ToolContext) -> Prepared:
        project = resolve_project(args.project)
        return Prepared(
            facts=Facts(
                self.name,
                "READ",
                outside_roots=outside(project, context),
                identity={"project": str(project)},
            ),
            preview={"summary": "Inspect a project's dependencies", "project": str(project)},
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: InspectArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        project = resolve_project(args.project)
        facts = self._deps.inspect(project)
        host = Host(context.config, context.paths, scratch_directory(context), context.cancel)
        facts["versions"] = await self._deps.runner.probe_versions(
            self._deps.toolchains(project), host
        )
        return ToolResult("SUCCEEDED", facts)


class DepsPlan(Tool[Need]):
    name = "deps.plan"
    description = (
        "Plan a dependency install without running anything. Give the project folder, the"
        " ecosystem (uv, pip, cargo, npm, pnpm, swiftpm, brew, or rustup for a Rust toolchain"
        " inside the project) and only the packages this task needs, each with a version"
        " constraint and a reason. Returns the exact commands, what they change, the hosts they"
        " contact and a plan_id for deps.install. target is project unless the owner asked for"
        " a user or system install."
    )
    tags = ("developer", "dependencies", "read")
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = 30_000
    example: ClassVar[dict[str, object]] = {
        "project": "/authorized/root/app",
        "ecosystem": "uv",
        "packages": [{"name": "pypdf", "constraint": ">=6,<7", "reason": "read PDF text"}],
    }
    arguments = Need

    def __init__(self, deps: Deps) -> None:
        self._deps = deps

    def prepare(self, args: Need, context: ToolContext) -> Prepared:
        project = resolve_project(args.project)
        return Prepared(
            facts=Facts(
                self.name,
                "READ",
                outside_roots=outside(project, context),
                identity={"project": str(project)},
            ),
            preview={"summary": "Plan a dependency install", "project": str(project)},
            timeout_ms=self.timeout_ms,
        )

    async def run(self, args: Need, prepared: Prepared, context: ToolContext) -> ToolResult:
        need, plan = self._deps.plan(args)
        assessment = self._deps.assess(plan, context.scope)
        self._deps.store.save_plan(need, plan, context.task_id)
        observation: dict[str, object] = {
            "plan_id": plan.plan_id,
            "action": plan.action,
            "satisfied": plan.action == "reuse",
            "policy": policy_view(plan, assessment),
            "next": guidance(plan, assessment),
            "plan": plan.as_dict(),
        }
        if unsettled := self._deps.store.unsettled(plan.project):
            observation["unsettled_installs"] = unsettled
            observation["warning"] = (
                "an earlier install in this project ended without a known outcome; the owner"
                " should check the project before another install"
            )
        return ToolResult("SUCCEEDED", observation)


class InstallArguments(Arguments):
    plan_id: Annotated[str, Field(pattern=rf"^{PLAN_ID_PREFIX}[0-9a-f]{{{PLAN_ID_HEX}}}$")]


class DepsInstall(Tool[InstallArguments]):
    name = "deps.install"
    description = (
        "Run a plan from deps.plan exactly as planned, then prove the result works and record"
        " the lockfile hash. Refused if the project or the plan changed since planning."
        " Installs outside the project always need the owner's approval."
    )
    tags = ("developer", "dependencies")
    # Decided per plan: a project install is reversible, anything wider is not.
    effect_class: ClassVar[Effect] = "UNKNOWN"
    timeout_ms = 1_800_000
    example: ClassVar[dict[str, object]] = {"plan_id": "dep-0123456789abcdef"}
    arguments = InstallArguments

    def __init__(self, deps: Deps) -> None:
        self._deps = deps

    def _current(self, args: InstallArguments) -> tuple[Need, Plan]:
        """The plan as it would be made right now. It must still be the one that was shown."""
        stored = self._deps.store.need_of(args.plan_id)
        if stored is None:
            raise DepsFailure("no such plan; call deps.plan first", reason="UNKNOWN_PLAN")
        need, plan = self._deps.plan(stored)
        if plan.plan_id != args.plan_id:
            raise DepsFailure(
                "the project, its lockfile or the toolchain changed since this plan was made;"
                " call deps.plan again",
                reason="PLAN_CHANGED",
            )
        if plan.action == "blocked":
            raise DepsFailure(
                "this plan cannot run: " + " ".join(plan.blockers), reason="PLAN_BLOCKED"
            )
        return need, plan

    def prepare(self, args: InstallArguments, context: ToolContext) -> Prepared:
        _, plan = self._current(args)
        assessment = self._deps.assess(plan, context.scope)
        return Prepared(
            facts=Facts(
                capability=self.name,
                effect=assessment.effect,
                forbidden=assessment.forbidden,
                confirm=assessment.confirm,
                needs_network=assessment.needs_network,
                outside_roots=assessment.outside_roots,
                # The whole plan: any difference at dispatch voids the approval.
                identity={"plan_sha256": plan.sha256, "plan": plan.body()},
            ),
            preview=preview(plan, assessment),
            timeout_ms=self._deps.settings.install_timeout_seconds * 1000,
        )

    async def run(
        self, args: InstallArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        need, plan = self._current(args)
        if plan.sha256 != prepared.facts.identity["plan_sha256"]:
            raise DepsFailure("the plan changed while waiting to run", reason="PLAN_CHANGED")
        assessment = self._deps.assess(plan, context.scope)
        if assessment.forbidden:
            raise DepsFailure("policy refuses this plan", reason="POLICY_DENIED")
        return await self._deps.runner.install(need, plan, assessment, context, prepared.timeout_ms)
