"""Deterministic serialization used for every authorization-relevant hash.

Rules (canonical version 1): object keys and strings are NFC normalized, keys are sorted by
code point, no insignificant whitespace, integers only (floats are rejected because their
textual form is ambiguous), UTF-8 output.
"""

from __future__ import annotations

import hashlib
import json
import unicodedata

from suar.errors import InvalidRequest

CANONICAL_VERSION = 1


def _normalize(value: object) -> object:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, list | tuple):
        return [_normalize(item) for item in value]
    if isinstance(value, dict):
        out: dict[str, object] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise InvalidRequest("canonical objects need string keys")
            normalized = unicodedata.normalize("NFC", key)
            if normalized in out:
                raise InvalidRequest("duplicate key after Unicode normalization")
            out[normalized] = _normalize(item)
        return out
    raise InvalidRequest(f"type {type(value).__name__} has no canonical form")


def canonical_json(value: object) -> str:
    return json.dumps(_normalize(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def canonical_hash(value: object) -> str:
    return sha256_text(canonical_json(value))
