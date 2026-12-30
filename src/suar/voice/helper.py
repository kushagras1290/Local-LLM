"""The voice helper as a child process: line-delimited JSON both ways (C06).

The helper is the only thing that can hold the microphone, so "the process has exited" is the
one fact this module must get right. ``close`` returns only after the kernel has reaped it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path

from suar.voice.errors import HelperProtocolError, VoiceError

MAX_LINE_BYTES = 32 * 1024
MAX_TEXT_CHARS = 8000
KILL_WAIT_SECONDS = 5.0
SEND_SECONDS = 2.0
EVENTS = frozenset(
    {
        "ready", "speech_started", "speech_ended", "partial", "utterance", "speak_started",
        "speak_finished", "barge_in", "input_ended", "device_restarted", "error", "ended",
    }
)  # fmt: skip
# The helper gets no SUAR state and no credentials: only what macOS frameworks need to run.
PASSED_ENVIRONMENT = ("HOME", "USER", "LOGNAME", "TMPDIR", "LANG", "__CF_USER_TEXT_ENCODING")

Event = dict[str, object]


def parse(line: bytes) -> Event:
    """One protocol event. Anything else means the helper cannot be trusted with a session."""
    try:
        event = json.loads(line)
    except (ValueError, UnicodeDecodeError) as error:
        raise HelperProtocolError("the voice helper wrote a line that is not JSON") from error
    if not isinstance(event, dict) or event.get("event") not in EVENTS:
        raise HelperProtocolError("the voice helper wrote an unknown event")
    text = event.get("text")
    if text is not None and (not isinstance(text, str) or len(text) > MAX_TEXT_CHARS):
        raise HelperProtocolError("the voice helper wrote an oversized transcript")
    return event


class HelperProcess:
    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process

    @classmethod
    async def spawn(cls, argv: list[str]) -> HelperProcess:
        environment = {k: os.environ[k] for k in PASSED_ENVIRONMENT if k in os.environ}
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=environment,
                cwd=Path(argv[0]).parent,
                limit=MAX_LINE_BYTES,
                start_new_session=True,
            )
        except OSError as error:
            raise VoiceError(f"the voice helper could not be started: {error.strerror}") from error
        return cls(process)

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def exit_code(self) -> int | None:
        return self._process.returncode

    async def events(self) -> AsyncIterator[Event]:
        """Events until the helper closes its output. An over-long line ends the stream."""
        assert self._process.stdout is not None  # noqa: S101 - piped in spawn
        while True:
            try:
                line = await self._process.stdout.readline()
            except ValueError as error:
                raise HelperProtocolError("the voice helper wrote an oversized line") from error
            if not line:
                return
            yield parse(line)

    async def send(self, command: dict[str, object]) -> bool:
        """False when the helper is no longer reading; its exit is noticed by the reader."""
        assert self._process.stdin is not None  # noqa: S101 - piped in spawn
        if self._process.returncode is not None:
            return False
        try:
            self._process.stdin.write(json.dumps(command).encode() + b"\n")
            await asyncio.wait_for(self._process.stdin.drain(), SEND_SECONDS)
        except OSError, TimeoutError:
            # A helper that stopped reading is handled by the timeouts, never waited on.
            return False
        return True

    def kill(self) -> None:
        with contextlib.suppress(ProcessLookupError):
            self._process.kill()

    async def close(self, grace_seconds: float) -> bool:
        """Ask the helper to stop, then make it. True once the process is confirmed gone."""
        if self._process.returncode is None:
            await self.send({"cmd": "stop"})
            assert self._process.stdin is not None  # noqa: S101 - piped in spawn
            with contextlib.suppress(OSError):
                self._process.stdin.close()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(self._process.wait()), grace_seconds)
        if self._process.returncode is None:
            self.kill()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(self._process.wait()), KILL_WAIT_SECONDS)
        return self._process.returncode is not None
