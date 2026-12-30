"""Optional local sentence vectors (B28, P5-02). Off unless ``features.memory.embeddings``.

The vectors come from the NaturalLanguage model that ships with macOS, through a small native
helper: nothing is downloaded, and it is not a second reasoning model. The helper reads record
text, which is untrusted, so it runs confined like any other child process: no network, no
writes outside a scratch directory that is removed afterwards.
"""

from __future__ import annotations

import array
import asyncio
import json
import math
import shutil
import uuid
from typing import Final, Protocol

from suar import features
from suar.adapters.process import run_process
from suar.adapters.sandbox import SandboxPlan, wrap
from suar.adapters.shell import minimal_environment
from suar.config import Config
from suar.errors import ToolFailure
from suar.paths import AppPaths, write_private

HELPER: Final = "memory"
MAX_BATCH: Final = 256
TIMEOUT_SECONDS: Final = 30.0
# One 512-number vector prints as about 11 KB of JSON.
BYTES_PER_VECTOR: Final = 24_000
MAX_TEXT_CHARS: Final = 2000

Vector = array.array[float]


class Embedder(Protocol):
    async def embed(
        self, texts: list[str], cancel: asyncio.Event
    ) -> tuple[str, list[Vector | None]]:
        """The model's name and one unit-length vector per text, None where it has none."""


def unit(values: list[float]) -> Vector | None:
    length = math.sqrt(math.sumprod(values, values))
    if not length or not math.isfinite(length):
        return None
    return array.array("f", [value / length for value in values])


def pack(vector: Vector) -> bytes:
    return vector.tobytes()


def unpack(data: bytes) -> Vector:
    vector = array.array("f")
    vector.frombytes(data)
    return vector


def similarity(left: Vector, right: Vector) -> float:
    """Cosine similarity of two unit vectors of the same model."""
    return math.sumprod(left, right) if len(left) == len(right) else 0.0


class HelperEmbedder:
    def __init__(self, config: Config, paths: AppPaths) -> None:
        self._config = config
        self._paths = paths

    def available(self) -> bool:
        try:
            features.helper(HELPER)
        except ToolFailure:
            return False
        return True

    async def embed(
        self, texts: list[str], cancel: asyncio.Event
    ) -> tuple[str, list[Vector | None]]:
        if len(texts) > MAX_BATCH:
            raise ToolFailure("too many texts for one embedding call", reason="EMBED_BATCH")
        helper = features.helper(HELPER)
        scratch = self._paths.staging / f"memory-embed-{uuid.uuid4().hex}"
        scratch.mkdir(mode=0o700, parents=True)
        scratch = scratch.resolve()
        try:
            source = scratch / "texts.json"
            write_private(source, json.dumps([text[:MAX_TEXT_CHARS] for text in texts]).encode())
            plan = SandboxPlan(
                state_root=self._paths.root.resolve(),
                socket=self._paths.socket.parent.resolve() / self._paths.socket.name,
                scratch=scratch,
                confined=True,
            )
            receipt = await run_process(
                wrap(plan, [str(helper), "embed", str(source)]),
                cwd=scratch,
                env=minimal_environment(scratch),
                timeout_s=TIMEOUT_SECONDS,
                grace_s=self._config.execution.cancel_grace_seconds,
                output_cap=BYTES_PER_VECTOR * len(texts) + 4096,
                cancel=cancel,
            )
        finally:
            shutil.rmtree(scratch, ignore_errors=True)
        if receipt.exit_code != 0 or receipt.stdout_bytes != len(receipt.stdout):
            reason = "TIMEOUT" if receipt.timed_out else "EMBED_FAILED"
            raise ToolFailure("the embedding helper did not answer", reason=reason)
        return _parse(receipt.stdout, len(texts))


def _parse(output: bytes, expected: int) -> tuple[str, list[Vector | None]]:
    try:
        body = json.loads(output)
        model, dimension, raw = str(body["model"]), int(body["dimension"]), body["vectors"]
        if not isinstance(raw, list) or len(raw) != expected:
            raise ValueError("wrong number of vectors")
        vectors: list[Vector | None] = []
        for item in raw:
            if item is None:
                vectors.append(None)
                continue
            if len(item) != dimension:
                raise ValueError("vector has the wrong size")
            vectors.append(unit([float(value) for value in item]))
    except (ValueError, KeyError, TypeError) as error:
        raise ToolFailure(
            "the embedding helper returned something unreadable", reason="EMBED_FAILED"
        ) from error
    return model, vectors
