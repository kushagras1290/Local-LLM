"""Purge and export cannot be reached by the model, widened, or aimed outside SUAR (RB13)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from conftest import Harness, call, shell
from privacy_support import done, online, plan, purge, rows_naming, site
from suar.client import Client
from suar.clock import system_clock
from suar.errors import Conflict, NotFound, ServiceUnavailable
from suar.paths import AppPaths
from suar.privacy import export as exporting
from suar.privacy import purge as purging
from suar.privacy.purge import Selector

Build = Callable[..., Harness]
Run = Callable[[Any], Any]
BIN = Path(sys.executable).parent


def test_the_model_has_no_way_to_purge_or_export(
    harness: Build, run: Run, work: Path, paths: AppPaths
) -> None:
    """A destructive owner command is never a tool, and ``suar`` is forbidden to every task."""

    async def scenario() -> None:
        replies = (
            call("privacy.purge", selector={"older_than_days": 0}, token="0" * 64),
            call("privacy.export", directory=str(work)),
            call("finish", summary="Done."),
        )
        async with harness(*replies) as h:
            names = h.sup.broker.registry.names()
            assert not [n for n in names if "privacy" in n or "purge" in n or "export" in n]
            await h.grant(work, effects=["READ", "REVERSIBLE"])
            victim = await done(h, shell(work, "ls"))
            task = await h.submit(program=[], objective="tidy up old data")
            await h.settle(task)
            assert h.sup.broker.actions(task) == [], "an unknown tool never becomes an action"
            for argv in (
                [str(BIN / "suar"), "privacy", "purge", "--everything", "--yes"],
                ["sh", "-c", "suar privacy purge --older-than 0 --yes"],
                ["env", str(BIN / "suar"), "privacy", "export", str(work / "out")],
            ):
                attempt = await h.submit(shell(work, *argv))
                assert await h.settle(attempt) == "FAILED", argv
                receipt = json.loads(h.sup.broker.actions(attempt)[0]["receipt_json"])
                assert "SELF_AUTHORIZATION" in receipt["reasons"], argv
            assert rows_naming(h, victim)["tasks.id"] == 1
            assert not (work / "out").exists()

    run(scenario())


def test_a_confirmation_covers_only_what_was_shown(harness: Build, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            one = await done(h, shell(work, "ls"))
            shown = await plan(h, older_than_days=0)
            assert shown["tasks"] == 1
            # A task finishes between the plan and the purge: the old confirmation is void.
            two = await done(h, shell(work, "ls"))
            with pytest.raises(Conflict) as refused:
                await h.rpc("privacy.purge", selector={"older_than_days": 0}, token=shown["token"])
            assert refused.value.details["reason"] == "PLAN_CHANGED"
            assert rows_naming(h, one)["tasks.id"] == 1 and rows_naming(h, two)["tasks.id"] == 1
            # A confirmation for one selection does not open another, nor a wider one.
            narrow = await plan(h, tasks=[one])
            for other in (
                {"tasks": [two]},
                {"tasks": [one, two]},
                {"tasks": [one], "copies": True},
            ):
                with pytest.raises(Conflict):
                    await h.rpc("privacy.purge", selector=other, token=narrow["token"])
            assert rows_naming(h, one)["tasks.id"] == 1 and rows_naming(h, two)["tasks.id"] == 1
            # The method cannot be called without one, or with a selection that is not exact.
            for bad in (
                {"selector": {"tasks": [one]}},
                {"selector": {"tasks": [one]}, "token": "short"},
                {"selector": {}, "token": "0" * 64},
                {"selector": {"tasks": [one], "scope": "s"}, "token": "0" * 64},
                {"selector": {"tasks": [one], "everything": True}, "token": "0" * 64},
                {"selector": {"older_than_days": -1}, "token": "0" * 64},
            ):
                with pytest.raises(ValidationError):
                    await h.rpc("privacy.purge", **bad)
            assert rows_naming(h, one)["tasks.id"] == 1

    run(scenario())


def test_identifiers_are_data_not_sql(harness: Build, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            task = await done(h, shell(work, "ls"))
            for hostile in ("x' OR '1'='1", "x') OR 1=1 --", f"{task}' --", "%"):
                with pytest.raises(NotFound):
                    await plan(h, tasks=[hostile])
                with pytest.raises(NotFound):
                    await plan(h, scope=hostile)
            assert rows_naming(h, task)["tasks.id"] == 1
            assert h.sup.database.one("SELECT count(*) AS n FROM scopes")["n"] >= 1

    run(scenario())


def test_work_in_progress_is_never_purged(harness: Build, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            waiting = await h.submit(shell(work, "rm", "-rf", "x"))
            assert await h.settle(waiting) == "WAITING_APPROVAL"
            before = rows_naming(h, waiting)
            for selector in ({"tasks": [waiting]}, {"scope": "s"}):
                with pytest.raises(Conflict) as refused:
                    await plan(h, **selector)
                assert refused.value.details["reason"] == "TASK_ACTIVE"
            assert (await purge(h, older_than_days=0))["tasks"] == 0
            assert rows_naming(h, waiting) == before
            assert (await h.rpc("approval.list"))["approvals"], "the approval is still pending"

    run(scenario())


def test_purge_deletes_nothing_outside_the_artifact_store(
    harness: Build, run: Run, work: Path, paths: AppPaths, base: Path
) -> None:
    """A tampered artifact row cannot aim the file deletion at the owner's files."""
    victim = base / "victim.txt"
    victim.write_text("mine")

    async def scenario() -> dict[str, Any]:
        async with site() as url, harness() as h:
            await online(h, work)
            task = await done(h, ("web.fetch", {"url": f"{url}/notes", "question": "memory"}))
            with h.sup.database.tx() as connection:
                connection.execute("UPDATE artifacts SET storage_path='../../../victim.txt'")
            return await purge(h, tasks=[task])

    result = run(scenario())
    assert victim.read_text() == "mine"
    assert any("outside the store" in problem for problem in result["problems"])


def test_erasing_everything_removes_links_not_what_they_point_to(
    paths: AppPaths, base: Path
) -> None:
    outside = base / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("mine")
    (paths.backups / "link").symlink_to(outside)
    (paths.root / "data.replaced-x").symlink_to(outside)
    (paths.logs / "log-link").symlink_to(outside / "keep.txt")
    (paths.root / "diagnostics").symlink_to(outside)
    (paths.data / "suar.db").write_text("not a database")
    paths.crash_log.write_text("[]")
    shown = purging.everything_plan(paths)
    with pytest.raises(Conflict):
        purging.erase_everything(paths, "0" * 64)
    assert paths.data.exists()
    done_ = purging.erase_everything(paths, shown["token"])
    assert done_["left_behind"] == []
    assert (outside / "keep.txt").read_text() == "mine"
    assert not paths.data.exists() and not (paths.root / "diagnostics").is_symlink()
    assert not paths.crash_log.exists() and paths.run.exists()
    assert not (paths.logs / "log-link").is_symlink()
    assert paths.root.exists() and paths.logs.exists()


def test_an_unreadable_database_does_not_block_erasure(paths: AppPaths) -> None:
    (paths.data / "suar.db").write_text("not a database")
    paths.crash_log.write_text("[]")
    done_ = subprocess.run(
        [BIN / "suar", "privacy", "purge", "--everything", "--yes"],
        env={**os.environ, "SUAR_HOME": str(paths.root)},
        capture_output=True,
        text=True,
        timeout=40,
        stdin=subprocess.DEVNULL,
    )
    assert done_.returncode == 0, done_.stderr
    assert not paths.data.exists() and not paths.crash_log.exists()


def test_export_follows_no_links_and_leaks_nothing(
    harness: Build, run: Run, work: Path, paths: AppPaths, base: Path
) -> None:
    secret = base / "secret.txt"
    secret.write_text("private-key-material")

    async def scenario() -> None:
        async with site() as url, harness() as h:
            await online(h, work)
            await done(h, ("web.fetch", {"url": f"{url}/notes", "question": "memory"}))

    run(scenario())
    stored = next(iter(paths.artifacts.glob("??/*")))
    stored.unlink()
    stored.symlink_to(secret)
    (paths.logs / "planted.jsonl").symlink_to(secret)
    paths.config_file.symlink_to(secret)
    made = exporting.export(paths, base / "out", system_clock())
    everything = b"".join(p.read_bytes() for p in (base / "out").rglob("*") if p.is_file())
    assert b"private-key-material" not in everything
    assert made["damaged_or_missing_artifacts"] == [stored.name]
    assert not any(p.is_symlink() for p in (base / "out").rglob("*"))
    assert exporting.verify(base / "out") == []


class Daemon:
    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths
        self.env = {**os.environ, "SUAR_HOME": str(paths.root)}
        self.process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        self.process = subprocess.Popen(
            [BIN / "suar-supervisor", "--serve"], env=self.env, stderr=subprocess.DEVNULL
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                Client(self.paths).__exit__()
                return
            except ServiceUnavailable:
                time.sleep(0.05)
        raise AssertionError("supervisor did not start")

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            self.process.wait(20)

    def cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [BIN / "suar", *arguments],
            env=self.env,
            capture_output=True,
            text=True,
            timeout=40,
            stdin=subprocess.DEVNULL,
        )


@pytest.fixture
def daemon(paths: AppPaths) -> Iterator[Daemon]:
    paths.config_file.write_text("schema_version = 1\n[resources]\ndisk_reserve_gb = 0\n")
    instance = Daemon(paths)
    yield instance
    instance.stop()


def test_the_real_supervisor_end_to_end(daemon: Daemon, work: Path, base: Path) -> None:
    """Through the socket and the installed commands, against a throwaway home."""
    daemon.start()
    paths = daemon.paths
    assert daemon.cli("scope", "grant", "s", "--root", str(work)).returncode == 0
    ran = daemon.cli("exec", "--scope", "s", "--cwd", str(work), "--", "echo", "hi")
    assert ran.returncode == 0, ran.stderr
    with Client(paths) as client:
        (task,) = [row["task_id"] for row in client.call("task.list")["tasks"]]
    # Everything cannot be erased under a running supervisor.
    refused = daemon.cli("privacy", "purge", "--everything", "--yes")
    assert refused.returncode != 0 and "stop SUAR first" in refused.stderr
    assert paths.database.exists()
    # A purge without confirmation, with no one at the terminal, removes nothing.
    assert daemon.cli("privacy", "purge", "--task", task).returncode != 0
    exported = daemon.cli("privacy", "export", str(base / "out"))
    assert exported.returncode == 0, exported.stderr
    assert task in (base / "out/database/tasks.jsonl").read_text()
    # The hold set by the diagnostics commands blocks the purge, online and for everything.
    assert daemon.cli("diagnose", "hold", "on").returncode == 0
    held = daemon.cli("privacy", "purge", "--task", task, "--yes")
    assert held.returncode != 0 and "incident hold" in held.stderr
    assert daemon.cli("diagnose", "hold", "off").returncode == 0
    purged = daemon.cli("privacy", "purge", "--task", task, "--yes", "--json")
    assert purged.returncode == 0, purged.stderr
    result = json.loads(purged.stdout)
    assert result["tasks"] == 1 and result["rows"]["tasks"] == 1 and result["problems"] == []
    # Online, the log file is in use: lines are counted and reported, never rewritten.
    assert result["log_lines_removed"] == 0 and "lines" in result["log_lines_remaining"]
    with Client(paths) as client:
        assert client.call("task.list")["tasks"] == []
        assert client.call("system.status")["state"]
    assert task.encode() not in paths.database.read_bytes()
    assert daemon.cli("system", "stop").returncode == 0
    daemon.stop()
    # Stopped: an age purge also clears the log lines that named the task.
    offline = daemon.cli("privacy", "purge", "--older-than", "0", "--yes")
    assert offline.returncode == 0, offline.stderr + offline.stdout
    assert Selector(older_than_days=0).kind == "age"
