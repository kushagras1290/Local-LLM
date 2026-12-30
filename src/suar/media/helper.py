"""Runs the native media helper: confined, offline, bounded in time, output and memory.

The helper reads one staged copy of a file and writes JSON. Long results arrive as JSON lines
in a file inside the workspace, which is read while the helper runs so that work finished
before a timeout or a cancellation is kept.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal

from suar import features
from suar.adapters.process import ProcessReceipt, run_process
from suar.adapters.sandbox import SandboxPlan, wrap
from suar.config import Config
from suar.errors import ToolFailure
from suar.logs import log
from suar.paths import AppPaths

_logger = logging.getLogger("suar.media")
HELPER: Final = "media"
STDOUT_CAP: Final = 256 * 1024
MAX_LINE_BYTES: Final = 4 * 1024 * 1024
MAX_LINES_BYTES: Final = 96 * 1024 * 1024
POLL_SECONDS: Final = 0.2
LINES_FILE: Final = "lines.jsonl"
# Codes the helper may report. Anything else is treated as a helper fault.
KNOWN_FAILURES: Final = frozenset(
    "UNSUPPORTED_MEDIA PROTECTED_MEDIA CORRUPT_MEDIA NO_AUDIO NO_VIDEO NO_CAPTIONS"
    " CAPTIONS_UNREADABLE SPEECH_UNAVAILABLE SPEECH_LANGUAGE_UNSUPPORTED SPEECH_MODEL_MISSING"
    " SPEECH_FAILED OCR_FAILED UNSUPPORTED_IMAGE IMAGE_TOO_LARGE CORRUPT_DOCUMENT DOCUMENT_LOCKED"
    " DOCUMENT_RESTRICTED MEMORY_CEILING".split()
)
Lines = list[dict[str, object]]


@dataclass(frozen=True, slots=True)
class HelperRun:
    summary: dict[str, object]
    # None when the helper ran to its end; otherwise why it was stopped early.
    stopped: Literal["TIMEOUT", "CANCELLED"] | None
    duration_ms: int


class _Tail:
    """Reads whole lines appended to a file, never more than the byte budget."""

    def __init__(self, path: Path, sink: Callable[[Lines], None] | None) -> None:
        self._path = path
        self._sink = sink
        self._offset = 0
        self._rest = b""

    def _read(self) -> bytes:
        """The next chunk. The helper can write this folder, so the name is not trusted: a link
        is not followed and nothing but a plain file is read."""
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            descriptor = os.open(self._path, flags)
            with os.fdopen(descriptor, "rb") as stream:
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise ToolFailure(
                        "the media helper's output is not a file", reason="HELPER_FAILED"
                    )
                stream.seek(self._offset)
                return stream.read(min(MAX_LINE_BYTES, MAX_LINES_BYTES - self._offset))
        except FileNotFoundError:
            return b""
        except OSError as error:
            raise ToolFailure(
                "the media helper's output cannot be read", reason="HELPER_FAILED"
            ) from error

    def drain(self) -> bool:
        """Deliver one chunk of whole lines. False when there was nothing more to read."""
        if self._sink is None or self._offset >= MAX_LINES_BYTES:
            return False
        data = self._read()
        self._offset += len(data)
        *whole, self._rest = (self._rest + data).split(b"\n")
        if len(self._rest) > MAX_LINE_BYTES:
            raise ToolFailure("the media helper wrote an oversized line", reason="HELPER_FAILED")
        batch: Lines = []
        for raw in whole:
            try:
                value = json.loads(raw)
            except ValueError as error:
                raise ToolFailure(
                    "the media helper wrote bad JSON", reason="HELPER_FAILED"
                ) from error
            if isinstance(value, dict):
                batch.append(value)
        if batch:
            self._sink(batch)
        return bool(data)

    def finish(self) -> None:
        """Everything that is left, after the helper has exited."""
        while self.drain():
            pass
        if self._offset >= MAX_LINES_BYTES:
            raise ToolFailure("the media helper wrote too much", reason="HELPER_FAILED")

    async def follow(self) -> None:
        while True:
            self.drain()
            await asyncio.sleep(POLL_SECONDS)


def model_cache() -> Path:
    """Where macOS keeps Vision's compiled text model for this binary.

    The helper may write here and in its workspace, nowhere else. Without it every OCR call
    recompiles the model, which takes about a minute.
    """
    return Path.home() / "Library" / "Caches" / f"suar-{HELPER}"


def _environment(workspace: Path) -> dict[str, str]:
    """Nothing is inherited from the supervisor."""
    return {
        "PATH": "/usr/bin:/bin",
        "HOME": str(Path.home()),
        "TMPDIR": f"{workspace}/",
        "LANG": "en_US.UTF-8",
    }


def _failure(receipt: ProcessReceipt) -> ToolFailure:
    for raw in reversed(receipt.stderr.splitlines()):
        with contextlib.suppress(ValueError):
            value = json.loads(raw)
            if isinstance(value, dict) and value.get("error") in KNOWN_FAILURES:
                return ToolFailure(str(value.get("message", "")), reason=str(value["error"]))
    log(
        _logger,
        logging.WARNING,
        "media.helper_failed",
        exit_code=receipt.exit_code,
        signal=receipt.signal,
    )
    if receipt.signal is not None:
        return ToolFailure(
            "the media helper crashed on this file; it may be damaged", reason="HELPER_CRASHED"
        )
    return ToolFailure("the media helper failed", reason="HELPER_FAILED")


async def run_helper(
    command: str,
    target: Path,
    options: dict[str, str | int],
    *,
    workspace: Path,
    paths: AppPaths,
    config: Config,
    memory_mb: int,
    timeout_s: float,
    cancel: asyncio.Event,
    on_lines: Callable[[Lines], None] | None = None,
) -> HelperRun:
    """One helper process. Raises ``ToolFailure`` with the helper's reason when it refuses."""
    if timeout_s <= 0:
        raise ToolFailure("no time is left for this step", reason="BUDGET_EXHAUSTED")
    argv = [str(features.helper(HELPER)), command, str(target), "--max-memory-mb", str(memory_mb)]
    for name, value in options.items():
        argv += [f"--{name}", str(value)]
    lines = workspace / LINES_FILE
    if on_lines is not None:
        lines.unlink(missing_ok=True)
        argv += ["--out", str(lines)]
    plan = SandboxPlan(
        state_root=paths.root.resolve(),
        socket=paths.socket.parent.resolve() / paths.socket.name,
        scratch=workspace,
        confined=True,
        writable_roots=(str(model_cache()),),
        network=False,
        tool_caches=False,
    )
    tail = _Tail(lines, on_lines)
    follower = asyncio.create_task(tail.follow())
    try:
        receipt = await run_process(
            wrap(plan, argv),
            cwd=workspace,
            env=_environment(workspace),
            timeout_s=timeout_s,
            grace_s=config.execution.cancel_grace_seconds,
            output_cap=STDOUT_CAP,
            cancel=cancel,
        )
    finally:
        follower.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await follower
    tail.finish()
    if receipt.cancelled or receipt.timed_out:
        return HelperRun({}, "CANCELLED" if receipt.cancelled else "TIMEOUT", receipt.duration_ms)
    if receipt.exit_code != 0:
        raise _failure(receipt)
    try:
        summary = json.loads(receipt.stdout)
    except ValueError as error:
        raise ToolFailure("the media helper wrote bad JSON", reason="HELPER_FAILED") from error
    if not isinstance(summary, dict) or receipt.stdout_bytes > STDOUT_CAP:
        raise ToolFailure("the media helper wrote bad JSON", reason="HELPER_FAILED")
    return HelperRun(summary, None, receipt.duration_ms)


def workspace_for(paths: AppPaths, token: str) -> Path:
    """A private folder for one action. ``sweep`` removes any a crash left behind."""
    path = paths.staging / f"media-{token}"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path.resolve()


def sweep(paths: AppPaths) -> int:
    """Delete staged copies and partial output left by a supervisor that died mid-action."""
    import shutil

    removed = 0
    if paths.staging.is_dir():
        for entry in os.scandir(paths.staging):
            if entry.name.startswith("media-") and entry.is_dir(follow_symlinks=False):
                shutil.rmtree(entry.path, ignore_errors=True)
                removed += 1
    return removed
