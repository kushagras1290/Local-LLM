"""The adaptation service behind the ``adapt.*`` control methods (P9-01, P9-02).

Order of authority: the owner picks examples, the owner starts training, code decides whether a
candidate passed, and the owner activates it. Nothing here runs on a schedule or on a model's
say-so.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from importlib import metadata
from typing import Any

from suar.adapt.adapters import AdapterStore, base_identity, verify_stored
from suar.adapt.dataset import DatasetStore, Example, dataset_digest
from suar.adapt.evaluate import ClientFactory, Evaluator, gate
from suar.adapt.jobs import Host, ModelSlot, TrainerCommand, TrainingJobs
from suar.adapt.settings import Settings
from suar.adapt.suite import Suite, load_suite
from suar.config import Config
from suar.errors import Busy, Conflict, InvalidRequest, NotFound, SuarError
from suar.inference.client import Adapter, Cancelled, InferenceClient, MlxClient
from suar.logs import log
from suar.paths import AppPaths
from suar.storage.artifacts import ArtifactStore, fsync_directory
from suar.storage.db import Database, connect
from suar.storage.scopes import ScopeStore
from suar.storage.tasks import TaskStore, new_id
from suar.tools.registry import Registry

WATCH_SECONDS = 2.0
_logger = logging.getLogger("suar.adapt")

Result = dict[str, object]


@dataclass(slots=True)
class _Evaluation:
    evaluation_id: str
    task: asyncio.Task[None]
    cancel: asyncio.Event
    reason: str | None = None
    done: int = 0
    total: int = 0
    configuration: str = ""


def mlx_clients(config: Config, paths: AppPaths) -> ClientFactory:
    """A fresh worker for one configuration: the same process and sandbox tasks use."""

    def build(adapter: Adapter | None) -> InferenceClient:
        client = MlxClient(config, paths)
        client.adapter = lambda: adapter
        return client

    return build


class Adapt:
    def __init__(
        self,
        *,
        config: Config,
        paths: AppPaths,
        database: Database,
        tasks: TaskStore,
        scopes: ScopeStore,
        artifacts: ArtifactStore,
        inference: InferenceClient,
        registry: Registry,
        settings: Settings,
        host: Host | None = None,
        trainer: TrainerCommand | None = None,
        clients: ClientFactory | None = None,
        suite: Suite | None = None,
    ) -> None:
        self._config = config
        self._paths = paths
        self._db = database
        self._tasks = tasks
        self._artifacts = artifacts
        self._inference = inference
        self._registry = registry
        self._settings = settings
        self._host = host or Host(paths.root)
        self._suite = suite or load_suite()
        self.adapters = AdapterStore(database, config, paths, self._emit)
        self.dataset = DatasetStore(database, tasks, scopes, registry, settings, self._emit)
        self.slot = ModelSlot(inference, database)
        self.jobs = TrainingJobs(
            database,
            config,
            paths,
            settings,
            self.dataset,
            self.adapters,
            self.slot,
            self._emit,
            host=self._host,
            command=trainer,
        )
        self._evaluator = Evaluator(registry, settings, clients or mlx_clients(config, paths))
        self._evaluation: _Evaluation | None = None
        self.recovered = self._recover()
        if isinstance(inference, MlxClient):
            # The one place the active pointer reaches the worker: read at every load.
            inference.adapter = self.adapters.resolve

    def _emit(self, kind: str, payload: dict[str, object]) -> None:
        self._tasks.emit(kind, payload)

    def _recover(self) -> dict[str, int]:
        """A restart ends whatever was running; nothing resumes without the owner."""
        with self._db.tx() as connection:
            interrupted = connection.execute(
                "UPDATE adapt_evaluations SET state='INTERRUPTED',ended_utc=?,"
                "reason='the supervisor stopped during the evaluation' WHERE state='RUNNING'",
                (self._db.now(),),
            ).rowcount
        return {"jobs": self.jobs.recover(), "evaluations": interrupted}

    async def stop(self) -> None:
        current = self._evaluation
        if current is not None:
            current.reason = current.reason or "the supervisor is stopping"
            current.cancel.set()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({current.task}, timeout=15)
        await self.jobs.shutdown()

    # -- dataset ------------------------------------------------------------------------------

    def remove_examples(self, example_id: str | None, task_id: str | None) -> Result:
        ids = [example_id] if example_id else []
        if task_id is not None:
            ids = [
                str(row["id"])
                for row in self._db.all("SELECT id FROM adapt_examples WHERE task_id=?", task_id)
            ]
        if self.jobs.busy_with(ids):
            raise Conflict("a running training job uses this example; cancel the job first")
        removed = self.dataset.remove(example_id=example_id, task_id=task_id)
        return {"removed": removed, **self.jobs.forget(removed)}

    # -- evaluation ---------------------------------------------------------------------------

    def _heldout(self, adapter_id: str | None) -> list[Example]:
        """Held-out examples the candidate has provably not trained on, nor their families."""
        heldout = self.dataset.examples("HELDOUT")
        if adapter_id is None:
            return heldout
        manifest = self.adapters.manifest(adapter_id)
        dataset = manifest.get("dataset")
        trained = set(dataset.get("train_ids", [])) if isinstance(dataset, dict) else set()
        families = {item.family for item in self.dataset.examples() if item.id in trained}
        return [item for item in heldout if item.id not in trained and item.family not in families]

    async def evaluate(self, adapter_id: str | None) -> Result:
        """Score the current configuration, and a candidate against it when one is named."""
        candidate = self.adapters.verify(adapter_id) if adapter_id is not None else None
        baseline = self.adapters.resolve()
        baseline_name = self.adapters.active_id() if baseline is not None else "base"
        if adapter_id is not None and adapter_id == baseline_name:
            raise InvalidRequest("that adapter is the active configuration already")
        pressure = await asyncio.to_thread(self._host.pressure)
        if pressure.elevated:
            raise Busy(
                "the evaluation was not started: the Mac is under pressure", reason="RESOURCES"
            )
        heldout = self._heldout(adapter_id)
        await self.slot.acquire("adapter evaluation")
        try:
            evaluation_id, run_id = new_id("eval"), new_id("run")
            parameters = {
                "kind": "adapter_evaluation",
                "evaluation_id": evaluation_id,
                "candidate": adapter_id,
                "baseline": baseline_name,
                "suite_sha256": self._suite.sha256,
                "heldout_ids": [item.id for item in heldout],
                "max_tokens": self._settings.evaluation_max_tokens,
                "decoding": "greedy, thinking off, seed 0",
            }
            with self._db.tx() as connection:
                connection.execute(
                    "INSERT INTO model_runs(id,base_revision,tokenizer_hash,adapter_hash,"
                    "runtime_version,parameters_json,metrics_json,started_utc)"
                    " VALUES(?,?,?,?,?,?,'{}',?)",
                    (
                        run_id,
                        self._config.model.revision,
                        base_identity(self._config)["tokenizer_sha256"],
                        candidate.weights_sha256 if candidate else None,
                        self._runtime(),
                        json.dumps(parameters),
                        self._db.now(),
                    ),
                )
                connection.execute(
                    "INSERT INTO adapt_evaluations(id,adapter_id,model_run_id,state,baseline,"
                    "candidate_sha256,suite_sha256,heldout_sha256,created_utc)"
                    " VALUES(?,?,?,'RUNNING',?,?,?,?,?)",
                    (
                        evaluation_id,
                        adapter_id,
                        run_id,
                        baseline_name,
                        candidate.weights_sha256 if candidate else None,
                        self._suite.sha256,
                        dataset_digest(heldout),
                        self._db.now(),
                    ),
                )
            cancel = asyncio.Event()
            task = asyncio.create_task(
                self._run_evaluation(
                    evaluation_id, run_id, baseline_name, baseline, adapter_id, candidate, heldout
                ),
                name=f"adapt:{evaluation_id}",
            )
            self._evaluation = _Evaluation(evaluation_id, task, cancel)
        except BaseException:
            self.slot.release()
            raise
        self._emit("adapt.evaluation_started", {"evaluation_id": evaluation_id, **parameters})
        return self.evaluation(evaluation_id)

    @staticmethod
    def _runtime() -> str:
        try:
            return f"mlx {metadata.version('mlx')}, mlx-lm {metadata.version('mlx-lm')}"
        except metadata.PackageNotFoundError:
            return "mlx not installed"

    async def _watch(self, current: _Evaluation) -> None:
        while True:
            await asyncio.sleep(WATCH_SECONDS)
            pressure = await asyncio.to_thread(self._host.pressure)
            if pressure.critical and current.reason is None:
                current.reason = "the Mac came under critical pressure"
                current.cancel.set()

    async def _run_evaluation(
        self,
        evaluation_id: str,
        run_id: str,
        baseline_name: str,
        baseline: Adapter | None,
        adapter_id: str | None,
        candidate: Adapter | None,
        heldout: list[Example],
    ) -> None:
        # The creating coroutine sets self._evaluation before this task first runs.
        await asyncio.sleep(0)
        current = self._evaluation
        assert current is not None  # noqa: S101 - see above
        watchdog = asyncio.create_task(self._watch(current))

        def progress(name: str, done: int, total: int) -> None:
            current.configuration, current.done, current.total = name, done, total

        state, reason, result = "FAILED", None, None
        try:
            async with asyncio.timeout(self._settings.evaluation_time_limit_seconds):
                scores = {
                    "baseline": await self._evaluator.score(
                        baseline_name, baseline, self._suite, heldout, current.cancel, progress
                    )
                }
                if adapter_id is not None:
                    scores["candidate"] = await self._evaluator.score(
                        adapter_id, candidate, self._suite, heldout, current.cancel, progress
                    )
            result = self._result(evaluation_id, scores, adapter_id)
            state = "DONE"
        except Cancelled:
            state = "CANCELLED" if current.reason == "cancelled by the owner" else "FAILED"
            reason = current.reason or "the evaluation was cancelled"
        except TimeoutError:
            reason = "the evaluation time limit was reached"
        except SuarError as error:
            reason = error.message
        finally:
            watchdog.cancel()
            try:
                self._finish_evaluation(evaluation_id, run_id, state, reason, result)
            except (SuarError, OSError, sqlite3.Error) as error:
                log(_logger, logging.ERROR, "adapt.evaluation_not_recorded", error=str(error))
            self._evaluation = None
            self.slot.release()

    def _result(
        self, evaluation_id: str, scores: dict[str, dict[str, object]], adapter_id: str | None
    ) -> dict[str, Any]:
        decision = (
            gate(scores["baseline"], scores["candidate"], self._settings.min_heldout_examples)
            if adapter_id is not None
            else None
        )
        return {
            "evaluation_id": evaluation_id,
            "candidate": adapter_id,
            "suite_sha256": self._suite.sha256,
            "gate": decision,
            "scores": scores,
        }

    def _store_report(self, report: bytes) -> str:
        """Keep the full report as an artifact. ``ArtifactStore.put`` needs a task; this has none,
        so the row is written here in the store's own layout and kept alive by ``model_runs``."""
        self._artifacts.check_capacity(len(report))
        digest = hashlib.sha256(report).hexdigest()
        existing = self._db.one("SELECT id FROM artifacts WHERE sha256=?", digest)
        if existing is not None:
            return str(existing["id"])
        target = self._paths.artifacts / digest[:2] / digest
        target.parent.mkdir(mode=0o700, exist_ok=True)
        staged = target.with_name(f".{digest}.{new_id('w')}")
        descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(report)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staged, target)
            fsync_directory(target.parent)
        finally:
            staged.unlink(missing_ok=True)
        artifact_id = new_id("art")
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO artifacts(id,sha256,storage_path,size_bytes,mime,created_utc,"
                "retention_class) VALUES(?,?,?,?,?,?,'MODEL_RUN')",
                (
                    artifact_id,
                    digest,
                    f"{digest[:2]}/{digest}",
                    len(report),
                    "application/json",
                    self._db.now(),
                ),
            )
        return artifact_id

    @staticmethod
    def _brief(result: dict[str, Any]) -> dict[str, object]:
        """The numbers without each reply: small enough for a control-socket frame."""
        scores = {
            name: {
                key: value for key, value in item.items() if key not in ("cases", "heldout_cases")
            }
            for name, item in result["scores"].items()
        }
        failed = {
            name: [case["id"] for case in item["cases"] if not case["passed"]]
            for name, item in result["scores"].items()
        }
        return {"gate": result["gate"], "scores": scores, "failed_cases": failed}

    def _finish_evaluation(
        self,
        evaluation_id: str,
        run_id: str,
        state: str,
        reason: str | None,
        result: dict[str, Any] | None,
    ) -> None:
        brief: dict[str, object] | None = None
        passed: int | None = None
        with self._db.tx() as connection:
            artifact_id = None
            if result is not None:
                brief = self._brief(result)
                report = json.dumps(result, indent=1, ensure_ascii=False).encode()
                artifact_id = self._store_report(report)
                if result["gate"] is not None:
                    passed = int(bool(result["gate"]["passed"]))
            connection.execute(
                "UPDATE adapt_evaluations SET state=?,reason=?,passed=?,result_json=?,ended_utc=?"
                " WHERE id=?",
                (
                    state,
                    reason,
                    passed,
                    json.dumps(brief) if brief is not None else None,
                    self._db.now(),
                    evaluation_id,
                ),
            )
            connection.execute(
                "UPDATE model_runs SET metrics_json=?,evaluation_artifact_id=?,ended_utc=?"
                " WHERE id=?",
                (
                    json.dumps(brief if brief is not None else {"state": state, "reason": reason}),
                    artifact_id,
                    self._db.now(),
                    run_id,
                ),
            )
        self._emit(
            "adapt.evaluated",
            {"evaluation_id": evaluation_id, "state": state, "passed": passed, "reason": reason},
        )

    def evaluation(self, evaluation_id: str | None) -> Result:
        row = (
            self._db.one("SELECT * FROM adapt_evaluations WHERE id=?", evaluation_id)
            if evaluation_id is not None
            else self._db.one("SELECT * FROM adapt_evaluations ORDER BY created_utc DESC LIMIT 1")
        )
        if row is None:
            raise NotFound("no such evaluation")
        run = self._db.one(
            "SELECT evaluation_artifact_id FROM model_runs WHERE id=?", row["model_run_id"]
        )
        entry: Result = {
            "evaluation_id": row["id"],
            "state": row["state"],
            "candidate": row["adapter_id"],
            "baseline": row["baseline"],
            "passed": None if row["passed"] is None else bool(row["passed"]),
            "reason": row["reason"],
            "suite_sha256": row["suite_sha256"],
            "heldout_sha256": row["heldout_sha256"],
            "model_run_id": row["model_run_id"],
            "report_artifact": run["evaluation_artifact_id"] if run else None,
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "created_utc": row["created_utc"],
            "ended_utc": row["ended_utc"],
        }
        current = self._evaluation
        if current is not None and current.evaluation_id == row["id"]:
            entry["progress"] = {
                "configuration": current.configuration,
                "done": current.done,
                "total": current.total,
            }
        return entry

    def cancel_evaluation(self) -> Result:
        current = self._evaluation
        if current is None:
            raise Conflict("no evaluation is running")
        current.reason = current.reason or "cancelled by the owner"
        current.cancel.set()
        return self.evaluation(current.evaluation_id)

    # -- activation and rollback ---------------------------------------------------------------

    def _approved_evaluation(self, adapter_id: str, adapter: Adapter) -> str:
        """The passing evaluation that still describes today's situation, or a refusal."""
        row = self._db.one(
            "SELECT * FROM adapt_evaluations WHERE adapter_id=? ORDER BY created_utc DESC LIMIT 1",
            adapter_id,
        )
        if row is None:
            raise Conflict("the adapter has not been evaluated; run: suar adapt evaluate")
        if row["state"] != "DONE":
            raise Conflict(f"the adapter's latest evaluation is {row['state']}; evaluate it again")
        if not row["passed"]:
            reasons = json.loads(row["result_json"])["gate"]["reasons"]
            raise Conflict(f"the adapter did not pass its evaluation: {'; '.join(reasons)}")
        active = self.adapters.active_id()
        if row["baseline"] != active:
            raise Conflict(
                f"it was compared with {row['baseline']} but {active} is active now;"
                " evaluate it again"
            )
        if row["candidate_sha256"] != adapter.weights_sha256:
            raise Conflict("the weights changed after the evaluation; evaluate it again")
        if row["suite_sha256"] != self._suite.sha256:
            raise Conflict("the regression suite changed after the evaluation; evaluate it again")
        return str(row["id"])

    async def activate(self, adapter_id: str) -> Result:
        """Owner command. Refused unless the gate passed against what is active right now."""
        adapter = self.adapters.verify(adapter_id)
        evaluation_id = self._approved_evaluation(adapter_id, adapter)
        result = self.adapters.activate(adapter_id, evaluation_id)
        # The next load reads the new pointer.
        await self._inference.unload()
        return result

    async def rollback(self) -> Result:
        result = self.adapters.rollback()
        await self._inference.unload()
        return result

    # -- status -------------------------------------------------------------------------------

    def show(self, adapter_id: str) -> Result:
        manifest = self.adapters.manifest(adapter_id)
        evaluations = self._db.all(
            "SELECT id,state,passed,baseline,created_utc FROM adapt_evaluations"
            " WHERE adapter_id=? ORDER BY created_utc",
            adapter_id,
        )
        return {
            "manifest": manifest,
            "evaluations": [
                {
                    "evaluation_id": row["id"],
                    "state": row["state"],
                    "passed": None if row["passed"] is None else bool(row["passed"]),
                    "baseline": row["baseline"],
                    "created_utc": row["created_utc"],
                }
                for row in evaluations
            ],
        }

    def _outdated_adapters(self) -> list[str]:
        """Adapters that learned from an example since removed. Only archiving undoes that."""
        present = {str(row["id"]) for row in self._db.all("SELECT id FROM adapt_examples")}
        rows = self._db.all(
            "SELECT a.id,j.spec_json FROM adapt_adapters a JOIN adapt_jobs j ON j.adapter_id=a.id"
            " WHERE a.archived_utc IS NULL ORDER BY a.created_utc,a.id"
        )
        return [
            str(row["id"])
            for row in rows
            if not set(json.loads(row["spec_json"])["train_ids"]) <= present
        ]

    def status(self) -> Result:
        counts = self._db.one(
            "SELECT count(*) AS n,coalesce(sum(split='HELDOUT'),0) AS heldout FROM adapt_examples"
        )
        return {
            "active": self.adapters.active_id(),
            "active_refused": self.adapters.refusal,
            "running": self.slot.holder,
            "examples": counts["n"] if counts else 0,
            "heldout_examples": counts["heldout"] if counts else 0,
            "adapters_with_removed_examples": self._outdated_adapters(),
            "suite_sha256": self._suite.sha256,
            "suite_cases": len(self._suite.cases),
        }

    def doctor(self) -> list[dict[str, object]]:
        """Runs on the doctor's thread, so it reads through a connection of its own."""
        try:
            with closing(connect(self._paths.database, read_only=True)) as connection:
                row = connection.execute(
                    "SELECT a.* FROM adapt_activations v JOIN adapt_adapters a"
                    " ON a.id=v.adapter_id WHERE v.rolled_back_utc IS NULL"
                    " ORDER BY v.seq DESC LIMIT 1"
                ).fetchone()
        except (sqlite3.Error, SuarError) as error:
            detail = f"cannot read the pointer: {type(error).__name__}"
            return [{"check": "adapter", "status": "FAIL", "detail": detail}]
        if row is None:
            return [{"check": "adapter", "status": "PASS", "detail": "base model, no adapter"}]
        try:
            verify_stored(row, self.adapters.directory(str(row["id"])), self._config)
        except (Conflict, InvalidRequest) as error:
            detail = f"{row['id']} is refused ({error.message}); the base model is used"
            return [{"check": "adapter", "status": "FAIL", "detail": detail}]
        return [{"check": "adapter", "status": "PASS", "detail": f"{row['id']} verifies"}]
