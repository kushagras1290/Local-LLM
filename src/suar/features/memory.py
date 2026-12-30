"""Memory (P5-01, P5-02, P5-04): the plug that wires the record service into the supervisor.

The control-socket methods here are the owner's side. A record written through ``memory.add`` or
``memory.correct`` is the owner's own text and may be shown to the planner. Tools get the store's
``propose`` and nothing else that writes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, Field

from suar.errors import Conflict, InvalidRequest, NotFound, StorageError, SuarError
from suar.features import Add, Feature, Nested, Services
from suar.logs import log
from suar.memory import purge, transfer
from suar.memory.embeddings import HelperEmbedder
from suar.memory.records import (
    ACTIVE,
    HARD_MAX_CHARS,
    KINDS,
    MAX_QUERY_CHARS,
    SUGGESTED,
    SUPERSEDED,
    Kind,
    MemorySettings,
    public,
)
from suar.memory.retrieval import Retrieval
from suar.memory.store import MemoryStore
from suar.memory.tools import MemoryForget, MemoryId, MemoryRemember, MemorySearch
from suar.paths import AppPaths, write_private
from suar.storage.db import connect
from suar.supervisor.ipc import Method, Params

_logger = logging.getLogger("suar.memory")
NAME: Final = "memory"
EXPORT_ROWS: Final = 500
Result = dict[str, object]
Identifier = Annotated[str, Field(min_length=1, max_length=128)]
Content = Annotated[str, Field(min_length=1, max_length=HARD_MAX_CHARS)]
StateFilter = Literal["current", "active", "suggested", "superseded", "all"]
STATES: Final[dict[str, tuple[str, ...]]] = {
    "current": (ACTIVE, SUGGESTED),
    "active": (ACTIVE,),
    "suggested": (SUGGESTED,),
    "superseded": (SUPERSEDED,),
    "all": (ACTIVE, SUGGESTED, SUPERSEDED),
}
BACKUP_NOTE: Final = (
    "Backups and data directories set aside by a restore are separate copies. Deleting here does"
    " not change them. 'suar memory scrub-backups' removes deleted memories from them; if one is"
    " restored before that, SUAR deletes the same memories again when it starts."
)


class Empty(Params):
    pass


class AddParams(Params):
    scope_id: Identifier
    content: Content
    kind: Kind = "fact"
    days: Annotated[int, Field(ge=1, le=36500)] | None = None
    confidence_pct: Annotated[int, Field(ge=0, le=100)] | None = None


class ListParams(Params):
    scope_id: Identifier | None = None
    state: StateFilter = "current"
    kind: Kind | None = None
    before: Annotated[int, Field(ge=0)] = 0
    limit: Annotated[int, Field(ge=1, le=100)] = 50


class IdParams(Params):
    memory_id: MemoryId


class SearchParams(Params):
    scope_id: Identifier
    query: Annotated[str, Field(min_length=2, max_length=MAX_QUERY_CHARS)]
    limit: Annotated[int, Field(ge=1, le=20)] | None = None


class CorrectParams(Params):
    memory_id: MemoryId
    content: Content
    kind: Kind | None = None


class PurgeParams(Params):
    scope_id: Identifier | None = None
    # Typed out by the client, so that no default or stray call can empty memory.
    confirm: Literal["PURGE"]


class ScrubParams(Params):
    confirm: Literal["SCRUB"]


class RetentionParams(Params):
    apply: bool = False


class ExportParams(Params):
    scope_id: Identifier | None = None
    after: Annotated[int, Field(ge=0)] = 0


class ImportParams(Params):
    records: Annotated[list[transfer.ExportedRecord], Field(min_length=1, max_length=500)]
    scope_id: Identifier | None = None
    trusted: bool = False
    id_map: Annotated[dict[str, MemoryId], Field(default_factory=dict, max_length=500)]


def _page(rows: list[sqlite3.Row], asked: int) -> tuple[list[Result], int | None]:
    """As many records as fit in one frame, and the cursor for the next page if there is one."""
    records: list[Result] = []
    size = 0
    for row in rows:
        record = public(row)
        weight = len(json.dumps(record, ensure_ascii=False).encode())
        if records and size + weight > transfer.PAGE_BYTES:
            break
        records.append(record)
        size += weight
    more = len(records) < len(rows) or len(rows) == asked
    return records, int(rows[len(records) - 1]["position"]) if more and records else None


class _Methods:
    """The owner's control-socket methods. Each one is a short synchronous database call."""

    def __init__(self, services: Services, store: MemoryStore, retrieval: Retrieval) -> None:
        self._services = services
        self._store = store
        self._retrieval = retrieval

    def table(self) -> dict[str, Method]:
        return {
            "memory.add": Method(AddParams, self.add),
            "memory.list": Method(ListParams, self.list_),
            "memory.get": Method(IdParams, self.get),
            "memory.search": Method(SearchParams, self.search),
            "memory.correct": Method(CorrectParams, self.correct),
            "memory.confirm": Method(IdParams, self.confirm),
            "memory.delete": Method(IdParams, self.delete),
            "memory.purge_all": Method(PurgeParams, self.purge_all),
            "memory.export": Method(ExportParams, self.export),
            "memory.import": Method(ImportParams, self.import_),
            "memory.retention": Method(RetentionParams, self.retention),
            "memory.backups": Method(Empty, self.backups),
            "memory.scrub_backups": Method(ScrubParams, self.scrub_backups),
            "memory.reindex": Method(Empty, self.reindex),
        }

    async def add(self, params: BaseModel) -> Result:
        assert isinstance(params, AddParams)  # noqa: S101 - guaranteed by Method
        row = self._store.add(
            params.scope_id,
            params.content,
            params.kind,
            days=params.days,
            confidence_pct=params.confidence_pct,
        )
        return {"memory": public(row)}

    async def list_(self, params: BaseModel) -> Result:
        assert isinstance(params, ListParams)  # noqa: S101
        rows = self._store.page(
            scope_id=params.scope_id,
            states=STATES[params.state],
            kind=params.kind,
            before=params.before,
            limit=params.limit,
        )
        records, cursor = _page(rows, params.limit)
        return {"memories": records, "next_before": cursor}

    async def get(self, params: BaseModel) -> Result:
        assert isinstance(params, IdParams)  # noqa: S101
        row = self._store.get(params.memory_id)
        return {
            "memory": public(row),
            "replaced_by": self._store.successor(params.memory_id),
            "earlier_wordings": [public(item) for item in self._store.history(params.memory_id)],
        }

    async def search(self, params: BaseModel) -> Result:
        assert isinstance(params, SearchParams)  # noqa: S101
        limit = params.limit or self._store.settings.search_results
        hits = await self._retrieval.hybrid(params.scope_id, params.query, limit, asyncio.Event())
        return {
            "results": [
                {"rank": hit.rank, "matched_by": hit.matched_by, **public(hit.row)} for hit in hits
            ]
        }

    async def correct(self, params: BaseModel) -> Result:
        assert isinstance(params, CorrectParams)  # noqa: S101
        row = self._store.correct(params.memory_id, params.content, params.kind)
        return {"memory": public(row), "replaced": params.memory_id}

    async def confirm(self, params: BaseModel) -> Result:
        assert isinstance(params, IdParams)  # noqa: S101
        return {"memory": public(self._store.confirm(params.memory_id))}

    async def delete(self, params: BaseModel) -> Result:
        assert isinstance(params, IdParams)  # noqa: S101
        result = self._store.delete(params.memory_id, reason="OWNER_DELETE")
        return {**result, "note": BACKUP_NOTE}

    async def purge_all(self, params: BaseModel) -> Result:
        assert isinstance(params, PurgeParams)  # noqa: S101
        return {**self._store.purge_all(params.scope_id), "note": BACKUP_NOTE}

    async def export(self, params: BaseModel) -> Result:
        assert isinstance(params, ExportParams)  # noqa: S101
        rows = self._store.export_page(params.scope_id, params.after, EXPORT_ROWS)
        records, cursor = _page(rows, EXPORT_ROWS)
        if cursor is None:
            self._services.tasks.emit("memory.exported", {"scope_id": params.scope_id})
        return {
            "records": records,
            "next_after": cursor,
            "exported_utc": self._services.database.now(),
        }

    async def import_(self, params: BaseModel) -> Result:
        assert isinstance(params, ImportParams)  # noqa: S101
        if params.scope_id is not None and not self._services.database.one(
            "SELECT 1 FROM scopes WHERE id=?", params.scope_id
        ):
            raise NotFound(f"no scope {params.scope_id!r}")
        return self._store.import_records(
            [record.model_dump(mode="json") for record in params.records],
            scope_id=params.scope_id,
            trusted=params.trusted,
            id_map=dict(params.id_map),
        )

    async def retention(self, params: BaseModel) -> Result:
        assert isinstance(params, RetentionParams)  # noqa: S101
        settings = self._store.settings
        applied = self._store.apply_retention() if params.apply else None
        return {
            "classes_days": {
                "suggested": settings.suggested_days,
                "superseded": settings.superseded_days,
                "derived": settings.derived_days,
                "owner": settings.owner_days,
            },
            "note": "0 keeps that class until you delete it. A record's own expiry always applies.",
            "records": self._store.counts(),
            "due_now": {name: len(ids) for name, ids in self._store.retention_due().items()},
            "applied": applied,
        }

    async def backups(self, _: BaseModel) -> Result:
        entries, damaged = self._store.ledger.read()
        found = await asyncio.to_thread(purge.survey, self._services.paths, entries)
        return {**found, "deletions_recorded": len(entries), "ledger_unreadable_lines": damaged}

    async def scrub_backups(self, params: BaseModel) -> Result:
        assert isinstance(params, ScrubParams)  # noqa: S101
        entries, _ = self._store.ledger.read()
        paths, now = self._services.paths, self._services.database.now()

        def work() -> list[Result]:
            done: list[Result] = []
            for snapshot in purge.snapshots(paths) if entries else []:
                removed = purge.scrub_snapshot(snapshot, entries, now)
                if removed:
                    done.append({"snapshot": snapshot.name, "records_removed": removed})
            return done

        # Snapshots are separate files with their own connections, so this can leave the loop.
        scrubbed = await asyncio.to_thread(work)
        self._services.tasks.emit("memory.snapshots_scrubbed", {"snapshots": len(scrubbed)})
        remaining = await asyncio.to_thread(purge.survey, paths, entries)
        return {"scrubbed": scrubbed, "older_copies": remaining}

    async def reindex(self, _: BaseModel) -> Result:
        return {"indexed": self._store.reindex()}


def _doctor(paths: AppPaths, ledger: purge.Ledger) -> list[Result]:
    """Runs on another thread, so it reads through a connection of its own."""
    checks: list[Result] = []
    try:
        with closing(connect(paths.database, read_only=True)) as connection:
            options = {str(row[0]) for row in connection.execute("PRAGMA compile_options")}
            row = connection.execute(
                "SELECT (SELECT count(*) FROM memory_fts) AS indexed,"
                " (SELECT count(*) FROM memories WHERE state='ACTIVE') AS active"
            ).fetchone()
        fts = "ENABLE_FTS5" in options
        checks.append(
            {
                "check": "memory fts5",
                "status": "PASS" if fts else "FAIL",
                "detail": f"SQLite {sqlite3.sqlite_version}",
            }
        )
        same = row["indexed"] == row["active"]
        detail = f"{row['indexed']} indexed, {row['active']} active"
        checks.append(
            {
                "check": "memory index",
                "status": "PASS" if same else "FAIL",
                "detail": detail if same else f"{detail}; run: suar memory reindex",
            }
        )
    except sqlite3.Error as error:
        checks.append({"check": "memory index", "status": "FAIL", "detail": f"unusable: {error}"})
    try:
        entries, damaged = ledger.read()
        private = not ledger.path.exists() or not ledger.path.stat().st_mode & 0o077
        ok = private and not damaged
        detail = f"{len(entries)} deletions recorded"
        if damaged:
            detail += f", {damaged} unreadable lines"
        if not private:
            detail += "; file is readable by others"
        checks.append(
            {"check": "memory ledger", "status": "PASS" if ok else "FAIL", "detail": detail}
        )
    except StorageError as error:
        checks.append({"check": "memory ledger", "status": "FAIL", "detail": error.message})
    return checks


def build(services: Services) -> Feature:
    settings = services.settings(NAME, MemorySettings)
    store = MemoryStore(services.database, services.tasks, services.paths, settings)
    embedder = HelperEmbedder(services.config, services.paths)
    retrieval = Retrieval(services.database, settings, embedder)
    if not settings.embeddings:
        # Vectors are derived from record text: none are kept while the option is off.
        with services.database.tx() as connection:
            connection.execute("DELETE FROM memory_vectors")
    ledger_error: str | None = None
    try:
        # A restored snapshot may hold records the owner deleted after it was taken.
        store.reapply_purges()
    except StorageError as error:
        ledger_error = error.message
        log(_logger, logging.ERROR, "memory.ledger_unreadable")

    def context(task_id: str, objective: str) -> list[str]:
        try:
            scope_id = str(services.tasks.get(task_id)["scope_id"])
            return retrieval.owner_notes(scope_id, objective)
        except (SuarError, sqlite3.Error) as error:
            # Planning goes on without notes rather than failing the task.
            log(_logger, logging.ERROR, "memory.context_failed", error=type(error).__name__)
            return []

    def daily() -> None:
        try:
            removed = store.apply_retention()
            if removed["deleted"]:
                log(_logger, logging.INFO, "memory.retention", **removed)
        except (SuarError, sqlite3.Error) as error:
            log(_logger, logging.ERROR, "memory.retention_failed", error=type(error).__name__)

    def status() -> Result:
        counts = store.counts()
        return {
            "records": counts,
            "awaiting_confirmation": counts.get("derived_suggested", 0),
            "index_consistent": store.index_consistent(),
            "removed_again_after_restore": store.reintroduced,
            "ledger_error": ledger_error,
            "embeddings": "on" if settings.embeddings else "off",
        }

    def doctor() -> list[Result]:
        checks = _doctor(services.paths, store.ledger)
        if settings.embeddings:
            ready = embedder.available()
            checks.append(
                {
                    "check": "memory embeddings",
                    "status": "PASS" if ready else "FAIL",
                    "detail": "helper built"
                    if ready
                    else "helper missing; run scripts/build_helper.sh memory (search uses words)",
                }
            )
        return checks

    return Feature(
        NAME,
        tools=(MemorySearch(store, retrieval), MemoryRemember(store), MemoryForget(store)),
        methods=_Methods(services, store, retrieval).table(),
        context=context,
        daily=daily,
        status=status,
        doctor=doctor,
    )


# -- command line --------------------------------------------------------------------------------


def _say(text: object) -> None:
    from suar.cli import printable

    sys.stdout.write(f"{printable(text)}\n")


def _show(value: object) -> None:
    _say(json.dumps(value, indent=2, ensure_ascii=False))


def _client(paths: AppPaths) -> Any:
    from suar.client import Client

    return Client(paths)


def _line(record: dict[str, Any]) -> str:
    text = " ".join(str(record["content"]).split())
    expires = f" expires {record['expires_utc'][:10]}" if record["expires_utc"] else ""
    return (
        f"{record['memory_id']}  {record['state']:<10} {record['origin']:<7} {record['kind']:<10}"
        f" [{record['scope_id']}]{expires}  {text[:100]}"
    )


def cmd_add(options: Any, paths: AppPaths) -> int:
    with _client(paths) as client:
        reply = client.call(
            "memory.add",
            scope_id=options.scope,
            content=options.text,
            kind=options.kind,
            days=options.days,
            confidence_pct=options.confidence,
        )
    _say(_line(reply["memory"]))
    return 0


def cmd_list(options: Any, paths: AppPaths) -> int:
    before: int | None = 0
    found: list[dict[str, Any]] = []
    with _client(paths) as client:
        while before is not None:
            page = client.call(
                "memory.list",
                scope_id=options.scope,
                state=options.state,
                kind=options.kind,
                before=before,
            )
            found += page["memories"]
            before = page["next_before"]
    if options.json:
        _show(found)
    else:
        for record in found:
            _say(_line(record))
        if not found:
            _say("No memories.")
    return 0


def cmd_show(options: Any, paths: AppPaths) -> int:
    with _client(paths) as client:
        _show(client.call("memory.get", memory_id=options.id))
    return 0


def cmd_search(options: Any, paths: AppPaths) -> int:
    with _client(paths) as client:
        reply = client.call(
            "memory.search", scope_id=options.scope, query=options.query, limit=options.limit
        )
    for record in reply["results"]:
        _say(f"{record['rank']}. {_line(record)}")
    if not reply["results"]:
        _say("Nothing matches.")
    return 0


def cmd_correct(options: Any, paths: AppPaths) -> int:
    with _client(paths) as client:
        reply = client.call(
            "memory.correct", memory_id=options.id, content=options.text, kind=options.kind
        )
    _say(f"Replaced {reply['replaced']} with:")
    _say(_line(reply["memory"]))
    return 0


def cmd_confirm(options: Any, paths: AppPaths) -> int:
    with _client(paths) as client:
        reply = client.call("memory.confirm", memory_id=options.id)
    _say(_line(reply["memory"]))
    _say("Searchable now. It stays marked as not written by you.")
    return 0


def _report_deletion(reply: dict[str, Any]) -> None:
    _say(
        f"Deleted {reply['deleted']} record(s); blanked {reply['journal_copies_blanked']}"
        " copies in task history."
    )
    if not reply["log_emptied"]:
        _say("The database log could not be emptied yet; it clears at the next checkpoint.")
    older = reply["older_copies"]
    for item in older["holding"]:
        _say(f"  still in {item['snapshot']}: {item['deleted_records_still_held']} record(s)")
    for name in older["unreadable"]:
        _say(f"  could not check {name}")
    if older["holding"] or older["unreadable"]:
        _say(reply["note"])


def cmd_delete(options: Any, paths: AppPaths) -> int:
    with _client(paths) as client:
        _report_deletion(client.call("memory.delete", memory_id=options.id))
    return 0


def cmd_purge_all(options: Any, paths: AppPaths) -> int:
    where = f"scope {options.scope}" if options.scope else "every scope"
    if not options.yes:
        _say(f"This permanently deletes all memories in {where}. Export first if unsure:")
        _say("  suar memory export FILE")
        _say("Run again with --yes to delete.")
        return 2
    with _client(paths) as client:
        _report_deletion(client.call("memory.purge_all", scope_id=options.scope, confirm="PURGE"))
    return 0


def cmd_export(options: Any, paths: AppPaths) -> int:
    target = Path(options.file).expanduser().absolute()
    if target.exists() and not options.force:
        raise Conflict(f"{target} already exists; choose another name or pass --force")
    records: list[dict[str, object]] = []
    after: int | None = 0
    stamp = ""
    with _client(paths) as client:
        while after is not None:
            page = client.call("memory.export", scope_id=options.scope, after=after)
            records += page["records"]
            after, stamp = page["next_after"], page["exported_utc"]
    body = json.dumps(
        transfer.document(records, options.scope, stamp), indent=2, ensure_ascii=False
    )
    try:
        write_private(target, body.encode())
    except OSError as error:
        raise InvalidRequest(f"cannot write {target}: {error.strerror}") from error
    _say(f"Wrote {len(records)} record(s) to {target} (readable only by you).")
    return 0


def cmd_import(options: Any, paths: AppPaths) -> int:
    source = Path(options.file).expanduser()
    try:
        if source.stat().st_size > transfer.MAX_FILE_BYTES:
            raise InvalidRequest("the file is too large to be a memory export")
        text = source.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise InvalidRequest(f"cannot read {source}") from error
    records = transfer.parse(text)
    mapping: dict[str, str] = {}
    totals: dict[str, int] = {}
    with _client(paths) as client:
        for batch in transfer.batches(records):
            parents = {str(record["supersedes"]) for record in batch if record["supersedes"]}
            reply = client.call(
                "memory.import",
                records=batch,
                scope_id=options.scope,
                trusted=options.trusted,
                id_map={old: new for old, new in mapping.items() if old in parents},
            )
            mapping |= reply.pop("id_map")
            for name, count in reply.items():
                totals[name] = totals.get(name, 0) + int(count)
    _show(totals)
    if not options.trusted and totals.get("imported"):
        _say("Imported as unconfirmed suggestions. Review: suar memory list --state suggested")
    return 0


def cmd_retention(options: Any, paths: AppPaths) -> int:
    with _client(paths) as client:
        _show(client.call("memory.retention", apply=options.apply))
    return 0


def cmd_backups(options: Any, paths: AppPaths) -> int:
    with _client(paths) as client:
        reply = client.call("memory.backups")
    _show(reply)
    if reply["holding"]:
        _say(BACKUP_NOTE)
    return 0


def cmd_scrub_backups(options: Any, paths: AppPaths) -> int:
    if not options.yes:
        _say("This rewrites older backups so that they no longer hold deleted memories.")
        _say("Run again with --yes.")
        return 2
    with _client(paths) as client:
        _show(client.call("memory.scrub_backups", confirm="SCRUB"))
    return 0


def cmd_reindex(options: Any, paths: AppPaths) -> int:
    with _client(paths) as client:
        _show(client.call("memory.reindex"))
    return 0


def cli(commands: Any, add: Add, nested: Nested) -> None:
    group = nested("memory", "See, correct and delete what SUAR remembers")
    child = add(group, "add", cmd_add, "Save a note you wrote yourself")
    child.add_argument("text")
    child.add_argument("--scope", required=True, help="the scope whose tasks may use it")
    child.add_argument("--kind", choices=KINDS, default="fact")
    child.add_argument("--days", type=int, help="delete it after this many days")
    child.add_argument("--confidence", type=int, metavar="PERCENT")
    child = add(group, "list", cmd_list, "List memories")
    child.add_argument("--scope")
    child.add_argument("--state", choices=tuple(STATES), default="current")
    child.add_argument("--kind", choices=KINDS)
    child.add_argument("--json", action="store_true")
    add(group, "show", cmd_show, "Show one memory with its history").add_argument("id")
    child = add(group, "search", cmd_search, "Search one scope the way a task would")
    child.add_argument("query")
    child.add_argument("--scope", required=True)
    child.add_argument("--limit", type=int)
    child = add(group, "correct", cmd_correct, "Replace a memory with your own wording")
    child.add_argument("id")
    child.add_argument("text")
    child.add_argument("--kind", choices=KINDS)
    add(group, "confirm", cmd_confirm, "Let a suggested memory be found by search").add_argument(
        "id"
    )
    add(group, "delete", cmd_delete, "Delete a memory and its earlier wordings").add_argument("id")
    child = add(group, "export", cmd_export, "Write memories to a private file")
    child.add_argument("file")
    child.add_argument("--scope")
    child.add_argument("--force", action="store_true", help="replace an existing file")
    child = add(group, "import", cmd_import, "Read memories from an export file")
    child.add_argument("file")
    child.add_argument("--scope", help="put every record in this scope")
    child.add_argument(
        "--trusted",
        action="store_true",
        help="the file is your own export: keep who wrote each record. Without this, everything"
        " arrives as an unconfirmed suggestion",
    )
    child = add(group, "purge-all", cmd_purge_all, "Delete every memory")
    child.add_argument("--scope")
    child.add_argument("--yes", action="store_true")
    child = add(group, "retention", cmd_retention, "Show retention classes and what is due")
    child.add_argument("--apply", action="store_true", help="delete what is due now")
    add(group, "backups", cmd_backups, "Show older copies that still hold deleted memories")
    child = add(group, "scrub-backups", cmd_scrub_backups, "Remove deleted memories from backups")
    child.add_argument("--yes", action="store_true")
    add(group, "reindex", cmd_reindex, "Rebuild the search index")
