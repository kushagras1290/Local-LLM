"""Privacy export and purge (RB13): exact scope, shared evidence, older copies, export integrity."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import Harness, shell
from privacy_support import MARKER, done, on_disk, online, plan, purge, rows_naming, site, tables
from suar.clock import system_clock
from suar.config import Config
from suar.errors import Conflict, InvalidRequest, NotFound, StorageError
from suar.paths import AppPaths
from suar.privacy import export as exporting
from suar.privacy import purge as purging
from suar.privacy.holdings import FOLDERS, HOLDINGS, declared
from suar.storage import backup
from suar.storage.db import integrity_problems

Build = Callable[..., Harness]
Run = Callable[[Any], Any]
BIN = Path(sys.executable).parent


def test_every_table_is_declared_with_a_way_to_purge_it(harness: Build, run: Run) -> None:
    """The merge hook: a feature's new table fails here until it has a line in HOLDINGS."""

    async def scenario() -> None:
        async with harness() as h:
            connection = h.sup.database.connection
            known = declared()
            present = set(tables(connection))
            assert present - set(known) == set(), "declare these in suar/privacy/holdings.py"
            assert {name for name in known if known[name].kind != "derived"} <= present
            for name in present:
                names = {str(row[1]) for row in connection.execute(f'PRAGMA table_info("{name}")')}
                holding = known[name]
                if "task_id" in names:
                    assert holding.task, f"{name} has task_id but no task condition"
                if "scope_id" in names:
                    assert holding.task or holding.scope, f"{name} has scope_id"
            assert len({holding.table for holding in HOLDINGS}) == len(HOLDINGS)
            assert {folder.name for folder in FOLDERS} >= {"artifacts", "logs", "backups"}

    run(scenario())


def test_a_table_without_a_purge_rule_stops_the_purge_whole(
    harness: Build, run: Run, work: Path
) -> None:
    """What a merge looks like before the new feature's line is added: refused, nothing lost."""

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            task = await done(h, shell(work, "ls"))
            with h.sup.database.tx() as connection:
                connection.execute(
                    "CREATE TABLE voice_clips(id TEXT PRIMARY KEY,"
                    " task_id TEXT NOT NULL REFERENCES tasks(id))"
                )
                connection.execute("INSERT INTO voice_clips VALUES('v1',?)", (task,))
            before = rows_naming(h, task)
            for attempt in (plan, purge):
                with pytest.raises(StorageError) as refused:
                    await attempt(h, tasks=[task])
                assert refused.value.details["reason"] == "HOLDING_NOT_DECLARED"
            assert rows_naming(h, task) == before
            assert not h.sup.database.connection.in_transaction
            found = exporting.inventory(h.sup.paths)
            assert found["undeclared_tables"] == ["voice_clips"]

    run(scenario())


def test_a_task_purge_removes_exactly_that_task(
    harness: Build, run: Run, work: Path, paths: AppPaths
) -> None:
    async def scenario() -> None:
        async with site() as base, harness() as h:
            await online(h, work)
            notes, blog = f"{base}/notes", f"{base}/blog"
            first = await done(
                h,
                ("web.fetch", {"url": notes, "question": "memory"}),
                ("web.fetch", {"url": blog, "question": "memory"}),
                ("files.write", {"path": str(work / "a.txt"), "content": "first"}),
                objective=f"look up {MARKER} for me",
            )
            second = await done(h, ("web.fetch", {"url": notes, "question": "memory"}))
            before = rows_naming(h, first)
            assert before["tasks.id"] == 1 and before["events.task_id"] > 3
            assert before["artifact_refs.task_id"] >= 1 and on_disk(paths, MARKER)
            kept_before = rows_naming(h, second)
            files_before = {p for p in paths.artifacts.glob("??/*")}

            shown = await plan(h, tasks=[first])
            assert shown["tasks"] == 1 and shown["task_ids"] == [first]
            assert shown["rows"]["tasks"] == 1 and shown["rows"]["actions"] == 3
            assert rows_naming(h, first) == before, "a plan removes nothing"

            with pytest.raises(Conflict) as refused:
                await h.rpc("privacy.purge", selector={"tasks": [first]}, token="0" * 64)
            assert refused.value.details["reason"] == "PLAN_CHANGED"
            assert rows_naming(h, first) == before

            result = await h.rpc("privacy.purge", selector={"tasks": [first]}, token=shown["token"])
            assert result["rows"] == shown["rows"] and result["problems"] == []
            assert rows_naming(h, first) == {}
            assert on_disk(paths, MARKER) == [], "the objective text is gone from the file itself"
            assert integrity_problems(h.sup.database.connection) == []
            # The other task is whole: same rows, a readable report, its evidence and its page.
            assert rows_naming(h, second) == kept_before
            report = await h.report(second)
            assert report["status"] == "SUCCEEDED"
            cited = h.sup.database.all(
                "SELECT s.canonical_url AS url FROM task_evidence t JOIN evidence e"
                " ON e.id=t.evidence_id JOIN sources s ON s.id=e.source_id WHERE t.task_id=?",
                second,
            )
            assert [row["url"] for row in cited] == [notes]
            for row in h.sup.artifacts.for_task(second):
                assert h.sup.artifacts.is_intact(row["id"])
            # The page only the purged task read is gone, with its cache entry and its file.
            urls = [r["canonical_url"] for r in h.sup.database.all("SELECT * FROM sources")]
            assert urls == [notes]
            keys = [r["key"] for r in h.sup.database.all("SELECT key FROM web_cache")]
            assert not any(blog in key for key in keys)
            assert result["artifact_files_removed"] >= 1
            assert len(set(paths.artifacts.glob("??/*"))) < len(files_before)
            known = {r["storage_path"] for r in h.sup.database.all("SELECT * FROM artifacts")}
            assert {f"{p.parent.name}/{p.name}" for p in paths.artifacts.glob("??/*")} == known
            # What was done is recorded, without naming what was removed.
            event = h.sup.database.one("SELECT * FROM events WHERE kind='privacy.purged'")
            assert event is not None and first not in event["payload_json"]
            assert json.loads(event["payload_json"])["tasks"] == 1
            with pytest.raises(NotFound):
                await plan(h, tasks=[first])
            # The supervisor still works after an online purge.
            assert await h.settle(await h.submit(shell(work, "ls"))) == "SUCCEEDED"

    run(scenario())


def test_scope_and_age_purges(harness: Build, run: Run, work: Path, paths: AppPaths) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            await h.grant(work, scope_id="old")
            kept = await done(h, shell(work, "ls"))
            gone = await done(h, shell(work, "ls"), scope_id="old", objective=f"{MARKER} one")
            now = h.sup.database.now()
            with h.sup.database.tx() as connection:
                connection.execute(
                    "INSERT INTO memories(id,scope_id,kind,content,provenance_json,state,"
                    "created_utc) VALUES('m1','old','fact',?,'{}','ACTIVE',?)",
                    (f"the owner likes {MARKER} tea", now),
                )
                connection.execute(
                    "INSERT INTO schedules(id,scope_id,objective_json,timezone,recurrence_json,"
                    "enabled,misfire) VALUES('sch1','old','{}','UTC','{}',1,'SKIP')"
                )
                connection.execute(
                    "INSERT INTO schedule_runs(schedule_id,occurrence_utc,task_id,state)"
                    " VALUES('sch1',?,?,'ENQUEUED')",
                    (now, gone),
                )
            found = h.sup.database.all("SELECT * FROM memory_fts WHERE memory_fts MATCH ?", MARKER)
            assert len(found) == 1
            with pytest.raises(NotFound):
                await plan(h, scope="nope")
            shown = await plan(h, scope="old")
            assert shown["scopes"] == ["old"] and shown["task_ids"] == [gone]
            assert shown["rows"]["memories"] == 1 and shown["rows"]["schedules"] == 1
            await purge(h, scope="old")
            assert rows_naming(h, gone) == {} and rows_naming(h, kept)["tasks.id"] == 1
            for table in ("memories", "schedules", "schedule_runs"):
                assert h.sup.database.all(f"SELECT * FROM {table}") == []
            assert h.sup.database.one("SELECT 1 FROM scopes WHERE id='old'") is None
            assert not h.sup.database.all(
                "SELECT * FROM memory_fts WHERE memory_fts MATCH ?", MARKER
            )
            assert on_disk(paths, MARKER) == [], "memory text and its search index are gone"
            assert integrity_problems(h.sup.database.connection) == []

            # By age: only finished tasks go; one that is waiting for the owner stays usable.
            waiting = await h.submit(shell(work, "rm", "-rf", "x"))
            assert await h.settle(waiting) == "WAITING_APPROVAL"
            with pytest.raises(Conflict) as refused:
                await plan(h, tasks=[waiting])
            assert refused.value.details["reason"] == "TASK_ACTIVE"
            with pytest.raises(Conflict):
                await plan(h, scope="s")
            assert (await plan(h, older_than_days=1))["tasks"] == 0
            result = await purge(h, older_than_days=0)
            assert result["tasks"] == 1 and rows_naming(h, kept) == {}
            assert rows_naming(h, waiting)["tasks.id"] == 1
            await h.decide("DENY")
            assert await h.settle(waiting) in ("FAILED", "CANCELLED", "PARTIAL")

    run(scenario())


def test_older_copies_are_counted_exactly_and_deleted_only_when_asked(
    harness: Build, run: Run, work: Path, paths: AppPaths
) -> None:
    async def scenario() -> tuple[Path, Path]:
        async with harness() as h:
            await h.grant(work)
            early = await done(h, shell(work, "ls"))
            first_backup = Path((await h.rpc("backup.create"))["path"])
            late = await done(h, shell(work, "ls"))
            shown = await plan(h, tasks=[early, late])
            (copy,) = shown["older_copies"]
            assert copy["kind"] == "backup" and copy["name"] == first_backup.name
            assert copy["tasks_held"] == 1, "the snapshot holds the early task only"
            result = await purge(h, tasks=[early, late])
            assert result["copies_removed"] == []
            (still,) = result["copies_still_holding"]
            assert still["name"] == first_backup.name and still["tasks_held"] == 1
            backup.verify(first_backup)  # untouched and still restorable

            third = await done(h, shell(work, "ls"))
            second_backup = Path((await h.rpc("backup.create"))["path"])
            (paths.root / "diagnostics" / "b1").mkdir(parents=True)
            (paths.root / "diagnostics" / "b1" / "tasks.json").write_text(json.dumps([third]))
            (paths.root / "diagnostics" / "b2").mkdir()
            (paths.root / "diagnostics" / "b2" / "tasks.json").write_text('["task-other"]')
            result = await purge(h, tasks=[third], copies=True)
            assert sorted(result["copies_removed"]) == [
                f"backup:{second_backup.name}",
                "bundle:b1",
            ]
            assert result["copies_still_holding"] == []
            return first_backup, second_backup

    first_backup, second_backup = run(scenario())
    assert not second_backup.exists() and first_backup.exists()
    assert (paths.root / "diagnostics" / "b2").exists()


def test_an_incident_hold_stops_every_purge(harness: Build, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            task = await done(h, shell(work, "ls"))
            await h.rpc("diagnostics.hold", hold=True)
            with pytest.raises(Conflict) as refused:
                await plan(h, tasks=[task])
            assert refused.value.details["reason"] == "INCIDENT_HOLD"
            await h.rpc("diagnostics.hold", hold=False)
            assert (await purge(h, tasks=[task]))["tasks"] == 1

    run(scenario())


def test_export_is_complete_private_and_verifiable(
    harness: Build, run: Run, work: Path, paths: AppPaths, base: Path
) -> None:
    secret = "ghp_" + "b" * 36

    async def scenario() -> dict[str, int]:
        async with site() as url, harness() as h:
            await online(h, work)
            task = await done(
                h,
                ("web.fetch", {"url": f"{url}/notes", "question": "memory"}),
                ("files.write", {"path": str(work / "a.txt"), "content": "one"}),
            )
            waiting = await h.submit(shell(work, "rm", "-rf", "x"))
            assert await h.settle(waiting) == "WAITING_APPROVAL"
            with h.sup.database.tx() as connection:
                connection.execute(
                    "INSERT INTO notes(task_id,kind,content,created_utc) VALUES(?,'ERROR',?,?)",
                    (task, f"leaked {secret}", h.sup.database.now()),
                )
            connection = h.sup.database.connection
            counts = {
                name: connection.execute(f'SELECT count(*) FROM "{name}"').fetchone()[0]
                for name in tables(connection)
            }
            paths.token.write_text("control-token-0123456789")
            # Works while the supervisor runs: it only reads.
            made = exporting.export(paths, base / "out", system_clock())
            assert made["tables"] == {k: v for k, v in counts.items() if k != "memory_fts"}
            return made["tables"]

    counted = run(scenario())
    out = base / "out"
    assert exporting.verify(out) == []
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    for item in out.rglob("*"):
        assert stat.S_IMODE(item.stat().st_mode) == (0o700 if item.is_dir() else 0o600), item
    everything = b"".join(p.read_bytes() for p in out.rglob("*") if p.is_file())
    assert secret.encode() not in everything and b"[REDACTED]" in everything
    assert b"control-token-0123456789" not in everything
    approvals = [json.loads(x) for x in (out / "database/approvals.jsonl").read_text().splitlines()]
    assert approvals and all("nonce" not in row for row in approvals)
    tasks = [json.loads(x) for x in (out / "database/tasks.jsonl").read_text().splitlines()]
    assert len(tasks) == counted["tasks"] and isinstance(tasks[0]["objective_json"], dict)
    manifest = json.loads((out / "manifest.json").read_text())
    assert manifest["artifact_files"] >= 1 and manifest["damaged_or_missing_artifacts"] == []
    assert manifest["withheld_columns"]["approvals"] == ["nonce"]
    assert any(name.startswith("reports/") for name in manifest["files"])
    assert "config/config.toml" not in manifest["files"]  # none was written in this home
    for name, entry in manifest["files"].items():
        if name.startswith("artifacts/"):
            assert name.rsplit("/", 1)[1] == entry["sha256"]
    # Tampering and stray files are noticed.
    (out / "database/tasks.jsonl").write_text("{}\n")
    (out / "extra.txt").write_text("x")
    problems = exporting.verify(out)
    assert (
        "changed: database/tasks.jsonl" in problems and "not in the manifest: extra.txt" in problems
    )
    # Refusals: a used folder, SUAR's own folders, a link.
    with pytest.raises(Conflict):
        exporting.export(paths, out, system_clock())
    with pytest.raises(InvalidRequest):
        exporting.export(paths, paths.root / "export", system_clock())
    (base / "link").symlink_to(base / "elsewhere")
    with pytest.raises(InvalidRequest):
        exporting.export(paths, base / "link", system_clock())
    assert not (base / "elsewhere").exists()


def cli(paths: AppPaths, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [BIN / "suar", *arguments],
        env={**os.environ, "SUAR_HOME": str(paths.root)},
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )


def test_commands_with_the_supervisor_stopped(
    harness: Build, run: Run, work: Path, paths: AppPaths, base: Path, config: Config
) -> None:
    async def scenario() -> tuple[str, str]:
        async with harness() as h:
            await h.grant(work)
            one = await done(h, shell(work, "ls"), objective=f"{MARKER} offline")
            two = await done(h, shell(work, "ls"))
            await h.rpc("backup.create")
            return one, two

    one, two = run(scenario())
    log = paths.logs / "supervisor.jsonl"
    log.write_text(f'{{"event":"x","task_id":"{one}"}}\n{{"event":"y","task_id":"{two}"}}\n')
    paths.config_file.write_text("schema_version = 1\n")

    listed = cli(paths, "privacy", "holdings", "--json")
    assert listed.returncode == 0, listed.stderr
    found = json.loads(listed.stdout)
    assert {t["table"]: t["rows"] for t in found["tables"]}["tasks"] == 2
    assert found["undeclared_tables"] == [] and found["older_copies"][0]["kind"] == "backup"

    exported = cli(paths, "privacy", "export", str(base / "out"))
    assert exported.returncode == 0 and "verified" in exported.stdout, exported.stderr
    assert (base / "out/config/config.toml").read_text() == "schema_version = 1\n"
    assert MARKER in (base / "out/database/tasks.jsonl").read_text()

    # No terminal and no --yes: refused, nothing removed.
    refused = cli(paths, "privacy", "purge", "--task", one)
    assert refused.returncode != 0 and "confirm" in refused.stderr
    dry = cli(paths, "privacy", "purge", "--task", one, "--dry-run")
    assert dry.returncode == 0 and "Dry run" in dry.stdout and "stays" in dry.stdout
    assert MARKER.encode() in paths.database.read_bytes()
    assert cli(paths, "privacy", "purge").returncode != 0
    assert cli(paths, "privacy", "purge", "--task", one, "--scope", "s").returncode != 0

    purged = cli(paths, "privacy", "purge", "--task", one, "--yes")
    assert purged.returncode == 0, purged.stderr + purged.stdout
    assert "STILL HOLDS" in purged.stdout and "Removed 1 log line" in purged.stdout
    assert on_disk(paths, MARKER) == []
    assert one not in log.read_text() and two in log.read_text()
    assert stat.S_IMODE(log.stat().st_mode) == 0o600

    # Everything: shown first, then erased; the settings file stays.
    shown = cli(paths, "privacy", "purge", "--everything", "--dry-run")
    assert shown.returncode == 0 and paths.database.exists()
    assert cli(paths, "privacy", "purge", "--everything").returncode != 0
    assert paths.database.exists()
    erased = cli(paths, "privacy", "purge", "--everything", "--yes")
    assert erased.returncode == 0 and "Erased" in erased.stdout, erased.stderr
    assert (
        not paths.data.exists() and not any(paths.backups.glob("*"))
        if paths.backups.exists()
        else True
    )
    assert list(paths.logs.iterdir()) == [] and paths.config_file.exists()
    again = cli(paths, "privacy", "holdings")
    assert again.returncode == 0

    # A new supervisor starts cleanly on the emptied home.
    async def fresh() -> None:
        paths.ensure()
        async with harness(config=config) as h:
            await h.grant(work)
            assert await h.settle(await h.submit(shell(work, "ls"))) == "SUCCEEDED"
            assert purging.held_back(h.sup.database.connection) is None

    run(fresh())
