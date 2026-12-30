"""Search, fetch and evidence with durable caching and provenance (B21-B23)."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import Callable, Coroutine
from datetime import timedelta
from typing import Any, Final

from suar.canonical import sha256_text
from suar.clock import after, from_iso
from suar.config import Config
from suar.errors import ToolFailure
from suar.redaction import redact
from suar.research.extract import Document, best_passages, extract
from suar.research.net import Egress, FetchReceipt, cancellable, fetch, normalize_url
from suar.research.search import MAX_SEARCH_BYTES, NAMED, ROUTES, SearchHit, Topic, searxng
from suar.storage.artifacts import ArtifactStore
from suar.storage.db import Database
from suar.storage.tasks import new_id

SEARCH_FRESH_SECONDS: Final = 900
PAGE_FRESH_SECONDS: Final = 600
SEARCH_TIMEOUT_SECONDS: Final = 15.0
COOLDOWN_SECONDS: Final = 60
MAX_COOLDOWN_SECONDS: Final = 3600
OUTAGES = frozenset(
    "RATE_LIMITED SITE_REFUSED TIMEOUT NETWORK_FAILURE DNS_FAILURE FORMAT_DISABLED HTTP_ERROR"
    " TLS_FAILURE".split()
)
OFFLINE = frozenset(("TIMEOUT", "NETWORK_FAILURE", "DNS_FAILURE"))
Reader = Callable[[FetchReceipt], Coroutine[Any, Any, Document]]
Fetcher = Callable[..., Coroutine[Any, Any, FetchReceipt]]


class Research:
    def __init__(
        self,
        database: Database,
        artifacts: ArtifactStore,
        config: Config,
        *,
        fetcher: Fetcher = fetch,
        reader: Reader | None = None,
    ) -> None:
        self._db = database
        self._artifacts = artifacts
        self._config = config
        self._fetch = fetcher
        self._reader = reader
        self._providers = dict(NAMED)
        self._loopback: tuple[tuple[str, int], ...] = ()
        self.wake_searxng: Callable[[], Coroutine[Any, Any, None]] | None = None
        if url := config.network.searxng_url:
            port = int(url.rsplit(":", 1)[1])
            self._loopback = (("127.0.0.1", port),)
            self._providers["searxng"] = searxng(url)

    # -- search ------------------------------------------------------------------------------

    async def search(
        self, query: str, topic: Topic, cancel: asyncio.Event
    ) -> tuple[list[SearchHit], dict[str, object]]:
        """Hits plus which providers were tried. Never scrapes around a refusal."""
        key = f"search:{topic}:{' '.join(query.lower().split())}"
        cached = self._db.one("SELECT * FROM web_cache WHERE key=?", key)
        age = self._age(cached)
        if cached is not None and age < SEARCH_FRESH_SECONDS:
            return self._load(cached), {"provider": "cache", "age_seconds": age, "attempts": []}
        attempts: list[dict[str, object]] = []
        egress = Egress(loopback=self._loopback)

        async def get(url: str) -> FetchReceipt:
            return await self._fetch(
                url, egress, max_bytes=MAX_SEARCH_BYTES, timeout_s=SEARCH_TIMEOUT_SECONDS
            )

        for name in ROUTES[topic]:
            provider = self._providers.get(name)
            if provider is None:
                continue
            if wait := self._cooling(name):
                attempts.append({"provider": name, "skipped": "cooling down", "until": wait})
                continue
            try:
                if name == "searxng" and self.wake_searxng is not None:
                    await self.wake_searxng()
                hits: list[SearchHit] = await cancellable(provider(get, query), cancel)
            except ToolFailure as error:
                reason = str(error.details.get("reason"))
                if reason == "CANCELLED":
                    raise
                attempts.append({"provider": name, "failed": reason})
                self._mark(name, reason, error.details.get("retry_after"))
                continue
            self._mark(name, "OK", None)
            attempts.append({"provider": name, "hits": len(hits)})
            if hits:
                self._store(key, "SEARCH", [hit.as_dict() for hit in hits])
                return hits, {"provider": name, "attempts": attempts}
        if cached is not None:
            return self._load(cached), {
                "provider": "cache",
                "age_seconds": age,
                "stale": True,
                "attempts": attempts,
            }
        if attempts and all("hits" in item for item in attempts):
            return [], {"provider": None, "attempts": attempts}
        raise ToolFailure(
            "no search provider is available right now",
            reason="SEARCH_UNAVAILABLE",
            attempts=attempts,
        )

    @staticmethod
    def _load(row: sqlite3.Row) -> list[SearchHit]:
        return [SearchHit(**item) for item in json.loads(row["value_json"])]

    def _age(self, row: sqlite3.Row | None) -> int:
        if row is None:
            return 0
        seconds = (self._db.clock() - from_iso(row["stored_utc"])).total_seconds()
        # A clock set backwards makes the entry look new forever; treat that as old.
        return int(seconds) if seconds >= 0 else MAX_COOLDOWN_SECONDS * 24

    def _cooling(self, provider: str) -> str | None:
        row = self._db.one("SELECT * FROM provider_health WHERE provider=?", provider)
        until = row["retry_after_utc"] if row else None
        return str(until) if until and from_iso(until) > self._db.clock() else None

    def _mark(self, provider: str, status: str, retry_after: object) -> None:
        until = None
        if status in OUTAGES:
            asked = int(str(retry_after)) if str(retry_after).isdigit() else COOLDOWN_SECONDS
            until = after(self._db.clock(), min(max(asked, 1), MAX_COOLDOWN_SECONDS))
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO provider_health(provider,status,retry_after_utc,checked_utc)"
                " VALUES(?,?,?,?) ON CONFLICT(provider) DO UPDATE SET status=excluded.status,"
                "retry_after_utc=excluded.retry_after_utc,checked_utc=excluded.checked_utc",
                (provider, status, until, self._db.now()),
            )

    def health(self) -> list[dict[str, object]]:
        rows = {row["provider"]: row for row in self._db.all("SELECT * FROM provider_health")}
        return [
            {
                "provider": name,
                "status": rows[name]["status"] if name in rows else "UNTRIED",
                "retry_after_utc": rows[name]["retry_after_utc"] if name in rows else None,
            }
            for name in self._providers
        ]

    def _store(
        self,
        key: str,
        kind: str,
        value: object,
        *,
        source_id: str | None = None,
        receipt: FetchReceipt | None = None,
    ) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO web_cache(key,kind,stored_utc,etag,last_modified,source_id,"
                "value_json) VALUES(?,?,?,?,?,?,?)",
                (
                    key,
                    kind,
                    self._db.now(),
                    receipt.etag if receipt else None,
                    receipt.last_modified if receipt else None,
                    source_id,
                    json.dumps(value, ensure_ascii=False),
                ),
            )

    def prune(self, keep: timedelta = timedelta(days=30)) -> None:
        cutoff = after(self._db.clock(), -keep.total_seconds())
        with self._db.tx() as connection:
            connection.execute("DELETE FROM web_cache WHERE stored_utc<?", (cutoff,))

    # -- pages -------------------------------------------------------------------------------

    async def read_page(
        self,
        url: str,
        question: str,
        egress: Egress,
        *,
        task_id: str,
        action_id: str,
        max_bytes: int,
        timeout_s: float,
        passages: int,
        cancel: asyncio.Event,
    ) -> dict[str, object]:
        """Fetch, extract and record one page. Only what this returns can be cited."""
        address = normalize_url(url)
        # A page fetched with leave to reach private addresses is not served to a scope without it.
        key = f"page:{'private:' if egress.allow_private else ''}{address}"
        cached = self._db.one("SELECT * FROM web_cache WHERE key=?", key)
        age = self._age(cached)
        note: dict[str, object] = {}
        received = 0
        if (
            cached is not None
            and age < PAGE_FRESH_SECONDS
            and egress.allows_host(str(json.loads(cached["value_json"])["host"]))
        ):
            source_id = str(cached["source_id"])
            note = {"from_cache": True, "age_seconds": age}
        else:
            try:
                receipt: FetchReceipt = await cancellable(
                    self._fetch(
                        address,
                        egress,
                        max_bytes=max_bytes,
                        timeout_s=timeout_s,
                        etag=cached["etag"] if cached else None,
                        last_modified=cached["last_modified"] if cached else None,
                    ),
                    cancel,
                )
                received = receipt.received_bytes
                if receipt.status == 304 and cached is not None:
                    source_id = str(cached["source_id"])
                    self._touch(key)
                    note = {"from_cache": True, "confirmed_current": True}
                else:
                    document = await self._document(receipt)
                    source_id = self._add_source(receipt, document, task_id, action_id)
                    host = receipt.final_url.split("/")[2]
                    self._store(key, "PAGE", {"host": host}, source_id=source_id, receipt=receipt)
            except ToolFailure as error:
                if cached is None or error.details.get("reason") not in OFFLINE:
                    raise
                source_id = str(cached["source_id"])
                note = {"from_cache": True, "stale": True, "age_seconds": age}
        return {
            **self.cite(source_id, question, task_id=task_id, action_id=action_id, count=passages),
            **note,
            "received_bytes": received,
        }

    def _touch(self, key: str) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE web_cache SET stored_utc=? WHERE key=?", (self._db.now(), key)
            )

    async def _document(self, receipt: FetchReceipt) -> Document:
        if receipt.media_type == "application/pdf" and self._reader is not None:
            document = await self._reader(receipt)
        else:
            document = await asyncio.to_thread(
                extract, receipt.body, receipt.media_type, receipt.charset, receipt.final_url
            )
        if not document.text.strip():
            raise ToolFailure(
                "the page has no readable text; it may need a browser", reason="NO_TEXT"
            )
        return document

    def _add_source(
        self, receipt: FetchReceipt, document: Document, task_id: str, action_id: str
    ) -> str:
        return self.add_source(
            kind="FETCHED",
            url=receipt.final_url,
            document=document,
            digest=receipt.sha256,
            task_id=task_id,
            action_id=action_id,
        )

    def add_source(
        self,
        *,
        kind: str,
        url: str | None,
        document: Document,
        digest: str,
        task_id: str,
        action_id: str,
    ) -> str:
        """Keep the extracted text, so every later citation can be checked against it."""
        source_id = new_id("src")
        artifact = self._artifacts.put(
            redact(document.text).encode(),
            mime="text/plain; charset=utf-8",
            task_id=task_id,
            purpose=f"source {source_id[-8:]}",
            action_id=action_id,
        )
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO sources(id,artifact_id,canonical_url,title,publisher,published_utc,"
                "retrieved_utc,content_sha256,access_kind) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    source_id,
                    artifact,
                    url,
                    redact(document.title),
                    document.publisher,
                    published(document.published),
                    self._db.now(),
                    digest,
                    kind,
                ),
            )
        return source_id

    def record(self, hit: SearchHit, *, task_id: str, action_id: str) -> str:
        """Keep a registry's own answer as a source, and return the label that cites it."""
        text = f"{hit.title}. {hit.snippet}"
        digest = sha256_text(text)
        known = self._db.one(
            "SELECT id FROM sources WHERE canonical_url=? AND content_sha256=?", hit.url, digest
        )
        source_id = (
            str(known["id"])
            if known is not None
            else self.add_source(
                kind="FETCHED",
                url=hit.url,
                document=Document(hit.title, text),
                digest=digest,
                task_id=task_id,
                action_id=action_id,
            )
        )
        return f"E{self._number(source_id, 0, redact(text), task_id, action_id)}"

    # -- evidence ----------------------------------------------------------------------------

    def cite(
        self, source_id: str, question: str, *, task_id: str, action_id: str, count: int
    ) -> dict[str, object]:
        """Pick passages, give each a task-local number, and return them for the model."""
        source = self._db.one("SELECT * FROM sources WHERE id=?", source_id)
        if source is None:
            raise ToolFailure("the source is no longer stored", reason="SOURCE_MISSING")
        text = self._artifacts.read(source["artifact_id"], limit=8 * 1024 * 1024).decode()
        shown: list[dict[str, object]] = []
        for offset, passage in best_passages(text, question, count):
            number = self._number(source_id, offset, passage, task_id, action_id)
            shown.append({"id": f"E{number}", "text": passage})
        return {
            "title": source["title"],
            "url": source["canonical_url"],
            "published": source["published_utc"],
            "retrieved": source["retrieved_utc"],
            "length": len(text),
            "passages": shown,
        }

    def _number(
        self, source_id: str, offset: int, passage: str, task_id: str, action_id: str
    ) -> int:
        locator = json.dumps({"start": offset, "end": offset + len(passage)})
        digest = sha256_text(passage)
        with self._db.tx() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO evidence(id,source_id,locator_json,passage,passage_hash)"
                " VALUES(?,?,?,?,?)",
                (new_id("ev"), source_id, locator, passage, digest),
            )
            row = self._db.one(
                "SELECT id FROM evidence WHERE source_id=? AND passage_hash=? AND locator_json=?",
                source_id,
                digest,
                locator,
            )
            assert row is not None  # noqa: S101 - inserted or already present
            known = self._db.one(
                "SELECT number FROM task_evidence WHERE task_id=? AND evidence_id=?",
                task_id,
                row["id"],
            )
            if known is not None:
                return int(known["number"])
            top = self._db.one(
                "SELECT coalesce(max(number),0) AS n FROM task_evidence WHERE task_id=?", task_id
            )
            number = int(top["n"]) + 1 if top else 1
            connection.execute(
                "INSERT INTO task_evidence(task_id,number,evidence_id,action_id) VALUES(?,?,?,?)",
                (task_id, number, row["id"], action_id),
            )
        return number

    def evidence(self, task_id: str) -> dict[int, sqlite3.Row]:
        rows = self._db.all(
            "SELECT t.number,e.id AS evidence_id,e.passage,s.id AS source_id,s.title,"
            "s.canonical_url,s.published_utc,s.retrieved_utc,s.access_kind,e.locator_json"
            " FROM task_evidence t JOIN evidence e ON e.id=t.evidence_id"
            " JOIN sources s ON s.id=e.source_id WHERE t.task_id=? ORDER BY t.number",
            task_id,
        )
        return {int(row["number"]): row for row in rows}

    # -- sub-questions and claims ------------------------------------------------------------

    def set_questions(self, task_id: str, questions: list[str]) -> None:
        with self._db.tx() as connection:
            connection.executemany(
                "INSERT INTO research_questions(task_id,number,text) VALUES(?,?,?)",
                [(task_id, number, text) for number, text in enumerate(questions, 1)],
            )

    def questions(self, task_id: str) -> list[str]:
        rows = self._db.all(
            "SELECT text FROM research_questions WHERE task_id=? ORDER BY number", task_id
        )
        return [str(row["text"]) for row in rows]

    def record_claims(self, task_id: str, claims: list[tuple[str, str, list[int]]]) -> None:
        """(text, assessment, evidence numbers). Runs in the task's final transaction."""
        known = self.evidence(task_id)
        with self._db.tx() as connection:
            for text, assessment, numbers in claims:
                claim_id = new_id("cl")
                connection.execute(
                    "INSERT INTO claims(id,task_id,claim_text,assessment) VALUES(?,?,?,?)",
                    (claim_id, task_id, text, assessment),
                )
                relation = "CONTRADICTS" if assessment == "CONFLICTED" else "SUPPORTS"
                connection.executemany(
                    "INSERT OR IGNORE INTO claim_evidence(claim_id,evidence_id,relation)"
                    " VALUES(?,?,?)",
                    [
                        (claim_id, known[n]["evidence_id"], relation)
                        for n in numbers
                        if n in known and assessment != "UNSUPPORTED"
                    ],
                )


def published(text: str | None) -> str | None:
    """Keep a page's own date only when it is a real one."""
    match = re.match(r"\d{4}-\d{2}-\d{2}", text or "")
    return match.group(0) if match else None
