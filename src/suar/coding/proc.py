"""Short helper processes (git, CLI probes): fixed arguments, a timeout, bounded output."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import IO

DEFAULT_CAP = 32 * 1024 * 1024
KILL_WAIT_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class Completed:
    code: int | None
    stdout: bytes
    stderr: bytes
    timed_out: bool = False
    # More output than the cap was produced; ``stdout`` holds only the first part.
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return self.code == 0 and not self.timed_out and not self.truncated

    def text(self) -> str:
        return self.stdout.decode("utf-8", "replace")

    def error(self) -> str:
        if self.timed_out:
            return "timed out"
        if self.truncated:
            return "produced too much output"
        tail = self.stderr.decode("utf-8", "replace").strip().splitlines()
        return tail[-1][:300] if tail else f"exit {self.code}"


def _read(stream: IO[bytes], cap: int) -> tuple[bytes, bool]:
    stream.seek(0)
    data = stream.read(cap + 1)
    return data[:cap], len(data) > cap


def run_bounded(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_s: float,
    cap: int = DEFAULT_CAP,
    stdin: bytes = b"",
) -> Completed:
    """Run to completion in its own process group. Output goes to unnamed temporary files, so a
    runaway child fills neither a pipe nor this process's memory."""
    with (
        tempfile.TemporaryFile() as out,
        tempfile.TemporaryFile() as err,
        tempfile.TemporaryFile() as source,
    ):
        source.write(stdin)
        source.seek(0)
        process = subprocess.Popen(  # noqa: S603 - a fixed argument list, never a shell string
            argv, cwd=cwd, env=env, stdin=source, stdout=out, stderr=err, start_new_session=True
        )
        timed_out = False
        try:
            process.wait(timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            # The leader may be gone while a child it started still holds the group.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(KILL_WAIT_SECONDS)
        stdout, long_out = _read(out, cap)
        stderr, _ = _read(err, min(cap, 64 * 1024))
    code = process.returncode
    return Completed(
        code if code is not None and code >= 0 else None, stdout, stderr, timed_out, long_out
    )
