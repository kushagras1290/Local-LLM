from __future__ import annotations

import asyncio
import json
import struct
import time

import pytest
from hypothesis import given
from hypothesis import strategies as st

from suar.canonical import canonical_hash, canonical_json
from suar.config import Config, parse_config
from suar.errors import ConfigError, InvalidRequest
from suar.framing import MAX_FRAME, decode, encode, read_frame
from suar.redaction import MARK, contains_secret, redact

JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.text(),
    lambda inner: st.lists(inner, max_size=4) | st.dictionaries(st.text(), inner, max_size=4),
    max_leaves=12,
)


def test_canonical_form_is_fixed() -> None:
    assert canonical_json({"b": 1, "a": ["é", True, None]}) == '{"a":["é",true,null],"b":1}'
    assert canonical_hash({"x": "e\u0301"}) == canonical_hash({"x": "\u00e9"})


@pytest.mark.parametrize("value", [1.5, {1: 2}, {"é": 1, "e\u0301": 2}, {"a": b"x"}])
def test_ambiguous_values_have_no_canonical_form(value: object) -> None:
    with pytest.raises(InvalidRequest):
        canonical_json(value)


@given(st.dictionaries(st.text(), st.integers(), max_size=6))
def test_key_order_never_changes_the_hash(value: dict[str, int]) -> None:
    try:
        expected = canonical_hash(value)
    except InvalidRequest:
        return
    assert canonical_hash(dict(reversed(value.items()))) == expected


async def _read(data: bytes) -> dict[str, object] | None:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return await read_frame(reader)


@given(st.dictionaries(st.text(), JSON, max_size=5))
def test_frames_round_trip(message: dict[str, object]) -> None:
    try:
        encoded = encode(message)
    except UnicodeEncodeError:
        return
    assert asyncio.run(_read(encoded)) == json.loads(encoded[4:])


@given(st.binary(max_size=200))
def test_garbage_never_escapes_the_typed_error(data: bytes) -> None:
    try:
        asyncio.run(_read(data))
    except InvalidRequest:
        pass


@pytest.mark.parametrize("length", [0, MAX_FRAME + 1, 2**32 - 1])
def test_bad_length_is_rejected_before_reading_a_body(length: int) -> None:
    with pytest.raises(InvalidRequest, match="length"):
        asyncio.run(_read(struct.pack(">I", length)))


@pytest.mark.parametrize(
    "body",
    [b"\xff\xfe", b"[]", b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":' + b"[" * 40 + b"]" * 40 + b"}"],
)
def test_malformed_bodies_are_rejected(body: bytes) -> None:
    with pytest.raises(InvalidRequest):
        decode(body)


SECRETS = [
    "sk-ant-" + "abcdefghijklmnopqrstuvwx",
    "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
    "AKIAIOSFODNN7EXAMPLE",
    "Authorization: Bearer abcdefghijklmnop1234",
    "postgres://admin:hunter2secret@db.local/x",
    'API_KEY="abcd1234efgh"',
    "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----",
]


@pytest.mark.parametrize("secret", SECRETS)
def test_known_secret_shapes_are_redacted(secret: str) -> None:
    result = redact(f"before {secret} after")
    assert MARK in result and result.startswith("before") and result.endswith("after")
    assert secret not in result
    assert contains_secret({"nested": [secret]})
    assert redact(result) == result


@pytest.mark.parametrize(
    "unit",
    [
        "x",
        "A",
        "-",
        "a.",
        "password",
        "password ",
        "eyJaaaaaaaaa-",
        "eyJaaaaaaaaa.",
        "a://b:",
        "\n",
        "bearer ",
        "sk-",
        "-----BEGIN ",
        "-----BEGIN PRIVATE KEY-----",
        "api_key=",
        "ghp_",
    ],
)
def test_redaction_is_linear_on_hostile_output(unit: str) -> None:
    text = unit * (1_000_000 // len(unit))
    started = time.perf_counter()
    redact(text)
    assert time.perf_counter() - started < 3


def test_ordinary_text_is_untouched() -> None:
    text = "tokenizer_config.json has 32 tokens; see https://example.com/a?b=c and key: value"
    assert redact(text) == text


def test_default_config_is_valid_and_hash_tracks_changes() -> None:
    base = parse_config("schema_version = 1")
    changed = parse_config(
        "schema_version = 1\n[mode.instant]\nwall_seconds = 31\n"
        "absolute_deadline_seconds = 60\ntool_calls = 5\nsearch_queries = 2\n"
        "generated_tokens = 100\n"
    )
    assert base == Config(schema_version=1)
    assert base.digest() != changed.digest()


@pytest.mark.parametrize(
    "text",
    [
        "schema_version = ",
        "schema_version = 2",
        "",
        "schema_version = 1\ntypo = 1",
        "schema_version = 1\n[network]\nallow_cloud_inference = true",
        "schema_version = 1\n[network]\npaid_fallback = true",
        "schema_version = 1\n[voice]\nmic_on_at_login = true",
        "schema_version = 1\n[model]\nrevision = 'main'",
        "schema_version = 1\n[model]\nidle_unload_seconds = -1",
        "schema_version = 1\n[resources]\ninference_workers = 2",
        "schema_version = 1\n[execution]\nlease_seconds = 10\nlease_renew_seconds = 9",
        "schema_version = 1\n[model]\ndirectory = 'sk-abcdefghijklmnopqrstuvwx'",
    ],
)
def test_bad_or_unsafe_config_is_refused(text: str) -> None:
    with pytest.raises(ConfigError):
        parse_config(text)


def test_a_decimal_in_a_feature_table_still_has_a_config_digest() -> None:
    text = "schema_version = 1\n[features.adapt]\nlearning_rate = {}\n"
    first = parse_config(text.format("0.00005"))
    assert first.digest() == parse_config(text.format("5e-05")).digest()
    assert first.digest() != parse_config(text.format("0.00004")).digest()
