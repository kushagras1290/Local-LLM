"""Managed training jobs: admission, one separate process, ceilings, checkpoints (B36, RB12).

A job starts only when the owner starts it, runs only while the host is not under pressure, and
never touches the active configuration: its result is a new adapter directory that still has to
be evaluated and activated.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

from suar import __version__
from suar.adapt.adapters import AdapterStore, base_identity
from suar.adapt.dataset import DatasetStore, Example, dataset_digest
from suar.adapt.settings import Settings
from suar.adapt.trainer import (
    ADAPTER_CONFIG,
    CHECKPOINT_STATE,
    CHECKPOINT_WEIGHTS,
)
from suar.config import Config
from suar.errors import Busy, Conflict, InvalidRequest, NotFound, SuarError
from suar.framing import encode, read_frame
from suar.inference.client import CS_DARWIN_USER_CACHE_DIR, InferenceClient, MlxClient
from suar.inference.worker import ADAPTER_WEIGHTS
from suar.logs import log
from suar.paths import AppPaths, write_private
from suar.resources.governor import GIB, Pressure, host_facts, sample
from suar.storage.db import Database
from suar.storage.tasks import new_id

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
PMSET = "/usr/bin/pmset"
PS = "/bin/ps"
HOST_COMMAND_SECONDS = 5.0
WATCH_SECONDS = 2.0
# One iteration plus a checkpoint must fit in this before the process is killed.
STOP_GRACE_SECONDS = 45.0
STARTUP_SLACK_SECONDS = 120.0
EXIT_SECONDS = 3.0
RESUMABLE = ("CANCELLED", "INTERRUPTED")
EXAMPLE_REMOVED = "an example it used was removed from the dataset"
_PROFILE = """(version 1)
(allow default)
(deny network*)
(deny process-exec*)
(allow process-exec* (literal (param "PYTHON")) (literal (param "PYTHON_REAL")))
(deny file-write*)
(allow file-write* (literal "/dev/null") (subpath (param "JOB")) (subpath (param "GPU")))
(deny file-read* (subpath (param "STATE")))
(allow file-read* (subpath (param "JOB")))"""
_logger = logging.getLogger("suar.adapt")

Emit = Callable[[str, dict[str, object]], None]
TrainerCommand = Callable[[Path], list[str]]


@dataclass(slots=True)
class Host:
    """Read-only host signals. Tests replace it; nothing here changes the machine."""

    root: Path

    def pressure(self) -> Pressure:
        return sample(self.root)

    def on_battery(self) -> bool | None:
        """None when the power source cannot be read."""
        try:
            output = subprocess.run(  # noqa: S603 - fixed argument list
                [PMSET, "-g", "batt"],
                capture_output=True,
                text=True,
                timeout=HOST_COMMAND_SECONDS,
                check=False,
            ).stdout
        except OSError, subprocess.SubprocessError:
            return None
        if "AC Power" in output:
            return False
        return True if "Battery Power" in output else None

    def command_of(self, pid: int) -> str:
        try:
            return subprocess.run(  # noqa: S603 - fixed argument list
                [PS, "-o", "command=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=HOST_COMMAND_SECONDS,
                check=False,
            ).stdout
        except OSError, subprocess.SubprocessError:
            return ""


def refusal(host: Host, settings: Settings, config: Config) -> str | None:
    """Why heavy model work may not run right now (B37), or None."""
    pressure = host.pressure()
    if pressure.memory in ("warning", "critical"):
        return f"memory pressure is {pressure.memory}"
    if pressure.thermal in ("heavy", "trapping", "sleeping"):
        return f"thermal state is {pressure.thermal}"
    if pressure.disk_free_bytes < config.resources.disk_reserve_gb * GIB:
        return "free disk space is below the configured reserve"
    if not settings.allow_battery and host.on_battery():
        return "the Mac is on battery power (set features.adapt.allow_battery to permit it)"
    return None


def trainer_command(config: Config, paths: AppPaths, job: Path) -> list[str]:
    """The trainer under Seatbelt: no network, no view of SUAR's state, one writable folder."""
    python = Path(sys.executable)
    parameters = {
        "PYTHON": python,
        "PYTHON_REAL": python.resolve(),
        "JOB": job.resolve(),
        "GPU": Path(os.confstr(CS_DARWIN_USER_CACHE_DIR) or "/private/var/empty").resolve(),
        "STATE": paths.root.resolve(),
    }
    command = [SANDBOX_EXEC]
    for name, value in parameters.items():
        command += ["-D", f"{name}={value}"]
    command += ["-p", _PROFILE, str(python), "-I", "-m", "suar.adapt.trainer"]
    return [*command, "--spec", str(job.resolve() / "spec.json")]


class ModelSlot:
    """One heavy model job at a time, with the inference worker unloaded and kept out."""

    def __init__(self, inference: InferenceClient, database: Database) -> None:
        self._inference = inference
        self._db = database
        self.holder: str | None = None

    async def acquire(self, holder: str) -> None:
        if self.holder is not None:
            raise Busy(f"{self.holder} is running; one model job at a time", reason="JOB_RUNNING")
        row = self._db.one(
            "SELECT count(*) AS n FROM tasks WHERE state IN ('PLANNING','RUNNING','VERIFYING')"
        )
        if row is not None and row["n"]:
            raise Busy(
                f"{row['n']} tasks are running; let them finish or cancel them first",
                reason="TASKS_RUNNING",
            )
        self.holder = holder
        if isinstance(self._inference, MlxClient):
            # Tasks that need the model now fail fast with this reason instead of loading it.
            self._inference.reserved = holder
        try:
            await self._inference.unload()
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        self.holder = None
        if isinstance(self._inference, MlxClient):
            self._inference.reserved = None


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verified_checkpoint(job: Path) -> int | None:
    """The iteration of a checkpoint whose weights match their recorded hash, else None."""
    try:
        state = json.loads((job / CHECKPOINT_STATE).read_text("utf-8"))
        iteration, digest = int(state["iteration"]), str(state["sha256"])
        if (job / CHECKPOINT_WEIGHTS).is_symlink() or _file_sha256(
            job / CHECKPOINT_WEIGHTS
        ) != digest:
            return None
    except OSError, ValueError, KeyError, TypeError:
        return None
    return iteration if iteration >= 0 else None


@dataclass(slots=True)
class _Live:
    job_id: str
    task: asyncio.Task[None]
    process: asyncio.subprocess.Process | None = None
    stop_reason: str | None = None
    killer: asyncio.TimerHandle | None = None


class TrainingJobs:
    def __init__(
        self,
        database: Database,
        config: Config,
        paths: AppPaths,
        settings: Settings,
        dataset: DatasetStore,
        adapters: AdapterStore,
        slot: ModelSlot,
        emit: Emit,
        *,
        host: Host | None = None,
        command: TrainerCommand | None = None,
    ) -> None:
        self._db = database
        self._config = config
        self._paths = paths
        self._settings = settings
        self._dataset = dataset
        self._adapters = adapters
        self._slot = slot
        self._emit = emit
        self._host = host or Host(paths.root)
        self._command = command or (lambda job: trainer_command(config, paths, job))
        self._jobs = adapters.root / "jobs"
        self._jobs.mkdir(mode=0o700, exist_ok=True)
        self._live: _Live | None = None

    # -- records ------------------------------------------------------------------------------

    def _job(self, job_id: str) -> sqlite3.Row:
        row = self._db.one("SELECT * FROM adapt_jobs WHERE id=?", job_id)
        if row is None:
            raise NotFound(f"no training job {job_id!r}")
        return row

    def _directory(self, job_id: str) -> Path:
        return self._jobs / job_id

    def describe(self, row: sqlite3.Row) -> dict[str, object]:
        spec = json.loads(row["spec_json"])
        return {
            "job_id": row["id"],
            "state": row["state"],
            "reason": row["reason"],
            "iterations": spec["hyperparameters"]["iterations"],
            "iterations_done": row["iterations_done"],
            "attempts": row["attempts"],
            "adapter_id": row["adapter_id"],
            "dataset_sha256": row["dataset_sha256"],
            "train_examples": len(spec["train_ids"]),
            "heldout_examples": len(spec["heldout_ids"]),
            "resumable": row["state"] in RESUMABLE,
            "progress": json.loads(row["progress_json"]),
            "created_utc": row["created_utc"],
            "updated_utc": row["updated_utc"],
        }

    def status(self, job_id: str | None) -> dict[str, object]:
        if job_id is not None:
            return self.describe(self._job(job_id))
        rows = self._db.all("SELECT * FROM adapt_jobs ORDER BY created_utc DESC,id LIMIT 20")
        return {"jobs": [self.describe(row) for row in rows]}

    def _update(self, job_id: str, **fields: object) -> None:
        columns = ",".join(f"{name}=?" for name in fields)
        with self._db.tx() as connection:
            connection.execute(
                f"UPDATE adapt_jobs SET {columns},updated_utc=? WHERE id=?",  # noqa: S608 - names
                (*fields.values(), self._db.now(), job_id),
            )

    def _close_run(self, run_id: str, metrics: dict[str, object], adapter_hash: str | None) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE model_runs SET metrics_json=?,adapter_hash=?,ended_utc=? WHERE id=?",
                (json.dumps(metrics), adapter_hash, self._db.now(), run_id),
            )

    # -- starting -----------------------------------------------------------------------------

    def _hyperparameters(self, iterations: int | None) -> dict[str, object]:
        settings = self._settings
        return {
            "iterations": iterations or settings.iterations,
            "batch_size": settings.batch_size,
            "num_layers": settings.num_layers,
            "rank": settings.rank,
            "scale": settings.scale,
            "learning_rate": settings.learning_rate,
            "max_sequence_tokens": settings.max_sequence_tokens,
            "save_every": settings.save_every,
            "grad_checkpoint": settings.grad_checkpoint,
            "seed": settings.seed,
            "time_limit_seconds": settings.time_limit_seconds,
            "memory_limit_bytes": settings.memory_limit_gb * GIB,
            "optimizer": "adam",
            "fine_tune_type": "lora",
            "mask_prompt": True,
        }

    async def _admit(self) -> None:
        reason = await asyncio.to_thread(refusal, self._host, self._settings, self._config)
        if reason is not None:
            raise Busy(f"training was not started: {reason}", reason="RESOURCES")

    async def start(self, iterations: int | None) -> dict[str, object]:
        """Begin a new job on the current dataset. Only an owner command calls this."""
        if iterations is not None and not 1 <= iterations <= 5000:
            raise InvalidRequest("iterations must be between 1 and 5000")
        await self._admit()
        train, heldout = self._dataset.examples("TRAIN"), self._dataset.examples("HELDOUT")
        if len(train) < self._settings.min_train_examples:
            raise Conflict(
                f"the dataset has {len(train)} training examples;"
                f" {self._settings.min_train_examples} are needed"
            )
        await self._slot.acquire("adapter training")
        try:
            job_id, run_id = new_id("job"), new_id("run")
            spec: dict[str, object] = {
                "hyperparameters": self._hyperparameters(iterations),
                "train_ids": [item.id for item in train],
                "heldout_ids": [item.id for item in heldout],
                "base": base_identity(self._config),
            }
            directory = self._directory(job_id)
            directory.mkdir(mode=0o700)
            self._write_examples(directory / "train.jsonl", train)
            self._write_examples(directory / "heldout.jsonl", heldout)
            with self._db.tx() as connection:
                connection.execute(
                    "INSERT INTO model_runs(id,base_revision,tokenizer_hash,runtime_version,"
                    "parameters_json,metrics_json,started_utc) VALUES(?,?,?,?,?,?,?)",
                    (
                        run_id,
                        self._config.model.revision,
                        base_identity(self._config)["tokenizer_sha256"],
                        self._runtime(),
                        json.dumps({"kind": "lora_training", "job_id": job_id, **spec}),
                        "{}",
                        self._db.now(),
                    ),
                )
                connection.execute(
                    "INSERT INTO adapt_jobs(id,state,model_run_id,dataset_sha256,spec_json,"
                    "progress_json,created_utc,updated_utc) VALUES(?,'RUNNING',?,?,?,'{}',?,?)",
                    (
                        job_id,
                        run_id,
                        dataset_digest([*train, *heldout]),
                        json.dumps(spec),
                        self._db.now(),
                        self._db.now(),
                    ),
                )
            self._launch(job_id, 0)
        except BaseException:
            self._slot.release()
            raise
        self._emit("adapt.training_started", {"job_id": job_id, "train_examples": len(train)})
        return self.describe(self._job(job_id))

    async def resume(self, job_id: str) -> dict[str, object]:
        """Continue an interrupted or cancelled job from its last verified checkpoint."""
        row = self._job(job_id)
        if row["state"] not in RESUMABLE:
            raise Conflict(f"job {job_id} is {row['state']}; only a stopped job can be resumed")
        spec = json.loads(row["spec_json"])
        if spec["base"] != base_identity(self._config):
            raise Conflict("the base model changed since this job started; start a new job")
        known = {item.id for item in self._dataset.examples()}
        if not set(spec["train_ids"]) | set(spec["heldout_ids"]) <= known:
            raise Conflict("the dataset changed since this job started; start a new job")
        directory = self._directory(job_id)
        iteration = verified_checkpoint(directory)
        if iteration is None:
            self._discard(job_id, "its checkpoint is missing or damaged")
            raise Conflict("the job's checkpoint is missing or damaged; start a new job")
        await self._admit()
        await self._slot.acquire("adapter training")
        try:
            self._update(job_id, state="RUNNING", reason=None, attempts=int(row["attempts"]) + 1)
            self._launch(job_id, iteration)
        except BaseException:
            self._slot.release()
            raise
        self._emit("adapt.training_resumed", {"job_id": job_id, "from_iteration": iteration})
        return self.describe(self._job(job_id))

    @staticmethod
    def _write_examples(path: Path, examples: list[Example]) -> None:
        lines = [json.dumps(item.record(), ensure_ascii=False) for item in examples]
        write_private(path, ("\n".join(lines) + "\n").encode() if lines else b"")

    @staticmethod
    def _runtime() -> str:
        try:
            return f"mlx {metadata.version('mlx')}, mlx-lm {metadata.version('mlx-lm')}"
        except metadata.PackageNotFoundError:
            return "mlx not installed"

    def _launch(self, job_id: str, start_iteration: int) -> None:
        directory = self._directory(job_id)
        spec = json.loads(self._job(job_id)["spec_json"])
        process_spec = {
            **spec["hyperparameters"],
            "job_id": job_id,
            "model_directory": str(self._config.model_directory().resolve()),
            "train": "train.jsonl",
            "heldout": "heldout.jsonl",
            "start_iteration": start_iteration,
        }
        write_private(directory / "spec.json", json.dumps(process_spec, indent=1).encode())
        task = asyncio.create_task(self._supervise(job_id, directory), name=f"adapt:{job_id}")
        self._live = _Live(job_id, task)

    # -- running ------------------------------------------------------------------------------

    async def _supervise(self, job_id: str, directory: Path) -> None:
        live = self._live
        assert live is not None  # noqa: S101 - set by _launch before this task first runs
        outcome: dict[str, Any] = {"event": "crashed"}
        ready: dict[str, Any] = {}
        trace = _Trace(self._host)
        watchdog: asyncio.Task[None] | None = None
        try:
            with (directory / "train.log").open("ab") as log_file:
                process = await asyncio.create_subprocess_exec(
                    *self._command(directory),
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=log_file,
                    start_new_session=True,
                    limit=2 * 1024 * 1024,
                    cwd=directory,
                    env={
                        "PATH": "/usr/bin:/bin",
                        "HOME": str(directory),
                        "TMPDIR": f"{directory}/",
                        "HF_HUB_OFFLINE": "1",
                        "TRANSFORMERS_OFFLINE": "1",
                        "TOKENIZERS_PARALLELISM": "false",
                    },
                )
            live.process = process
            self._update(job_id, pid=process.pid)
            if live.stop_reason is not None:
                self._signal_stop(live)
            watchdog = asyncio.create_task(self._watch(live, trace))
            limit = self._settings.time_limit_seconds + STARTUP_SLACK_SECONDS
            async with asyncio.timeout(limit):
                outcome, ready = await self._follow(job_id, process)
        except TimeoutError:
            live.stop_reason = live.stop_reason or "TIME_LIMIT"
        except (OSError, InvalidRequest) as error:
            outcome = {"event": "failed", "message": f"trainer: {type(error).__name__}"}
        finally:
            if watchdog is not None:
                watchdog.cancel()
            await self._reap(live, outcome.get("event") in ("done", "failed"))
            try:
                self._settle(job_id, directory, outcome, ready, live.stop_reason, trace)
            except (SuarError, OSError, sqlite3.Error) as error:
                log(_logger, logging.ERROR, "adapt.settle_failed", job_id=job_id, error=str(error))
                with contextlib.suppress(sqlite3.Error):
                    self._update(job_id, state="FAILED", reason="the result could not be recorded")
            self._live = None
            self._slot.release()

    async def _follow(
        self, job_id: str, process: asyncio.subprocess.Process
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        assert process.stdout is not None  # noqa: S101 - piped
        ready: dict[str, Any] = {}
        while (frame := await read_frame(process.stdout)) is not None:
            event = frame.get("event")
            if event == "ready":
                ready = frame
            elif event == "progress":
                self._update(job_id, progress_json=json.dumps(frame))
            elif event == "checkpoint":
                self._update(job_id, iterations_done=int(str(frame["iteration"])))
            elif event in ("done", "failed"):
                return frame, ready
        return {"event": "crashed"}, ready

    async def _watch(self, live: _Live, trace: _Trace) -> None:
        """Stop the job as soon as the host comes under pressure (F12)."""
        while True:
            await asyncio.sleep(WATCH_SECONDS)
            pressure = await asyncio.to_thread(trace.sample)
            reason = None
            if pressure.elevated:
                reason = "PRESSURE"
            elif not self._settings.allow_battery:
                battery: bool | None = await asyncio.to_thread(self._host.on_battery)
                reason = "ON_BATTERY" if battery else None
            if reason is not None and live.stop_reason is None:
                self._request_stop(live, reason)

    def _signal_stop(self, live: _Live) -> None:
        process = live.process
        if process is None or process.stdin is None or process.returncode is not None:
            return
        with contextlib.suppress(OSError, RuntimeError):
            process.stdin.write(encode({"op": "stop", "reason": live.stop_reason}))
            process.stdin.close()
        if live.killer is None:
            loop = asyncio.get_running_loop()
            live.killer = loop.call_later(STOP_GRACE_SECONDS, self._kill, process)

    def _request_stop(self, live: _Live, reason: str) -> None:
        live.stop_reason = reason
        self._signal_stop(live)

    @staticmethod
    def _kill(process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)

    async def _reap(self, live: _Live, finished: bool) -> None:
        """Wait briefly for a trainer that said it was done; kill one that did not."""
        process = live.process
        if live.killer is not None:
            live.killer.cancel()
        if process is None:
            return
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), EXIT_SECONDS if finished else 0.05)
            except TimeoutError:
                self._kill(process)
                await process.wait()
        # Nothing the trainer started may outlive it.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)

    def cancel(self) -> dict[str, object]:
        """Owner cancel: stop at the next iteration and keep a checkpoint."""
        live = self._live
        if live is None:
            raise Conflict("no training job is running")
        if live.stop_reason is None:
            self._request_stop(live, "CANCELLED")
        return self.describe(self._job(live.job_id))

    async def shutdown(self) -> None:
        live = self._live
        if live is None:
            return
        if live.stop_reason is None:
            self._request_stop(live, "SUPERVISOR_STOPPING")
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.wait({live.task}, timeout=STOP_GRACE_SECONDS + 5)

    # -- finishing ----------------------------------------------------------------------------

    def _settle(
        self,
        job_id: str,
        directory: Path,
        outcome: dict[str, Any],
        ready: dict[str, Any],
        stop_reason: str | None,
        trace: _Trace,
    ) -> None:
        row = self._job(job_id)
        metrics: dict[str, object] = {
            **(outcome.get("metrics") or {}),
            "attempts": row["attempts"],
            "resources": trace.summary(),
        }
        if self._erased(row):
            # The data it was trained on is gone: nothing is sealed and nothing can resume.
            self._discard(job_id, EXAMPLE_REMOVED)
            self._close_run(row["model_run_id"], {**metrics, "state": "FAILED"}, None)
            self._emit(
                "adapt.training_stopped",
                {"job_id": job_id, "state": "FAILED", "reason": EXAMPLE_REMOVED},
            )
            return
        completed = outcome.get("event") == "done" and outcome.get("status") == "completed"
        if completed and stop_reason is None:
            try:
                spec = json.loads(row["spec_json"])
                adapter_id = self._seal(job_id, directory, spec, ready, metrics)
                weights = self._adapters.verify(adapter_id).weights_sha256
            except Conflict as error:
                # What the trainer handed back is not trusted: nothing is registered.
                self._discard(job_id, error.message)
                self._close_run(row["model_run_id"], {**metrics, "state": "FAILED"}, None)
                self._emit(
                    "adapt.training_stopped",
                    {"job_id": job_id, "state": "FAILED", "reason": error.message},
                )
                return
            self._update(
                job_id,
                state="SUCCEEDED",
                adapter_id=adapter_id,
                reason=None,
                pid=None,
                iterations_done=int(outcome["iteration"]),
            )
            self._close_run(row["model_run_id"], metrics, weights)
            shutil.rmtree(directory, ignore_errors=True)
            self._emit("adapt.training_finished", {"job_id": job_id, "adapter_id": adapter_id})
            return
        reason = stop_reason or str(
            outcome.get("reason") or outcome.get("message") or "the trainer exited unexpectedly"
        )
        iteration = verified_checkpoint(directory)
        if iteration is None or outcome.get("event") == "failed":
            # Nothing trustworthy to continue from: drop the data snapshot, keep the log.
            self._purge(directory, keep=("train.log",))
            state, done = "FAILED", 0
        else:
            state, done = ("CANCELLED" if reason == "CANCELLED" else "INTERRUPTED"), iteration
        self._update(job_id, state=state, reason=reason, pid=None, iterations_done=done)
        self._close_run(row["model_run_id"], {**metrics, "state": state, "reason": reason}, None)
        self._emit("adapt.training_stopped", {"job_id": job_id, "state": state, "reason": reason})

    def _seal(
        self,
        job_id: str,
        directory: Path,
        spec: dict[str, Any],
        ready: dict[str, Any],
        metrics: dict[str, object],
    ) -> str:
        """Check what the trainer produced, then store it with its manifest."""
        base = spec["base"]
        for key in ("model_sha256", "tokenizer_sha256"):
            if ready.get(key) != base[key]:
                raise Conflict("the trainer did not report the pinned base model")
        for name in (ADAPTER_WEIGHTS, ADAPTER_CONFIG):
            if not (directory / name).is_file() or (directory / name).is_symlink():
                raise Conflict(f"the trainer did not produce {name}")
        manifest: dict[str, object] = {
            "dataset": {
                "sha256": self._job(job_id)["dataset_sha256"],
                "train_ids": spec["train_ids"],
                "heldout_ids": spec["heldout_ids"],
                "train_examples_used": ready.get("train_examples"),
                "skipped_too_long": ready.get("skipped_long"),
                "longest_example_tokens": ready.get("longest_example_tokens"),
            },
            "hyperparameters": spec["hyperparameters"],
            "trainable_parameters": ready.get("trainable_parameters"),
            "metrics": metrics,
            "tools": {
                "suar": __version__,
                "mlx": ready.get("mlx"),
                "mlx_lm": ready.get("mlx_lm"),
                "python": sys.version.split()[0],
                "host": host_facts(),
            },
        }
        return self._adapters.register(job_id, directory, manifest)

    @staticmethod
    def _purge(directory: Path, keep: tuple[str, ...] = ()) -> None:
        if not directory.is_dir():
            return
        for item in directory.iterdir():
            if item.name in keep:
                continue
            if item.is_dir() and not item.is_symlink():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)

    def _discard(self, job_id: str, why: str) -> None:
        self._purge(self._directory(job_id), keep=("train.log",))
        self._update(job_id, state="FAILED", reason=why, pid=None)

    def forget(self, example_ids: list[str]) -> dict[str, list[str]]:
        """After examples are removed: drop job snapshots that hold them, name what they trained."""
        removed = set(example_ids)
        dropped: list[str] = []
        trained: list[str] = []
        for row in self._db.all("SELECT * FROM adapt_jobs"):
            spec = json.loads(row["spec_json"])
            if not removed & (set(spec["train_ids"]) | set(spec["heldout_ids"])):
                continue
            if row["state"] in RESUMABLE:
                self._discard(str(row["id"]), EXAMPLE_REMOVED)
                dropped.append(str(row["id"]))
            if row["adapter_id"] is not None and removed & set(spec["train_ids"]):
                trained.append(str(row["adapter_id"]))
        return {"jobs_discarded": dropped, "adapters_trained_on_them": trained}

    def _erased(self, row: sqlite3.Row) -> bool:
        """True when an example the job's data snapshot holds no longer exists."""
        spec = json.loads(row["spec_json"])
        wanted = set(spec["train_ids"]) | set(spec["heldout_ids"])
        present = self._db.all("SELECT id FROM adapt_examples")
        return not wanted <= {str(item["id"]) for item in present}

    def revoke_erased(self) -> None:
        """A deletion elsewhere removed examples: stop or drop every job that holds a copy."""
        live = self._live
        known: set[str] = set()
        for row in self._db.all("SELECT * FROM adapt_jobs"):
            job_id = str(row["id"])
            known.add(job_id)
            if not self._erased(row):
                continue
            if live is not None and live.job_id == job_id:
                if live.stop_reason is None:
                    self._request_stop(live, EXAMPLE_REMOVED)
            elif row["state"] in RESUMABLE:
                self._discard(job_id, EXAMPLE_REMOVED)
        # A restored database does not know the jobs started after its backup was taken.
        if self._jobs.is_dir():
            for directory in self._jobs.iterdir():
                if directory.name not in known and not directory.is_symlink():
                    self._purge(directory, keep=("train.log",))

    def busy_with(self, example_ids: list[str]) -> bool:
        live = self._live
        if live is None:
            return False
        spec = json.loads(self._job(live.job_id)["spec_json"])
        return bool(set(example_ids) & (set(spec["train_ids"]) | set(spec["heldout_ids"])))

    def recover(self) -> int:
        """After a restart a running job is over. Its checkpoint is kept only if it verifies."""
        rows = self._db.all("SELECT * FROM adapt_jobs WHERE state='RUNNING'")
        for row in rows:
            job_id, pid = str(row["id"]), row["pid"]
            if pid and job_id in self._host.command_of(int(pid)):
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(int(pid), signal.SIGKILL)
                    time.sleep(0.2)
            reason = "the supervisor stopped while the job was running"
            iteration = verified_checkpoint(self._directory(job_id))
            if iteration is None:
                self._discard(job_id, reason)
            else:
                self._update(
                    job_id, state="INTERRUPTED", reason=reason, pid=None, iterations_done=iteration
                )
            self._close_run(row["model_run_id"], {"state": "INTERRUPTED", "reason": reason}, None)
        return len(rows)


class _Trace:
    """What the host looked like while a job ran: counts, not a time series."""

    def __init__(self, host: Host) -> None:
        self._host = host
        self._before = host.pressure()
        self._battery = host.on_battery()
        self._memory: dict[str, int] = {}
        self._thermal: dict[str, int] = {}
        self._swap = self._before.swap_used_bytes or 0

    def sample(self) -> Pressure:
        pressure = self._host.pressure()
        memory, thermal = pressure.memory or "unknown", pressure.thermal or "unknown"
        self._memory[memory] = self._memory.get(memory, 0) + 1
        self._thermal[thermal] = self._thermal.get(thermal, 0) + 1
        self._swap = max(self._swap, pressure.swap_used_bytes or 0)
        return pressure

    def summary(self) -> dict[str, object]:
        power = {True: "battery", False: "AC", None: "unknown"}[self._battery]
        return {
            "power": power,
            "before": self._before.as_dict(),
            "after": self._host.pressure().as_dict(),
            "memory_pressure_samples": self._memory,
            "thermal_samples": self._thermal,
            "swap_used_bytes_max": self._swap,
            "sample_seconds": WATCH_SECONDS,
        }
