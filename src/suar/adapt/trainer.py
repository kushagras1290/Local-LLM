"""Isolated LoRA training process (B36).

Started by ``suar.adapt.jobs`` under a Seatbelt profile with no network and one writable
directory. It holds no credentials and no handle on SUAR's state: a spec and two JSONL files in,
adapter weights out. Training itself is MLX-LM's (``mlx_lm.tuner``); this file adds exact prompt
construction, checkpoints that can be verified, and ceilings on time and memory.

Protocol: length-prefixed JSON frames. stdout carries ``ready``, ``progress``, ``checkpoint``,
then ``done`` or ``failed``. A ``stop`` frame on stdin, or stdin closing, ends the run at the next
iteration with a checkpoint.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import threading
import time
from collections.abc import Callable
from importlib import metadata
from pathlib import Path
from typing import Any, BinaryIO

from suar.errors import InvalidRequest, ServiceUnavailable, SuarError
from suar.framing import encode, read_frame_sync
from suar.inference.worker import ADAPTER_WEIGHTS, TOOL_CALL_PREFIX, prompt_ids, verify_files

ADAPTER_CONFIG = "adapter_config.json"
CHECKPOINT_WEIGHTS = "checkpoint.safetensors"
CHECKPOINT_STATE = "checkpoint.json"
CACHE_LIMIT_BYTES = 512 * 1024 * 1024
CLEAR_CACHE_BYTES = 1024 * 1024 * 1024

Send = Callable[[dict[str, object]], None]


class Stop(SuarError):
    """Training was asked to end early; ``reason`` says by what."""


class Tokens(list[int]):
    """One tokenized example; ``offset`` is where the part to learn begins."""

    offset: int = 0


class TokenSet:
    """The dataset shape ``mlx_lm.tuner.datasets.CacheDataset`` wraps."""

    def __init__(self, items: list[Tokens]) -> None:
        self._items = items

    def __getitem__(self, index: int) -> Tokens:
        return self._items[index]

    def __len__(self) -> int:
        return len(self._items)

    @staticmethod
    def process(item: Tokens) -> tuple[list[int], int]:
        return list(item), item.offset


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def tokenize(tokenizer: Any, record: dict[str, Any]) -> Tokens:
    """Exactly what the worker feeds the model, followed by exactly what it should then emit."""
    completion = str(record["completion"])
    if not completion.startswith(TOOL_CALL_PREFIX):
        raise InvalidRequest("an example's completion is not a function call")
    request = {"messages": record["messages"], "tools": record["tools"], "thinking": False}
    given = prompt_ids(tokenizer, request)
    given += tokenizer.encode(TOOL_CALL_PREFIX, add_special_tokens=False)
    rest = tokenizer.encode(completion[len(TOOL_CALL_PREFIX) :], add_special_tokens=False)
    tokens = Tokens([*given, *rest])
    tokens.offset = len(given)
    return tokens


def load_examples(path: Path, tokenizer: Any, max_tokens: int) -> tuple[list[Tokens], int]:
    """Tokenized examples that fit. Longer ones are counted and left out, never truncated."""
    kept: list[Tokens] = []
    skipped = 0
    if not path.is_file():
        return kept, skipped
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            tokens = tokenize(tokenizer, json.loads(line))
            if len(tokens) > max_tokens:
                skipped += 1
            else:
                kept.append(tokens)
    return kept, skipped


def write_atomic(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


class Reporter:
    """The two hooks MLX-LM's training loop calls (``mlx_lm.tuner.callbacks.TrainingCallback``)."""

    def __init__(self, report: Callable[[dict[str, Any]], None]) -> None:
        self._report = report

    def on_train_loss_report(self, train_info: dict[str, Any]) -> None:
        self._report(train_info)

    def on_val_loss_report(self, val_info: dict[str, Any]) -> None:
        """Held-out loss is measured by ``Run._loss`` before and after, not during."""


class Run:
    def __init__(self, spec: dict[str, Any], directory: Path, send: Send) -> None:
        self._spec = spec
        self._dir = directory
        self._send = send
        self.stop = threading.Event()
        self.stop_reason = "STOPPED"
        self._started = time.monotonic()
        self._deadline = self._started + float(spec["time_limit_seconds"])
        self._first = int(spec["start_iteration"])
        self._iteration = self._first
        self._losses: list[float] = []
        self._speeds: list[float] = []
        self._peak = 0
        self._mx: Any = None
        self._model: Any = None

    def _weights(self) -> dict[str, Any]:
        from mlx.utils import tree_flatten

        return dict(tree_flatten(self._model.trainable_parameters()))

    def checkpoint(self) -> None:
        """Weights first, then the record that names their hash: a torn write never verifies."""
        staged = self._dir / "checkpoint.staged.safetensors"
        self._mx.save_safetensors(str(staged), self._weights())
        digest = file_sha256(staged)
        os.replace(staged, self._dir / CHECKPOINT_WEIGHTS)
        state = {"iteration": self._iteration, "sha256": digest}
        write_atomic(self._dir / CHECKPOINT_STATE, json.dumps(state).encode())
        self._send({"event": "checkpoint", **state})

    def report(self, info: dict[str, Any]) -> None:
        """Called by MLX-LM after every iteration."""
        self._iteration = self._first + int(info["iteration"])
        loss = float(info["train_loss"])
        if not math.isfinite(loss):
            raise Stop("the training loss is not a number", reason="DIVERGED")
        self._peak = max(self._peak, int(self._mx.get_peak_memory()))
        self._losses.append(loss)
        self._speeds.append(float(info["tokens_per_second"]))
        self._send(
            {
                "event": "progress",
                "iteration": self._iteration,
                "train_loss": round(loss, 5),
                "tokens_per_second": round(float(info["tokens_per_second"]), 1),
                "peak_memory_bytes": self._peak,
            }
        )
        if self._iteration % int(self._spec["save_every"]) == 0:
            self.checkpoint()
        if self._peak > int(self._spec["memory_limit_bytes"]):
            raise Stop("the memory ceiling was reached", reason="MEMORY_CEILING")
        if time.monotonic() > self._deadline:
            raise Stop("the time limit was reached", reason="TIME_LIMIT")
        if self.stop.is_set():
            raise Stop("stopped", reason=self.stop_reason)

    def _loss(self, items: list[Tokens]) -> float | None:
        if not items:
            return None
        from mlx_lm.tuner.datasets import CacheDataset
        from mlx_lm.tuner.trainer import evaluate

        value = float(
            evaluate(
                model=self._model,
                dataset=CacheDataset(TokenSet(items)),
                batch_size=1,
                num_batches=-1,
                max_seq_length=int(self._spec["max_sequence_tokens"]),
                clear_cache_threshold=CLEAR_CACHE_BYTES,
            )
        )
        return round(value, 5) if math.isfinite(value) else None

    def run(self) -> dict[str, object]:
        spec = self._spec
        model_directory = Path(spec["model_directory"])
        digests = verify_files(model_directory)
        import mlx.core as mx
        import mlx.optimizers as optim
        import numpy as np
        from mlx_lm import load
        from mlx_lm.tuner.datasets import CacheDataset
        from mlx_lm.tuner.trainer import TrainingArgs, train
        from mlx_lm.tuner.utils import linear_to_lora_layers

        self._mx = mx
        mx.set_memory_limit(int(spec["memory_limit_bytes"]))
        mx.set_cache_limit(CACHE_LIMIT_BYTES)
        mx.random.seed(int(spec["seed"]))
        np.random.seed(int(spec["seed"]) + self._first)
        self._model, tokenizer = load(str(model_directory), trust_remote_code=False)[:2]
        self._model.freeze()
        lora = {"rank": spec["rank"], "scale": spec["scale"], "dropout": 0.0}
        linear_to_lora_layers(self._model, int(spec["num_layers"]), lora)
        # What ``mlx_lm.load(adapter_path=...)`` reads to rebuild the same layers.
        config = {
            "fine_tune_type": "lora",
            "num_layers": spec["num_layers"],
            "lora_parameters": lora,
        }
        write_atomic(self._dir / ADAPTER_CONFIG, json.dumps(config, sort_keys=True).encode())
        if self._first:
            state = json.loads((self._dir / CHECKPOINT_STATE).read_text("utf-8"))
            if state["iteration"] != self._first or state["sha256"] != file_sha256(
                self._dir / CHECKPOINT_WEIGHTS
            ):
                raise ServiceUnavailable("the checkpoint is damaged", reason="CHECKPOINT_DAMAGED")
            self._model.load_weights(str(self._dir / CHECKPOINT_WEIGHTS), strict=False)
        limit = int(spec["max_sequence_tokens"])
        examples, skipped = load_examples(self._dir / spec["train"], tokenizer, limit)
        heldout, _ = load_examples(self._dir / spec["heldout"], tokenizer, limit)
        if not examples:
            raise InvalidRequest("no training example fits the sequence limit", reason="NO_DATA")
        self._send(
            {
                "event": "ready",
                "pid": os.getpid(),
                "model_sha256": digests["model.safetensors"],
                "tokenizer_sha256": digests["tokenizer.json"],
                "mlx": metadata.version("mlx"),
                "mlx_lm": metadata.version("mlx-lm"),
                "train_examples": len(examples),
                "skipped_long": skipped,
                "heldout_examples": len(heldout),
                "longest_example_tokens": max(len(item) for item in examples),
                "trainable_parameters": sum(int(value.size) for value in self._weights().values()),
                "resumed_from": self._first,
            }
        )
        before = self._loss(heldout) if not self._first else None
        mx.reset_peak_memory()

        remaining = int(spec["iterations"]) - self._first
        arguments = TrainingArgs(
            batch_size=1,
            iters=remaining,
            steps_per_report=1,
            # Saving is done by ``checkpoint`` above, where its hash is recorded.
            steps_per_eval=remaining + 1,
            steps_per_save=remaining + 1,
            adapter_file=str(self._dir / ADAPTER_WEIGHTS),
            max_seq_length=limit,
            grad_checkpoint=bool(spec["grad_checkpoint"]),
            clear_cache_threshold=CLEAR_CACHE_BYTES,
        )
        status, reason = "completed", ""
        try:
            train(
                model=self._model,
                optimizer=optim.Adam(learning_rate=float(spec["learning_rate"])),
                train_dataset=CacheDataset(TokenSet(examples)),
                val_dataset=None,
                args=arguments,
                training_callback=Reporter(self.report),
            )
        except Stop as stopped:
            status, reason = "stopped", str(stopped.details["reason"])
            self.checkpoint()
        result: dict[str, object] = {
            "event": "done",
            "status": status,
            "reason": reason,
            "iteration": self._iteration,
            "metrics": {
                "iterations": self._iteration,
                "first_train_loss": self._losses[0] if self._losses else None,
                "final_train_loss": self._losses[-1] if self._losses else None,
                "heldout_loss_before": before,
                "heldout_loss_after": self._loss(heldout) if status == "completed" else None,
                "peak_memory_bytes": self._peak,
                "median_tokens_per_second": sorted(self._speeds)[len(self._speeds) // 2]
                if self._speeds
                else None,
                "train_seconds": round(time.monotonic() - self._started, 1),
            },
        }
        if status == "completed":
            result["weights_sha256"] = file_sha256(self._dir / ADAPTER_WEIGHTS)
        return result


def serve(stdin: BinaryIO, stdout: BinaryIO, spec_path: Path) -> int:
    def send(message: dict[str, object]) -> None:
        stdout.write(encode(message))
        stdout.flush()

    spec = json.loads(spec_path.read_text("utf-8"))
    run = Run(spec, spec_path.parent, send)

    def listen() -> None:
        try:
            message = read_frame_sync(stdin)
        except InvalidRequest, OSError:
            message = None
        # A closed pipe means the supervisor is gone: stop and keep a checkpoint.
        run.stop_reason = str(message.get("reason", "STOPPED")) if message else "SUPERVISOR_GONE"
        run.stop.set()

    threading.Thread(target=listen, daemon=True).start()
    try:
        send(run.run())
    except SuarError as error:
        send({"event": "failed", "message": error.message, **error.details})
        return 1
    except (RuntimeError, ValueError, OSError, KeyError, MemoryError) as error:
        send({"event": "failed", "message": f"training: {type(error).__name__}", "reason": "ERROR"})
        raise
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--spec", type=Path, required=True)
    options = parser.parse_args()
    # Keep the protocol pipe private: MLX-LM's progress display goes to stderr instead.
    protocol = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    # A private reader: the listener thread is still blocked in it when the interpreter shuts
    # down, and a thread blocked inside sys.stdin's own buffer aborts the shutdown.
    return serve(os.fdopen(os.dup(0), "rb"), protocol, options.spec)


if __name__ == "__main__":
    raise SystemExit(main())
