"""A scripted stand-in for ``suar.adapt.trainer``: same protocol and files, no model.

Run as a real separate process by the adapt tests. ``--behaviour`` is a JSON object:
delay (seconds per iteration), crash_at, hang, fail, corrupt_checkpoint, ready (fields to
report), peak_memory_bytes.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import sys
import threading
import time
from pathlib import Path
from typing import Any

HEADER = struct.Struct(">I")


def send(message: dict[str, Any]) -> None:
    body = json.dumps(message).encode()
    sys.stdout.buffer.write(HEADER.pack(len(body)) + body)
    sys.stdout.buffer.flush()


def checkpoint(job: Path, iteration: int, *, corrupt: bool) -> None:
    data = f"weights-at-{iteration}".encode()
    (job / "checkpoint.safetensors").write_bytes(data)
    digest = "0" * 64 if corrupt else hashlib.sha256(data).hexdigest()
    (job / "checkpoint.json").write_text(json.dumps({"iteration": iteration, "sha256": digest}))
    send({"event": "checkpoint", "iteration": iteration, "sha256": digest})


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--behaviour", default="{}")
    options = parser.parse_args()
    behaviour = json.loads(options.behaviour)
    spec = json.loads(options.spec.read_text())
    job = options.spec.parent
    stop = threading.Event()
    reason = ["SUPERVISOR_GONE"]

    def listen() -> None:
        header = sys.stdin.buffer.read(HEADER.size)
        if len(header) == HEADER.size:
            message = json.loads(sys.stdin.buffer.read(HEADER.unpack(header)[0]))
            reason[0] = message.get("reason", "STOPPED")
        stop.set()

    threading.Thread(target=listen, daemon=True).start()
    if behaviour.get("fail"):
        send({"event": "failed", "message": behaviour["fail"], "reason": "ERROR"})
        return 1
    first = int(spec["start_iteration"])
    if first:
        state = json.loads((job / "checkpoint.json").read_text())
        data = (job / "checkpoint.safetensors").read_bytes()
        if state["iteration"] != first or state["sha256"] != hashlib.sha256(data).hexdigest():
            send({"event": "failed", "message": "the checkpoint is damaged", "reason": "X"})
            return 1
    examples = [line for line in (job / spec["train"]).read_text().splitlines() if line]
    (job / "pid").write_text(str(os.getpid()))
    send(
        {
            "event": "ready",
            "pid": os.getpid(),
            "mlx": "fake",
            "mlx_lm": "fake",
            "train_examples": len(examples),
            "skipped_long": 0,
            "longest_example_tokens": 100,
            "trainable_parameters": 1234,
            "resumed_from": first,
            **behaviour.get("ready", {}),
        }
    )
    iteration = first
    for iteration in range(first + 1, int(spec["iterations"]) + 1):
        time.sleep(float(behaviour.get("delay", 0)))
        while behaviour.get("hang"):
            time.sleep(1)
        if behaviour.get("crash_at") == iteration:
            os._exit(3)
        send(
            {
                "event": "progress",
                "iteration": iteration,
                "train_loss": round(2.0 / iteration, 4),
                "tokens_per_second": 100.0,
                "peak_memory_bytes": behaviour.get("peak_memory_bytes", 1000),
            }
        )
        if iteration % int(spec["save_every"]) == 0:
            checkpoint(job, iteration, corrupt=bool(behaviour.get("corrupt_checkpoint")))
        if stop.is_set():
            checkpoint(job, iteration, corrupt=bool(behaviour.get("corrupt_checkpoint")))
            send(
                {"event": "done", "status": "stopped", "reason": reason[0], "iteration": iteration}
            )
            return 0
    weights = f"adapter-{spec['seed']}-{spec['iterations']}-{len(examples)}".encode()
    if behaviour.get("symlink_weights"):
        os.symlink(behaviour["symlink_weights"], job / "adapters.safetensors")
    else:
        (job / "adapters.safetensors").write_bytes(weights)
    (job / "adapter_config.json").write_text(json.dumps({"fine_tune_type": "lora"}))
    send(
        {
            "event": "done",
            "status": "completed",
            "reason": "",
            "iteration": iteration,
            "weights_sha256": hashlib.sha256(weights).hexdigest(),
            "metrics": {
                "iterations": iteration,
                "final_train_loss": 0.5,
                "heldout_loss_before": 2.0,
                "heldout_loss_after": 1.0,
                "peak_memory_bytes": 1000,
                "train_seconds": 0.1,
            },
        }
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
