"""Length-prefixed UTF-8 JSON frames shared by the control socket and worker pipes (C01)."""

from __future__ import annotations

import asyncio
import json
import struct
from typing import BinaryIO

from suar.errors import InvalidRequest

MAX_FRAME = 1_048_576
MAX_DEPTH = 24
MAX_NODES = 20_000
_HEADER = struct.Struct(">I")


def _check_shape(value: object) -> None:
    stack: list[tuple[object, int]] = [(value, 1)]
    nodes = 0
    while stack:
        item, depth = stack.pop()
        nodes += 1
        if depth > MAX_DEPTH or nodes > MAX_NODES:
            raise InvalidRequest("message is too deeply nested or has too many fields")
        if isinstance(item, dict):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)


def _reject_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def loads_strict(text: str) -> object:
    """JSON without duplicate keys or NaN/Infinity, whose handling differs between parsers."""
    return json.loads(text, parse_constant=_reject_constant, object_pairs_hook=_unique)


def decode(body: bytes) -> dict[str, object]:
    try:
        value = loads_strict(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise InvalidRequest("frame is not valid UTF-8 JSON") from error
    if not isinstance(value, dict):
        raise InvalidRequest("frame must contain a JSON object")
    _check_shape(value)
    return value


def encode(message: dict[str, object]) -> bytes:
    body = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "replace")
    if len(body) > MAX_FRAME:
        raise InvalidRequest("message exceeds the frame limit")
    return _HEADER.pack(len(body)) + body


def _length(header: bytes) -> int:
    length = int(_HEADER.unpack(header)[0])
    if not 0 < length <= MAX_FRAME:
        raise InvalidRequest("frame length is out of range")
    return length


async def read_frame(reader: asyncio.StreamReader) -> dict[str, object] | None:
    """Read one frame; None on a clean end of stream. The length is checked before allocation."""
    try:
        header = await reader.readexactly(_HEADER.size)
    except asyncio.IncompleteReadError as error:
        if not error.partial:
            return None
        raise InvalidRequest("connection closed inside a frame header") from error
    length = _length(header)
    try:
        return decode(await reader.readexactly(length))
    except asyncio.IncompleteReadError as error:
        raise InvalidRequest("connection closed inside a frame") from error


def read_frame_sync(stream: BinaryIO) -> dict[str, object] | None:
    header = stream.read(_HEADER.size)
    if not header:
        return None
    if len(header) < _HEADER.size:
        raise InvalidRequest("stream closed inside a frame header")
    length = _length(header)
    body = stream.read(length)
    if len(body) < length:
        raise InvalidRequest("stream closed inside a frame")
    return decode(body)
