"""Assembles the coding feature: tools, owner commands over IPC, restart handling, doctor rows."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Annotated

from pydantic import Field

from suar.adapters.shell import minimal_environment
from suar.coding.agents import PROBE_SECONDS, Agent, Agents, Probe, default_agents
from suar.coding.confine import Confinement, confine
from suar.coding.git import GIT
from suar.coding.loop import Delegation
from suar.coding.proc import Completed, run_bounded
from suar.coding.settings import CodingSettings
from suar.coding.store import RunStore
from suar.coding.tools import Apply, Delegate, Review
from suar.coding.worktree import Worktrees
from suar.errors import SuarError
from suar.features import Feature, Services
from suar.logs import log
from suar.paths import AppPaths
from suar.supervisor.ipc import Method, Params

_logger = logging.getLogger("suar.coding")
NAME = "coding"
PROBE_OUTPUT = 256 * 1024
RunId = Annotated[str, Field(pattern=r"^cr-[0-9a-f]{32}$")]


class Empty(Params):
    pass


class RunParams(Params):
    run_id: RunId


class ListParams(Params):
    limit: Annotated[int, Field(ge=1, le=200)] = 20


def probe_factory(
    paths: AppPaths, settings: CodingSettings, root: Path
) -> Callable[[Agent], Probe]:
    """How a CLI is asked for its version and help: confined like a run, without any network."""

    def make(agent: Agent) -> Probe:
        def probe(binary: Path, arguments: list[str]) -> Completed:
            scratch = root / ".probe"
            scratch.mkdir(mode=0o700, parents=True, exist_ok=True)
            spec = Confinement(
                paths=paths,
                scratch=scratch.resolve(),
                readable=(*agent.read_paths(binary), *(Path(p) for p in settings.read_paths)),
                state=agent.state_paths(),
                frozen=agent.frozen_paths(),
                keychain=agent.keychain,
            )
            return run_bounded(
                confine(spec, [str(binary), *arguments]),
                cwd=scratch,
                env=minimal_environment(scratch) | agent.environment(),
                timeout_s=PROBE_SECONDS,
                cap=PROBE_OUTPUT,
            )

        return probe

    return make


def build_feature(services: Services, agents: dict[str, Agent] | None = None) -> Feature:
    """``agents`` replaces the providers from the settings; tests pass their own mock."""
    settings = services.settings(NAME, CodingSettings)
    paths, config = services.paths, services.config
    worktrees = Worktrees(
        paths, max_files=settings.max_files, max_bytes=settings.max_repository_bytes
    )
    known = default_agents(settings) if agents is None else agents
    registry = Agents(known, probe_factory(paths, settings, worktrees.root))
    store = RunStore(services.database)
    delegation = Delegation(
        paths=paths,
        config=config,
        settings=settings,
        artifacts=services.artifacts,
        tasks=services.tasks,
        store=store,
        worktrees=worktrees,
        agents=registry,
    )
    delegation.recover()
    resuming: set[asyncio.Task[None]] = set()

    def summary(row: sqlite3.Row) -> dict[str, object]:
        result = json.loads(row["result_json"]) if row["result_json"] else {}
        return {
            "run_id": row["id"],
            "task_id": row["task_id"],
            "provider": row["provider"],
            "repository": row["repo_root"],
            "state": row["state"],
            "reason": result.get("reason"),
            "created_utc": row["created_utc"],
            "patch_artifact": row["diff_artifact"],
            "applied_utc": row["applied_utc"],
            "discarded_utc": row["discarded_utc"],
        }

    def describe() -> list[dict[str, object]]:
        return [
            {
                **registry.detect(name).public(),
                "usable": registry.detect(name).usable,
                "label": registry.get(name).label,
                "hosts": [host for host, _ in registry.get(name).destinations],
                "billing": registry.get(name).billing,
            }
            for name in registry.names()
        ]

    async def agents_method(_: object) -> dict[str, object]:
        return {
            "delegation_enabled": config.delegation.enabled,
            "additional_paid_usage": config.delegation.additional_paid_usage,
            "agents": await asyncio.to_thread(describe),
        }

    async def runs_method(params: object) -> dict[str, object]:
        assert isinstance(params, ListParams)  # noqa: S101 - guaranteed by Method
        return {"runs": [summary(row) for row in store.recent(params.limit)]}

    async def show_method(params: object) -> dict[str, object]:
        assert isinstance(params, RunParams)  # noqa: S101
        row = store.get(params.run_id)
        return {
            **summary(row),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "calls": [
                {
                    "cycle": item["cycle"],
                    "state": item["state"],
                    "started_utc": item["started_utc"],
                    "ended_utc": item["ended_utc"],
                }
                for item in store.cycles(params.run_id)
            ],
        }

    async def finish_interrupted(run_id: str) -> None:
        try:
            outcome = await delegation.resume(run_id, asyncio.Event())
            log(_logger, logging.INFO, "coding.resumed", run_id=run_id, state=outcome.state)
        except SuarError as error:
            # Still nothing lost: the worktree is there and the run can be resumed again.
            store.set_state(run_id, "INTERRUPTED")
            log(_logger, logging.ERROR, "coding.resume_failed", run_id=run_id, error=error.message)

    async def resume_method(params: object) -> dict[str, object]:
        assert isinstance(params, RunParams)  # noqa: S101
        delegation.claim_for_resume(params.run_id)
        job = asyncio.create_task(finish_interrupted(params.run_id), name=f"coding:{params.run_id}")
        resuming.add(job)
        job.add_done_callback(resuming.discard)
        return {"run_id": params.run_id, "state": "QA", "agent_called_again": False}

    async def discard_method(params: object) -> dict[str, object]:
        assert isinstance(params, RunParams)  # noqa: S101
        removed = delegation.discard(params.run_id)
        return {"run_id": params.run_id, "worktree_removed": removed, "patch_kept": True}

    async def stop() -> None:
        for job in list(resuming):
            job.cancel()
        await asyncio.gather(*resuming, return_exceptions=True)

    def daily() -> None:
        delegation.prune()

    def doctor() -> list[dict[str, object]]:
        rows: list[dict[str, object]] = [
            {
                "check": "coding.git",
                "status": "PASS" if os.access(GIT, os.X_OK) else "FAIL",
                "detail": GIT,
            },
            {
                "check": "coding.delegation",
                "status": "PASS" if config.delegation.enabled else "SKIP",
                "detail": "enabled by the owner"
                if config.delegation.enabled
                else "off (delegation.enabled is false); no provider is ever called",
            },
        ]
        for name in registry.names():
            found = registry.detect(name)
            if not found.installed:
                status, detail = "SKIP", "not installed"
            elif found.problems:
                status, detail = "FAIL", "; ".join(found.problems)
            else:
                status, detail = "PASS", f"{found.version} at {found.path}"
            rows.append({"check": f"coding.agent.{name}", "status": status, "detail": detail})
        return rows

    return Feature(
        NAME,
        tools=(
            Delegate(settings, registry, worktrees, delegation, services.tasks),
            Review(),
            Apply(store, worktrees),
        ),
        methods={
            "coding.agents": Method(Empty, agents_method),
            "coding.runs": Method(ListParams, runs_method),
            "coding.show": Method(RunParams, show_method),
            "coding.resume": Method(RunParams, resume_method),
            "coding.discard": Method(RunParams, discard_method),
        },
        stop=stop,
        daily=daily,
        status=lambda: {
            "delegation_enabled": config.delegation.enabled,
            "providers": list(registry.names()),
            "runs": store.counts(),
        },
        doctor=doctor,
    )
