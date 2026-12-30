"""What a memory record is, what may be stored in one, and the feature's settings (B27)."""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from suar.canonical import sha256_text
from suar.errors import InvalidRequest
from suar.redaction import contains_secret

Kind = Literal["preference", "fact", "procedure", "feedback"]
KINDS: Final[tuple[Kind, ...]] = ("preference", "fact", "procedure", "feedback")
# OWNER: typed by the owner through the control socket. DERIVED: everything else, including text
# the model proposed. Only OWNER records may be shown to the planner as the owner's notes.
OWNER: Final = "OWNER"
DERIVED: Final = "DERIVED"
SUGGESTED: Final = "SUGGESTED"
ACTIVE: Final = "ACTIVE"
SUPERSEDED: Final = "SUPERSEDED"

TOOL_SEARCH: Final = "memory.search"
TOOL_REMEMBER: Final = "memory.remember"
TOOL_FORGET: Final = "memory.forget"
MEMORY_TOOLS: Final = (TOOL_SEARCH, TOOL_REMEMBER, TOOL_FORGET)

HARD_MAX_CHARS: Final = 8000
MAX_QUERY_CHARS: Final = 200
_ALLOWED_CONTROLS: Final = frozenset("\n\t")

Days = Annotated[int, Field(ge=0, le=36500)]


class MemoryRejected(InvalidRequest):
    """Text that may not be stored. ``details['reason']`` says why, never what it was."""


class MemorySettings(BaseModel):
    """``[features.memory]``. A retention value of 0 keeps that class until it is deleted."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    max_record_chars: Annotated[int, Field(ge=64, le=HARD_MAX_CHARS)] = 2000
    max_records_per_scope: Annotated[int, Field(ge=1, le=100_000)] = 5000
    # Unconfirmed proposals from the model. A cap keeps a manipulated model from flooding review.
    max_suggestions_per_scope: Annotated[int, Field(ge=1, le=10_000)] = 100
    # What one memory.search may return: the context window is 8K tokens for everything.
    search_results: Annotated[int, Field(ge=1, le=20)] = 5
    search_chars: Annotated[int, Field(ge=200, le=12_000)] = 2400
    # The owner's own notes shown with every objective. 0 turns that off.
    context_records: Annotated[int, Field(ge=0, le=20)] = 6
    context_chars: Annotated[int, Field(ge=0, le=4000)] = 800
    # Retention classes, in days, enforced once a day.
    suggested_days: Days = 30
    superseded_days: Days = 90
    derived_days: Days = 0
    owner_days: Days = 0
    # Optional sentence vectors from the model built into macOS (needs the memory helper).
    # Measured in docs/phases/memory.md: more paraphrases found, more unrelated notes returned.
    embeddings: bool = False
    semantic_floor_pct: Annotated[int, Field(ge=0, le=100)] = 30


def clean_content(text: str, limit: int) -> str:
    """Normalize one record's text, or refuse it. Nothing is silently cut or redacted."""
    value = unicodedata.normalize("NFC", text).strip()
    if not value:
        raise MemoryRejected("a memory needs some text", reason="EMPTY")
    if len(value) > limit:
        raise MemoryRejected(
            f"a memory may hold at most {limit} characters; this one has {len(value)}",
            reason="TOO_LARGE",
        )
    if any(
        unicodedata.category(char) in ("Cc", "Cs") and char not in _ALLOWED_CONTROLS
        for char in value
    ):
        raise MemoryRejected("a memory may not contain control characters", reason="CONTROL")
    if contains_secret(value):
        raise MemoryRejected(
            "this looks like it contains a credential; memory never stores secrets",
            reason="SECRET",
        )
    return value


def proposal_id(action_id: str) -> str:
    """The id of the record one memory.remember action writes, so a repeat cannot add a second."""
    return f"m-{sha256_text(f'{TOOL_REMEMBER}:{action_id}')[:32]}"


def percent(confidence: object) -> int | None:
    return None if confidence is None else round(float(str(confidence)) * 100)


def public(row: sqlite3.Row) -> dict[str, object]:
    """A record as the owner sees it. Whole numbers only, so it has a canonical form."""
    return {
        "memory_id": row["id"],
        "scope_id": row["scope_id"],
        "kind": row["kind"],
        "content": row["content"],
        "origin": row["origin"],
        "state": row["state"],
        "confidence_pct": percent(row["confidence"]),
        "created_utc": row["created_utc"],
        "updated_utc": row["updated_utc"],
        "expires_utc": row["expires_utc"],
        "supersedes": row["supersedes"],
        "provenance": json.loads(row["provenance_json"]),
    }
