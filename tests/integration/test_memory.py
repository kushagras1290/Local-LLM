"""P5 memory: records, correction, retrieval, retention, export and deletion that is real."""

from __future__ import annotations

import argparse
import array
import asyncio
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from conftest import Harness, call
from suar.config import Config
from suar.errors import Conflict, InvalidRequest, NotFound, StorageError, ToolFailure
from suar.features import memory as plug
from suar.memory import benchmark, embeddings, purge, retrieval, transfer
from suar.memory.records import MemoryRejected, MemorySettings, clean_content
from suar.memory.retrieval import Retrieval, match_expression, stem, terms
from suar.memory.store import MemoryStore
from suar.paths import AppPaths
from suar.storage import backup
from suar.storage.db import Database
from suar.storage.scopes import ScopeStore
from suar.storage.tasks import TaskStore

Build = Callable[..., Harness]
Run = Callable[[Any], Any]

# Words that occur nowhere else in the database, so finding them proves a copy survived.
MARKER = "The zanzibarquokka nests at 7731 Xylophonia Street"
NEEDLES = (b"zanzibarquokka", b"Xylophonia", b"xylophonia")
SECOND = "Remember the plumbuswidget invoice for Quillfeather Ltd"
SECOND_NEEDLES = (b"plumbuswidget", b"Quillfeather", b"quillfeather")


def with_memory(config: Config, **settings: object) -> Config:
    return config.model_copy(update={"features": {"memory": settings}})


def files(paths: AppPaths) -> bytes:
    """Every byte of the live database, including its write-ahead log."""
    return b"".join(item.read_bytes() for item in sorted(paths.data.glob("suar.db*")))


async def add(h: Harness, text: str, scope: str = "s", **extra: object) -> str:
    reply = await h.rpc("memory.add", scope_id=scope, content=text, **extra)
    return str(reply["memory"]["memory_id"])


async def search(h: Harness, query: str, scope: str = "s") -> list[dict[str, Any]]:
    """Search the way a task does, through the tool and the broker."""
    task = await h.submit(("memory.search", {"query": query}), scope_id=scope)
    assert await h.settle(task) == "SUCCEEDED", await h.report(task)
    result = (await h.report(task))["actions"][0]["result"]
    assert result["untrusted"] is True
    found: list[dict[str, Any]] = result["results"]
    return found


def feature(h: Harness) -> Any:
    return next(item for item in h.sup.features if item.name == "memory")


def all_kinds(h: Harness) -> list[str]:
    return [row["kind"] for row in h.sup.tasks.events_after(None, 0, 1000)]


# -- records, correction, restart ------------------------------------------------------------


def test_a_correction_replaces_the_record_and_survives_restart(harness: Build, run: Run) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant()
            first = await add(h, "The staging server is rebuilt every Monday.")
            reply = await h.rpc(
                "memory.correct",
                memory_id=first,
                content="The staging server is rebuilt every Thursday.",
            )
            second = reply["memory"]["memory_id"]
            assert reply["memory"]["supersedes"] == first
            with pytest.raises(Conflict, match="already replaced"):
                await h.rpc("memory.correct", memory_id=first, content="Friday.")
        # A new supervisor on the same files: nothing is held in memory.
        async with harness() as h:
            shown = await h.rpc("memory.get", memory_id=second)
            assert shown["memory"]["state"] == "ACTIVE" and shown["memory"]["origin"] == "OWNER"
            assert [item["memory_id"] for item in shown["earlier_wordings"]] == [first]
            assert shown["earlier_wordings"][0]["state"] == "SUPERSEDED"
            assert (await h.rpc("memory.get", memory_id=first))["replaced_by"] == second
            found = await search(h, "staging server rebuilt")
            assert [item["id"] for item in found] == [second]
            assert "Thursday" in found[0]["text"] and found[0]["written_by"] == "owner"
            listed = (await h.rpc("memory.list"))["memories"]
            assert [item["memory_id"] for item in listed] == [second]
            everything = (await h.rpc("memory.list", state="all"))["memories"]
            assert {item["memory_id"] for item in everything} == {first, second}
            assert {"memory.added", "memory.corrected"} <= set(all_kinds(h))

    run(scenario())


def test_records_carry_provenance_kind_scope_confidence_and_times(harness: Build, run: Run) -> None:
    replies = (
        call("memory.remember", content="Tom owns the pipeline.", kind="fact"),
        call("finish", summary="Saved.", evidence=[1]),
    )

    async def scenario() -> None:
        async with harness(*replies) as h:
            await h.grant()
            owned = await add(h, "I prefer short answers.", kind="preference", confidence_pct=80)
            record = (await h.rpc("memory.get", memory_id=owned))["memory"]
            assert record["provenance"]["author"] == "owner"
            assert (record["kind"], record["scope_id"]) == ("preference", "s")
            assert record["confidence_pct"] == 80 and record["created_utc"].endswith("Z")
            task = await h.submit(program=[], objective="note who owns the pipeline")
            assert await h.settle(task) == "SUCCEEDED", await h.report(task)
            proposed = (await h.rpc("memory.list", state="suggested"))["memories"]
            assert len(proposed) == 1
            origin = proposed[0]["provenance"]
            action = h.sup.broker.actions(task)[0]["id"]
            assert proposed[0]["origin"] == "DERIVED" and proposed[0]["confidence_pct"] is None
            assert (origin["author"], origin["task_id"], origin["action_id"]) == (
                "model",
                task,
                action,
            )
            with pytest.raises(ValidationError, match="kind"):
                await h.rpc("memory.add", scope_id="s", content="x", kind="rumour")
            with pytest.raises(NotFound):
                await h.rpc("memory.add", scope_id="no-such-scope", content="x")

    run(scenario())


def test_a_proposal_is_not_searchable_until_the_owner_confirms_it(
    harness: Build, run: Run, config: Config
) -> None:
    async def scenario() -> None:
        async with harness(config=with_memory(config, max_suggestions_per_scope=2)) as h:
            await h.grant()
            text = "The release checklist lives in docs/release.md."
            task = await h.submit(("memory.remember", {"content": text, "kind": "procedure"}))
            assert await h.settle(task) == "SUCCEEDED", await h.report(task)
            result = (await h.report(task))["actions"][0]["result"]
            assert result["state"] == "SUGGESTED" and "suar memory confirm" in result["next"]
            assert await search(h, "release checklist") == []
            # Saying it twice does not store it twice.
            again = await h.submit(("memory.remember", {"content": text}))
            assert await h.settle(again) == "SUCCEEDED"
            repeat = (await h.report(again))["actions"][0]["result"]
            assert repeat["already_known"] and repeat["memory_id"] == result["memory_id"]
            confirmed = await h.rpc("memory.confirm", memory_id=result["memory_id"])
            assert confirmed["memory"]["state"] == "ACTIVE"
            assert confirmed["memory"]["origin"] == "DERIVED"
            found = await search(h, "release checklist")
            assert found[0]["written_by"] == "not the owner"
            with pytest.raises(Conflict):
                await h.rpc("memory.confirm", memory_id=result["memory_id"])
            # The review queue is capped.
            for index in range(2):
                extra = await h.submit(("memory.remember", {"content": f"Queued note {index}."}))
                assert await h.settle(extra) == "SUCCEEDED"
            flood = await h.submit(("memory.remember", {"content": "One note too many."}))
            assert await h.settle(flood) == "FAILED"
            assert "review" in (await h.report(flood))["summary"]

    run(scenario())


# -- deletion --------------------------------------------------------------------------------


def test_deletion_leaves_nothing_in_the_table_the_index_or_the_files(
    harness: Build, run: Run, paths: AppPaths
) -> None:
    # The model proposes the second note. (A program's steps are the owner's own request and
    # stay in task history: see "what deletion does not reach" in docs/phases/memory.md.)
    replies = (
        call("memory.remember", content=SECOND),
        call("finish", summary="Proposed a note.", evidence=[1]),
    )

    async def scenario() -> None:
        async with harness(*replies) as h:
            await h.grant()
            await add(h, "An unrelated note about gardens and invoices.")
            first = await add(h, MARKER)
            current = (await h.rpc("memory.correct", memory_id=first, content=f"{MARKER}, flat 2"))[
                "memory"
            ]["memory_id"]
            proposal = await h.submit(program=[], objective="note the supplier")
            assert await h.settle(proposal) == "SUCCEEDED", await h.report(proposal)
            proposed = (await h.report(proposal))["actions"][0]["result"]["memory_id"]
            await h.rpc("memory.confirm", memory_id=proposed)
            # A task reads both, so the journal and its report hold copies.
            reader = await h.submit(("memory.search", {"query": "nests street invoice"}))
            assert await h.settle(reader) == "SUCCEEDED"
            assert MARKER in json.dumps(await h.report(reader))
            before = files(paths)
            assert all(needle in before for needle in (*NEEDLES, *SECOND_NEEDLES))

            gone = await h.rpc("memory.delete", memory_id=current)
            assert gone["deleted"] == 2, "the earlier wording goes with the current one"
            assert gone["journal_copies_blanked"] == 1 and gone["log_emptied"]
            assert (await h.rpc("memory.delete", memory_id=proposed))["deleted"] == 1

            for memory_id in (first, current, proposed):
                with pytest.raises(NotFound):
                    await h.rpc("memory.get", memory_id=memory_id)
            found = await search(h, "nests street invoice gardens")
            assert [item["text"] for item in found] == [
                "An unrelated note about gardens and invoices."
            ]
            db = h.sup.database
            assert (
                db.one("SELECT 1 FROM memory_fts WHERE memory_fts MATCH 'zanzibarquokka'") is None
            )
            assert db.one("SELECT 1 FROM memory_fts WHERE content LIKE '%plumbuswidget%'") is None
            assert db.one("SELECT count(*) AS n FROM memory_fts")["n"] == 1
            report = json.dumps(await h.report(reader))
            assert "zanzibarquokka" not in report and purge.MARK in report
            assert "plumbuswidget" not in json.dumps(await h.report(proposal))
            after = files(paths)
            left = [needle for needle in (*NEEDLES, *SECOND_NEEDLES) if needle in after]
            assert left == [], f"deleted text is still in the database files: {left}"
            events = json.dumps(
                [row["payload_json"] for row in h.sup.tasks.events_after(None, 0, 1000)]
            )
            assert "zanzibarquokka" not in events and "memory.deleted" in all_kinds(h)
        # Still gone after a restart, and the files are still clean.
        async with harness() as h:
            assert await search(h, "nests street") == []
            assert not any(needle in files(paths) for needle in NEEDLES)

    run(scenario())


def test_an_earlier_wording_does_not_linger_in_freed_pages(
    harness: Build, run: Run, paths: AppPaths
) -> None:
    """Correcting and confirming rewrite rows long before anything is deleted. The bytes those
    rewrites free must be zeroed then, because the later deletion never touches them again."""

    async def scenario() -> None:
        async with harness() as h:
            await h.grant()
            first = await add(h, MARKER)
            await add(h, "The staging database runs on port 5544.")
            current = (await h.rpc("memory.correct", memory_id=first, content=SECOND))["memory"][
                "memory_id"
            ]
            for number in range(300):
                await add(h, f"Filler note number {number} about nothing in particular.")
            assert (await h.rpc("memory.delete", memory_id=current))["deleted"] == 2
            after = files(paths)
            left = [needle for needle in (*NEEDLES, *SECOND_NEEDLES) if needle in after]
            assert left == [], f"deleted text is still in the database files: {left}"

    run(scenario())


def test_purge_all_empties_one_scope_and_blanks_pending_text(
    harness: Build, run: Run, paths: AppPaths
) -> None:
    replies = (
        call("memory.remember", content=SECOND),
        call("finish", summary="Proposed a note.", evidence=[1]),
    )

    async def scenario() -> None:
        async with harness(*replies) as h:
            await h.grant()
            await h.grant(scope_id="other")
            kept = await add(h, "A note in the other scope.", scope="other")
            await add(h, MARKER)
            task = await h.submit(program=[], objective="note the supplier")
            assert await h.settle(task) == "SUCCEEDED"
            with pytest.raises(ValidationError, match="confirm"):
                await h.rpc("memory.purge_all", scope_id="s")
            reply = await h.rpc("memory.purge_all", scope_id="s", confirm="PURGE")
            assert reply["deleted"] == 2 and reply["journal_copies_blanked"] == 1
            assert (await h.rpc("memory.list", state="all"))["memories"][0]["memory_id"] == kept
            data = files(paths)
            assert not any(needle in data for needle in (*NEEDLES, *SECOND_NEEDLES))
            everything = await h.rpc("memory.purge_all", confirm="PURGE")
            assert everything["deleted"] == 1
            assert (await h.rpc("memory.list", state="all"))["memories"] == []
            assert feature(h).status()["records"] == {}

    run(scenario())


def test_a_restored_backup_does_not_bring_deleted_memories_back(
    harness: Build, run: Run, paths: AppPaths
) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant()
            doomed = await add(h, MARKER)
            kept = await add(h, "A note the owner keeps.")
            snapshot = Path((await h.rpc("backup.create"))["path"])
        # Restoring sets the live data directory aside: a second older copy.
        assert backup.restore(paths, snapshot) is not None
        async with harness() as h:
            reply = await h.rpc("memory.delete", memory_id=doomed)
            holding = {
                item["snapshot"]: item["deleted_records_still_held"]
                for item in reply["older_copies"]["holding"]
            }
            assert len(holding) == 2 and set(holding.values()) == {1}
            assert f"backups/{snapshot.name}" in holding and "scrub-backups" in reply["note"]
            assert any(name.startswith("data.replaced-") for name in holding)
            assert not any(needle in files(paths) for needle in NEEDLES)
            assert NEEDLES[0] in (snapshot / "suar.db").read_bytes(), "the backup still has it"
        # The owner restores the old backup. The deletion is applied again at startup.
        backup.restore(paths, snapshot)
        async with harness() as h:
            assert feature(h).status()["removed_again_after_restore"] == 1
            with pytest.raises(NotFound):
                await h.rpc("memory.get", memory_id=doomed)
            assert (await h.rpc("memory.get", memory_id=kept))["memory"]["state"] == "ACTIVE"
            assert not any(needle in files(paths) for needle in NEEDLES)
            assert "memory.purge_reapplied" in all_kinds(h)
            listed = await h.rpc("memory.backups")
            assert len(listed["holding"]) == 2 and listed["deletions_recorded"] == 1
            with pytest.raises(ValidationError, match="confirm"):
                await h.rpc("memory.scrub_backups")
            scrubbed = await h.rpc("memory.scrub_backups", confirm="SCRUB")
            assert len(scrubbed["scrubbed"]) == 2
            assert scrubbed["older_copies"]["holding"] == []
        # The scrubbed backup still verifies, still restores, and no longer holds the text.
        manifest = backup.verify(snapshot)
        assert purge.SCRUBBED_KEY in manifest
        for copy in (snapshot / "suar.db", *paths.root.glob("data.replaced-*/suar.db*")):
            assert not any(needle in copy.read_bytes() for needle in NEEDLES), copy
        with closing(sqlite3.connect(snapshot / "suar.db")) as connection:
            rows = connection.execute("SELECT id FROM memories").fetchall()
            assert rows == [(kept,)]
        backup.restore(paths, snapshot)
        async with harness() as h:
            assert feature(h).status()["removed_again_after_restore"] == 0
            assert (await h.rpc("memory.get", memory_id=kept))["memory"]["content"]

    run(scenario())


def test_the_deletion_ledger_holds_ids_only_and_tolerates_damage(paths: AppPaths) -> None:
    ledger = purge.Ledger(paths)
    ledger.append(purge.Purge("2026-12-28T00:00:00.000000Z", "OWNER_DELETE", ids=("m-1", "m-2")))
    ledger.append(
        purge.Purge(
            "2026-12-28T00:00:01.000000Z",
            "OWNER_PURGE",
            before_utc="2026-12-28T00:00:01.000000Z",
            scope_id="s",
        )
    )
    with ledger.path.open("a") as stream:
        stream.write('{"v":1,"at":"torn wri')
    entries, damaged = ledger.read()
    assert damaged == 1 and [entry.ids for entry in entries] == [("m-1", "m-2"), ()]
    assert entries[1].scope_id == "s" and entries[1].before_utc
    assert ledger.path.stat().st_mode & 0o777 == 0o600
    ledger.path.unlink()
    ledger.path.mkdir()
    with pytest.raises(StorageError):
        ledger.read()


# -- retention -------------------------------------------------------------------------------


def test_retention_classes_are_enforced_by_the_daily_pass(
    harness: Build, run: Run, config: Config
) -> None:
    chosen = with_memory(config, suggested_days=7, superseded_days=30, derived_days=60)

    async def scenario() -> None:
        async with harness(config=chosen) as h:
            await h.grant()
            keep = await add(h, "An old note the owner wrote: kept, owner_days is 0.")
            old = await add(h, "First wording.")
            new = (await h.rpc("memory.correct", memory_id=old, content="Second wording."))[
                "memory"
            ]["memory_id"]
            brief = await add(h, "Valid for one day.", days=1)
            ids = {}
            for name in ("stale suggestion", "fresh suggestion", "old confirmed", "new confirmed"):
                task = await h.submit(("memory.remember", {"content": f"A {name}."}))
                assert await h.settle(task) == "SUCCEEDED"
                ids[name] = (await h.report(task))["actions"][0]["result"]["memory_id"]
            for name in ("old confirmed", "new confirmed"):
                await h.rpc("memory.confirm", memory_id=ids[name])
            shown = await h.rpc("memory.retention")
            assert shown["classes_days"] == {
                "suggested": 7,
                "superseded": 30,
                "derived": 60,
                "owner": 0,
            }
            assert sum(shown["due_now"].values()) == 0
            feature(h).daily()
            assert len((await h.rpc("memory.list", state="all"))["memories"]) == 8

            def age(memory_id: str, column: str, days: int) -> None:
                with h.sup.database.tx() as connection:
                    table, key = (
                        ("memory_trust", "memory_id")
                        if column == "updated_utc"
                        else ("memories", "id")
                    )
                    connection.execute(
                        f"UPDATE {table} SET {column}=strftime('%Y-%m-%dT%H:%M:%fZ','now',?)"
                        f" WHERE {key}=?",
                        (f"-{days} days", memory_id),
                    )

            age(keep, "created_utc", 4000)
            age(ids["stale suggestion"], "created_utc", 8)
            age(ids["old confirmed"], "created_utc", 61)
            age(old, "updated_utc", 31)
            age(brief, "expires_utc", 1)
            due = (await h.rpc("memory.retention"))["due_now"]
            assert due == {"expired": 1, "suggested": 1, "superseded": 1, "derived": 1}
            feature(h).daily()
            left = {m["memory_id"] for m in (await h.rpc("memory.list", state="all"))["memories"]}
            assert left == {keep, new, ids["fresh suggestion"], ids["new confirmed"]}
            assert (await h.rpc("memory.get", memory_id=new))["earlier_wordings"] == []
            assert "memory.expired" in all_kinds(h)

    run(scenario())


def test_an_expired_record_is_not_retrieved_even_before_the_daily_pass(
    harness: Build, run: Run
) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant()
            brief = await add(h, "The door code is valid this week.", kind="preference", days=1)
            task = await h.submit(("memory.search", {"query": "door code"}))
            assert await h.settle(task) == "SUCCEEDED"
            assert len(feature(h).context(task, "door code")) == 1
            with h.sup.database.tx() as connection:
                connection.execute(
                    "UPDATE memories SET expires_utc='2020-01-01T00:00:00.000000Z' WHERE id=?",
                    (brief,),
                )
            assert await search(h, "door code") == []
            assert feature(h).context(task, "door code") == []

    run(scenario())


def test_wrong_settings_stop_the_supervisor(config: Config, paths: AppPaths) -> None:
    from suar.errors import ConfigError

    for wrong in ({"suggested_days": -1}, {"search_results": 0}, {"retention": 5}):
        with pytest.raises(ConfigError, match=r"features\.memory\."):
            Harness(with_memory(config, **wrong), paths)


# -- retrieval -------------------------------------------------------------------------------


def test_search_is_ranked_and_bounded_for_a_small_context(
    harness: Build, run: Run, config: Config
) -> None:
    chosen = with_memory(config, search_results=3, search_chars=1000, max_record_chars=2000)

    async def scenario() -> None:
        async with harness(config=chosen) as h:
            await h.grant()
            best = await add(h, "Rotate the TLS certificate with scripts/renew_cert.sh.")
            for index in range(6):
                await add(h, f"Certificate note {index}. " + "padding words " * 120)
            await add(h, "Unrelated: recycling is collected on Tuesdays.")
            task = await h.submit(
                ("memory.search", {"query": "rotating TLS certificates", "limit": 9})
            )
            assert await h.settle(task) == "SUCCEEDED"
            result = (await h.report(task))["actions"][0]["result"]
            texts = [item["text"] for item in result["results"]]
            assert result["results"][0]["id"] == best, "the closest match ranks first"
            assert len(texts) <= 3 and sum(map(len, texts)) <= 1000
            assert result["left_out"] >= 1 and result["results"][1]["clipped"]
            assert all(len(text) <= retrieval.PER_RESULT_CHARS for text in texts)
            # No words, no results: a search is never a dump of everything.
            for empty in ("??", "--", "  ..  "):
                assert await search(h, empty) == []
            assert await search(h, "zebra") == []

    run(scenario())


def test_query_text_cannot_reach_fts_syntax() -> None:
    assert terms("the AND of it") == ["the", "and", "of", "it"], "kept when nothing else is left"
    assert terms("the port") == ["port"]
    assert terms('scripts/release.sh "NEAR(" memory_id:* -x') == [
        "scripts",
        "release",
        "sh",
        "near",
        "memory",
        "id",
    ]
    assert match_expression(terms('" OR memory_id:ab* OR "')) == '"memory"* OR "id" OR "ab"'
    assert match_expression(["release", "sh"]) == '"release"* OR "sh"'
    assert stem("deployments") == stem("deployed") == "deploy" and stem("bus") == "bus"
    assert terms("") == [] and terms("?!") == []


def test_search_falls_back_to_a_scan_when_the_index_is_unusable(
    harness: Build, run: Run, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant()
            wanted = await add(h, "The boiler is serviced every October.")
            await add(h, "Recycling is collected on Tuesdays.")
            with monkeypatch.context() as patch:
                patch.setattr(retrieval, "match_expression", lambda *_, **__: 'broken "')
                found = await search(h, "boiler serviced")
            assert [item["id"] for item in found] == [wanted]
            # An index that lost its rows is reported by doctor and rebuilt on request.
            with h.sup.database.tx() as connection:
                connection.execute("DELETE FROM memory_fts")
            assert await search(h, "boiler serviced") == []
            checks = {row["check"]: row for row in feature(h).doctor()}
            assert checks["memory index"]["status"] == "FAIL"
            assert checks["memory fts5"]["status"] == "PASS"
            assert (await h.rpc("memory.reindex"))["indexed"] == 2
            assert len(await search(h, "boiler serviced")) == 1
            checks = {row["check"]: row["status"] for row in feature(h).doctor()}
            assert set(checks.values()) == {"PASS"}

    run(scenario())


def test_the_benchmark_holds_for_search_by_words() -> None:
    """The numbers recorded in docs/phases/memory.md, as a regression guard."""
    with benchmark.bench() as bench:
        exact = benchmark.evaluate(bench.lexical(prefixes=False), bench.scope_of, repeats=1)
        stems = benchmark.evaluate(bench.lexical(prefixes=True), bench.scope_of, repeats=1)
    assert exact["exact"]["recall_at_5"] == 1.0 and exact["variant"]["recall_at_5"] < 0.7
    assert stems["exact"]["recall_at_5"] == 1.0 and stems["variant"]["recall_at_5"] == 1.0
    assert stems["exact"]["mrr"] == 1.0
    assert stems["negative"]["mean_results_returned"] == 0
    assert stems["cross_scope_results"] == 0 and exact["cross_scope_results"] == 0
    assert stems["paraphrase"]["recall_at_5"] < 0.2, "words alone do not find paraphrases"


# -- optional embeddings ---------------------------------------------------------------------


class FakeEmbedder:
    """Three topics on three axes. Records every text it was asked to embed."""

    TOPICS = (("coffee", "flat white", "drink"), ("router", "wi-fi"), ("payroll", "salar"))

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.model = "fake-1"
        self.fail = False

    async def embed(
        self, texts: list[str], cancel: asyncio.Event
    ) -> tuple[str, list[array.array[float] | None]]:
        if self.fail:
            raise ToolFailure("the embedding helper did not answer", reason="EMBED_FAILED")
        self.asked += texts
        found: list[array.array[float] | None] = []
        for text in texts:
            axes = [float(any(word in text.lower() for word in topic)) for topic in self.TOPICS]
            found.append(embeddings.unit(axes))
        return self.model, found


@pytest.fixture
def stack(paths: AppPaths) -> Iterator[tuple[MemoryStore, Database, FakeEmbedder]]:
    database = Database(paths.database)
    try:
        database.migrate()
        for scope in ("home", "work"):
            ScopeStore(database).create({"scope_id": scope})
        tasks = TaskStore(database, Config(schema_version=1))
        store = MemoryStore(database, tasks, paths, MemorySettings(embeddings=True))
        yield store, database, FakeEmbedder()
    finally:
        database.close()


def test_meaning_fills_only_the_slots_words_left_and_stays_in_scope(
    stack: tuple[MemoryStore, Database, FakeEmbedder], run: Run
) -> None:
    store, database, fake = stack
    coffee = store.add("home", "I take a flat white with oat milk.")["id"]
    router = store.add("home", "Hold the router button for ten seconds.")["id"]
    store.add("home", "The piano tuner comes in spring.")
    store.add("work", "Payroll runs on the 25th; salaries are confidential.")
    found = Retrieval(database, store.settings, fake)
    stop = asyncio.Event()

    async def scenario() -> None:
        hits = await found.hybrid("home", "what do I like to drink", 5, stop)
        assert [(hit.row["id"], hit.matched_by) for hit in hits] == [(coffee, "meaning")]
        assert not any("Payroll" in text for text in fake.asked), "other scopes are never embedded"
        assert database.one("SELECT count(*) AS n FROM memory_vectors")["n"] == 3
        asked = len(fake.asked)
        await found.hybrid("home", "something to drink", 5, stop)
        assert len(fake.asked) == asked + 1, "record vectors are cached; the query is not"
        assert database.one("SELECT 1 FROM memory_vectors WHERE memory_id='query'") is None
        # Words come first, and a full page of word matches never calls the helper.
        mixed = await found.hybrid("home", "router drink", 5, stop)
        assert [(hit.row["id"], hit.matched_by) for hit in mixed] == [
            (router, "words"),
            (coffee, "meaning"),
        ]
        asked = len(fake.asked)
        assert len(await found.hybrid("home", "router", 1, stop)) == 1 and len(fake.asked) == asked
        # A query about another scope's topic finds nothing here.
        assert await found.hybrid("home", "salary payroll", 5, stop) == []
        assert await found.hybrid("home", "?!", 5, stop) == []
        # Vectors go when the record is corrected or deleted.
        store.correct(coffee, "I take black tea now.")
        assert database.one("SELECT 1 FROM memory_vectors WHERE memory_id=?", coffee) is None
        store.delete(router, reason="OWNER_DELETE")
        assert database.one("SELECT 1 FROM memory_vectors WHERE memory_id=?", router) is None
        # A new model revision invalidates what was cached.
        fake.model = "fake-2"
        await found.hybrid("home", "anything to drink", 5, stop)
        models = {row["model"] for row in database.all("SELECT model FROM memory_vectors")}
        assert models <= {"fake-2"}
        # If the helper fails, search by words still answers.
        fake.fail = True
        assert [hit.matched_by for hit in await found.hybrid("home", "piano drink", 5, stop)] == [
            "words"
        ]
        # With the option off the helper is never used.
        off = Retrieval(database, MemorySettings(), fake)
        fake.fail, asked = False, len(fake.asked)
        assert await off.hybrid("home", "what do I like to drink", 5, stop) == []
        assert len(fake.asked) == asked

    run(scenario())


def test_vectors_are_dropped_when_the_option_is_off(
    harness: Build, run: Run, config: Config
) -> None:
    async def scenario() -> None:
        async with harness(config=with_memory(config, embeddings=True)) as h:
            await h.grant()
            memory_id = await add(h, "A note.")
            with h.sup.database.tx() as connection:
                connection.execute(
                    "INSERT INTO memory_vectors(memory_id,model,dimension,vector)"
                    " VALUES(?,'m',1,x'0000803f')",
                    (memory_id,),
                )
            assert feature(h).status()["embeddings"] == "on"
        async with harness() as h:
            assert h.sup.database.one("SELECT count(*) AS n FROM memory_vectors")["n"] == 0
            assert feature(h).status()["embeddings"] == "off"

    run(scenario())


# -- input limits, export and import ---------------------------------------------------------


def test_oversize_and_malformed_input_is_refused_not_cut(
    harness: Build, run: Run, config: Config
) -> None:
    async def scenario() -> None:
        async with harness(config=with_memory(config, max_record_chars=100)) as h:
            await h.grant()
            with pytest.raises(MemoryRejected, match="at most 100") as caught:
                await add(h, "x" * 101)
            assert caught.value.details["reason"] == "TOO_LARGE"
            with pytest.raises(ValidationError, match="content"):
                await add(h, "x" * 8001)
            for bad in ("   ", "bell\x07", "nul\x00byte", "\x1b[2Jcleared"):
                with pytest.raises(MemoryRejected):
                    await add(h, bad)
            with pytest.raises(ValidationError, match="query"):
                await h.rpc("memory.search", scope_id="s", query="q" * 201)
            # The same limits through the tools: refused before anything is journaled as run.
            for arguments in (
                {"content": "y" * 101},
                {"content": "y" * 9000},
                {"content": "fine", "kind": "rumour"},
                {"content": "fine", "origin": "OWNER"},
                {"content": "bell\x07"},
            ):
                task = await h.submit(("memory.remember", arguments))
                assert await h.settle(task) == "FAILED", arguments
                assert "action.started" not in h.kinds(task)
            task = await h.submit(("memory.search", {"query": "q" * 201}))
            assert await h.settle(task) == "FAILED"
            task = await h.submit(("memory.forget", {"memory_id": "../../etc/passwd"}))
            assert await h.settle(task) == "FAILED"
            assert (await h.rpc("memory.list", state="all"))["memories"] == []
            assert clean_content("  cafe\u0301 \n", 10) == "café"

    run(scenario())


def test_the_scope_record_limit_is_enforced(harness: Build, run: Run, config: Config) -> None:
    async def scenario() -> None:
        async with harness(config=with_memory(config, max_records_per_scope=2)) as h:
            await h.grant()
            await add(h, "One.")
            await add(h, "Two.")
            with pytest.raises(Conflict, match="delete some"):
                await add(h, "Three.")

    run(scenario())


def test_export_and_import_round_trip_through_the_real_socket(
    harness: Build, run: Run, paths: AppPaths, base: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = base / "export.json"

    def options(**values: object) -> argparse.Namespace:
        return argparse.Namespace(**values)

    async def scenario() -> None:
        async with harness() as h:
            await h.grant()
            await h.grant(scope_id="other")
            old = await add(h, "The dentist is Dr. Okafor.")
            await h.rpc("memory.correct", memory_id=old, content="The dentist is Dr. Adeyemi.")
            await add(h, "Prefer vegetarian recipes.", kind="preference", confidence_pct=70)
            await add(h, "A note in another scope with ünïcödé.", scope="other", days=30)
            task = await h.submit(("memory.remember", {"content": "Bins go out on Monday."}))
            assert await h.settle(task) == "SUCCEEDED"
            before = (await h.rpc("memory.list", state="all"))["memories"]

            assert (
                await asyncio.to_thread(
                    plug.cmd_export, options(file=str(target), scope=None, force=False), paths
                )
                == 0
            )
            assert target.stat().st_mode & 0o777 == 0o600
            with pytest.raises(Conflict, match="already exists"):
                plug.cmd_export(options(file=str(target), scope=None, force=False), paths)
            document = json.loads(target.read_text())
            assert document["count"] == 5 and document["format"] == transfer.FORMAT
            assert document["records"] == sorted(before, key=lambda item: item["created_utc"])
            assert transfer.parse(target.read_text()) == document["records"]

            await h.rpc("memory.purge_all", confirm="PURGE")
            imported = options(file=str(target), scope=None, trusted=True)
            assert await asyncio.to_thread(plug.cmd_import, imported, paths) == 0
            after = (await h.rpc("memory.list", state="all"))["memories"]

            def shape(records: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
                return sorted(
                    (
                        item["scope_id"],
                        item["kind"],
                        item["content"],
                        item["origin"],
                        item["state"],
                        item["confidence_pct"],
                        item["expires_utc"],
                        item["supersedes"] is not None,
                    )
                    for item in records
                )

            assert shape(after) == shape(before)
            assert not {item["memory_id"] for item in after} & {
                item["memory_id"] for item in before
            }
            current = next(item for item in after if "Adeyemi" in item["content"])
            earlier = (await h.rpc("memory.get", memory_id=current["memory_id"]))[
                "earlier_wordings"
            ]
            assert [item["content"] for item in earlier] == ["The dentist is Dr. Okafor."]
            assert current["provenance"]["via"] == "import"
            # Importing the same file again adds nothing.
            await asyncio.to_thread(plug.cmd_import, imported, paths)
            assert len((await h.rpc("memory.list", state="all"))["memories"]) == 5
            # A second scope export holds exactly that scope.
            scoped = base / "other.json"
            await asyncio.to_thread(
                plug.cmd_export, options(file=str(scoped), scope="other", force=False), paths
            )
            assert [r["scope_id"] for r in json.loads(scoped.read_text())["records"]] == ["other"]

    run(scenario())
    assert "Wrote 5 record(s)" in capsys.readouterr().out


def test_a_changed_or_foreign_export_file_is_refused() -> None:
    record = {
        "memory_id": "m-" + "0" * 32,
        "scope_id": "s",
        "kind": "fact",
        "content": "A note.",
        "origin": "OWNER",
        "state": "ACTIVE",
        "confidence_pct": 100,
        "created_utc": "2026-12-28T00:00:00.000000Z",
        "updated_utc": None,
        "expires_utc": None,
        "supersedes": None,
        "provenance": {"author": "owner"},
    }
    good = transfer.document([record], None, "2026-12-28T00:00:00.000000Z")
    assert transfer.parse(json.dumps(good)) == [record]
    tampered = json.loads(json.dumps(good))
    tampered["records"][0]["content"] = "Another note."
    for text, message in (
        (json.dumps(tampered), "digest"),
        ("not json", "not JSON"),
        (json.dumps({"format": "other"}), "not a SUAR memory export"),
        (json.dumps(good | {"version": 2}), "unsupported"),
        (json.dumps(transfer.document([record | {"extra": 1}], None, "x")), "record 1"),
        (json.dumps(transfer.document([record | {"origin": "ROOT"}], None, "x")), "record 1"),
    ):
        with pytest.raises(InvalidRequest, match=message):
            transfer.parse(text)
    many = [record | {"content": "x" * 7000, "memory_id": f"m-{n:032d}"} for n in range(100)]
    batches = transfer.batches(many)
    assert sum(map(len, batches)) == 100 and len(batches) > 1
    assert all(len(json.dumps(batch).encode()) < 400_000 for batch in batches)


def test_paging_never_exceeds_one_frame(harness: Build, run: Run, config: Config) -> None:
    async def scenario() -> None:
        async with harness(config=with_memory(config, max_record_chars=8000)) as h:
            await h.grant()
            for index in range(60):
                await add(h, f"{index} " + "é" * 7000)
            seen: list[str] = []
            after: int | None = 0
            while after is not None:
                page = await h.rpc("memory.export", after=after)
                assert len(json.dumps(page, ensure_ascii=False).encode()) < 1_048_576
                seen += [item["memory_id"] for item in page["records"]]
                after = page["next_after"]
            assert len(seen) == len(set(seen)) == 60
            listed: list[str] = []
            before: int | None = 0
            while before is not None:
                page = await h.rpc("memory.list", before=before, limit=100)
                assert len(json.dumps(page, ensure_ascii=False).encode()) < 1_048_576
                listed += [item["memory_id"] for item in page["memories"]]
                before = page["next_before"]
            assert listed == seen[::-1]

    run(scenario())
