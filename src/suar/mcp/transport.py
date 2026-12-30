"""stdio transport: one confined child process, newline-delimited JSON-RPC, bounded both ways.

MCP defines stdio and Streamable HTTP. Only stdio exists here: a server is a local program the
owner configured, started for one exchange and stopped after it. There is no code path to a
remote server.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import signal
from pathlib import Path

from suar.adapters.process import _signal_group, _terminate
from suar.framing import loads_strict
from suar.mcp.errors import McpFailure, ProtocolViolation, ServerGone

STDERR_CAP = 64 * 1024
READ_SIZE = 65536
MAX_BLANK_LINES = 64


class StdioSession:
    """Owns the server's process group for the length of one exchange."""

    def __init__(self, process: asyncio.subprocess.Process, max_total_bytes: int) -> None:
        self._process = process
        self._group = process.pid
        self._max_total = max_total_bytes
        self._received = 0
        self._stderr = bytearray()
        self.stderr_bytes = 0
        self._drain = asyncio.create_task(self._drain_stderr())

    @classmethod
    async def start(
        cls,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        max_message_bytes: int,
        max_total_bytes: int,
    ) -> StdioSession:
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=max_message_bytes,
            )
        except OSError as error:
            raise McpFailure(
                f"the server could not be started: {error.strerror}", reason="MCP_START_FAILED"
            ) from error
        return cls(process, max_total_bytes)

    @property
    def stderr(self) -> bytes:
        return bytes(self._stderr)

    async def _drain_stderr(self) -> None:
        """Keep the first bytes, discard the rest, never let the child block on a full pipe."""
        stream = self._process.stderr
        assert stream is not None  # noqa: S101 - piped in start()
        while chunk := await stream.read(READ_SIZE):
            self.stderr_bytes += len(chunk)
            room = STDERR_CAP - len(self._stderr)
            if room > 0:
                self._stderr += chunk[:room]

    async def send(self, message: dict[str, object]) -> None:
        stream = self._process.stdin
        assert stream is not None  # noqa: S101 - piped in start()
        # json.dumps never emits a raw newline, so one message is one line.
        line = json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            stream.write(line.encode("utf-8", "replace"))
            await stream.drain()
        except (BrokenPipeError, ConnectionResetError) as error:
            raise ServerGone("the server closed its input", reason="MCP_SERVER_EXITED") from error

    async def receive(self) -> dict[str, object]:
        """The next message. The caller bounds the wait; this bounds the size."""
        stream = self._process.stdout
        assert stream is not None  # noqa: S101 - piped in start()
        for _ in range(MAX_BLANK_LINES):
            try:
                line = await stream.readline()
            except ValueError as error:
                raise ProtocolViolation(
                    "the server sent a message larger than the limit", reason="MCP_FLOOD"
                ) from error
            if not line.endswith(b"\n"):
                raise ServerGone(
                    "the server closed its output before answering", reason="MCP_SERVER_EXITED"
                )
            self._received += len(line)
            if self._received > self._max_total:
                raise ProtocolViolation(
                    "the server sent more output than one exchange may hold", reason="MCP_FLOOD"
                )
            if line.strip():
                return self._decode(line)
        raise ProtocolViolation("the server sent only blank lines", reason="MCP_PROTOCOL")

    @staticmethod
    def _decode(line: bytes) -> dict[str, object]:
        try:
            value = loads_strict(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError) as error:
            raise ProtocolViolation(
                "the server wrote something that is not a JSON-RPC message", reason="MCP_PROTOCOL"
            ) from error
        if not isinstance(value, dict) or value.get("jsonrpc") != "2.0":
            raise ProtocolViolation(
                "the server wrote something that is not a JSON-RPC message", reason="MCP_PROTOCOL"
            )
        return value

    def kill_now(self) -> None:
        """Last resort for a path that may not await."""
        _signal_group(self._group, signal.SIGKILL)
        self._drain.cancel()

    async def close(self, grace_s: float) -> None:
        """Close the input, wait, then terminate the whole group (the spec's shutdown order)."""
        stream = self._process.stdin
        try:
            if stream is not None and not stream.is_closing():
                stream.close()
            try:
                await asyncio.wait_for(self._process.wait(), grace_s)
            except TimeoutError:
                await _terminate(self._group, grace_s)
                await self._process.wait()
            if _signal_group(self._group, 0):
                # The server exited but left members of its group behind.
                await _terminate(self._group, grace_s)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(self._drain), 1.0)
        except BaseException:
            self.kill_now()
            raise
        finally:
            self._drain.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(self._drain, return_exceptions=True)
