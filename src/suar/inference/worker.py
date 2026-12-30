"""Isolated MLX inference process (B08).

Started on demand by ``suar.inference.client`` under a Seatbelt profile that denies all network
access and hides SUAR's state. It holds no credentials, grants or tools: text in, text out.
"""

from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import queue
import re
import sys
import threading
import time
from importlib import metadata, resources
from pathlib import Path
from typing import Any, BinaryIO

from suar.errors import InvalidRequest, ServiceUnavailable, SuarError
from suar.framing import encode, read_frame_sync

TOOL_CALL_PREFIX = '<tool_call>\n{"name": "'
CONTROL = re.compile(r"<(?=\||/?(?:tool_call|tool_response|tools|think)>)")
CACHE_LIMIT_BYTES = 512 * 1024 * 1024
ADAPTER_WEIGHTS = "adapters.safetensors"


def neutralize(text: str) -> str:
    """Stop content from forging chat-template control tokens such as <|im_end|>."""
    return CONTROL.sub("<\u200b", text)


def verify_files(directory: Path) -> dict[str, str]:
    """Compare every model file with the inventory pinned in this release."""
    text = (resources.files("suar.inference") / "model-inventory.json").read_text("utf-8")
    inventory = json.loads(text)
    digests: dict[str, str] = {}
    for name, expected in inventory["files"].items():
        path = directory / name
        if not path.is_file():
            raise ServiceUnavailable(f"model file is missing: {name}", reason="MODEL_MISSING")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != expected["sha256"]:
            raise ServiceUnavailable(f"model file is corrupt: {name}", reason="MODEL_MISMATCH")
        digests[name] = digest
    return digests


def verify_adapter(directory: Path, expected: str) -> str:
    """The approved LoRA weights, byte for byte, or no load at all (B36)."""
    try:
        with (directory / ADAPTER_WEIGHTS).open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
    except OSError as error:
        raise ServiceUnavailable("adapter weights are missing", reason="ADAPTER_MISSING") from error
    if digest != expected:
        raise ServiceUnavailable("adapter weights are corrupt", reason="ADAPTER_MISMATCH")
    return digest


def prompt_ids(tokenizer: Any, request: dict[str, Any]) -> list[int]:
    """The exact tokens a request becomes. Adapter training builds its examples with this."""
    messages = [{**m, "content": neutralize(str(m["content"]))} for m in request["messages"]]
    text = tokenizer.apply_chat_template(
        messages,
        tools=request.get("tools") or None,
        add_generation_prompt=True,
        tokenize=False,
        enable_thinking=bool(request["thinking"]),
    )
    return list(tokenizer.encode(text, add_special_tokens=False))


class Engine:
    def __init__(
        self, directory: Path, context_limit: int, adapter: tuple[Path, str] | None = None
    ) -> None:
        started = time.monotonic()
        digests = verify_files(directory)
        adapter_digest = verify_adapter(*adapter) if adapter else None
        verified = time.monotonic()
        import mlx.core as mx
        from mlx_lm import load

        mx.set_cache_limit(CACHE_LIMIT_BYTES)
        self._mx: Any = mx
        self._model: Any
        self._tokenizer: Any
        self._model, self._tokenizer = load(
            str(directory),
            adapter_path=str(adapter[0]) if adapter else None,
            trust_remote_code=False,
        )[:2]
        self._context = context_limit
        self._think_end = self._single("</think>")
        self._call_end = self._single("</tool_call>")
        self.info: dict[str, object] = {
            "pid": os.getpid(),
            "context_limit": context_limit,
            "model_sha256": digests["model.safetensors"],
            "tokenizer_sha256": digests["tokenizer.json"],
            "adapter_sha256": adapter_digest,
            "mlx": metadata.version("mlx"),
            "mlx_lm": metadata.version("mlx-lm"),
            "verify_ms": int((verified - started) * 1000),
            "load_ms": int((time.monotonic() - started) * 1000),
        }

    def _single(self, text: str) -> int:
        ids = self._tokenizer.encode(text, add_special_tokens=False)
        if len(ids) != 1:
            raise ServiceUnavailable(f"tokenizer has no single token for {text}")
        return int(ids[0])

    def prompt_ids(self, request: dict[str, Any]) -> list[int]:
        return prompt_ids(self._tokenizer, request)

    def generate(self, request: dict[str, Any], cancelled: threading.Event) -> dict[str, object]:
        from mlx_lm import stream_generate
        from mlx_lm.models.cache import make_prompt_cache, trim_prompt_cache
        from mlx_lm.sample_utils import make_sampler

        started = time.monotonic()
        max_tokens, think_limit = int(request["max_tokens"]), int(request["think_tokens"])
        ids = self.prompt_ids(request)
        prompt_tokens = len(ids)
        if prompt_tokens + max_tokens > self._context:
            raise InvalidRequest(
                "prompt does not fit the working context",
                reason="CONTEXT_OVERFLOW",
                prompt_tokens=prompt_tokens,
            )
        self._mx.random.seed(int(request.get("seed", 0)))
        self._mx.reset_peak_memory()
        cache = make_prompt_cache(self._model)
        generated = 0
        first_token_ms: int | None = None
        decode_tps = 0.0

        def run(prompt: list[int], limit: int, sampler: Any, stop: int | None) -> tuple[str, str]:
            nonlocal generated, first_token_ms, decode_tps
            text, reason = "", "length"
            for item in stream_generate(
                self._model,
                self._tokenizer,
                prompt,
                max_tokens=limit,
                sampler=sampler,
                prompt_cache=cache,
            ):
                if first_token_ms is None:
                    first_token_ms = int((time.monotonic() - started) * 1000)
                ids.append(int(item.token))
                generated += 1
                text += item.text
                decode_tps = float(item.generation_tps)
                if cancelled.is_set():
                    return text, "cancelled"
                if stop is not None and int(item.token) == stop:
                    return text, "stop"
                if item.finish_reason == "stop":
                    return text, "eos"
            return text, reason

        greedy = make_sampler(temp=0.0)
        pending = list(ids)
        reasoning_tokens = 0
        thought = ""
        if request["thinking"]:
            # The model card warns against greedy decoding while reasoning.
            sampler = make_sampler(temp=0.6, top_p=0.95, top_k=20)
            thought, reason = run(
                pending, min(think_limit, max_tokens - 1), sampler, self._think_end
            )
            reasoning_tokens = generated
            if reason == "cancelled":
                return self._cancelled(generated)
            if reason == "eos":
                ids.pop()
            if reason != "stop":
                ids.append(self._think_end)
            ids += self._tokenizer.encode("\n\n", add_special_tokens=False)
        prefix = TOOL_CALL_PREFIX if request["force_tool"] else ""
        if prefix:
            ids += self._tokenizer.encode(prefix, add_special_tokens=False)
        if request["thinking"] or prefix:
            # Feed exactly what the cache has not consumed yet.
            consumed = int(cache[0].offset)
            shared = min(consumed, len(ids) - 1)
            if reasoning_tokens and consumed > prompt_tokens + reasoning_tokens - 1:
                shared = min(shared, prompt_tokens + reasoning_tokens - 1)
            if consumed > shared:
                trim_prompt_cache(cache, consumed - shared)
            pending = ids[shared:]
        text, reason = run(
            pending, max(1, max_tokens - generated), greedy, self._call_end if prefix else None
        )
        if reason == "cancelled":
            return self._cancelled(generated)
        peak = int(self._mx.get_peak_memory())
        cache.clear()
        gc.collect()
        return {
            "status": "ok",
            "text": prefix + text,
            "thought": thought.replace("<think>", "").replace("</think>", "").strip(),
            "finish_reason": reason,
            "prompt_tokens": prompt_tokens,
            "generated_tokens": generated,
            "reasoning_tokens": reasoning_tokens,
            "first_token_ms": first_token_ms,
            "total_ms": int((time.monotonic() - started) * 1000),
            "decode_tps": round(decode_tps, 1),
            "peak_memory_bytes": peak,
        }

    @staticmethod
    def _cancelled(generated: int) -> dict[str, object]:
        return {"status": "cancelled", "generated_tokens": generated}


def _error(error: SuarError) -> dict[str, object]:
    return {"status": "error", "code": error.code, "message": error.message, **error.details}


def serve(
    stdin: BinaryIO,
    stdout: BinaryIO,
    directory: Path,
    context_limit: int,
    adapter: tuple[Path, str] | None = None,
) -> int:
    def send(message: dict[str, object]) -> None:
        stdout.write(encode(message))
        stdout.flush()

    try:
        engine = Engine(directory, context_limit, adapter)
    except SuarError as error:
        send({"event": "failed", **_error(error)})
        return 1
    except Exception as error:
        send({"event": "failed", "status": "error", "message": f"load: {type(error).__name__}"})
        raise
    send({"event": "ready", **engine.info})
    requests: queue.Queue[dict[str, Any] | None] = queue.Queue()
    cancelled = threading.Event()

    def listen() -> None:
        while (message := read_frame_sync(stdin)) is not None:
            if message.get("op") == "cancel":
                cancelled.set()
            else:
                requests.put(message)
        # The supervisor is gone: abandon work and exit.
        cancelled.set()
        requests.put(None)

    threading.Thread(target=listen, daemon=True).start()
    while (request := requests.get()) is not None:
        cancelled.clear()
        try:
            if request["op"] == "count":
                reply: dict[str, object] = {
                    "status": "ok",
                    "prompt_tokens": len(engine.prompt_ids(request)),
                }
            else:
                reply = engine.generate(request, cancelled)
        except SuarError as error:
            reply = _error(error)
        send({"event": "result", "id": request["id"], **reply})
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--directory", type=Path, required=True)
    parser.add_argument("--context", type=int, required=True)
    parser.add_argument("--adapter", type=Path)
    parser.add_argument("--adapter-sha256", default="")
    options = parser.parse_args()
    adapter = (options.adapter, options.adapter_sha256) if options.adapter else None
    # Keep the protocol pipe private: stray library prints go to stderr instead.
    protocol = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    return serve(sys.stdin.buffer, protocol, options.directory, options.context, adapter)


if __name__ == "__main__":
    raise SystemExit(main())
