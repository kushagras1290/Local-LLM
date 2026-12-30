"""The memory record service (B27): provenance, supersession, retention and deletion.

Two ways in, kept apart on purpose. ``add``, ``correct``, ``confirm`` and ``import_records`` are
reached only from the owner's control socket. ``propose`` is the only write a tool can reach, and
it has no parameter that could mark a record as the owner's.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Iterable
from datetime import timedelta
from typing import Final

from suar.clock import from_iso, to_iso
from suar.errors import Conflict, InvalidRequest, NotFound
from suar.logs import log
from suar.memory import purge
from suar.memory.records import (
    ACTIVE,
    DERIVED,
    KINDS,
    OWNER,
    SUGGESTED,
    SUPERSEDED,
    MemoryRejected,
    MemorySettings,
    clean_content,
    proposal_id,
    public,
)
from suar.paths import AppPaths
from suar.redaction import contains_secret
from suar.storage.db import Database
from suar.storage.tasks import TaskStore, new_id

_logger = logging.getLogger("suar.memory")
MAX_PROVENANCE_STEPS: Final = 8
MAX_TARGET_CHARS: Final = 200
MAX_IMPORT_PROVENANCE_CHARS: Final = 2000
_TARGET_KEYS: Final = ("url", "path", "query", "argv")
STATES: Final = (SUGGESTED, ACTIVE, SUPERSEDED)


class MemoryStore:
    def __init__(
        self, database: Database, tasks: TaskStore, paths: AppPaths, settings: MemorySettings
    ) -> None:
        self._db = database
        self._tasks = tasks
        self._paths = paths
        self.settings = settings
        self.ledger = purge.Ledger(paths)
        # A correction, a confirmation and every index merge rewrite pages that hold memory text
        # long before anything is deleted, and a later deletion never visits those pages again.
        # So freed bytes are zeroed on every write of this connection, not only while deleting.
        self._zero_freed_bytes()
        # Records that came back with a restored snapshot and were removed again at startup.
        self.reintroduced = 0

    def _zero_freed_bytes(self) -> None:
        self._db.connection.execute("PRAGMA secure_delete = ON")

    # -- reading -----------------------------------------------------------------------------

    def get(self, memory_id: str) -> sqlite3.Row:
        row = self._db.one("SELECT * FROM memory_records WHERE id=?", memory_id)
        if row is None:
            raise NotFound(f"no memory {memory_id!r}")
        return row

    def in_scope(self, memory_id: str, scope_id: str) -> sqlite3.Row | None:
        """A record as a task may see it: one answer for "missing" and "in another scope"."""
        return self._db.one(
            "SELECT * FROM memory_records WHERE id=? AND scope_id=?", memory_id, scope_id
        )

    def history(self, memory_id: str) -> list[sqlite3.Row]:
        """Earlier wordings of a record, newest first."""
        return self._db.all(
            "WITH RECURSIVE chain(id,depth) AS (SELECT supersedes,1 FROM memories WHERE id=?"
            " UNION ALL SELECT m.supersedes,c.depth+1 FROM memories m JOIN chain c ON m.id=c.id)"
            " SELECT m.* FROM chain c JOIN memory_records m ON m.id=c.id ORDER BY c.depth",
            memory_id,
        )

    def successor(self, memory_id: str) -> str | None:
        row = self._db.one("SELECT id FROM memory_records WHERE supersedes=?", memory_id)
        return None if row is None else str(row["id"])

    def page(
        self,
        *,
        scope_id: str | None,
        states: tuple[str, ...],
        kind: str | None,
        before: int,
        limit: int,
    ) -> list[sqlite3.Row]:
        marks = ",".join("?" * len(states))
        return self._db.all(
            "SELECT * FROM memory_records WHERE (? IS NULL OR scope_id=?)"  # noqa: S608
            f" AND state IN ({marks}) AND (? IS NULL OR kind=?) AND (?=0 OR position<?)"
            " ORDER BY position DESC LIMIT ?",
            scope_id,
            scope_id,
            *states,
            kind,
            kind,
            before,
            before,
            limit,
        )

    def export_page(self, scope_id: str | None, after: int, limit: int) -> list[sqlite3.Row]:
        """Insertion order, so a record always follows the one it replaced."""
        return self._db.all(
            "SELECT * FROM memory_records WHERE (? IS NULL OR scope_id=?)"
            " AND position>? ORDER BY position LIMIT ?",
            scope_id,
            scope_id,
            after,
            limit,
        )

    def counts(self) -> dict[str, int]:
        rows = self._db.all(
            "SELECT state,origin,count(*) AS n FROM memory_records GROUP BY state,origin"
        )
        found = {f"{row['origin']}_{row['state']}".lower(): int(row["n"]) for row in rows}
        return dict(sorted(found.items()))

    def index_consistent(self) -> bool:
        """The search index should hold exactly the ACTIVE records."""
        row = self._db.one(
            "SELECT (SELECT count(*) FROM memory_fts) AS indexed,"
            " (SELECT count(*) FROM memory_records WHERE state='ACTIVE') AS active"
        )
        return row is not None and row["indexed"] == row["active"]

    # -- writing: the owner ------------------------------------------------------------------

    def _require_scope(self, scope_id: str) -> None:
        if self._db.one("SELECT 1 FROM scopes WHERE id=?", scope_id) is None:
            raise NotFound(f"no scope {scope_id!r}")

    def _require_room(self, scope_id: str) -> None:
        row = self._db.one(
            "SELECT count(*) AS n FROM memory_records WHERE scope_id=? AND state<>'SUPERSEDED'",
            scope_id,
        )
        if row is not None and row["n"] >= self.settings.max_records_per_scope:
            raise Conflict(
                f"scope {scope_id!r} already holds {row['n']} memories; delete some first",
                reason="MEMORY_FULL",
            )

    def _insert(
        self,
        connection: sqlite3.Connection,
        *,
        memory_id: str,
        scope_id: str,
        kind: str,
        content: str,
        origin: str,
        state: str,
        provenance: dict[str, object],
        confidence: float | None = None,
        supersedes: str | None = None,
        expires_utc: str | None = None,
    ) -> None:
        if kind not in KINDS:
            raise InvalidRequest(f"kind must be one of: {', '.join(KINDS)}")
        now = self._db.now()
        # The trust row goes first: once the record exists, nothing can make it the owner's.
        connection.execute(
            "INSERT INTO memory_trust(memory_id,origin,updated_utc) VALUES(?,?,?)",
            (memory_id, origin, now),
        )
        connection.execute(
            "INSERT INTO memories(id,scope_id,kind,content,provenance_json,confidence,supersedes,"
            "state,created_utc,expires_utc) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                memory_id,
                scope_id,
                kind,
                content,
                json.dumps(provenance, ensure_ascii=False, sort_keys=True),
                confidence,
                supersedes,
                state,
                now,
                expires_utc,
            ),
        )

    def _touch(self, connection: sqlite3.Connection, memory_id: str) -> None:
        connection.execute(
            "UPDATE memory_trust SET updated_utc=? WHERE memory_id=?", (self._db.now(), memory_id)
        )

    def _audit(self, kind: str, row: sqlite3.Row, **extra: object) -> None:
        """Who changed what, by id. Never the text."""
        self._tasks.emit(
            kind,
            {
                "memory_id": row["id"],
                "scope_id": row["scope_id"],
                "kind": row["kind"],
                "origin": row["origin"],
                "state": row["state"],
                **extra,
            },
        )

    def _expiry(self, days: int | None) -> str | None:
        return None if not days else to_iso(self._db.clock() + timedelta(days=days))

    def add(
        self,
        scope_id: str,
        content: str,
        kind: str = "fact",
        *,
        days: int | None = None,
        confidence_pct: int | None = None,
    ) -> sqlite3.Row:
        """A record the owner wrote. It is active at once and counts as the owner's words."""
        text = clean_content(content, self.settings.max_record_chars)
        memory_id = new_id("m")
        with self._db.tx() as connection:
            self._require_scope(scope_id)
            self._require_room(scope_id)
            self._insert(
                connection,
                memory_id=memory_id,
                scope_id=scope_id,
                kind=kind,
                content=text,
                origin=OWNER,
                state=ACTIVE,
                provenance={"author": "owner", "via": "owner command"},
                confidence=1.0 if confidence_pct is None else confidence_pct / 100,
                expires_utc=self._expiry(days),
            )
            row = self.get(memory_id)
            self._audit("memory.added", row)
        return row

    def correct(self, memory_id: str, content: str, kind: str | None = None) -> sqlite3.Row:
        """Replace a record with the owner's wording. The old one is kept as history."""
        text = clean_content(content, self.settings.max_record_chars)
        new = new_id("m")
        with self._db.tx() as connection:
            old = self.get(memory_id)
            if old["state"] == SUPERSEDED:
                current = self.successor(memory_id)
                raise Conflict(f"{memory_id} was already replaced by {current}; correct that one")
            connection.execute("UPDATE memories SET state='SUPERSEDED' WHERE id=?", (memory_id,))
            self._touch(connection, memory_id)
            self._insert(
                connection,
                memory_id=new,
                scope_id=old["scope_id"],
                kind=kind or old["kind"],
                content=text,
                origin=OWNER,
                state=ACTIVE,
                provenance={"author": "owner", "via": "correction", "corrects": memory_id},
                confidence=1.0,
                supersedes=memory_id,
                expires_utc=old["expires_utc"],
            )
            row = self.get(new)
            self._audit("memory.corrected", row, replaced=memory_id)
        return row

    def confirm(self, memory_id: str) -> sqlite3.Row:
        """Let a proposal be found by search. It stays DERIVED: confirming is not authoring."""
        with self._db.tx() as connection:
            row = self.get(memory_id)
            if row["state"] != SUGGESTED:
                raise Conflict(f"{memory_id} is {row['state']}, not a suggestion")
            provenance = json.loads(row["provenance_json"]) | {"confirmed_utc": self._db.now()}
            connection.execute(
                "UPDATE memories SET state='ACTIVE',provenance_json=? WHERE id=?",
                (json.dumps(provenance, ensure_ascii=False, sort_keys=True), row["id"]),
            )
            self._touch(connection, row["id"])
            row = self.get(memory_id)
            self._audit("memory.confirmed", row)
        return row

    # -- writing: tools ----------------------------------------------------------------------

    def _read_before(self, task_id: str) -> list[dict[str, object]]:
        """What the task had read when it proposed a memory: the likely source of the text."""
        rows = self._db.all(
            "SELECT a.tool_name,a.args_redacted_json,d.step FROM actions a"
            " JOIN action_details d ON d.action_id=a.id"
            " WHERE d.task_id=? AND a.state='SUCCEEDED' ORDER BY d.step DESC LIMIT ?",
            task_id,
            MAX_PROVENANCE_STEPS,
        )
        found: list[dict[str, object]] = []
        for row in reversed(rows):
            entry: dict[str, object] = {"step": row["step"], "tool": row["tool_name"]}
            args = json.loads(row["args_redacted_json"])
            target = next((args[key] for key in _TARGET_KEYS if key in args), None)
            if target is not None:
                entry["target"] = str(target)[:MAX_TARGET_CHARS]
            found.append(entry)
        return found

    def check_proposal(self, scope_id: str, content: str, kind: str) -> str:
        """Everything that can be refused before the action is journaled. No side effects."""
        text = clean_content(content, self.settings.max_record_chars)
        if kind not in KINDS:
            raise InvalidRequest(f"kind must be one of: {', '.join(KINDS)}")
        if self._duplicate(scope_id, text) is None:
            row = self._db.one(
                "SELECT count(*) AS n FROM memory_records WHERE scope_id=? AND state='SUGGESTED'",
                scope_id,
            )
            if row is not None and row["n"] >= self.settings.max_suggestions_per_scope:
                raise Conflict(
                    "too many unconfirmed memories are waiting for the owner's review",
                    reason="SUGGESTIONS_FULL",
                )
            self._require_room(scope_id)
        return text

    def _duplicate(self, scope_id: str, text: str) -> sqlite3.Row | None:
        return self._db.one(
            "SELECT * FROM memory_records WHERE scope_id=? AND content=? AND state<>'SUPERSEDED'"
            " ORDER BY position LIMIT 1",
            scope_id,
            text,
        )

    def propose(
        self, scope_id: str, content: str, kind: str, *, task_id: str, action_id: str
    ) -> tuple[sqlite3.Row, bool]:
        """Store what a task wants remembered: DERIVED and SUGGESTED, whatever the caller says.

        Returns the record and whether it is new. Nothing a task writes is found by search until
        the owner confirms it, and no confirmation makes it the owner's words.
        """
        with self._db.tx() as connection:
            text = self.check_proposal(scope_id, content, kind)
            memory_id = proposal_id(action_id)
            existing = self._db.one("SELECT * FROM memory_records WHERE id=?", memory_id)
            existing = existing or self._duplicate(scope_id, text)
            if existing is not None:
                return existing, False
            self._insert(
                connection,
                memory_id=memory_id,
                scope_id=scope_id,
                kind=kind,
                content=text,
                origin=DERIVED,
                state=SUGGESTED,
                provenance={
                    "author": "model",
                    "via": "memory.remember",
                    "task_id": task_id,
                    "action_id": action_id,
                    "read_before": self._read_before(task_id),
                },
            )
            row = self.get(memory_id)
            self._tasks.emit(
                "memory.proposed",
                {"memory_id": memory_id, "scope_id": scope_id, "kind": kind},
                task_id=task_id,
                action_id=action_id,
            )
        return row, True

    # -- deletion ----------------------------------------------------------------------------

    def _erase[T](self, work: Callable[[sqlite3.Connection], T]) -> tuple[T, bool]:
        """Run a deleting transaction so that the text does not survive in the database files.

        Freed bytes are zeroed (see ``__init__``), the search index is merged (deleted words
        otherwise stay in its older segments) and the write-ahead log, which still holds the old
        pages, is emptied. Returns the result and whether the log could be emptied.
        """
        connection = self._db.connection
        nested = connection.in_transaction
        self._zero_freed_bytes()
        with self._db.tx() as transaction:
            result = work(transaction)
        purge.optimize_index(connection)
        cleared = False
        if not nested:
            busy = connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
            cleared = busy == 0
        return result, cleared

    def _remove(
        self, connection: sqlite3.Connection, entry: purge.Purge, *, record: bool
    ) -> dict[str, int]:
        """Delete rows and their journal copies. The ledger line is written before the commit:
        if the commit then fails, the next start finishes the deletion instead of losing it."""
        counts = purge.apply(connection, [entry])
        if record:
            self.ledger.append(entry)
        return counts

    def _older_copies(self) -> dict[str, object]:
        entries, _ = self.ledger.read()
        return purge.survey(self._paths, entries)

    def delete(
        self, memory_id: str, *, reason: str, scope_id: str | None = None
    ) -> dict[str, object]:
        """Delete a record and every earlier wording it replaced.

        ``scope_id`` is set when a task asks: a record in another scope does not exist for it.
        """
        row = self.get(memory_id) if scope_id is None else self.in_scope(memory_id, scope_id)
        if row is None:
            raise NotFound(f"no memory {memory_id!r} in this scope")

        def work(connection: sqlite3.Connection) -> dict[str, int]:
            ids = purge.with_earlier_revisions(connection, [memory_id])
            entry = purge.Purge(self._db.now(), reason, ids=tuple(sorted(ids)))
            return self._remove(connection, entry, record=True)

        counts, cleared = self._erase(work)
        self._tasks.emit(
            "memory.deleted",
            {"memory_id": memory_id, "scope_id": row["scope_id"], "reason": reason, **counts},
        )
        return {**counts, "log_emptied": cleared, "older_copies": self._older_copies()}

    def purge_all(self, scope_id: str | None) -> dict[str, object]:
        """Delete every record, in one scope or in all of them (RB13)."""
        if scope_id is not None:
            self._require_scope(scope_id)

        def work(connection: sqlite3.Connection) -> dict[str, int]:
            now = self._db.now()
            entry = purge.Purge(now, "OWNER_PURGE", before_utc=now, scope_id=scope_id)
            return self._remove(connection, entry, record=True)

        counts, cleared = self._erase(work)
        self._tasks.emit("memory.purged", {"scope_id": scope_id, **counts})
        return {**counts, "log_emptied": cleared, "older_copies": self._older_copies()}

    def _cutoff(self, days: int) -> str:
        return to_iso(self._db.clock() - timedelta(days=days))

    def retention_due(self) -> dict[str, list[str]]:
        """Ids each retention class would remove now."""
        settings = self.settings
        classes: dict[str, tuple[str, tuple[object, ...]]] = {
            "expired": ("expires_utc IS NOT NULL AND expires_utc<=?", (self._db.now(),)),
        }
        timed = (
            ("suggested", settings.suggested_days, "state='SUGGESTED' AND created_utc<=?"),
            (
                "superseded",
                settings.superseded_days,
                "state='SUPERSEDED' AND coalesce(updated_utc,created_utc)<=?",
            ),
            (
                "derived",
                settings.derived_days,
                "state='ACTIVE' AND origin='DERIVED' AND created_utc<=?",
            ),
            ("owner", settings.owner_days, "state='ACTIVE' AND origin='OWNER' AND created_utc<=?"),
        )
        for name, days, condition in timed:
            if days:
                classes[name] = (condition, (self._cutoff(days),))
        return {
            name: [
                str(row["id"])
                for row in self._db.all(f"SELECT id FROM memory_records WHERE {condition}", *params)  # noqa: S608
            ]
            for name, (condition, params) in classes.items()
        }

    def apply_retention(self) -> dict[str, int]:
        """The daily pass. Not written to the ledger: after a restore it simply runs again."""
        due = self.retention_due()
        wanted = {memory_id for ids in due.values() for memory_id in ids}
        if not wanted:
            return {name: 0 for name in due} | {"deleted": 0}

        def work(connection: sqlite3.Connection) -> dict[str, int]:
            entry = purge.Purge(self._db.now(), "RETENTION", ids=tuple(sorted(wanted)))
            return self._remove(connection, entry, record=False)

        counts, _ = self._erase(work)
        result = {name: len(ids) for name, ids in due.items()} | counts
        self._tasks.emit("memory.expired", result)
        return result

    def reapply_purges(self) -> int:
        """Remove deleted records that a restored snapshot brought back. Runs at startup."""
        entries, damaged = self.ledger.read()
        if damaged:
            log(_logger, logging.WARNING, "memory.ledger_damaged", unreadable_lines=damaged)
        if not entries or not purge.matching(self._db.connection, entries):
            return 0

        def work(connection: sqlite3.Connection) -> dict[str, int]:
            return purge.apply(connection, entries)

        counts, _ = self._erase(work)
        self.reintroduced = counts["deleted"]
        self._tasks.emit("memory.purge_reapplied", counts)
        log(_logger, logging.WARNING, "memory.purge_reapplied", **counts)
        return self.reintroduced

    def scrub_snapshots(self) -> dict[str, object]:
        """Remove deleted records from every older copy SUAR made."""
        entries, _ = self.ledger.read()
        scrubbed: list[dict[str, object]] = []
        for snapshot in purge.snapshots(self._paths) if entries else []:
            removed = purge.scrub_snapshot(snapshot, entries, self._db.now())
            if removed:
                scrubbed.append({"snapshot": snapshot.name, "records_removed": removed})
        self._tasks.emit("memory.snapshots_scrubbed", {"snapshots": len(scrubbed)})
        return {"scrubbed": scrubbed, "older_copies": purge.survey(self._paths, entries)}

    def reindex(self) -> int:
        """Rebuild the search index from the records (B28: when the index is damaged)."""
        with self._db.tx() as connection:
            connection.execute("DELETE FROM memory_fts")
            connection.execute(
                "INSERT INTO memory_fts(memory_id,content)"
                " SELECT id,content FROM memory_records WHERE state='ACTIVE'"
            )
        row = self._db.one("SELECT count(*) AS n FROM memory_fts")
        return int(row["n"]) if row else 0

    # -- export and import -------------------------------------------------------------------

    def import_records(
        self,
        records: Iterable[dict[str, object]],
        *,
        scope_id: str | None,
        trusted: bool,
        id_map: dict[str, str],
    ) -> dict[str, object]:
        """Bring exported records back in under new ids.

        ``trusted`` is the owner saying the file is their own export: origin and state are kept.
        Otherwise everything arrives as an unconfirmed DERIVED suggestion, whatever the file
        claims. ``id_map`` carries old-to-new ids from earlier batches of the same file.
        """
        mapping = dict(id_map)
        counts = {"imported": 0, "duplicates": 0, "refused": 0, "unknown_scope": 0, "expired": 0}
        now = self._db.clock()
        with self._db.tx() as connection:
            for record in records:
                target = scope_id or str(record["scope_id"])
                if self._db.one("SELECT 1 FROM scopes WHERE id=?", target) is None:
                    counts["unknown_scope"] += 1
                    continue
                expires = record.get("expires_utc")
                if expires is not None and from_iso(str(expires)) <= now:
                    counts["expired"] += 1
                    continue
                try:
                    text = clean_content(str(record["content"]), self.settings.max_record_chars)
                    self._require_room(target)
                except MemoryRejected, Conflict:
                    counts["refused"] += 1
                    continue
                state = str(record["state"])
                same = self._same(target, text, state)
                if same is not None:
                    # Later records of the file may still name this one as their predecessor.
                    mapping[str(record["memory_id"])] = str(same["id"])
                    counts["duplicates"] += 1
                    continue
                origin = str(record["origin"]) if trusted else DERIVED
                if not trusted and state == ACTIVE:
                    state = SUGGESTED
                new = new_id("m")
                self._insert(
                    connection,
                    memory_id=new,
                    scope_id=target,
                    kind=str(record["kind"]),
                    content=text,
                    origin=origin,
                    state=state,
                    provenance=self._import_provenance(record, trusted),
                    confidence=self._confidence(record.get("confidence_pct")),
                    supersedes=self._mapped_parent(mapping, record.get("supersedes"), target),
                    expires_utc=None if expires is None else str(expires),
                )
                mapping[str(record["memory_id"])] = new
                counts["imported"] += 1
        self._tasks.emit("memory.imported", {**counts, "trusted": trusted})
        return {**counts, "id_map": mapping}

    def _same(self, scope_id: str, text: str, state: str) -> sqlite3.Row | None:
        """A record this import would only repeat: same scope and text, history or current."""
        if state != SUPERSEDED:
            return self._duplicate(scope_id, text)
        return self._db.one(
            "SELECT * FROM memory_records WHERE scope_id=? AND content=? AND state='SUPERSEDED'"
            " ORDER BY position LIMIT 1",
            scope_id,
            text,
        )

    @staticmethod
    def _confidence(value: object) -> float | None:
        return None if value is None else int(str(value)) / 100

    def _mapped_parent(self, mapping: dict[str, str], old: object, scope_id: str) -> str | None:
        """The imported predecessor, when there is one in the same scope without a successor."""
        parent = mapping.get(str(old)) if old is not None else None
        if parent is None or self.in_scope(parent, scope_id) is None:
            return None
        return None if self.successor(parent) else parent

    @staticmethod
    def _import_provenance(record: dict[str, object], trusted: bool) -> dict[str, object]:
        provenance: dict[str, object] = {
            "via": "import",
            "trusted_import": trusted,
            "imported_from": record["memory_id"],
            "original_created_utc": record["created_utc"],
            "original_origin": record["origin"],
        }
        original = record.get("provenance")
        encoded = json.dumps(original, ensure_ascii=False)
        if isinstance(original, dict) and len(encoded) <= MAX_IMPORT_PROVENANCE_CHARS:
            if not contains_secret(original):
                provenance["original"] = original
        author = original.get("author") if isinstance(original, dict) else None
        provenance["author"] = (
            "owner" if trusted and record["origin"] == OWNER else str(author or "unknown")
        )
        return provenance

    def exported(self, rows: list[sqlite3.Row]) -> list[dict[str, object]]:
        return [public(row) for row in rows]
