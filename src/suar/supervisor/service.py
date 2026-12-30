"""Composition root: builds the core, exposes it over IPC, and owns startup and shutdown (B01)."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import sqlite3
import sys
import time
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field

from suar import __version__
from suar import features as plugins
from suar.adapters.sandbox import PACKAGE_ROOT
from suar.config import Config
from suar.errors import (
    ConfigError,
    Conflict,
    InvalidRequest,
    MigrationError,
    ServiceUnavailable,
    StorageError,
    SuarError,
)
from suar.inference.client import InferenceClient, MlxClient
from suar.logs import log
from suar.media.reader import pdf_reader
from suar.orchestration.conversation import chain
from suar.orchestration.engine import Engine
from suar.orchestration.objective import ObjectiveSpec, compile_objective
from suar.paths import AppPaths
from suar.policy.commands import overlaps
from suar.reporting.report import Reporter
from suar.research.service import Research
from suar.storage import backup
from suar.storage.artifacts import ArtifactStore
from suar.storage.db import Database
from suar.storage.scopes import ScopeStore
from suar.storage.tasks import TERMINAL, TaskStore
from suar.supervisor.doctor import run_doctor
from suar.supervisor.ipc import Method, Params, RpcServer
from suar.tools.broker import Broker
from suar.tools.registry import Registry, builtin_registry

_logger = logging.getLogger("suar.supervisor")
DEFAULT_SCOPE = "scope-status"
MAX_ARTIFACT_CHUNK = 512 * 1024
MAINTENANCE_SECONDS = 24 * 3600
# What one chat window shows, and how much of each tool result it gets.
THREAD_TURNS = 30
STEP_RESULT_CHARS = 2000
# Features answer PASS, FAIL or SKIP; the core report says OK, PROBLEM or UNAVAILABLE.
DOCTOR_STATUS = {"PASS": "OK", "FAIL": "PROBLEM", "SKIP": "UNAVAILABLE"}
DRAIN_SECONDS = 15.0

Identifier = Annotated[str, Field(min_length=1, max_length=128)]
Result = dict[str, object]


class Empty(Params):
    pass


class TaskId(Params):
    task_id: Identifier


class SubmitParams(Params):
    client_key: Annotated[str, Field(min_length=8, max_length=128)]
    objective: str
    mode: Literal["instant", "thinking", "deep_research"] = "instant"
    scope_id: Identifier = DEFAULT_SCOPE
    program: Annotated[list[object], Field(default_factory=list, max_length=100)]
    checks: Annotated[list[object], Field(default_factory=list, max_length=50)]
    # A chat message: a plain reply is a result, and it may follow an earlier message.
    chat: bool = False
    follows: Identifier | None = None


class ListParams(Params):
    state: str | None = None
    newest_first: bool = False
    cursor: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=100)] = 50
    # With newest_first: the archived tasks instead of the others.
    archived: bool = False


class CancelParams(TaskId):
    expected_version: int | None = None


class ExtendParams(TaskId):
    grant_id: Annotated[str, Field(min_length=8, max_length=128)]
    units: dict[str, int]


class RetryParams(TaskId):
    client_key: Annotated[str, Field(min_length=8, max_length=128)]


class AnswerParams(TaskId):
    text: Annotated[str, Field(min_length=1, max_length=4000)]


class ApprovalListParams(Params):
    pending_only: bool = True


class RespondParams(Params):
    approval_id: Identifier
    decision: Literal["ALLOW", "DENY"]
    nonce: Annotated[str, Field(max_length=256)]
    action_hash: Annotated[str, Field(max_length=64)]
    # Also allow this tool in this scope from now on.
    always: bool = False


class ArchiveParams(Params):
    task_id: Identifier
    archived: bool


class StandingParams(Params):
    scope_id: Identifier
    tool: Annotated[str, Field(max_length=64)]


class ResolveParams(Params):
    action_id: Identifier
    performed: bool


class ScopeParams(Params):
    scope: dict[str, object]


class ScopeId(Params):
    scope_id: Identifier


class ArtifactParams(Params):
    artifact_id: Identifier
    offset: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=MAX_ARTIFACT_CHUNK)] = MAX_ARTIFACT_CHUNK


class Supervisor:
    """STARTING -> DORMANT <-> ACTIVE -> DRAINING. DIAGNOSTIC serves status without dispatching."""

    def __init__(
        self,
        config: Config,
        paths: AppPaths,
        *,
        registry: Registry | None = None,
        inference: InferenceClient | None = None,
        research: Research | None = None,
        diagnostic_reason: str | None = None,
        features: list[plugins.Builder] | None = None,
    ) -> None:
        self.config = config
        self.paths = paths
        self._phase = "STARTING"
        self._diagnostic = diagnostic_reason
        self._started = time.monotonic()
        self.stopping = asyncio.Event()
        self.recovery: Result = {}
        self._jobs: list[asyncio.Task[None]] = []
        self.database = self._open_database()
        self.tasks = TaskStore(self.database, config)
        self.scopes = ScopeStore(self.database)
        self.artifacts = ArtifactStore(self.database, paths.artifacts, config)
        self.research = research or Research(
            self.database, self.artifacts, config, reader=pdf_reader(config, paths)
        )
        self.inference = inference or MlxClient(config, paths)
        self.features = self._build_features(features)
        tools = tuple(tool for feature in self.features for tool in feature.tools)
        self.broker = Broker(
            self.database,
            self.tasks,
            self.scopes,
            self.artifacts,
            (registry or builtin_registry(self.research)).extended(tools),
            config,
            paths,
        )
        self.reporter = Reporter(
            self.database, self.tasks, self.broker, self.artifacts, self.research
        )
        self.engine = Engine(
            self.database,
            self.tasks,
            self.scopes,
            self.broker,
            self.artifacts,
            self.reporter,
            self.inference,
            config,
            paths,
            self.research,
        )
        self.engine.context = [f.context for f in self.features if f.context is not None]
        self.server = RpcServer(paths, self.tasks, self._methods(), lambda: self.state)
        self.tasks.on_event = self._changed

    def _build_features(self, chosen: list[plugins.Builder] | None) -> tuple[plugins.Feature, ...]:
        """Features see the stores and may queue tasks. They never see the broker or policy."""
        if self._diagnostic is not None:
            return ()

        async def submit(**request: object) -> Result:
            return await self._task_submit(SubmitParams.model_validate(request))

        services = plugins.Services(
            self.config,
            self.paths,
            self.database,
            self.tasks,
            self.scopes,
            self.artifacts,
            self.research,
            self.inference,
            submit,
        )
        builders = plugins.builders() if chosen is None else chosen
        return tuple(build(services) for build in builders)

    def _changed(self) -> None:
        self.server.publish()
        for feature in self.features:
            if feature.on_event is not None:
                feature.on_event()

    def _open_database(self) -> Database:
        """Open and migrate. A damaged database is left untouched for diagnosis (RB06)."""
        database: Database | None = None
        try:
            database = Database(self.paths.database)
            self._migrate(database)
            return database
        except (MigrationError, StorageError, sqlite3.Error) as error:
            if database is not None:
                database.close()
            self._diagnostic = f"database is not usable: {error}"
        # An empty stand-in lets status and doctor answer; nothing is dispatched from it.
        stand_in = self.paths.staging / "diagnostic.db"
        for suffix in ("", "-wal", "-shm"):
            stand_in.with_name(stand_in.name + suffix).unlink(missing_ok=True)
        return Database(stand_in)

    def _migrate(self, database: Database) -> None:
        def snapshot(version: int) -> None:
            backup.create(self.paths, database.connection, f"pre-migration-v{version}")

        database.migrate(before_upgrade=snapshot)

    @property
    def state(self) -> str:
        if self._diagnostic:
            return "DIAGNOSTIC"
        if self._phase == "READY":
            busy = self.engine.active_count or self.inference.loaded
            live = any(f.active is not None and f.active() for f in self.features)
            return "ACTIVE" if busy or live else "DORMANT"
        return self._phase

    # -- lifecycle ---------------------------------------------------------------------------

    async def start(self) -> None:
        """Recovery finishes before the socket exists, so readiness implies a consistent state."""
        if self._diagnostic is None:
            self.recovery = self.engine.recover()
            if not self.database.one("SELECT 1 FROM scopes WHERE id=?", DEFAULT_SCOPE):
                self.scopes.create({"scope_id": DEFAULT_SCOPE, "capabilities": ["system.status"]})
            self.broker.dispatch_enabled = self.database.get_meta(backup.HOLD_KEY) is None
        else:
            self.broker.dispatch_enabled = False
        await self.server.start()
        if self._diagnostic is None:
            self._jobs = [
                asyncio.create_task(self.engine.run()),
                asyncio.create_task(self._housekeeping()),
                *(asyncio.create_task(job()) for f in self.features for job in f.jobs),
            ]
        self._phase = "READY"
        log(
            _logger,
            logging.INFO,
            "supervisor.ready",
            state=self.state,
            version=__version__,
            recovery=self.recovery,
            diagnostic=self._diagnostic,
        )

    async def _housekeeping(self) -> None:
        next_gc = 0.0
        while True:
            unload = getattr(self.inference, "unload_if_idle", None)
            if self.engine.pressure.elevated and not self.engine.active_count:
                await self.inference.unload()
            elif unload is not None:
                await unload()
            if time.monotonic() >= next_gc:
                self.artifacts.gc()
                self.research.prune()
                for feature in self.features:
                    if feature.daily is not None:
                        feature.daily()
                next_gc = time.monotonic() + MAINTENANCE_SECONDS
            await asyncio.sleep(1.0)

    async def stop(self) -> None:
        """Reverse of startup: intake, then workers, then storage."""
        self._phase = "DRAINING"
        self.broker.dispatch_enabled = False
        await self.server.stop()
        await self.engine.drain(DRAIN_SECONDS)
        for job in self._jobs:
            job.cancel()
        await asyncio.gather(*self._jobs, return_exceptions=True)
        for feature in self.features:
            if feature.stop is not None:
                with contextlib.suppress(SuarError):
                    await feature.stop()
        with contextlib.suppress(SuarError):
            await self.inference.unload()
        self.database.close()
        log(_logger, logging.INFO, "supervisor.stopped")

    # -- RPC methods -------------------------------------------------------------------------

    def _methods(self) -> dict[str, Method]:
        methods: dict[str, Method] = {
            "system.status": Method(Empty, self._system_status),
            "system.doctor": Method(Empty, self._system_doctor),
            "system.stop": Method(Empty, self._system_stop),
        }
        if self._diagnostic:
            return methods
        for feature in self.features:
            if taken := methods.keys() & feature.methods.keys():
                raise ConfigError(f"feature {feature.name} redefines {sorted(taken)}")
            methods |= feature.methods
        return methods | {
            "system.release_hold": Method(Empty, self._release_hold),
            "task.submit": Method(SubmitParams, self._task_submit),
            "task.get": Method(TaskId, self._task_get),
            "task.list": Method(ListParams, self._task_list),
            "task.archive": Method(ArchiveParams, self._task_archive),
            "task.cancel": Method(CancelParams, self._task_cancel),
            "task.extend_budget": Method(ExtendParams, self._task_extend),
            "task.retry": Method(RetryParams, self._task_retry),
            "task.answer": Method(AnswerParams, self._task_answer),
            "task.report": Method(TaskId, self._task_report),
            "task.thread": Method(TaskId, self._task_thread),
            "action.resolve": Method(ResolveParams, self._action_resolve),
            "approval.list": Method(ApprovalListParams, self._approval_list),
            "approval.respond": Method(RespondParams, self._approval_respond),
            "approval.always_list": Method(Params, self._always_list),
            "approval.always_forget": Method(StandingParams, self._always_forget),
            "scope.create": Method(ScopeParams, self._scope_create),
            "scope.list": Method(Empty, self._scope_list),
            "scope.revoke": Method(ScopeId, self._scope_revoke),
            "artifact.open": Method(ArtifactParams, self._artifact_open),
            "tool.list": Method(Empty, self._tool_list),
            "backup.create": Method(Empty, self._backup_create),
        }

    def _summary(self, task: sqlite3.Row) -> Result:
        return {
            "task_id": task["id"],
            "state": task["state"],
            "version": task["version"],
            "mode": task["mode"],
            "scope_id": task["scope_id"],
            "follows": self.tasks.follows(task["id"]),
            "objective": json.loads(task["objective_json"])["original_text"],
            "cancel_requested": bool(task["cancel_requested"]),
            "created_utc": task["created_utc"],
            "deadline_utc": task["deadline_utc"],
        }

    async def _system_status(self, _: object) -> Result:
        counts: dict[str, object] = {}
        if self._diagnostic is None:
            counts = {
                row["state"]: row["n"]
                for row in self.database.all("SELECT state,count(*) AS n FROM tasks GROUP BY state")
            }
        return {
            "state": self.state,
            "version": __version__,
            "diagnostic": self._diagnostic,
            "uptime_ms": int((time.monotonic() - self._started) * 1000),
            "config_sha256": self.config.digest(),
            "schema_version": self.database.schema_version() if not self._diagnostic else None,
            "cursor": self.tasks.latest_seq() if not self._diagnostic else 0,
            "dispatch_enabled": self.broker.dispatch_enabled,
            "recovery_hold": self.database.get_meta(backup.HOLD_KEY)
            if self._diagnostic is None
            else None,
            "active_tasks": self.engine.active_count,
            "tasks": counts,
            "workers": {"inference": self.inference.loaded},
            "recovery": self.recovery,
            "search": self.research.health() if self._diagnostic is None else [],
            "features": {f.name: f.status() if f.status else {} for f in self.features},
            "pressure": self.engine.pressure.as_dict(),
        }

    async def _system_doctor(self, _: object) -> Result:
        report = await asyncio.to_thread(run_doctor, self.config, self.paths)
        checks = report["checks"]
        assert isinstance(checks, list)  # noqa: S101 - run_doctor's contract
        for feature in self.features:
            if feature.doctor is not None:
                for row in await asyncio.to_thread(feature.doctor):
                    status = str(row["status"])
                    checks.append({**row, "status": DOCTOR_STATUS.get(status, status)})
        report["healthy"] = all(row["status"] != "PROBLEM" for row in checks)
        return report

    async def _system_stop(self, _: object) -> Result:
        stopped = [] if self._diagnostic else await self.engine.emergency_stop()
        unknown = (
            []
            if self._diagnostic
            else [
                row["id"]
                for row in self.database.all("SELECT id FROM actions WHERE state='UNKNOWN'")
            ]
        )
        # Give this reply time to flush before the socket closes.
        asyncio.get_running_loop().call_later(0.2, self.stopping.set)
        return {"cancelled_tasks": stopped, "unknown_effects": unknown}

    async def _release_hold(self, _: object) -> Result:
        self.database.set_meta(backup.HOLD_KEY, None)
        self.broker.dispatch_enabled = True
        self.engine.wake()
        return {"dispatch_enabled": True}

    async def _task_submit(self, params: object) -> Result:
        assert isinstance(params, SubmitParams)  # noqa: S101 - guaranteed by Method
        if self.stopping.is_set() or not self.broker.dispatch_enabled:
            raise ServiceUnavailable("dispatch is on hold; see: suar system status")
        spec = compile_objective(
            params.objective, program=params.program, checks=params.checks, chat=params.chat
        )
        self.scopes.require_active(params.scope_id)
        return self._enqueue(
            params.client_key, spec, params.mode, params.scope_id, None, params.follows
        )

    def _enqueue(
        self,
        client_key: str,
        spec: ObjectiveSpec,
        mode: Literal["instant", "thinking", "deep_research"],
        scope_id: str,
        retry_of: str | None,
        follows: str | None = None,
    ) -> Result:
        task, created = self.tasks.submit(
            client_key=client_key,
            objective=spec.model_dump(mode="json"),
            mode=mode,
            scope_id=scope_id,
            retry_of=retry_of,
            follows=follows,
        )
        self.engine.wake()
        return {**self._summary(task), "created": created}

    async def _task_get(self, params: object) -> Result:
        assert isinstance(params, TaskId)  # noqa: S101
        task = self.tasks.get(params.task_id)
        questions = [q["question"] for q in self.tasks.questions(task["id"]) if q["answer"] is None]
        return {
            **self._summary(task),
            "budget": self.tasks.budgets(task["id"]),
            "question": questions[0] if questions else None,
            "report_available": task["state"] in TERMINAL,
            "cursor": self.tasks.latest_seq(),
        }

    async def _task_archive(self, params: object) -> Result:
        assert isinstance(params, ArchiveParams)  # noqa: S101
        self.tasks.set_archived(params.task_id, params.archived)
        return {"task_id": params.task_id, "archived": params.archived}

    async def _task_list(self, params: object) -> Result:
        assert isinstance(params, ListParams)  # noqa: S101
        if params.newest_first:
            if params.state is not None:
                raise InvalidRequest("state cannot be combined with newest_first")
            rows = self.tasks.recent(
                before_rowid=params.cursor, limit=params.limit, archived=params.archived
            )
        else:
            rows = self.tasks.list_tasks(
                state=params.state, after_rowid=params.cursor, limit=params.limit
            )
        more = len(rows) == params.limit
        return {
            "tasks": [self._summary(row) for row in rows],
            "next_cursor": rows[-1]["position"] if more else None,
        }

    async def _task_cancel(self, params: object) -> Result:
        assert isinstance(params, CancelParams)  # noqa: S101
        return self._summary(self.engine.cancel(params.task_id, params.expected_version))

    async def _task_extend(self, params: object) -> Result:
        assert isinstance(params, ExtendParams)  # noqa: S101
        applied = self.tasks.extend(params.task_id, params.grant_id, params.units)
        return {"applied": applied, "budget": self.tasks.budgets(params.task_id)}

    async def _task_retry(self, params: object) -> Result:
        assert isinstance(params, RetryParams)  # noqa: S101
        original = self.tasks.get(params.task_id)
        if original["state"] not in TERMINAL:
            raise Conflict("only a finished task can be retried")
        if any(row["state"] == "UNKNOWN" for row in self.broker.actions(original["id"])):
            raise Conflict("resolve the task's unknown actions before retrying it")
        self.scopes.require_active(original["scope_id"])
        spec = ObjectiveSpec.model_validate_json(original["objective_json"])
        return self._enqueue(
            params.client_key,
            spec,
            original["mode"],
            original["scope_id"],
            original["id"],
            self.tasks.follows(original["id"]),
        )

    async def _task_answer(self, params: object) -> Result:
        assert isinstance(params, AnswerParams)  # noqa: S101
        if any(row["state"] == "UNKNOWN" for row in self.broker.actions(params.task_id)):
            raise Conflict("this task is waiting for: suar resolve ACTION performed|not-performed")
        self.tasks.answer(params.task_id, params.text)
        self.engine.wake()
        return self._summary(self.tasks.get(params.task_id))

    async def _task_report(self, params: object) -> Result:
        assert isinstance(params, TaskId)  # noqa: S101
        return self.reporter.load(params.task_id)

    async def _task_thread(self, params: object) -> Result:
        """The conversation ending at this task, with every step, for the chat window."""
        assert isinstance(params, TaskId)  # noqa: S101
        self.tasks.get(params.task_id)
        ids = chain(self.tasks, params.task_id, THREAD_TURNS)
        return {"turns": [self._turn(task_id) for task_id in ids]}

    def _turn(self, task_id: str) -> Result:
        task = self.tasks.get(task_id)
        thoughts = self.tasks.thoughts(task_id)
        steps = []
        for row in self.broker.actions(task_id):
            receipt = json.loads(row["receipt_json"] or "{}")
            result = receipt.get("observation")
            steps.append(
                {
                    "step": row["step"],
                    "plan": thoughts.get(int(row["step"])),
                    "tool": row["tool_name"],
                    "args": json.loads(row["args_redacted_json"]),
                    "state": row["state"],
                    "approved": row["approval_id"] is not None,
                    "error": receipt.get("error_class"),
                    "result": json.dumps(result, ensure_ascii=False)[:STEP_RESULT_CHARS]
                    if result
                    else None,
                }
            )
        report: dict[str, object] = {}
        if task["state"] in TERMINAL:
            report = self.reporter.load(task_id)
        questions = [q["question"] for q in self.tasks.questions(task_id) if q["answer"] is None]
        return {
            **self._summary(task),
            "steps": steps,
            "final_plan": thoughts.get(len(steps) + 1),
            "reply": report.get("summary"),
            "sources": report.get("sources", []),
            "unresolved": report.get("unresolved", []),
            "question": questions[0] if questions else None,
            "rejected": [
                note["content"] for note in self.tasks.notes(task_id) if note["kind"] == "REJECTED"
            ],
        }

    async def _action_resolve(self, params: object) -> Result:
        assert isinstance(params, ResolveParams)  # noqa: S101
        task_id = self.broker.resolve_unknown(params.action_id, params.performed)
        if self.tasks.get(task_id)["state"] == "WAITING_USER":
            outcome = "performed" if params.performed else "not performed"
            self.tasks.answer(task_id, f"The owner confirmed the action was {outcome}.")
        self.engine.wake()
        return self._summary(self.tasks.get(task_id))

    async def _approval_list(self, params: object) -> Result:
        assert isinstance(params, ApprovalListParams)  # noqa: S101
        return {"approvals": self.broker.approvals(pending_only=params.pending_only)}

    async def _approval_respond(self, params: object) -> Result:
        assert isinstance(params, RespondParams)  # noqa: S101
        task_id = self.broker.respond(
            params.approval_id,
            params.decision,
            params.nonce,
            params.action_hash,
            always=params.always,
        )
        self.engine.wake()
        return {"task_id": task_id, "decision": params.decision}

    async def _always_list(self, _: object) -> Result:
        return {"rules": self.broker.standing_allows()}

    async def _always_forget(self, params: object) -> Result:
        assert isinstance(params, StandingParams)  # noqa: S101
        return {"removed": self.broker.forget_standing_allow(params.scope_id, params.tool)}

    async def _scope_create(self, params: object) -> Result:
        assert isinstance(params, ScopeParams)  # noqa: S101
        unknown = set(self._strings(params.scope.get("capabilities", []))) - set(
            self.broker.registry.names()
        )
        if unknown:
            raise InvalidRequest(f"unknown capabilities: {', '.join(sorted(unknown))}")
        for root in self._strings(params.scope.get("roots", [])):
            if any(overlaps(Path(root), own) for own in self._own_directories()):
                raise InvalidRequest(f"a root may not overlap SUAR's own files: {root}")
        scope = self.scopes.create(params.scope)
        return {"scope": scope.model_dump(mode="json"), "scope_hash": scope.hash()}

    def _own_directories(self) -> tuple[Path, ...]:
        """State, code and model. A task that could write here could rewrite its own limits."""
        return (
            self.paths.root,
            self.paths.logs,
            PACKAGE_ROOT,
            Path(sys.prefix),
            self.config.model_directory(),
        )

    @staticmethod
    def _strings(value: object) -> list[str]:
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise InvalidRequest("roots and capabilities must be lists of text")
        return value

    async def _scope_list(self, _: object) -> Result:
        return {"scopes": self.scopes.list()}

    async def _scope_revoke(self, params: object) -> Result:
        assert isinstance(params, ScopeId)  # noqa: S101
        self.scopes.revoke(params.scope_id)
        self.engine.wake()
        return {"scope_id": params.scope_id, "revoked": True}

    async def _artifact_open(self, params: object) -> Result:
        assert isinstance(params, ArtifactParams)  # noqa: S101
        row = self.artifacts.describe(params.artifact_id)
        data = self.artifacts.read(params.artifact_id, offset=params.offset, limit=params.limit)
        return {
            "artifact_id": row["id"],
            "sha256": row["sha256"],
            "size": row["size_bytes"],
            "mime": row["mime"],
            "offset": params.offset,
            "base64": base64.b64encode(data).decode(),
        }

    async def _tool_list(self, _: object) -> Result:
        registry = self.broker.registry
        return {
            "tools": [
                {
                    "name": tool.name,
                    "version": tool.version,
                    "description": tool.description,
                    "effect_class": tool.effect_class,
                    "manifest_sha256": tool.manifest_hash(),
                }
                for tool in map(registry.resolve, registry.names())
            ]
        }

    async def _backup_create(self, _: object) -> Result:
        return {"path": str(backup.create(self.paths, self.database.connection))}
