"""Scope-filtered retrieval over active records (B28).

FTS5 ranks with BM25. The scope, state and expiry filters are part of the same statement as the
match, so a record outside the caller's scope is never ranked, counted or returned. With
``features.memory.embeddings`` on, slots that words did not fill go to the nearest records by
sentence vector; word matches always come first.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from dataclasses import dataclass
from typing import Final, Literal

from suar.errors import ToolFailure
from suar.logs import log
from suar.memory.embeddings import Embedder, Vector, pack, similarity, unpack
from suar.memory.records import MAX_QUERY_CHARS, OWNER, MemorySettings
from suar.storage.db import Database

_logger = logging.getLogger("suar.memory")
# Mirrors the unicode61 tokenizer: letters and digits are tokens, everything else separates.
_WORD: Final = re.compile(r"[^\W_]+")
MAX_TERMS: Final = 24
MIN_STEM: Final = 4
PER_RESULT_CHARS: Final = 600
CONTEXT_LINE_CHARS: Final = 240
# Vectors computed during one search. The rest are filled by later searches.
MAX_EMBED_PER_SEARCH: Final = 64
_SUFFIXES: Final = ("ations", "ation", "ments", "ment", "ings", "ing", "ies", "ed", "es", "ly", "s")
STOPWORDS: Final = frozenset(
    "a an and are as at be but by can do does for from had has have how i if in is it its me my"
    " of on or our so that the their them then there these this to us was we were what when"
    " where which who why will with you your".split()
)


@dataclass(frozen=True, slots=True)
class Hit:
    row: sqlite3.Row
    rank: int
    matched_by: Literal["words", "meaning"] = "words"


def terms(query: str) -> list[str]:
    """Distinct search words, in order. Common words go unless nothing else is left."""
    words = list(dict.fromkeys(_WORD.findall(query[:MAX_QUERY_CHARS].lower())))
    useful = [word for word in words if word not in STOPWORDS and len(word) > 1]
    return (useful or words)[:MAX_TERMS]


def stem(word: str) -> str:
    """Cut a common English ending, so "deployed" and "deployment" share a prefix."""
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= MIN_STEM:
            return word[: -len(suffix)]
    return word


def match_expression(words: list[str], *, prefixes: bool = True) -> str:
    """An FTS5 query of quoted words joined by OR. Quoting leaves no query syntax to inject."""
    parts: list[str] = []
    for word in words:
        root = stem(word) if prefixes else word
        parts.append(f'"{root}"*' if prefixes and len(root) >= MIN_STEM else f'"{word}"')
    return " OR ".join(parts)


def one_line(text: str, limit: int) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else f"{flat[: limit - 1]}…"


class Retrieval:
    def __init__(
        self, database: Database, settings: MemorySettings, embedder: Embedder | None = None
    ) -> None:
        self._db = database
        self._settings = settings
        self._embedder = embedder if settings.embeddings else None

    def search(
        self,
        scope_id: str,
        query: str,
        limit: int,
        *,
        origin: str | None = None,
        prefixes: bool = True,
    ) -> list[Hit]:
        """Best matches among active, unexpired records of one scope. No words, no results."""
        words = terms(query)
        if not words:
            return []
        try:
            rows = self._db.all(
                "SELECT m.* FROM memory_fts JOIN memory_records m ON m.id=memory_fts.memory_id"
                " WHERE memory_fts MATCH ? AND m.scope_id=? AND m.state='ACTIVE'"
                " AND (m.expires_utc IS NULL OR m.expires_utc>?) AND (? IS NULL OR m.origin=?)"
                " ORDER BY bm25(memory_fts),m.created_utc DESC,m.id LIMIT ?",
                match_expression(words, prefixes=prefixes),
                scope_id,
                self._db.now(),
                origin,
                origin,
                limit,
            )
        except sqlite3.DatabaseError as error:
            # A damaged index must not hide memory: fall back to scanning the records.
            log(_logger, logging.ERROR, "memory.index_unusable", error=type(error).__name__)
            rows = self._scan(scope_id, words, limit, origin)
        return [Hit(row, rank) for rank, row in enumerate(rows, 1)]

    def _scan(
        self, scope_id: str, words: list[str], limit: int, origin: str | None
    ) -> list[sqlite3.Row]:
        rows = self._db.all(
            "SELECT * FROM memory_records WHERE scope_id=? AND state='ACTIVE'"
            " AND (expires_utc IS NULL OR expires_utc>?) AND (? IS NULL OR origin=?)"
            " ORDER BY created_utc DESC,id LIMIT ?",
            scope_id,
            self._db.now(),
            origin,
            origin,
            self._settings.max_records_per_scope,
        )
        scored: list[tuple[int, sqlite3.Row]] = []
        for row in rows:
            present = set(_WORD.findall(row["content"].lower()))
            scored.append((sum(word in present for word in words), row))
        ranked = sorted((item for item in scored if item[0]), key=lambda item: -item[0])
        return [row for _, row in ranked[:limit]]

    async def hybrid(
        self, scope_id: str, query: str, limit: int, cancel: asyncio.Event
    ) -> list[Hit]:
        """Word matches first; any slots left go to the nearest records by meaning."""
        hits = self.search(scope_id, query, limit)
        if self._embedder is None or len(hits) >= limit or not terms(query):
            return hits
        try:
            near = await self._nearest(scope_id, query, limit, cancel)
        except ToolFailure as error:
            # Retrieval never depends on the optional model: without it, words still work.
            reason = str(error.details.get("reason", "EMBED_FAILED"))
            log(_logger, logging.WARNING, "memory.embeddings_unavailable", reason=reason)
            return hits
        seen = {hit.row["id"] for hit in hits}
        extra = [row for row in near if row["id"] not in seen][: limit - len(hits)]
        return hits + [Hit(row, len(hits) + n, "meaning") for n, row in enumerate(extra, 1)]

    async def _nearest(
        self, scope_id: str, query: str, limit: int, cancel: asyncio.Event
    ) -> list[sqlite3.Row]:
        assert self._embedder is not None  # noqa: S101 - checked by the caller
        candidates = self._db.all(
            "SELECT m.id,m.content,v.model,v.vector FROM memory_records m"
            " LEFT JOIN memory_vectors v ON v.memory_id=m.id"
            " WHERE m.scope_id=? AND m.state='ACTIVE'"
            " AND (m.expires_utc IS NULL OR m.expires_utc>?) ORDER BY m.created_utc DESC,m.id"
            " LIMIT ?",
            scope_id,
            self._db.now(),
            self._settings.max_records_per_scope,
        )
        if not candidates:
            return []
        missing = [row for row in candidates if row["vector"] is None][:MAX_EMBED_PER_SEARCH]
        # The query is embedded each time and never stored (B28: no cache of query text).
        texts = [query[:MAX_QUERY_CHARS], *(str(row["content"]) for row in missing)]
        model, vectors = await self._embedder.embed(texts, cancel)
        fresh = dict(zip((str(row["id"]) for row in missing), vectors[1:], strict=True))
        self._keep(model, fresh)
        target = vectors[0]
        if target is None:
            return []
        scored: list[tuple[float, str]] = []
        for row in candidates:
            memory_id = str(row["id"])
            vector: Vector | None = fresh.get(memory_id)
            if vector is None and row["vector"] and row["model"] == model:
                vector = unpack(row["vector"])
            if vector:
                scored.append((similarity(target, vector), memory_id))
        floor = self._settings.semantic_floor_pct / 100
        best = [memory_id for score, memory_id in sorted(scored, reverse=True) if score >= floor]
        # Read the rows again: the owner may have deleted or corrected one while the helper ran.
        found: list[sqlite3.Row] = []
        for memory_id in best[:limit]:
            current = self._db.one(
                "SELECT * FROM memory_records WHERE id=? AND scope_id=? AND state='ACTIVE'",
                memory_id,
                scope_id,
            )
            if current is not None:
                found.append(current)
        return found

    def _keep(self, model: str, fresh: dict[str, Vector | None]) -> None:
        """Cache new vectors by record. A different model revision invalidates the old ones."""
        with self._db.tx() as connection:
            connection.execute("DELETE FROM memory_vectors WHERE model<>?", (model,))
            for memory_id, vector in fresh.items():
                # An empty blob records "this text has no vector" so it is not asked for again.
                data = pack(vector) if vector is not None else b""
                connection.execute(
                    "INSERT OR REPLACE INTO memory_vectors(memory_id,model,dimension,vector)"
                    " SELECT id,?,?,? FROM memory_records WHERE id=? AND state='ACTIVE'",
                    (model, max(1, len(vector) if vector is not None else 1), data, memory_id),
                )

    def bounded(self, hits: list[Hit], budget: int) -> tuple[list[tuple[Hit, str, bool]], int]:
        """Clip each text and stop at the budget. Returns what fits and how many were left out."""
        kept: list[tuple[Hit, str, bool]] = []
        for hit in hits:
            content = str(hit.row["content"])
            text = content[:PER_RESULT_CHARS]
            if len(text) > budget:
                break
            budget -= len(text)
            kept.append((hit, text, len(text) < len(content)))
        return kept, len(hits) - len(kept)

    def owner_notes(self, scope_id: str, objective: str) -> list[str]:
        """Lines for the planner: this scope's active records that the owner wrote, and no others.

        Standing preferences come first, then facts and procedures that match the objective.
        """
        settings = self._settings
        if not settings.context_records or not settings.context_chars:
            return []
        rows = self._db.all(
            "SELECT * FROM memory_records WHERE scope_id=? AND origin='OWNER' AND state='ACTIVE'"
            " AND kind='preference' AND (expires_utc IS NULL OR expires_utc>?)"
            " ORDER BY created_utc DESC,id LIMIT ?",
            scope_id,
            self._db.now(),
            settings.context_records,
        )
        seen = {row["id"] for row in rows}
        matches = self.search(scope_id, objective, settings.context_records, origin=OWNER)
        rows += [hit.row for hit in matches if hit.row["id"] not in seen]
        lines: list[str] = []
        room = settings.context_chars
        for row in rows[: settings.context_records]:
            # Belt and braces: the statements above already select only the owner's records.
            if row["origin"] != OWNER or row["scope_id"] != scope_id:
                continue
            line = f"({row['kind']}) {one_line(row['content'], CONTEXT_LINE_CHARS)}"
            if len(line) > room:
                break
            room -= len(line)
            lines.append(line)
        return lines
