"""Owned process groups with bounded output, timeout and cancellation (B14)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import secrets
import signal
import time
from dataclasses import dataclass
from pathlib import Path

HEAD_BYTES = 4096
TAIL_BYTES = 8192
READ_SIZE = 65536
PIPE_DRAIN_SECONDS = 1.0
PS_TIMEOUT_SECONDS = 5.0
RUN_TAG = "SUAR_RUN"


@dataclass(frozen=True, slots=True)
class ProcessReceipt:
    exit_code: int | None
    signal: int | None
    timed_out: bool
    cancelled: bool
    duration_ms: int
    stdout: bytes
    stderr: bytes
    stdout_bytes: int
    stderr_bytes: int
    unresolved_pids: tuple[int, ...]


class _Capture:
    """Keeps the first ``cap`` bytes but always drains the pipe, so the child never blocks."""

    def __init__(self, cap: int) -> None:
        self._cap = cap
        self.kept = bytearray()
        self.total = 0

    async def drain(self, stream: asyncio.StreamReader) -> None:
        while chunk := await stream.read(READ_SIZE):
            self.total += len(chunk)
            room = self._cap - len(self.kept)
            if room > 0:
                self.kept += chunk[:room]


async def _process_table() -> dict[int, tuple[int, str]]:
    """pid -> (ppid, start time). Start time distinguishes a recycled pid."""
    process = await asyncio.create_subprocess_exec(
        "/bin/ps",
        "-axo",
        "pid=,ppid=,lstart=",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"LC_ALL": "C"},
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), PS_TIMEOUT_SECONDS)
    except TimeoutError:
        process.kill()
        await process.wait()
        return {}
    table: dict[int, tuple[int, str]] = {}
    for line in output.decode("ascii", "replace").splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3:
            table[int(parts[0])] = (int(parts[1]), parts[2].strip())
    return table


async def _tagged(marker: str) -> dict[int, str]:
    """pid -> start time of processes still carrying this run's tag, wherever they moved to.

    macOS hides the environment of its own system binaries, and a program may clear its own.
    """
    process = await asyncio.create_subprocess_exec(
        "/bin/ps",
        "-axwwE",
        "-o",
        "pid=,command=",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={"LC_ALL": "C"},
    )
    try:
        output, _ = await asyncio.wait_for(process.communicate(), PS_TIMEOUT_SECONDS)
    except TimeoutError:
        process.kill()
        await process.wait()
        return {}
    wanted = f"{RUN_TAG}={marker}".encode()
    pids = [int(line.split()[0]) for line in output.splitlines() if wanted in line.split()]
    if not pids:
        return {}
    table = await _process_table()
    return {pid: table[pid][1] for pid in pids if pid in table}


def _descendants(table: dict[int, tuple[int, str]], root: int) -> dict[int, str]:
    children: dict[int, list[int]] = {}
    for pid, (parent, _) in table.items():
        children.setdefault(parent, []).append(pid)
    found: dict[int, str] = {}
    queue = [root]
    while queue:
        for child in children.get(queue.pop(), []):
            if child not in found:
                found[child] = table[child][1]
                queue.append(child)
    return found


def _signal_group(group: int, number: int) -> bool:
    """Signal a group we created. False when no member is left (or signalable)."""
    try:
        os.killpg(group, number)
    except ProcessLookupError, PermissionError:
        return False
    return True


async def _terminate(group: int, grace: float) -> None:
    if not _signal_group(group, signal.SIGTERM):
        return
    deadline = time.monotonic() + grace
    while time.monotonic() < deadline:
        await asyncio.sleep(0.05)
        if not _signal_group(group, 0):
            return
    _signal_group(group, signal.SIGKILL)


async def run_process(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    timeout_s: float,
    grace_s: float,
    output_cap: int,
    cancel: asyncio.Event,
) -> ProcessReceipt:
    started = time.monotonic()
    marker = secrets.token_hex(16)
    process = await asyncio.create_subprocess_exec(
        *argv,
        cwd=cwd,
        env={**env, RUN_TAG: marker},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    assert process.stdout is not None and process.stderr is not None  # noqa: S101 - both piped
    group = process.pid
    out, err = _Capture(output_cap), _Capture(output_cap)
    readers = [
        asyncio.create_task(out.drain(process.stdout)),
        asyncio.create_task(err.drain(process.stderr)),
    ]
    waiter = asyncio.create_task(process.wait())
    canceller = asyncio.create_task(cancel.wait())
    descendants: dict[int, str] = {}
    timed_out = cancelled = False
    try:
        done, _ = await asyncio.wait(
            {waiter, canceller}, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED
        )
        if waiter not in done:
            cancelled = canceller in done
            timed_out = not cancelled
            descendants = _descendants(await _process_table(), group)
            await _terminate(group, grace_s)
            await waiter
        elif _signal_group(group, 0):
            # The leader exited but left members of its group behind.
            await _terminate(group, grace_s)
        _, unfinished = await asyncio.wait(readers, timeout=PIPE_DRAIN_SECONDS)
        if unfinished and not descendants:
            # Something outside the group still holds our pipes; it cannot be identified by ppid.
            descendants = {-1: ""}
    except BaseException:
        _signal_group(group, signal.SIGKILL)
        raise
    finally:
        for pending in (*readers, canceller, waiter):
            pending.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.gather(*readers, canceller, waiter, return_exceptions=True)
    descendants |= await _tagged(marker)
    unresolved: tuple[int, ...] = ()
    if descendants:
        table = await _process_table()
        unresolved = tuple(
            pid
            for pid, start in descendants.items()
            if pid == -1 or (pid in table and table[pid][1] == start)
        )
    code = process.returncode
    return ProcessReceipt(
        exit_code=code if code is not None and code >= 0 else None,
        signal=-code if code is not None and code < 0 else None,
        timed_out=timed_out,
        cancelled=cancelled,
        duration_ms=int((time.monotonic() - started) * 1000),
        stdout=bytes(out.kept),
        stderr=bytes(err.kept),
        stdout_bytes=out.total,
        stderr_bytes=err.total,
        unresolved_pids=unresolved,
    )


def preview(data: bytes, total: int) -> str:
    """Head and tail of a stream, noting exactly how much is missing."""
    if len(data) <= HEAD_BYTES + TAIL_BYTES and total == len(data):
        return data.decode("utf-8", "replace")
    head = data[:HEAD_BYTES].decode("utf-8", "replace")
    tail = data[HEAD_BYTES:][-TAIL_BYTES:].decode("utf-8", "replace")
    omitted = total - min(len(data), HEAD_BYTES) - len(data[HEAD_BYTES:][-TAIL_BYTES:])
    return f"{head}\n[... {omitted} bytes omitted ...]\n{tail}"
