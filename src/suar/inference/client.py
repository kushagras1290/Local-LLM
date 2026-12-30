"""Supervisor-side handle for the single reasoning worker: load on demand, unload when idle."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from suar.config import Config
from suar.errors import InvalidRequest, ServiceUnavailable
from suar.framing import encode, read_frame
from suar.logs import log
from suar.paths import AppPaths

LOAD_TIMEOUT_SECONDS = 90.0
CANCEL_TIMEOUT_SECONDS = 10.0
STOP_TIMEOUT_SECONDS = 3.0
# From <unistd.h>; Python does not expose the name.
CS_DARWIN_USER_CACHE_DIR = 65538
_PROFILE = """(version 1)
(allow default)
(deny network*)
(deny process-exec*)
(allow process-exec* (literal (param "PYTHON")) (literal (param "PYTHON_REAL")))
(deny file-write*)
(allow file-write* (literal "/dev/null") (subpath (param "SCRATCH")) (subpath (param "GPU")))
(deny file-read* (subpath (param "STATE")))
(allow file-read* (subpath (param "SCRATCH")) (subpath (param "ADAPTER")))"""
_logger = logging.getLogger("suar.inference")


@dataclass(frozen=True, slots=True)
class Generation:
    text: str
    prompt_tokens: int
    generated_tokens: int
    metrics: dict[str, object]
    # Reasoning before the answer. It may repeat file or page content, so it stays out of metrics.
    thought: str = ""


@dataclass(frozen=True, slots=True)
class Adapter:
    """LoRA weights the owner activated; the worker refuses any other bytes (B36)."""

    directory: Path
    weights_sha256: str


def _base_only() -> Adapter | None:
    return None


class Cancelled(Exception):
    """Generation stopped because the task was cancelled; its output is discarded."""


class InferenceClient(Protocol):
    @property
    def loaded(self) -> bool: ...

    async def generate(
        self,
        messages: list[dict[str, str]],
        *,
        tools: list[dict[str, object]],
        thinking: bool,
        max_tokens: int,
        think_tokens: int,
        cancel: asyncio.Event,
        force_tool: bool = True,
        seed: int = 0,
    ) -> Generation: ...

    async def warm(self) -> None: ...

    async def unload(self) -> None: ...


class MlxClient:
    def __init__(self, config: Config, paths: AppPaths) -> None:
        self._config = config
        self._paths = paths
        self._lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        self._scratch = paths.staging.resolve() / "inference"
        self.info: dict[str, object] = {}
        self.last_used = time.monotonic()
        # Read at every load. The adapt feature points it at the active, verified adapter.
        self.adapter: Callable[[], Adapter | None] = _base_only
        # Why the model may not load right now (training owns the GPU), or None.
        self.reserved: str | None = None

    @property
    def loaded(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def busy(self) -> bool:
        return self._lock.locked()

    def _command(self, scratch: Path) -> list[str]:
        directory = self._config.model_directory()
        if not directory.is_dir():
            raise ServiceUnavailable(
                "the local model is not installed; run scripts/fetch_model.sh",
                reason="MODEL_MISSING",
            )
        scratch.mkdir(mode=0o700, exist_ok=True)
        adapter = self.adapter()
        python = Path(sys.executable)
        parameters = {
            "PYTHON": python,
            "PYTHON_REAL": python.resolve(),
            "SCRATCH": scratch,
            # Metal compiles and caches shaders in the per-user Darwin cache directory.
            "GPU": Path(os.confstr(CS_DARWIN_USER_CACHE_DIR) or "/private/var/empty").resolve(),
            "STATE": self._paths.root.resolve(),
            "ADAPTER": adapter.directory.resolve() if adapter else scratch,
        }
        command = ["/usr/bin/sandbox-exec"]
        for name, value in parameters.items():
            command += ["-D", f"{name}={value}"]
        command += ["-p", _PROFILE, str(python), "-I", "-m", "suar.inference.worker"]
        command += ["--directory", str(directory.resolve())]
        command += ["--context", str(self._config.model.working_context_tokens)]
        if adapter is not None:
            command += ["--adapter", str(adapter.directory.resolve())]
            command += ["--adapter-sha256", adapter.weights_sha256]
        return command

    async def _start(self) -> asyncio.subprocess.Process:
        if self.reserved is not None:
            raise ServiceUnavailable(
                f"the model is reserved: {self.reserved}", reason="MODEL_RESERVED"
            )
        scratch = self._scratch
        command = self._command(scratch)
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
            limit=2 * 1024 * 1024,
            # Python fails to start a module from a folder its sandbox cannot read.
            cwd=scratch,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": str(scratch),
                "TMPDIR": f"{scratch}/",
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "TOKENIZERS_PARALLELISM": "false",
            },
        )
        self._process = process
        try:
            assert process.stdout is not None  # noqa: S101 - piped above
            hello = await asyncio.wait_for(read_frame(process.stdout), LOAD_TIMEOUT_SECONDS)
            if hello is None or hello.get("event") != "ready":
                detail = str((hello or {}).get("message", "the worker exited while loading"))
                raise ServiceUnavailable(f"model unavailable: {detail}")
        except BaseException as error:
            await self._kill()
            if isinstance(error, TimeoutError):
                raise ServiceUnavailable("model load timed out") from error
            raise
        self.info = hello
        log(_logger, logging.INFO, "inference.loaded", load_ms=hello.get("load_ms"))
        return process

    async def _kill(self) -> None:
        process, self._process = self._process, None
        if process is None:
            return
        if process.stdin is not None:
            process.stdin.close()
        if process.returncode is None:
            try:
                await asyncio.wait_for(process.wait(), STOP_TIMEOUT_SECONDS)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                await process.wait()

    async def _call(self, request: dict[str, object], cancel: asyncio.Event) -> dict[str, Any]:
        process = self._process if self.loaded else await self._start()
        assert process is not None and process.stdin and process.stdout  # noqa: S101
        request = {**request, "id": uuid.uuid4().hex}
        reply = asyncio.create_task(read_frame(process.stdout))
        stopper = asyncio.create_task(cancel.wait())
        try:
            process.stdin.write(encode(request))
            await process.stdin.drain()
            await asyncio.wait({reply, stopper}, return_when=asyncio.FIRST_COMPLETED)
            if not reply.done():
                process.stdin.write(encode({"op": "cancel"}))
                await process.stdin.drain()
            result = await asyncio.wait_for(
                reply, None if not cancel.is_set() else CANCEL_TIMEOUT_SECONDS
            )
        except (TimeoutError, OSError, InvalidRequest) as error:
            await self._kill()
            if cancel.is_set():
                raise Cancelled from error
            raise ServiceUnavailable("the inference worker failed") from error
        except BaseException:
            await self._kill()
            raise
        finally:
            stopper.cancel()
            reply.cancel()
            self.last_used = time.monotonic()
        if result is None or result.get("id") != request["id"]:
            await self._kill()
            raise ServiceUnavailable("the inference worker exited")
        if cancel.is_set() or result["status"] == "cancelled":
            raise Cancelled
        if result["status"] == "error":
            if result.get("reason") == "CONTEXT_OVERFLOW":
                raise InvalidRequest(str(result["message"]), reason="CONTEXT_OVERFLOW")
            raise ServiceUnavailable(str(result["message"]))
        return result

    async def generate(
        self,
        messages: list[dict[str, str]],
        *,
        tools: list[dict[str, object]],
        thinking: bool,
        max_tokens: int,
        think_tokens: int,
        cancel: asyncio.Event,
        force_tool: bool = True,
        seed: int = 0,
    ) -> Generation:
        async with self._lock:
            if cancel.is_set():
                raise Cancelled
            result = await self._call(
                {
                    "op": "generate",
                    "messages": messages,
                    "tools": tools,
                    "thinking": thinking,
                    "max_tokens": max_tokens,
                    "think_tokens": think_tokens,
                    "force_tool": force_tool,
                    "seed": seed,
                },
                cancel,
            )
        skip = {"event", "id", "status", "text", "thought"}
        return Generation(
            text=str(result["text"]),
            thought=str(result.get("thought", "")),
            prompt_tokens=int(result["prompt_tokens"]),
            generated_tokens=int(result["generated_tokens"]),
            metrics={key: value for key, value in result.items() if key not in skip},
        )

    async def warm(self) -> None:
        async with self._lock:
            if not self.loaded:
                await self._start()
            self.last_used = time.monotonic()

    async def unload(self) -> None:
        async with self._lock:
            if self.loaded:
                await self._kill()
                log(_logger, logging.INFO, "inference.unloaded")

    async def unload_if_idle(self) -> None:
        idle = time.monotonic() - self.last_used
        if self.loaded and not self.busy and idle >= self._config.model.idle_unload_seconds:
            await self.unload()
