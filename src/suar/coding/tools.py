"""The tools a task uses: delegate, review, apply. Each states truthfully what it does."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Annotated, ClassVar

from pydantic import Field

from suar.adapters.shell import file_identity, resolve_executable
from suar.canonical import sha256_text
from suar.coding.agents import Agent, Agents, Detection
from suar.coding.git import Git
from suar.coding.loop import Delegation, Outcome, Request
from suar.coding.qa import Check
from suar.coding.review import review
from suar.coding.settings import CodingSettings
from suar.coding.store import RunStore
from suar.coding.worktree import RepoFacts, Worktrees
from suar.errors import NotFound, ToolFailure
from suar.policy.commands import classify, is_sensitive, is_within
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.redaction import redact
from suar.research.net import Egress
from suar.storage.tasks import TaskStore
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult, scratch_directory

LISTED_FILES = 40
MAX_FINDINGS_SHOWN = 60
MARGIN_SECONDS = 180
MAX_TIMEOUT_MS = 6 * 3600 * 1000
Text = Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[^\x00]*$")]
Argument = Annotated[str, Field(min_length=1, max_length=2048, pattern=r"^[^\x00]*$")]
Glob = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\\]+$")]


def repository(raw: str, context: ToolContext) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        raise ToolFailure("repo must be an absolute path")
    resolved = path.resolve()
    if not is_within(resolved, context.scope.roots) or is_sensitive(resolved):
        raise ToolFailure("repo is outside the authorized roots", reason="OUTSIDE_SCOPE")
    if not resolved.is_dir():
        raise ToolFailure("repo is not a directory")
    return resolved


class CheckArguments(Arguments):
    name: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,39}$")]
    argv: Annotated[tuple[Argument, ...], Field(min_length=1, max_length=64)]


class DelegateArguments(Arguments):
    repo: Text
    objective: Annotated[str, Field(min_length=8, max_length=8000, pattern=r"^[^\x00]*$")]
    provider: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")]
    checks: Annotated[tuple[CheckArguments, ...], Field(min_length=1, max_length=8)]
    acceptance: Annotated[str, Field(max_length=4000, pattern=r"^[^\x00]*$")] = ""
    base_ref: Annotated[str, Field(min_length=1, max_length=200)] = "HEAD"
    max_repair_cycles: Annotated[int, Field(ge=0, le=10)] = 3
    protect: Annotated[tuple[Glob, ...], Field(max_length=50)] = ()


class Delegate(Tool[DelegateArguments]):
    name = "coding.delegate"
    description = (
        "Hand one coding task in a git repository to an external coding agent (a third-party"
        " CLI), working on an isolated copy. SUAR then runs the given checks itself, with the"
        " original tests, and lets the agent repair failures a limited number of times. The"
        " result is a patch and test evidence; the repository is not changed. Sends the"
        " repository's tracked files to the provider, so the owner must approve every call."
    )
    tags = ("developer", "delegation")
    # A real provider receives repository content. Only the offline mock is less than this.
    effect_class: ClassVar[Effect] = "EXTERNAL"
    timeout_ms = 3_600_000
    example: ClassVar[dict[str, object]] = {
        "repo": "/authorized/root/project",
        "objective": "Make tests/test_parser.py::test_empty_input pass without changing tests.",
        "provider": "claude_code",
        "checks": [{"name": "unit", "argv": ["python3", "-m", "pytest", "-q"]}],
    }
    arguments = DelegateArguments

    def __init__(
        self,
        settings: CodingSettings,
        agents: Agents,
        worktrees: Worktrees,
        delegation: Delegation,
        tasks: TaskStore,
    ) -> None:
        self._settings = settings
        self._agents = agents
        self._worktrees = worktrees
        self._delegation = delegation
        self._tasks = tasks

    def _gates(self, agent: Agent, context: ToolContext) -> list[str]:
        """Standing refusals. None of them can be lifted by an approval."""
        forbidden: list[str] = []
        if not context.config.delegation.enabled:
            forbidden.append("DELEGATION_DISABLED")
        if not context.scope.external_agent.enabled:
            forbidden.append("EXTERNAL_AGENT_NOT_IN_SCOPE")
        allowed = Egress(hosts=context.scope.network.hosts)
        if not all(allowed.allows_host(host) for host, _ in agent.destinations):
            forbidden.append("HOST_NOT_ALLOWED")
        return list(dict.fromkeys(forbidden))

    def _repairs(self, args: DelegateArguments, context: ToolContext) -> int:
        try:
            left = self._tasks.remaining(context.task_id, "repair_cycles")
        except NotFound:
            left = 0
        return max(0, min(args.max_repair_cycles, self._settings.max_repair_cycles, left))

    def _timeout(self, repairs: int, checks: int) -> int:
        runs = (repairs + 2) * (1 + self._settings.flaky_reruns) * checks
        seconds = (
            (repairs + 1) * self._settings.agent_timeout_seconds
            + runs * self._settings.test_timeout_seconds
            + MARGIN_SECONDS
        )
        return min(seconds * 1000, MAX_TIMEOUT_MS)

    def _check_facts(
        self, args: DelegateArguments, repo: Path, context: ToolContext
    ) -> tuple[list[str], list[object]]:
        """Words no command may contain, and the identity of each program named by a path."""
        forbidden: list[str] = []
        programs: list[object] = []
        for check in args.checks:
            name = check.argv[0]
            executable = Path(name) if Path(name).is_absolute() else None
            if executable is None and "/" not in name:
                executable = resolve_executable(name, repo)
            if executable is not None:
                if not executable.is_file():
                    raise ToolFailure(f"check {check.name}: executable not found: {name}")
                programs.append(file_identity(executable))
            found = classify(
                list(check.argv), executable or repo / name, repo, context.scope.roots, trusted=True
            )
            forbidden += found.forbidden
        return forbidden, programs

    def _preview(
        self,
        args: DelegateArguments,
        agent: Agent,
        detection: Detection,
        facts: RepoFacts,
        repairs: int,
        external: bool,
    ) -> dict[str, object]:
        paths = [entry.path for entry in facts.entries]
        shown = paths[:LISTED_FILES]
        if len(paths) > LISTED_FILES:
            shown.append(f"... and {len(paths) - LISTED_FILES} more")
        notes: list[str] = []
        if facts.status.modified or facts.status.untracked:
            notes.append(
                f"{facts.status.modified} uncommitted changes and {facts.status.untracked}"
                " untracked items are in the repository; they are not part of this delegation"
                " and are not touched."
            )
        if facts.submodules:
            notes.append(f"Submodules are not included: {', '.join(facts.submodules[:10])}")
        if facts.lfs:
            notes.append("Git LFS files are sent as pointers, not as content.")
        if facts.unscanned:
            notes.append(f"{facts.unscanned} large files were not scanned for credentials.")
        return {
            "summary": f"Delegate a coding task to {agent.label}",
            "provider": agent.label,
            "provider_version": detection.version,
            "sent_to": [f"{host}:{port}" for host, port in agent.destinations]
            or "nothing leaves this Mac (local mock)",
            "instruction": redact(args.objective),
            "acceptance": redact(args.acceptance),
            "repository": str(facts.root),
            "base": f"{facts.base_ref} ({facts.base_commit[:12]})",
            "files_sent": f"{len(paths)} tracked files, {facts.total_bytes} bytes, no history",
            "files": shown,
            "withheld": [f"{path}: {reason}" for path, reason in facts.withheld[:LISTED_FILES]],
            "checks": [f"{check.name}: {' '.join(check.argv)}" for check in args.checks],
            "repair_cycles": repairs,
            "protected": "tests, fixtures, test configuration, dependency manifests and lock"
            " files cannot be changed by the agent",
            "billing": agent.billing,
            "notes": notes,
            "effect": "EXTERNAL" if external else "REVERSIBLE",
            "network": external,
            "reversible": not external,
            "rollback": "the worktree can be discarded; content already sent to the provider"
            " cannot be recalled"
            if external
            else "discard the worktree",
            "changes_repository": False,
            "cost_minor": 0,
        }

    def prepare(self, args: DelegateArguments, context: ToolContext) -> Prepared:
        agent = self._agents.get(args.provider)
        external = bool(agent.destinations)
        effect: Effect = "EXTERNAL" if external else "REVERSIBLE"
        gates = self._gates(agent, context)
        if gates:
            # Refused on standing settings alone: the repository and the provider are not touched.
            return Prepared(
                Facts(self.name, effect, forbidden=tuple(gates), needs_network=external),
                {"summary": f"Delegate a coding task to {agent.label}", "refused": gates},
                self.timeout_ms,
            )
        repo = repository(args.repo, context)
        detection = self._agents.detect(args.provider)
        if not detection.usable:
            problem = "; ".join(detection.problems) or "it is not installed on this Mac"
            raise ToolFailure(
                f"{agent.label} cannot be used: {problem}", reason="MISSING_CAPABILITY"
            )
        names = [check.name for check in args.checks]
        if len(set(names)) != len(names):
            raise ToolFailure("check names must be unique")
        forbidden, programs = self._check_facts(args, repo, context)
        facts = self._worktrees.inspect(repo, args.base_ref, within=context.scope.roots)
        repairs = self._repairs(args, context)
        identity: dict[str, object] = {
            "provider": agent.name,
            "provider_cli": detection.identity,
            "hosts": [f"{host}:{port}" for host, port in agent.destinations],
            "repo": str(repo),
            "base_commit": facts.base_commit,
            "data_scope": facts.scope_hash(),
            "instruction": sha256_text(args.objective + "\0" + args.acceptance),
            "checks": [[check.name, *check.argv] for check in args.checks],
            "programs": programs,
            "protect": list(args.protect),
            "repair_cycles": repairs,
        }
        return Prepared(
            facts=Facts(
                capability=self.name,
                effect=effect,
                forbidden=tuple(dict.fromkeys(forbidden)),
                # Every delegation is shown to the owner, whatever the scope allows.
                confirm=("DELEGATION",),
                needs_network=external,
                identity=identity,
            ),
            preview=self._preview(args, agent, detection, facts, repairs, external),
            timeout_ms=self._timeout(repairs, len(args.checks)),
            state={"repairs": repairs},
            budget={"repair_cycles": repairs} if repairs else {},
        )

    async def run(
        self, args: DelegateArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        agent = self._agents.get(args.provider)
        if self._gates(agent, context) or not context.approved:
            raise ToolFailure("a delegation needs the owner's approval", reason="NOT_APPROVED")
        repo = repository(args.repo, context)
        facts = await asyncio.to_thread(
            self._worktrees.inspect, repo, args.base_ref, within=context.scope.roots
        )
        if facts.base_commit != prepared.facts.identity.get("base_commit"):
            raise ToolFailure("the base commit changed after approval", reason="STALE_REVISION")
        repairs = int(str(prepared.state.get("repairs", 0)))
        outcome = await self._delegation.run(
            Request(
                provider=args.provider,
                objective=args.objective,
                acceptance=args.acceptance,
                checks=tuple(Check(check.name, check.argv) for check in args.checks),
                protect=args.protect,
                repairs=repairs,
                facts=facts,
                scope_id=context.scope.scope_id,
                roots=context.scope.roots,
            ),
            task_id=context.task_id,
            action_id=context.action_id,
            cancel=context.cancel,
            timeout_ms=prepared.timeout_ms,
        )
        return _result(outcome)


def _result(outcome: Outcome) -> ToolResult:
    usage = {"repair_cycles": outcome.repairs_used}
    diff = outcome.result.get("diff")
    artifacts = (str(diff["artifact"]),) if isinstance(diff, dict) and diff.get("artifact") else ()
    if outcome.state == "PASSED":
        return ToolResult("SUCCEEDED", outcome.result, artifacts, usage=usage)
    if outcome.state == "CANCELLED":
        # Not "CANCELLED" as an error class: what happened is known and recorded, including
        # whether anything was sent, so this is not an action of unknown effect.
        return ToolResult(
            "CANCELLED", outcome.result, artifacts, "DELEGATION_CANCELLED", usage=usage
        )
    return ToolResult("FAILED", outcome.result, artifacts, outcome.reason, usage=usage)


class ReviewArguments(Arguments):
    repo: Text


class Review(Tool[ReviewArguments]):
    name = "coding.review"
    description = (
        "Review a repository without changing it: languages, manifests, entry points, and"
        " findings from static reading, each with file, line and the line's text. Runs nothing"
        " and writes nothing. 'likely' and 'needs review' findings are not confirmed defects."
    )
    tags = ("developer", "read")
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = 120_000
    example: ClassVar[dict[str, object]] = {"repo": "/authorized/root/project"}
    arguments = ReviewArguments

    def prepare(self, args: ReviewArguments, context: ToolContext) -> Prepared:
        repo = repository(args.repo, context)
        return Prepared(
            Facts(self.name, "READ", identity={"repo": str(repo)}),
            {"summary": "Review a repository without changing it", "repo": str(repo)},
            self.timeout_ms,
        )

    async def run(
        self, args: ReviewArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        repo = repository(args.repo, context)
        report = await asyncio.to_thread(review, repo)
        encoded = json.dumps(report, ensure_ascii=False, indent=1).encode()
        artifact = context.artifacts.put(
            encoded,
            mime="application/json",
            task_id=context.task_id,
            action_id=context.action_id,
            purpose=f"review:{context.action_id}",
        )
        findings = report["findings"]
        assert isinstance(findings, list)  # noqa: S101 - built by ``review``
        shown = {**report, "findings": findings[:MAX_FINDINGS_SHOWN], "report_artifact": artifact}
        if len(findings) > MAX_FINDINGS_SHOWN:
            shown["findings_omitted_here"] = len(findings) - MAX_FINDINGS_SHOWN
        return ToolResult("SUCCEEDED", shown, (artifact,))


class ApplyArguments(Arguments):
    run_id: Annotated[str, Field(pattern=r"^cr-[0-9a-f]{32}$")]


class Apply(Tool[ApplyArguments]):
    name = "coding.apply"
    description = (
        "Apply the patch of a delegation that passed its checks to the working tree of the"
        " owner's repository. Nothing is staged, committed, merged or pushed. Always needs the"
        " owner's approval."
    )
    tags = ("developer", "write")
    effect_class: ClassVar[Effect] = "REVERSIBLE"
    timeout_ms = 120_000
    example: ClassVar[dict[str, object]] = {"run_id": "cr-" + "0" * 32}
    arguments = ApplyArguments

    def __init__(self, store: RunStore, worktrees: Worktrees) -> None:
        self._store = store
        self._worktrees = worktrees

    def _run(self, args: ApplyArguments, context: ToolContext) -> tuple[Path, str, str]:
        try:
            row = self._store.get(args.run_id)
        except NotFound as error:
            raise ToolFailure(error.message) from error
        repo = repository(str(row["repo_root"]), context)
        if row["state"] != "PASSED":
            raise ToolFailure(
                f"run {args.run_id} is {row['state']}; only a run that passed its checks"
                " can be applied",
                reason="NOT_PASSED",
            )
        if row["applied_utc"] is not None:
            raise ToolFailure("this patch was already applied", reason="ALREADY_APPLIED")
        if row["diff_artifact"] is None or row["diff_sha256"] is None:
            raise ToolFailure("the run produced no patch")
        return repo, str(row["diff_artifact"]), str(row["diff_sha256"])

    def prepare(self, args: ApplyArguments, context: ToolContext) -> Prepared:
        repo, artifact, digest = self._run(args, context)
        result = json.loads(self._store.get(args.run_id)["result_json"])
        status = self._worktrees.status(repo)
        changed = (result.get("diff") or {}).get("files") or []
        files = [
            f"{item.get('path')} (+{item.get('added')} -{item.get('deleted')})"
            for item in changed[:LISTED_FILES]
        ]
        if len(changed) > LISTED_FILES:
            files.append(f"... and {len(changed) - LISTED_FILES} more")
        return Prepared(
            facts=Facts(
                capability=self.name,
                effect="REVERSIBLE",
                confirm=("APPLY_PATCH",),
                identity={
                    "run": args.run_id,
                    "repo": str(repo),
                    "patch": digest,
                    "head": status.head,
                    "status": status.digest,
                },
            ),
            preview={
                "summary": "Apply a tested patch to your working tree",
                "repository": str(repo),
                "run": args.run_id,
                "patch_artifact": artifact,
                "patch_sha256": digest,
                "files": files,
                "tested_against": str(result["original_repository"].get("base_commit", ""))[:12],
                "current_head": status.head[:12],
                "effect": "REVERSIBLE",
                "reversible": True,
                "rollback": "git apply -R with the same patch; nothing is staged or committed",
                "cost_minor": 0,
            },
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: ApplyArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        repo, artifact, digest = self._run(args, context)
        patch = context.artifacts.read(artifact, limit=256 * 1024 * 1024)
        if hashlib.sha256(patch).hexdigest() != digest:
            raise ToolFailure("the stored patch does not match its recorded digest")
        scratch = scratch_directory(context)
        file = scratch / "candidate.patch"
        file.write_bytes(patch)
        # The one git command that writes in the owner's repository: working tree only, and the
        # sandbox still refuses hooks and configuration.
        git = Git(context.paths, scratch, writable_roots=(str(repo),))
        options = ["-C", str(repo), "apply", "--whitespace=nowarn"]
        check = await asyncio.to_thread(git.run, [*options, "--check", str(file)], check=False)
        if not check.ok:
            raise ToolFailure(
                f"the patch does not apply to the working tree as it is now: {check.error()}",
                reason="PATCH_CONFLICT",
            )
        applied = await asyncio.to_thread(git.run, [*options, str(file)], check=False)
        if not applied.ok:
            return ToolResult(
                "UNKNOWN",
                {"error": f"git apply stopped: {applied.error()}", "repository": str(repo)},
                error_class="APPLY_INTERRUPTED",
            )
        self._store.stamp(args.run_id, "applied_utc")
        return ToolResult(
            "SUCCEEDED",
            {
                "repository": str(repo),
                "run": args.run_id,
                "patch_sha256": digest,
                "applied_to": "working tree only; nothing staged or committed",
                "undo": f"suar artifact {artifact} | git -C {repo} apply -R",
            },
        )
