"""The durable index: what was read from each file, and the citable sources built from it.

Segments are the working store and the checkpoint. A layer's segments are rendered into one
text source through ``Research.add_source``, and ``media_spans`` remembers which characters of
that stored text came from which time range, page or slide. Every passage the model can cite
is then a slice of stored text with a locator.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Final

from suar.clock import after
from suar.errors import Conflict, SuarError, ToolFailure
from suar.logs import log
from suar.media.erase import blank_copies
from suar.media.model import LayerKind, Segment, clean, clock
from suar.media.staging import Identity
from suar.paths import AppPaths
from suar.redaction import redact
from suar.research.extract import Document
from suar.research.service import Research
from suar.storage.artifacts import ArtifactStore
from suar.storage.db import Database
from suar.storage.tasks import new_id

_logger = logging.getLogger("suar.media")
ACCESS_KIND: Final[dict[str, str]] = {
    "CAPTION": "TRANSCRIPT",
    "SPEECH": "TRANSCRIPT",
    "SCREEN": "OCR",
    "TEXT": "LOCAL",
}
MAX_STORED_BYTES: Final = 6 * 1024 * 1024
MAX_UNIT_CHARS: Final = 20_000
INDENT: Final = "    "


@dataclass(frozen=True, slots=True)
class Span:
    start: int
    end: int
    start_ms: int | None
    end_ms: int | None
    locator: dict[str, object]


def label(locator: dict[str, object]) -> str:
    """The words that introduce a unit of document text."""
    if "page" in locator:
        how = ", read by OCR" if locator.get("method") == "ocr" else ""
        return f"page {locator['page']}{how}"
    if "slide" in locator:
        return f"slide {locator['slide']}"
    for name in ("rows", "paragraphs", "lines"):
        bounds = locator.get(name)
        if isinstance(bounds, list) and len(bounds) == 2:
            sheet = f"sheet {locator['sheet']}, " if "sheet" in locator else ""
            return f"{sheet}{name} {bounds[0]}-{bounds[1]}"
    return "text in the image"


def _stable(text: str) -> str:
    """Redact until nothing changes, so storing the text cannot alter it again."""
    for _ in range(3):
        again = redact(text)
        if again == text:
            break
        text = again
    return text


def unit(kind: str, segment: Segment) -> str:
    """One stored unit. It opens with "- [where]" and its own lines never start a line bare,
    so text inside a file cannot pose as a locator or join the unit before it."""
    body = _stable(clean(segment.text))[:MAX_UNIT_CHARS].strip()
    if segment.start_ms is not None and segment.end_ms is not None:
        stamp = f"{clock(segment.start_ms)}-{clock(segment.end_ms, ceil=True)}"
        if kind != "SCREEN":
            return f"- [{stamp}] {' '.join(body.split())}"
        head = f"- [{stamp}] on screen:"
    else:
        head = f"- [{label(segment.locator)}]"
    lines = [f"{INDENT}{line.rstrip()}" for line in body.split("\n") if line.strip()]
    return "\n".join([head, *lines])


def render(kind: str, segments: Iterable[Segment], limit: int) -> tuple[str, list[Span], bool]:
    """(text, spans, truncated). Units past the size limit are left out and reported."""
    parts: list[str] = []
    spans: list[Span] = []
    size = 0
    for segment in segments:
        if not segment.text.strip():
            continue
        text = unit(kind, segment)
        if size + len(text) + 1 > limit:
            return "\n".join(parts), spans, True
        spans.append(
            Span(size, size + len(text), segment.start_ms, segment.end_ms, segment.locator)
        )
        parts.append(text)
        size += len(text) + 1
    return "\n".join(parts), spans, False


def combine(locators: list[dict[str, object]]) -> dict[str, object]:
    """One locator for a passage that covers several units."""
    if not locators:
        return {}
    if len(locators) == 1:
        return locators[0]
    if all("start_ms" in item for item in locators):
        merged: dict[str, object] = {
            "start_ms": min(int(str(item["start_ms"])) for item in locators),
            "end_ms": max(int(str(item["end_ms"])) for item in locators),
        }
        frames = [item["frame"] for item in locators if "frame" in item]
        return merged | ({"frames": frames} if frames else {})
    for name, plural in (("page", "pages"), ("slide", "slides")):
        if all(name in item for item in locators):
            numbers = [int(str(item[name])) for item in locators]
            return {plural: [min(numbers), max(numbers)]}
    for name in ("rows", "paragraphs", "lines"):
        if (
            all(name in item for item in locators)
            and len({item.get("sheet") for item in locators}) == 1
        ):
            bounds = [int(n) for item in locators for n in item[name]]  # type: ignore[attr-defined]
            head = {"sheet": locators[0]["sheet"]} if "sheet" in locators[0] else {}
            return {**head, name: [min(bounds), max(bounds)]}
    return {"parts": locators[:6]}


class MediaIndex:
    def __init__(
        self, database: Database, artifacts: ArtifactStore, research: Research, paths: AppPaths
    ) -> None:
        self._db = database
        self._artifacts = artifacts
        self._research = research
        self._paths = paths

    # -- items -------------------------------------------------------------------------------

    def known(self, identity: Identity) -> sqlite3.Row | None:
        """The item for a file that was hashed before and has not changed since."""
        return self._db.one(
            "SELECT i.* FROM media_files f JOIN media_items i ON i.id=f.media_id"
            " WHERE f.device=? AND f.inode=? AND f.size_bytes=? AND f.mtime_ns=?",
            *identity,
        )

    def item(
        self,
        digest: str,
        path: Path,
        size: int,
        family: str,
        descriptor: dict[str, object],
        identity: Identity,
    ) -> str:
        """Find or create the record for this content. The same bytes share one index."""
        encoded = json.dumps(descriptor, ensure_ascii=False)
        with self._db.tx() as connection:
            row = self._db.one("SELECT id FROM media_items WHERE content_sha256=?", digest)
            media_id = str(row["id"]) if row else new_id("med")
            if row is None:
                connection.execute(
                    "INSERT INTO media_items(id,content_sha256,path,size_bytes,family,"
                    "descriptor_json,created_utc,used_utc) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        media_id,
                        digest,
                        str(path),
                        size,
                        family,
                        encoded,
                        self._db.now(),
                        self._db.now(),
                    ),
                )
            else:
                connection.execute(
                    "UPDATE media_items SET path=?,used_utc=? WHERE id=?",
                    (str(path), self._db.now(), media_id),
                )
            connection.execute(
                "INSERT OR REPLACE INTO media_files(device,inode,size_bytes,mtime_ns,media_id)"
                " VALUES(?,?,?,?,?)",
                (*identity, media_id),
            )
        return media_id

    def get(self, media_id: str) -> sqlite3.Row:
        row = self._db.one("SELECT * FROM media_items WHERE id=?", media_id)
        if row is None:
            raise ToolFailure("the file's index was deleted", reason="NOT_INDEXED")
        return row

    def touch(self, media_id: str) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE media_items SET used_utc=? WHERE id=?", (self._db.now(), media_id)
            )

    # -- layers and segments -----------------------------------------------------------------

    def layers(self, media_id: str) -> list[sqlite3.Row]:
        return self._db.all("SELECT * FROM media_layers WHERE media_id=? ORDER BY kind", media_id)

    def layer(self, media_id: str, kind: LayerKind, variant: str) -> sqlite3.Row | None:
        return self._db.one(
            "SELECT * FROM media_layers WHERE media_id=? AND kind=? AND variant=?",
            media_id,
            kind,
            variant,
        )

    def open_layer(
        self, media_id: str, kind: LayerKind, variant: str, method: str, total: int = 0
    ) -> sqlite3.Row:
        """The layer to append to. Work that was checkpointed earlier is kept."""
        with self._db.tx() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO media_layers(id,media_id,kind,variant,method,total,"
                "updated_utc) VALUES(?,?,?,?,?,?,?)",
                (new_id("lay"), media_id, kind, variant, method, total, self._db.now()),
            )
        row = self.layer(media_id, kind, variant)
        assert row is not None  # noqa: S101 - inserted or already present
        return row

    def append(self, layer_id: str, segments: list[Segment], covered: int | None = None) -> None:
        """Checkpoint: the segments and how far the work got are committed together."""
        with self._db.tx() as connection:
            connection.executemany(
                "INSERT INTO media_segments(layer_id,start_ms,end_ms,text,confidence,locator_json,"
                "detail_json) VALUES(?,?,?,?,?,?,?)",
                [
                    (
                        layer_id,
                        item.start_ms,
                        item.end_ms,
                        item.text,
                        item.confidence,
                        json.dumps(item.locator, ensure_ascii=False),
                        json.dumps(item.detail, ensure_ascii=False),
                    )
                    for item in segments
                ],
            )
            if covered is not None:
                connection.execute(
                    "UPDATE media_layers SET covered=max(covered,?),updated_utc=? WHERE id=?",
                    (covered, self._db.now(), layer_id),
                )

    def settle(
        self, layer_id: str, *, covered: int, complete: bool, notes: dict[str, object]
    ) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE media_layers SET covered=max(covered,?),complete=?,notes_json=?,"
                "updated_utc=? WHERE id=?",
                (covered, int(complete), json.dumps(notes), self._db.now(), layer_id),
            )

    def set_total(self, layer_id: str, total: int) -> None:
        with self._db.tx() as connection:
            connection.execute("UPDATE media_layers SET total=? WHERE id=?", (total, layer_id))

    def segments(self, layer_id: str) -> list[Segment]:
        rows = self._db.all("SELECT * FROM media_segments WHERE layer_id=? ORDER BY id", layer_id)
        return [
            Segment(
                row["text"],
                json.loads(row["locator_json"]),
                row["start_ms"],
                row["end_ms"],
                row["confidence"],
                json.loads(row["detail_json"]),
            )
            for row in rows
        ]

    def segment_count(self, layer_id: str) -> int:
        row = self._db.one("SELECT count(*) AS n FROM media_segments WHERE layer_id=?", layer_id)
        return int(row["n"]) if row else 0

    def replace_segments(self, layer_id: str, segments: list[Segment]) -> None:
        with self._db.tx() as connection:
            connection.execute("DELETE FROM media_segments WHERE layer_id=?", (layer_id,))
            self.append(layer_id, segments)

    # -- sources -----------------------------------------------------------------------------

    def publish(
        self,
        layer: sqlite3.Row,
        *,
        path: Path,
        title: str,
        limit: int,
        task_id: str,
        action_id: str,
    ) -> tuple[str | None, bool]:
        """Store the layer's text as a citable source. Returns (source id, truncated)."""
        count = self.segment_count(layer["id"])
        notes = json.loads(layer["notes_json"])
        # A source names the file it came from. The same bytes may sit in another scope, so a
        # source is reused only by a reader of that same path.
        url = path.as_uri()
        if layer["source_id"] is not None and layer["source_segments"] == count:
            current = self._db.one(
                "SELECT canonical_url FROM sources WHERE id=?", layer["source_id"]
            )
            if current is not None and current["canonical_url"] == url:
                return str(layer["source_id"]), bool(notes.get("truncated"))
        item = self.get(layer["media_id"])
        text, spans, truncated = render(layer["kind"], self.segments(layer["id"]), limit)
        while len(text.encode()) > MAX_STORED_BYTES and spans:
            truncated = True
            spans = spans[: len(spans) * 3 // 4]
            text = text[: spans[-1].end] if spans else ""
        if not text.strip():
            return None, truncated
        digest = hashlib.sha256(text.encode()).hexdigest()
        earlier = self._db.one(
            "SELECT s.id FROM media_sources m JOIN sources s ON s.id=m.source_id"
            " JOIN artifacts a ON a.id=s.artifact_id"
            " WHERE m.media_id=? AND m.kind=? AND s.canonical_url=? AND a.sha256=?",
            layer["media_id"],
            layer["kind"],
            url,
            digest,
        )
        if earlier is not None:
            notes["truncated"] = truncated
            with self._db.tx() as connection:
                connection.execute(
                    "UPDATE media_layers SET source_id=?,source_segments=?,notes_json=? WHERE id=?",
                    (earlier["id"], count, json.dumps(notes), layer["id"]),
                )
            return str(earlier["id"]), truncated
        source_id = self._research.add_source(
            # A picture has no text of its own: everything read from it came through OCR.
            kind="OCR" if layer["method"] == "image" else ACCESS_KIND[layer["kind"]],
            url=url,
            document=Document(title, text),
            digest=item["content_sha256"],
            task_id=task_id,
            action_id=action_id,
        )
        stored = self._db.one(
            "SELECT a.sha256 FROM sources s JOIN artifacts a ON a.id=s.artifact_id WHERE s.id=?",
            source_id,
        )
        exact = stored is not None and stored["sha256"] == digest
        if not exact:
            # Redaction changed the text as it was stored, so offsets no longer line up.
            log(_logger, logging.WARNING, "media.locators_dropped", source_id=source_id)
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO media_sources(source_id,media_id,kind) VALUES(?,?,?)",
                (source_id, layer["media_id"], layer["kind"]),
            )
            if exact:
                connection.executemany(
                    "INSERT INTO media_spans(source_id,start_char,end_char,start_ms,end_ms,"
                    "locator_json) VALUES(?,?,?,?,?,?)",
                    [
                        (source_id, s.start, s.end, s.start_ms, s.end_ms, json.dumps(s.locator))
                        for s in spans
                    ],
                )
            notes["truncated"] = truncated
            connection.execute(
                "UPDATE media_layers SET source_id=?,source_segments=?,notes_json=? WHERE id=?",
                (source_id, count, json.dumps(notes), layer["id"]),
            )
        return source_id, truncated

    def spans(self, source_id: str, start: int, end: int) -> list[sqlite3.Row]:
        return self._db.all(
            "SELECT * FROM media_spans WHERE source_id=? AND start_char<? AND end_char>?"
            " ORDER BY start_char",
            source_id,
            end,
            start,
        )

    def window(self, source_id: str, from_ms: int, to_ms: int) -> list[sqlite3.Row]:
        """Units on screen or spoken at any moment in the window, in time order."""
        return self._db.all(
            "SELECT * FROM media_spans WHERE source_id=? AND start_ms IS NOT NULL AND end_ms>=?"
            " AND start_ms<=? ORDER BY start_ms,start_char",
            source_id,
            from_ms,
            to_ms,
        )

    def where(self, source_id: str, start: int, end: int) -> dict[str, object] | None:
        """The locator of a character range of a stored source; None when it is unknown."""
        rows = self.spans(source_id, start, end)
        return combine([json.loads(row["locator_json"]) for row in rows]) if rows else None

    def text(self, source_id: str) -> str:
        row = self._db.one("SELECT artifact_id FROM sources WHERE id=?", source_id)
        if row is None:
            raise ToolFailure("the source is no longer stored", reason="SOURCE_MISSING")
        return self._artifacts.read(row["artifact_id"], limit=MAX_STORED_BYTES + 1024).decode()

    # -- evidence ----------------------------------------------------------------------------

    def cite(
        self, source_id: str, question: str, count: int, *, task_id: str, action_id: str
    ) -> list[dict[str, object]]:
        """The best passages for a question, each with its label and its locator."""
        cited = self._research.cite(
            source_id, question, task_id=task_id, action_id=action_id, count=count
        )
        evidence = self._research.evidence(task_id)
        shown: list[dict[str, object]] = []
        for passage in cited["passages"]:  # type: ignore[attr-defined]
            offsets = json.loads(evidence[int(str(passage["id"])[1:])]["locator_json"])
            where = self.where(source_id, int(offsets["start"]), int(offsets["end"]))
            shown.append({"id": passage["id"], "locator": where, "text": passage["text"]})
        return shown

    def quote(
        self, source_id: str, text: str, start: int, end: int, *, task_id: str, action_id: str
    ) -> dict[str, object]:
        """Label one exact slice of stored text. ``text`` is the stored source, never a caller's
        words, so the passage that is cited is always what is on disk."""
        passage = text[start:end]
        if not passage.strip():
            raise ToolFailure("the passage is empty", reason="SOURCE_MISSING")
        # Same numbering, table and hash as Research.cite: the label must mean the same thing.
        number = self._research._number(source_id, start, passage, task_id, action_id)
        return {"id": f"E{number}", "locator": self.where(source_id, start, end), "text": passage}

    # -- retention ---------------------------------------------------------------------------

    def listing(self) -> list[dict[str, object]]:
        rows = self._db.all("SELECT * FROM media_items ORDER BY used_utc DESC LIMIT 500")
        return [
            {
                "media_id": row["id"],
                "path": row["path"],
                "family": row["family"],
                "size": row["size_bytes"],
                "used_utc": row["used_utc"],
                "layers": [
                    {
                        "kind": layer["kind"],
                        "method": layer["method"],
                        "complete": bool(layer["complete"]),
                        "covered": layer["covered"],
                    }
                    for layer in self.layers(row["id"])
                ],
            }
            for row in rows
        ]

    def find(self, wanted: str) -> list[str]:
        """Items by id, or by any path their text was read from."""
        url = Path(wanted).as_uri() if Path(wanted).is_absolute() else None
        rows = self._db.all(
            "SELECT id FROM media_items WHERE id=?1 OR path=?1 OR id IN (SELECT m.media_id"
            " FROM media_sources m JOIN sources s ON s.id=m.source_id WHERE s.canonical_url=?2)",
            wanted,
            url,
        )
        return [str(row["id"]) for row in rows]

    def forget(self, media_id: str) -> dict[str, int]:
        """Delete everything derived from one file: its index, stored text and citations."""
        sources = [
            str(row["source_id"])
            for row in self._db.all(
                "SELECT source_id FROM media_sources WHERE media_id=?", media_id
            )
        ]
        files: list[Path] = []
        passages = 0
        try:
            texts: list[str] | None = [self.text(source_id) for source_id in sources]
        except SuarError, OSError, UnicodeDecodeError:
            texts = None  # cannot compare, so every quote from those tasks is blanked
        try:
            with self._db.tx() as connection:
                blank_copies(connection, sources, texts)
                connection.execute(
                    "UPDATE media_layers SET source_id=NULL WHERE media_id=?", (media_id,)
                )
                for source_id in sources:
                    passages += self._drop_source(connection, source_id, files)
                connection.execute("DELETE FROM media_items WHERE id=?", (media_id,))
        except sqlite3.IntegrityError as error:
            raise Conflict("other records still point at this file's passages") from error
        for path in files:
            path.unlink(missing_ok=True)
        return {"sources": len(sources), "passages": passages, "files": len(files)}

    def _drop_source(
        self, connection: sqlite3.Connection, source_id: str, files: list[Path]
    ) -> int:
        picked = "SELECT id FROM evidence WHERE source_id=?"
        for table in ("claim_evidence", "task_evidence"):
            connection.execute(
                f"DELETE FROM {table} WHERE evidence_id IN ({picked})",  # noqa: S608
                (source_id,),
            )
        passages = connection.execute(
            "DELETE FROM evidence WHERE source_id=?", (source_id,)
        ).rowcount
        connection.execute("DELETE FROM media_spans WHERE source_id=?", (source_id,))
        connection.execute("DELETE FROM media_sources WHERE source_id=?", (source_id,))
        row = self._db.one(
            "SELECT a.id,a.storage_path FROM sources s JOIN artifacts a ON a.id=s.artifact_id"
            " WHERE s.id=?",
            source_id,
        )
        connection.execute("DELETE FROM sources WHERE id=?", (source_id,))
        if row is None:
            return passages
        # The stored text goes too, unless something else (the same text from another file,
        # another feature's record) still refers to it.
        connection.execute("SAVEPOINT media_artifact")
        try:
            connection.execute("DELETE FROM artifact_refs WHERE artifact_id=?", (row["id"],))
            connection.execute("DELETE FROM artifacts WHERE id=?", (row["id"],))
        except sqlite3.IntegrityError:
            connection.execute("ROLLBACK TO media_artifact")
        else:
            files.append(self._paths.artifacts / str(row["storage_path"]))
        connection.execute("RELEASE media_artifact")
        return passages

    def prune(self, days: int) -> int:
        """Forget files that have not been used for ``days``. 0 keeps everything."""
        if days <= 0:
            return 0
        cutoff = after(self._db.clock(), -timedelta(days=days).total_seconds())
        stale = self._db.all("SELECT id FROM media_items WHERE used_utc<?", cutoff)
        for row in stale:
            self.forget(str(row["id"]))
        return len(stale)
