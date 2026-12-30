"""Delegation with independent QA (D05): baseline, agent, protected checks, bounded repair.

SUAR decides everything here. The agent edits a worktree; SUAR records what it left, undoes any
change to a protected path, runs the checks itself and compares them with the baseline it took
before the agent started. A failed run ends in a failure report, never in a pass, and the
owner's repository is not written at any point.
"""

from __future__ import annotations

import asyncio
import calendar
import contextlib
import hashlib
import json
import logging
import os
import shutil
import signal
import time
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path
from typing import Final

from suar.adapters.process import ProcessReceipt, run_process
from suar.adapters.shell import file_identity, minimal_environment
from suar.canonical import canonical_hash
from suar.clock import from_iso
from suar.coding.agents import Agent, AgentRequest, Agents
from suar.coding.confine import Confinement, confine, interpreter
from suar.coding.git import GitError
from suar.coding.proc import run_bounded
from suar.coding.protect import LOCKS, Protected, protected_for
from suar.coding.proxy import EgressProxy
from suar.coding.qa import Check, CheckRun, Comparison, Qa, compare, has_regression
from suar.coding.settings import CodingSettings
from suar.coding.store import ACTIVE, RunStore
from suar.coding.worktree import RepoFacts, Worktree, Worktrees
from suar.config import Config
from suar.errors import Conflict, ToolFailure
from suar.logs import log
from suar.paths import AppPaths
from suar.redaction import redact
from suar.storage.artifacts import ArtifactStore
from suar.storage.tasks import TaskStore, new_id

_logger = logging.getLogger("suar.coding")
LAUNCHER: Final = Path(__file__).with_name("launch.py")
PID_FILE: Final = "agent.pid"
MAX_PROMPT_CHARS: Final = 48_000
LISTED_FILES: Final = 40
SETUP_SECONDS: Final = 120
PS: Final = "/bin/ps"
CHANGE_WORDS: Final = {"A": "added", "M": "modified", "D": "deleted", "T": "type changed"}
AGENT_OK: Final = "COMPLETED"
NEXT_STEPS: Final = {
    "PASSED": [
        "Review the patch: suar artifact <diff artifact>",
        "Apply it to your working tree, with your approval: suar coding apply RUN",
        "Or drop it: suar coding discard RUN",
    ],
    "FAILED": [
        "The candidate patch and every log are kept; nothing was applied.",
        "Fix it yourself from the patch, start another delegation, or: suar coding discard RUN",
    ],
    "CANCELLED": ["The worktree is kept until: suar coding discard RUN"],
}


@dataclass(frozen=True, slots=True)
class Request:
    provider: str
    objective: str
    acceptance: str
    checks: tuple[Check, ...]
    protect: tuple[str, ...]
    repairs: int
    facts: RepoFacts
    scope_id: str
    roots: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Outcome:
    state: str
    reason: str
    result: dict[str, object]
    repairs_used: int
    data_sent: bool


@dataclass(slots=True)
class _Evaluation:
    accepted: bool
    record: dict[str, object]
    checks: list[CheckRun] = field(default_factory=list)
    comparison: Comparison | None = None
    rejected: list[dict[str, object]] = field(default_factory=list)
    reason: str | None = None


@dataclass(slots=True)
class _Run:
    run_id: str
    task_id: str
    action_id: str | None
    provider: str
    repo: Path
    worktree: Worktree
    checks: list[Check]
    protected: Protected
    files: dict[str, tuple[str, str]]
    private: tuple[str, ...]
    cancel: asyncio.Event
    deadline: float
    spec: dict[str, object]
    baseline: list[CheckRun] = field(default_factory=list)
    cycles: list[dict[str, object]] = field(default_factory=list)
    rejected: list[dict[str, object]] = field(default_factory=list)
    prompts: list[str] = field(default_factory=list)
    session: str | None = None
    started: bool = False
    last: _Evaluation | None = None

    def out_of_time(self) -> bool:
        return time.monotonic() >= self.deadline


def _process_start(pid: int) -> float | None:
    done = run_bounded(
        [PS, "-o", "lstart=", "-p", str(pid)],
        cwd=Path("/"),
        # A zone name alone ("IST") is read by ``ps`` as UTC, so ask for UTC and read it as such.
        env={"LC_ALL": "C", "TZ": "UTC0"},
        timeout_s=5,
        cap=4096,
    )
    text = done.text().strip()
    if not done.ok or not text:
        return None
    try:
        return float(calendar.timegm(time.strptime(text, "%a %b %d %H:%M:%S %Y")))
    except ValueError:
        return None


def stop_leftover(record: Path) -> str | None:
    """Stop an agent that outlived the supervisor that started it. Returns what was done.

    The record holds the id of the agent's process group and was written when it started. A
    process with that id that began later is somebody else's and is left alone.
    """
    try:
        pid = int(record.read_text(encoding="ascii").strip())
        written = record.stat().st_mtime
    except OSError, ValueError:
        return None
    record.unlink(missing_ok=True)
    started = _process_start(pid)
    if pid <= 1 or started is None or started > written + 2:
        return None
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError, PermissionError:
        return None
    return f"stopped agent process group {pid}, left running by the previous supervisor"


def _command_text(argv: tuple[str, ...]) -> str:
    """A check command as shown to the provider: without the local directory of its program."""
    return " ".join([Path(argv[0]).name, *argv[1:]])


def _check_lines(runs: list[CheckRun], comparison: Comparison | None) -> list[str]:
    rows = {str(row["name"]): row for row in (comparison.checks if comparison else [])}
    lines: list[str] = []
    for run in runs:
        lines.append(
            f"- {run.name}: `{_command_text(run.command)}` ended {run.result}"
            f" (exit status {run.exit_code})."
        )
        row = rows.get(run.name, {})
        for key, title in (
            ("regressed", "Passed before your change, fails now"),
            ("pre_existing_failures", "Failed before your change and still fails"),
            ("missing_tests", "No longer runs (not acceptable)"),
            ("newly_skipped", "Now skipped (not acceptable)"),
        ):
            items = row.get(key)
            if isinstance(items, list) and items:
                lines.append(f"  {title}: {', '.join(str(item) for item in items)}")
        if run.result != "PASS":
            if comparison is None and run.tests:
                broken = [test for test, outcome in run.tests.items() if outcome != "passed"]
                lines.append(f"  Failing: {', '.join(broken[:25])}")
            if run.note:
                lines.append(f"  Note: {run.note}")
            if run.excerpt:
                lines += ["  Output (end):", *(f"    {line}" for line in run.excerpt.splitlines())]
    return lines


def build_prompt(
    objective: str,
    acceptance: str,
    protected: Protected,
    baseline: list[CheckRun],
    feedback: _Evaluation | None,
    cycle: int,
) -> str:
    lines = [
        "You are working in a copy of a repository prepared for this one task. Your working"
        " directory is its top directory.",
        "",
        "Task:",
        objective.strip(),
        "",
        "Acceptance:",
        acceptance.strip() or "Every check listed below passes.",
        "",
        "Rules:",
        "- Change files only inside this directory. Do not commit: the working tree is collected"
        " as it is when you finish.",
        "- Do not create, change, delete or rename tests, fixtures, snapshots, test"
        " configuration, dependency manifests or lock files. Such changes are undone and"
        " reported. Protected patterns: " + ", ".join((*protected.exact, *protected.patterns)),
        "- Do not add a module named like one of Python's standard library or of the test runner"
        " where it would be imported instead. It is removed too.",
        "- The checks are run independently after you finish, with the original tests. What you"
        " report about them is not used.",
        "- You have no network access beyond your own provider and cannot install packages.",
        "",
    ]
    if feedback is None:
        lines += ["State of the checks before any change:", *_check_lines(baseline, None)]
    else:
        lines.append(f"Attempt {cycle} did not pass. Result of the independent run:")
        if feedback.rejected:
            lines.append("Changes that were undone because the path is protected:")
            lines += [
                f"- {item['path']} ({item['change']}): {item['reason']}"
                for item in feedback.rejected
            ]
        if feedback.reason:
            lines.append(f"- {feedback.reason}")
        lines += _check_lines(feedback.checks, feedback.comparison)
        lines += ["", "Your earlier changes are still in the working tree. Repair the cause."]
    return redact("\n".join(lines))[:MAX_PROMPT_CHARS]


class Delegation:
    def __init__(
        self,
        *,
        paths: AppPaths,
        config: Config,
        settings: CodingSettings,
        artifacts: ArtifactStore,
        tasks: TaskStore,
        store: RunStore,
        worktrees: Worktrees,
        agents: Agents,
    ) -> None:
        self._paths = paths
        self._config = config
        self._settings = settings
        self._artifacts = artifacts
        self._tasks = tasks
        self._store = store
        self._worktrees = worktrees
        self._agents = agents
        self._qa = Qa(
            paths,
            config,
            artifacts,
            timeout_s=settings.test_timeout_seconds,
            read_paths=settings.read_paths,
        )

    # -- a delegation ----------------------------------------------------------------------------

    async def run(
        self,
        request: Request,
        *,
        task_id: str,
        action_id: str,
        cancel: asyncio.Event,
        timeout_ms: int,
    ) -> Outcome:
        agent = self._agents.get(request.provider)
        detection = self._agents.detect(request.provider)
        binary = agent.locate()
        if binary is None or not detection.usable:
            raise ToolFailure(
                f"{agent.label} cannot be used: "
                + ("; ".join(detection.problems) or "it is not installed"),
                reason="MISSING_CAPABILITY",
            )
        facts = request.facts
        run_id = new_id("cr")
        spec: dict[str, object] = {
            "provider": request.provider,
            "provider_version": detection.version,
            "objective": request.objective,
            "acceptance": request.acceptance,
            "checks": [{"name": c.name, "argv": list(c.argv)} for c in request.checks],
            "max_repair_cycles": request.repairs,
            "base_ref": facts.base_ref,
            "private": list(request.roots),
            "withheld": [path for path, _ in facts.withheld],
            "submodules": list(facts.submodules),
            "status_before": {"head": facts.status.head, "digest": facts.status.digest},
            "data_scope": {
                "provider": agent.label,
                "hosts": [host for host, _ in agent.destinations],
                "files": len(facts.entries),
                "bytes": facts.total_bytes,
                "scope_hash": facts.scope_hash(),
                "withheld": [list(item) for item in facts.withheld],
                "history": "not included",
                "untracked_and_uncommitted": "not included",
            },
        }
        self._store.create(
            run_id,
            task_id=task_id,
            action_id=action_id,
            scope_id=request.scope_id,
            provider=request.provider,
            repo_root=str(facts.root),
            base_commit=facts.base_commit,
            workspace=str(self._worktrees.home(run_id)),
            branch=f"suar/{run_id}",
            spec=spec,
        )
        self._emit("coding.started", task_id, action_id, run_id=run_id, provider=request.provider)
        worktree = await asyncio.to_thread(self._worktrees.create, facts, run_id)
        files = await asyncio.to_thread(worktree.manifest, worktree.base)
        protected = protected_for(
            [check.argv for check in request.checks],
            (*self._settings.protect, *request.protect),
            files,
        )
        spec |= {
            "base": worktree.base,
            "patterns": list(protected.patterns),
            "exact": list(protected.exact),
            "shadows": list(protected.shadows),
            "import_roots": list(protected.import_roots),
            "protected_digest": protected.digest(files),
            "protected_files": len(protected.manifest(files)),
            "environment_hash": self._environment_hash(request.checks, worktree, files),
        }
        spec["suite_id"] = f"suite-{str(spec['protected_digest'])[:16]}"
        self._store.set_spec(run_id, spec)
        state = _Run(
            run_id=run_id,
            task_id=task_id,
            action_id=action_id,
            provider=request.provider,
            repo=facts.root,
            worktree=worktree,
            checks=list(request.checks),
            protected=protected,
            files=files,
            private=request.roots,
            cancel=cancel,
            deadline=time.monotonic() + timeout_ms / 1000,
            spec=spec,
        )
        self._store.set_state(run_id, "BASELINE")
        state.baseline = await self._qa.run(
            worktree,
            worktree.base,
            state.checks,
            label="baseline",
            private=state.private,
            task_id=task_id,
            action_id=action_id,
            cancel=cancel,
            deadline=state.deadline,
        )
        self._store.set_baseline(run_id, [run.stored() for run in state.baseline])
        if cancel.is_set():
            return await self._finish(state, "CANCELLED", "CANCELLED_BEFORE_DELEGATION")
        unusable = [run for run in state.baseline if run.result in ("ERROR", "NOT_RUN")]
        if unusable and all(run.exit_code is None for run in unusable):
            # Nothing has left the machine yet, and a check that cannot run can judge nothing.
            return await self._finish(state, "FAILED", "CHECK_NOT_RUNNABLE")
        feedback: _Evaluation | None = None
        for cycle in range(request.repairs + 1):
            if state.out_of_time():
                return await self._finish(state, "FAILED", "TIME_BUDGET_EXHAUSTED")
            status = await self._call_agent(state, agent, binary, cycle, feedback)
            if status == "CANCELLED":
                return await self._finish(state, "CANCELLED", "CANCELLED")
            feedback = await self._evaluate(state, cycle)
            if cancel.is_set():
                return await self._finish(state, "CANCELLED", "CANCELLED")
            if feedback.accepted:
                return await self._finish(state, "PASSED", "CHECKS_PASSED")
            if feedback.reason is not None and feedback.comparison is None:
                return await self._finish(state, "FAILED", "CANDIDATE_REJECTED")
            if status != AGENT_OK:
                # The provider is not in a state to be asked again (RB11).
                return await self._finish(state, "FAILED", f"AGENT_{status}")
            if cycle == request.repairs:
                return await self._finish(state, "FAILED", "REPAIR_BUDGET_EXHAUSTED")
        return await self._finish(state, "FAILED", "REPAIR_BUDGET_EXHAUSTED")

    def _environment_hash(
        self, checks: tuple[Check, ...], worktree: Worktree, files: dict[str, tuple[str, str]]
    ) -> str:
        locks = Protected(LOCKS)
        executables: list[object] = []
        for check in checks:
            found = self._qa.executable(check.argv[0], worktree.tree)
            executables.append(file_identity(found) if found else None)
        return canonical_hash(
            {
                "commands": [[check.name, *check.argv] for check in checks],
                "executables": executables,
                "locks": locks.manifest(files),
            }
        )

    def _emit(self, kind: str, task_id: str, action_id: str | None, **payload: object) -> None:
        self._tasks.emit(kind, payload, task_id=task_id, action_id=action_id)

    # -- one call to the agent -------------------------------------------------------------------

    async def _call_agent(
        self, state: _Run, agent: Agent, binary: Path, cycle: int, feedback: _Evaluation | None
    ) -> str:
        worktree = state.worktree
        spec = state.spec
        prompt = build_prompt(
            str(spec["objective"]),
            str(spec["acceptance"]),
            state.protected,
            state.baseline,
            feedback,
            cycle,
        )
        prompt_id = self._artifacts.put(
            prompt.encode(),
            mime="text/plain; charset=utf-8",
            task_id=state.task_id,
            action_id=state.action_id,
            purpose=f"coding-prompt:{state.run_id}:{cycle}",
        )
        state.prompts.append(prompt_id)
        # Durable before the process exists: after a crash this row says "may have been sent".
        self._store.start_cycle(state.run_id, cycle)
        self._emit(
            "coding.agent_started",
            state.task_id,
            state.action_id,
            run_id=state.run_id,
            cycle=cycle,
            provider=state.provider,
        )
        state.started = True
        request = AgentRequest(prompt, worktree.tree, worktree.scratch, cycle, state.session)
        record = worktree.home / PID_FILE
        egress: dict[str, object] = {"network": "none"}
        async with contextlib.AsyncExitStack() as stack:
            port: int | None = None
            proxy: EgressProxy | None = None
            if agent.destinations:
                proxy = await stack.enter_async_context(
                    EgressProxy(agent.destinations, agent.egress())
                )
                port = proxy.port
            confinement = Confinement(
                paths=self._paths,
                scratch=worktree.scratch,
                writable=(worktree.tree,),
                readable=(
                    *agent.read_paths(binary),
                    worktree.repo,
                    *(Path(item) for item in self._settings.read_paths),
                ),
                private=state.private,
                state=agent.state_paths(),
                frozen=agent.frozen_paths(),
                proxy_port=port,
                keychain=agent.keychain,
            )
            environment = minimal_environment(worktree.scratch) | agent.environment()
            if port is not None:
                address = f"http://127.0.0.1:{port}"
                environment |= dict.fromkeys(
                    ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy", "ALL_PROXY"), address
                )
            python, _ = interpreter()
            command = [
                *(str(python), "-I", "-S", "-B", str(LAUNCHER), str(record)),
                *confine(confinement, agent.command(binary, request)),
            ]
            remaining = max(1.0, state.deadline - time.monotonic())
            receipt = await run_process(
                command,
                cwd=worktree.tree,
                env=environment,
                timeout_s=min(self._settings.agent_timeout_seconds, remaining),
                grace_s=self._config.execution.cancel_grace_seconds,
                output_cap=self._config.execution.log_cap_bytes // 2,
                cancel=state.cancel,
            )
            if proxy is not None:
                egress = proxy.log.public()
        record.unlink(missing_ok=True)
        return self._record_agent(state, agent, cycle, receipt, prompt_id, egress)

    def _record_agent(
        self,
        state: _Run,
        agent: Agent,
        cycle: int,
        receipt: ProcessReceipt,
        prompt_id: str,
        egress: dict[str, object],
    ) -> str:
        log_id = self._artifacts.put(
            redact(
                "== stdout ==\n"
                + receipt.stdout.decode("utf-8", "replace")
                + "\n== stderr ==\n"
                + receipt.stderr.decode("utf-8", "replace")
            ).encode(),
            mime="text/plain",
            task_id=state.task_id,
            action_id=state.action_id,
            purpose=f"coding-agent-log:{state.run_id}:{cycle}",
        )
        claim, usage = "", {}
        if receipt.cancelled:
            status = "CANCELLED"
        elif receipt.timed_out:
            status = "HUNG"
        else:
            report = agent.interpret(receipt)
            claim, usage = report.message, report.usage
            state.session = report.session or state.session
            status = report.failure or AGENT_OK
            if status == AGENT_OK and receipt.exit_code != 0:
                status = "CRASHED"
        entry: dict[str, object] = {
            "status": status,
            "exit_code": receipt.exit_code,
            "signal": receipt.signal,
            "duration_ms": receipt.duration_ms,
            # Untrusted: what the provider says. It has no bearing on the decision.
            "claim": claim,
            "provider_run_id": state.session,
            "usage": usage,
            "log_artifact": log_id,
            "prompt_artifact": prompt_id,
            "egress": egress,
        }
        if receipt.unresolved_pids:
            entry["unresolved_descendants"] = [pid for pid in receipt.unresolved_pids if pid > 0]
        self._store.agent_finished(state.run_id, cycle, entry)
        state.cycles.append({"cycle": cycle, "agent": entry})
        self._emit(
            "coding.agent_finished",
            state.task_id,
            state.action_id,
            run_id=state.run_id,
            cycle=cycle,
            status=status,
        )
        return status

    # -- judging what the agent left -------------------------------------------------------------

    def _violations(self, state: _Run, worktree: Worktree, commit: str) -> list[dict[str, object]]:
        withheld = {str(item) for item in _strings(state.spec.get("withheld"))}
        modules = _strings(state.spec.get("submodules"))
        rejected: list[dict[str, object]] = []
        changed: set[str] = set()
        for change in worktree.changes(worktree.base, commit):
            changed.add(change.path)
            reason: str | None = None
            if state.protected.covers(change.path):
                reason = (
                    "tests, test configuration, dependency files and modules that would stand"
                    " in for the test runner cannot be changed"
                )
            elif change.path in withheld or any(
                change.path == module or change.path.startswith(f"{module}/") for module in modules
            ):
                reason = "this path was withheld from the delegation"
            if reason:
                word = CHANGE_WORDS.get(change.status[:1], "changed")
                rejected.append({"path": change.path, "change": word, "reason": reason})
        listed = {str(item["path"]) for item in rejected}
        for chain in worktree.escaping_chains(commit).values():
            for path in chain:
                if path in changed and path not in listed:
                    listed.add(path)
                    rejected.append(
                        {
                            "path": path,
                            "change": "added",
                            "reason": "a symbolic link that points outside the repository",
                        }
                    )
        return rejected

    def _candidate(
        self, state: _Run, cycle: int
    ) -> tuple[str, list[dict[str, object]], bytes, list[dict[str, object]], bool]:
        """Record the tree, undo rejected changes, and return the commit that will be tested."""
        worktree = state.worktree
        commit = worktree.snapshot(f"cycle {cycle}: as the agent left it")
        rejected = self._violations(state, worktree, commit)
        if rejected:
            paths = [str(item["path"]) for item in rejected]
            worktree.restore(
                [path for path in paths if path in state.files],
                [path for path in paths if path not in state.files],
            )
            commit = worktree.snapshot(f"cycle {cycle}: protected paths restored by SUAR")
        intact = state.protected.digest(worktree.manifest(commit)) == state.spec["protected_digest"]
        return commit, rejected, worktree.diff(commit), worktree.summary(commit), intact

    async def _evaluate(self, state: _Run, cycle: int) -> _Evaluation:
        worktree = state.worktree
        limit = self._settings
        too_large = await asyncio.to_thread(
            worktree.measure, limit.max_files * 2, limit.max_repository_bytes * 2
        )
        if too_large is not None:
            reason = f"the worktree was left too large to record ({too_large})"
            return self._store_evaluation(state, cycle, _Evaluation(False, {}, reason=reason))
        try:
            commit, rejected, patch, summary, intact = await asyncio.to_thread(
                self._candidate, state, cycle
            )
        except GitError as error:
            reason = f"the worktree could not be recorded: {error.message}"
            return self._store_evaluation(state, cycle, _Evaluation(False, {}, reason=reason))
        for item in rejected:
            state.rejected.append({"cycle": cycle, **item})
        digest = hashlib.sha256(patch).hexdigest()
        diff_id = self._artifacts.put(
            patch,
            mime="text/x-diff",
            task_id=state.task_id,
            action_id=state.action_id,
            purpose=f"coding-diff:{state.run_id}:{cycle}",
        )
        record: dict[str, object] = {
            "candidate_commit": commit,
            "candidate_diff_hash": digest,
            "diff_artifact": diff_id,
            "diff_bytes": len(patch),
            "files_changed": summary,
            "rejected": rejected,
        }
        if not intact:
            # Would mean the restore above did not work. Never test against altered tests.
            reason = "the protected suite could not be restored to its recorded state"
            return self._store_evaluation(
                state, cycle, _Evaluation(False, record, rejected=rejected, reason=reason)
            )
        runs = await self._check(state, commit, f"c{cycle}", state.checks)
        comparison = compare(state.baseline, runs)
        for attempt in range(self._settings.flaky_reruns):
            again = [
                check
                for check in state.checks
                if has_regression(comparison, check.name) and not state.cancel.is_set()
            ]
            if not again:
                break
            reruns = {
                run.name: run
                for run in await self._check(state, commit, f"c{cycle}r{attempt}", again)
            }
            runs = [
                replace(reruns[run.name], flaky=True)
                if run.name in reruns and reruns[run.name].result == "PASS"
                else run
                for run in runs
            ]
            comparison = compare(state.baseline, runs)
        evaluation = _Evaluation(comparison.accepted, record, runs, comparison, rejected)
        return self._store_evaluation(state, cycle, evaluation)

    async def _check(
        self, state: _Run, commit: str, label: str, checks: list[Check]
    ) -> list[CheckRun]:
        return await self._qa.run(
            state.worktree,
            commit,
            checks,
            label=label,
            private=state.private,
            task_id=state.task_id,
            action_id=state.action_id,
            cancel=state.cancel,
            deadline=state.deadline,
        )

    def _store_evaluation(self, state: _Run, cycle: int, evaluation: _Evaluation) -> _Evaluation:
        evaluation.record |= {
            "suite_id": state.spec.get("suite_id"),
            "baseline_commit": state.spec.get("base"),
            "environment_hash": state.spec.get("environment_hash"),
            "cycle": cycle,
            "checks": [run.stored() for run in evaluation.checks],
            "comparison": evaluation.comparison.checks if evaluation.comparison else [],
            "decision": "PASS" if evaluation.accepted else "REPAIR_OR_FAIL",
            "reason": evaluation.reason,
        }
        self._store.evaluated(state.run_id, cycle, evaluation.record)
        for entry in state.cycles:
            if entry["cycle"] == cycle:
                entry["evaluation"] = evaluation.record
                break
        else:
            state.cycles.append({"cycle": cycle, "evaluation": evaluation.record})
        state.last = evaluation
        return evaluation

    # -- the result (C08) ------------------------------------------------------------------------

    async def _finish(self, state: _Run, outcome: str, reason: str) -> Outcome:
        spec, last = state.spec, state.last
        before = spec["status_before"]
        assert isinstance(before, dict)  # noqa: S101 - written by ``run``
        try:
            now = await asyncio.to_thread(self._worktrees.status, state.repo)
            original: dict[str, object] = {
                "root": str(state.repo),
                "base_commit": self._store.get(state.run_id)["base_commit"],
                "written_by_suar": False,
                "status_hash_before": before["digest"],
                "status_hash_after": now.digest,
                # False means somebody else worked in the repository during the run.
                "status_unchanged": now.digest == before["digest"],
            }
        except ToolFailure as error:
            original = {"root": str(state.repo), "written_by_suar": False, "status": error.message}
        shutil.rmtree(state.worktree.home / "qa", ignore_errors=True)
        cycles: list[dict[str, object]] = []
        for entry in state.cycles:
            evaluation = entry.get("evaluation")
            cycles.append(
                {
                    "cycle": entry["cycle"],
                    "agent": entry.get("agent"),
                    "evaluation": _public_evaluation(evaluation)
                    if isinstance(evaluation, dict)
                    else None,
                }
            )
        diff = (
            {
                "artifact": last.record.get("diff_artifact"),
                "sha256": last.record.get("candidate_diff_hash"),
                "bytes": last.record.get("diff_bytes"),
                "files": last.record.get("files_changed"),
            }
            if last is not None and last.record.get("diff_artifact")
            else None
        )
        scope = spec["data_scope"]
        assert isinstance(scope, dict)  # noqa: S101 - written by ``run``
        result: dict[str, object] = {
            "run_id": state.run_id,
            "provider": state.provider,
            "workspace_id": state.run_id,
            "objective": spec["objective"],
            "acceptance_fixture_id": spec.get("suite_id"),
            "data_scope_id": self._store.get(state.run_id)["scope_id"],
            "max_repair_cycles": spec["max_repair_cycles"],
            "additional_paid_usage_allowed": False,
            "provider_run_id": state.session,
            "decision": {"PASSED": "PASS", "FAILED": "FAIL"}.get(outcome, outcome),
            "reason": reason,
            "suite": {
                "suite_id": spec.get("suite_id"),
                "baseline_commit": spec.get("base"),
                "environment_hash": spec.get("environment_hash"),
                "protected_digest": spec.get("protected_digest"),
                "protected_files": spec.get("protected_files"),
            },
            "baseline": [run.public() for run in state.baseline],
            "final": [run.public() for run in last.checks] if last else [],
            "comparison": last.comparison.checks if last and last.comparison else [],
            "cycles": cycles,
            "agent_calls": sum(1 for entry in state.cycles if entry.get("agent")),
            "rejected": state.rejected,
            "diff": diff,
            "data_sent": {
                **scope,
                "sent": state.started,
                "prompts": state.prompts,
            },
            "original_repository": original,
            "worktree": {
                "path": str(state.worktree.tree),
                "branch": state.worktree.branch,
                "kept_until": "discarded by the owner, or"
                f" {self._settings.retain_days} days after the run",
            },
            "merged_or_applied": False,
            "next_steps": [
                step.replace("RUN", state.run_id) for step in NEXT_STEPS.get(outcome, [])
            ],
        }
        self._store.finish(
            state.run_id,
            outcome,
            result,
            str(diff["artifact"]) if diff else None,
            str(diff["sha256"]) if diff else None,
        )
        self._emit(
            "coding.finished",
            state.task_id,
            state.action_id,
            run_id=state.run_id,
            decision=result["decision"],
            reason=reason,
        )
        repairs = max(0, sum(1 for entry in state.cycles if entry.get("agent")) - 1)
        return Outcome(outcome, reason, result, repairs, state.started)

    # -- restart ---------------------------------------------------------------------------------

    def recover(self) -> list[str]:
        """Called once at startup: nothing is running any more, whatever the table says.

        A run that was in flight becomes INTERRUPTED. Its agent is stopped if it survived, and it
        is never started again: the owner can have the existing candidate tested (``resume``),
        which involves no provider, or start a new delegation.
        """
        interrupted: list[str] = []
        for row in self._store.active():
            run_id = str(row["id"])
            note = stop_leftover(Path(row["workspace"]) / PID_FILE)
            self._store.set_state(run_id, "INTERRUPTED")
            cycles = self._store.cycles(run_id)
            uncertain = bool(cycles) and cycles[-1]["state"] == "AGENT_STARTED"
            self._emit(
                "coding.interrupted",
                str(row["task_id"]),
                None,
                run_id=run_id,
                was=row["state"],
                agent_call_uncertain=uncertain,
                note=note,
            )
            log(_logger, logging.WARNING, "coding.interrupted", run_id=run_id, note=note)
            interrupted.append(run_id)
        return interrupted

    def claim_for_resume(self, run_id: str) -> None:
        self._store.set_state(run_id, "QA", expect=("INTERRUPTED",))

    async def resume(self, run_id: str, cancel: asyncio.Event) -> Outcome:
        """Finish an interrupted run from what is on disk. The agent is not called."""
        row = self._store.get(run_id)
        spec = json.loads(row["spec_json"])
        cycles = self._store.cycles(run_id)
        home = Path(row["workspace"])
        checks = [Check(str(c["name"]), tuple(c["argv"])) for c in spec["checks"]]
        budget = SETUP_SECONDS + len(checks) * self._settings.test_timeout_seconds * (
            1 + self._settings.flaky_reruns
        )
        ready = "base" in spec and (home / "tree").is_dir() and row["baseline_json"]
        worktree = self._worktrees.open(run_id, str(spec.get("base", "")))
        state = _Run(
            run_id=run_id,
            task_id=str(row["task_id"]),
            action_id=None,
            provider=str(row["provider"]),
            repo=Path(row["repo_root"]),
            worktree=worktree,
            checks=checks,
            protected=Protected(
                tuple(spec.get("patterns", ())),
                tuple(spec.get("exact", ())),
                tuple(spec.get("shadows", ())),
                tuple(spec.get("import_roots", ("",))),
            ),
            files={},
            private=tuple(spec["private"]),
            cancel=cancel,
            deadline=time.monotonic() + budget,
            spec=spec,
            started=bool(cycles),
        )
        last_cycle = int(cycles[-1]["cycle"]) if cycles else -1
        for item in cycles:
            entry: dict[str, object] = {"cycle": item["cycle"]}
            if item["agent_json"]:
                entry["agent"] = json.loads(item["agent_json"])
            else:
                entry["agent"] = {
                    "status": "INTERRUPTED",
                    "note": "the supervisor stopped during this call; it was not repeated",
                }
            if item["evaluation_json"]:
                earlier = json.loads(item["evaluation_json"])
                entry["evaluation"] = earlier
                if item["cycle"] != last_cycle:
                    # The last cycle is judged again below, from the tree as it is now.
                    state.rejected += [
                        {"cycle": item["cycle"], **rejected}
                        for rejected in earlier.get("rejected", [])
                    ]
            state.cycles.append(entry)
        if not ready or not cycles:
            # Stopped before any agent was called: nothing was sent and there is nothing to test.
            return await self._finish(state, "FAILED", "INTERRUPTED_BEFORE_DELEGATION")
        state.baseline = [CheckRun.load(item) for item in json.loads(row["baseline_json"])]
        state.files = await asyncio.to_thread(worktree.manifest, worktree.base)
        evaluation = await self._evaluate(state, int(cycles[-1]["cycle"]))
        if cancel.is_set():
            return await self._finish(state, "CANCELLED", "CANCELLED")
        if evaluation.accepted:
            return await self._finish(state, "PASSED", "CHECKS_PASSED_AFTER_INTERRUPTION")
        return await self._finish(state, "FAILED", "INTERRUPTED_AND_NOT_REPEATED")

    # -- housekeeping ----------------------------------------------------------------------------

    def discard(self, run_id: str) -> bool:
        row = self._store.get(run_id)
        if row["state"] in ACTIVE:
            raise Conflict("the run is still in progress; cancel its task first")
        removed = self._worktrees.remove(run_id)
        if row["discarded_utc"] is None:
            self._store.stamp(run_id, "discarded_utc")
        return removed

    def prune(self) -> int:
        """Remove worktrees of runs that ended long ago. Their patches stay as artifacts."""
        keep = timedelta(days=self._settings.retain_days)
        removed = 0
        for row in self._store.recent(10_000):
            ended = row["state"] not in ACTIVE and row["discarded_utc"] is None
            if ended and from_iso(row["updated_utc"]) + keep <= self._tasks.db.clock():
                removed += self.discard(str(row["id"]))
        return removed


def _strings(value: object) -> list[str]:
    return [str(item) for item in value] if isinstance(value, list) else []


def _public_evaluation(record: dict[str, object]) -> dict[str, object]:
    """An evaluation without the per-test table, which is kept in the database instead."""
    checks = record.get("checks")
    slim = [
        {key: value for key, value in check.items() if key != "test_outcomes"}
        for check in (checks if isinstance(checks, list) else [])
    ]
    return {**record, "checks": slim}
