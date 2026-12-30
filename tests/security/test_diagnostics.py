"""Diagnostics must not leak, must not be led out of its folders, and must not phone home."""

from __future__ import annotations

import argparse
import ast
import asyncio
import gzip
import hashlib
import json
import os
import pwd
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import suar.diagnostics
from conftest import Harness, shell
from suar.config import Config
from suar.diagnostics import bundle, inspect, retention
from suar.diagnostics.scrub import Scrubber
from suar.errors import Conflict, InvalidRequest, NotFound, StorageError
from suar.features import diagnostics
from suar.paths import AppPaths

Build = Callable[..., Harness]
Run = Callable[[Any], Any]
ONLY = {"features": [diagnostics.build]}
TOKEN = "ghp_" + "A1b2C3d4E5f6G7h8I9j0" * 2
KEY = "sk-" + "livesecret0123456789abcdef"
HOME = str(Path.home())
USER = pwd.getpwuid(os.getuid()).pw_name
HOST = os.uname().nodename
PRIVATE = f"{HOME}/Documents/tax-return-2026.pdf"
OBJECTIVE = "Summarise my PRIVATE-OBJECTIVE-MARKER notes"
OUTPUT = "PRIVATE-OUTPUT-MARKER"
ESC, CSI = "\x1b", "\x9b"


def contents(directory: Path) -> bytes:
    return b"\n".join(path.read_bytes() for path in directory.rglob("*") if path.is_file())


def assert_clean(data: bytes) -> None:
    text = data.decode("utf-8", "replace")
    for forbidden in (TOKEN, KEY, HOME, PRIVATE, OBJECTIVE, OUTPUT, "PRIVATE-ARGUMENT-MARKER"):
        assert forbidden not in text, forbidden
    assert USER.casefold() not in text.casefold(), "the login name leaked"
    if len(HOST) >= 3:
        assert HOST.casefold() not in text.casefold(), "the host name leaked"


def seed_logs(paths: AppPaths) -> None:
    entry = {
        "ts": "2026-12-28T00:00:00.000000Z",
        "level": "ERROR",
        "event": f"could not open {PRIVATE} on {HOST}",
        "token": TOKEN,
        "nested": {"owner": USER, "paths": [f"/Users/someone-else/x {KEY}"]},
    }
    (paths.logs / "supervisor.jsonl").write_text(
        json.dumps(entry) + f"\nTraceback: {PRIVATE} Authorization: Bearer {TOKEN}\n"
    )
    (paths.logs / "supervisor.err").write_text(f"{ESC}[2Jcrash in {HOME}/suar api_key={KEY}\n")
    (paths.logs / "supervisor.jsonl.1").write_text(json.dumps({"event": f"file://{PRIVATE}"}))


def test_seeded_secrets_and_private_paths_never_reach_a_bundle(
    harness: Build, run: Run, config: Config, paths: AppPaths, work: Path
) -> None:
    private_config = config.model_copy(
        update={"features": {"demo": {"vault": f"{HOME}/Vault", "owner": USER}}}
    )

    async def scenario() -> None:
        async with Harness(private_config, paths, features=[diagnostics.build]) as h:
            await h.grant(work)
            (work / "PRIVATE-ARGUMENT-MARKER.txt").write_text(OUTPUT)
            step = shell(work, "cat", "PRIVATE-ARGUMENT-MARKER.txt")
            task = await h.submit(step, objective=OBJECTIVE)
            assert await h.settle(task) == "SUCCEEDED"
            assert OUTPUT in json.dumps(await h.report(task)), "the fixture really held the text"
            h.sup.tasks.emit(
                "task.state",
                {
                    "from": "RUNNING",
                    "to": "FAILED",
                    "reason": f"reading {PRIVATE} failed, token {TOKEN}",
                    "reasons": [f"{HOME}/x", KEY],
                    "observation": {"stdout": OUTPUT},
                    "preview": OBJECTIVE,
                },
                task_id=task,
            )
            seed_logs(paths)
            status = await h.rpc("system.status")
            status["diagnostic"] = f"database at {HOME}/Library is unusable ({TOKEN})"
            live = bundle.Live(status, await h.rpc("system.doctor"), f"error near {PRIVATE} {KEY}")
            made = bundle.create(private_config, None, paths, live, bundle.Options(archive=True))
            assert_clean(contents(made.path))
            assert made.archive is not None
            assert_clean(gzip.decompress(made.archive.read_bytes()))
            manifest = json.loads((made.path / "manifest.json").read_text())
            assert manifest["redactions"]["strings_with_secrets_removed"] >= 5
            assert manifest["redactions"]["strings_with_private_names_generalised"] >= 5
            assert manifest["redactions"]["payload_keys_dropped"] >= 2
            text = contents(made.path).decode()
            # The scrubbed forms are present: the lines were kept, not silently lost.
            assert "~/Documents/tax-return-2026.pdf" in text and "[REDACTED]" in text
            assert "/Users/<user>/x" in text and '"vault": "~/Vault"' in text
            assert '"owner": "<user>"' in text
            assert ESC not in text and "\\x1b[2Jcrash in ~/suar" in text

    run(scenario())


def test_scrubber_generalises_every_spelling(base: Path) -> None:
    paths = AppPaths(base / "h", base / "h" / "logs-elsewhere")
    scrub = Scrubber(paths, home=Path("/Users/ann"), user="ann", host="anns-air.local")
    assert scrub.text(f"{base}/h/data/suar.db") == "$SUAR_HOME/data/suar.db"
    assert scrub.text(f"{base}/h/logs-elsewhere/x") == "$SUAR_LOGS/x"
    assert scrub.text("/Users/ann/Documents/a b.txt") == "~/Documents/a b.txt"
    assert scrub.text("/Users/anna/x and /users/Bob/y") == "/Users/<user>/x and /Users/<user>/y"
    assert scrub.text("/Users/Shared/tool") == "/Users/Shared/tool"
    assert scrub.text("owner=ann host=ANNS-AIR.local short=anns-air") == (
        "owner=<user> host=<host> short=<host>"
    )
    assert scrub.text("annual plan") == "annual plan"
    assert scrub.value({"/Users/ann/k": ["/Users/ann", 3, None, 1.5]}) == {
        "~/k": ["~", 3, None, 1.5]
    }
    assert scrub.secrets == 0 and scrub.private > 0
    assert scrub.text(f"key {KEY}") == "key [REDACTED]" and scrub.secrets == 1
    # A secret that straddles the clip point is removed before the text is cut.
    assert KEY[:8] not in scrub.clipped("x" * 95 + KEY, 100)


def test_event_payloads_pass_only_the_allow_list() -> None:
    raw = json.dumps(
        {
            "to": "FAILED",
            "reasons": ["A", {"nested": OUTPUT}, 5],
            "units": {"time_ms": 5, "note": OUTPUT},
            "stdout": OUTPUT,
            "arguments": {"path": PRIVATE},
            "reason": "r" * 500,
        }
    )
    kept, dropped = inspect.filter_payload(raw)
    assert kept["to"] == "FAILED" and kept["reasons"] == ["A", 5]
    assert kept["units"] == {"time_ms": 5} and dropped == 2
    assert len(str(kept["reason"])) < 220
    assert OUTPUT not in json.dumps(kept) and PRIVATE not in json.dumps(kept)
    assert inspect.filter_payload("[1,2]") == ({}, 1)
    assert inspect.filter_payload("not json") == ({}, 1)


def test_links_are_never_followed_or_deleted_through(
    config: Config, paths: AppPaths, base: Path
) -> None:
    outside = base / "outside"
    outside.mkdir()
    secret = outside / "secret.log"
    secret.write_text(f"{OUTPUT}\n" * 200_000)
    precious = outside / "20260101T000000000000Z"
    precious.mkdir()
    (precious / "keep.txt").write_text("keep")
    for name in ("supervisor.err", "supervisor.jsonl.3", "supervisor.jsonl", "resources.jsonl"):
        (paths.logs / name).symlink_to(secret)
    folder = paths.root / "diagnostics"
    folder.mkdir()
    (folder / "20260101T000000000000Z").symlink_to(precious)
    (folder / "20260102T000000000000Z.tar.gz").symlink_to(secret)
    for day in (3, 4):
        (folder / f"2026010{day}T000000000000Z").mkdir()
    long_ago = 1_000_000_000
    os.utime(secret, (long_ago, long_ago))
    for name in ("supervisor.jsonl.3",):
        os.utime(paths.logs / name, (long_ago, long_ago), follow_symlinks=False)

    made = bundle.create(config, None, paths, bundle.Live(), bundle.Options())
    assert OUTPUT.encode() not in contents(made.path)
    manifest = json.loads((made.path / "manifest.json").read_text())
    skipped = {item["name"] for item in manifest["logs"] if not item["included"]}
    assert skipped == {"supervisor.err", "supervisor.jsonl.3", "supervisor.jsonl"}
    assert any("resources" in problem for problem in manifest["unavailable"])

    size = secret.stat().st_size
    policy = retention.Policy(log_retention_days=1, keep_bundles=1, launchd_log_max_mb=1)
    outcome = retention.apply(paths, policy, hold=False)
    assert outcome["rotated_logs_removed"] == 0 and outcome["bytes_trimmed"] == 0
    assert outcome["bundles_removed"] == 2, "only real bundle directories count and go"
    assert secret.stat().st_size == size and (precious / "keep.txt").read_text() == "keep"
    assert (folder / "20260101T000000000000Z").is_symlink()
    assert (folder / "20260102T000000000000Z.tar.gz").is_symlink()
    assert made.path.exists(), "the newest real bundle is kept"

    with pytest.raises(OSError):
        retention.Sampler(paths).record()
    assert secret.stat().st_size == size


def test_a_linked_bundle_folder_or_name_is_refused(
    config: Config, paths: AppPaths, base: Path
) -> None:
    outside = base / "elsewhere"
    outside.mkdir()
    (paths.root / "diagnostics").symlink_to(outside)
    with pytest.raises(StorageError, match="not a private directory"):
        bundle.create(config, None, paths, bundle.Live(), bundle.Options())
    assert list(outside.iterdir()) == []
    assert retention.bundles(paths) == []
    policy = retention.Policy()
    assert retention.apply(paths, policy, hold=False)["bundles_removed"] == 0


def test_an_existing_bundle_name_is_never_written_into(
    config: Config, paths: AppPaths, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bundle, "stamp", lambda _: "20260101T000000000000Z")
    target = base / "target"
    target.mkdir()
    out = base / "out"
    out.mkdir()
    (out / "suar-diagnostics-20260101T000000000000Z").symlink_to(target)
    with pytest.raises(Conflict):
        bundle.create(config, None, paths, bundle.Live(), bundle.Options(output=out))
    assert list(target.iterdir()) == []
    first = bundle.create(config, None, paths, bundle.Live(), bundle.Options())
    with pytest.raises(Conflict):
        bundle.create(config, None, paths, bundle.Live(), bundle.Options())
    assert (first.path / "manifest.json").is_file()


def test_bundle_is_private_and_bounded(config: Config, paths: AppPaths) -> None:
    line = json.dumps({"event": "x" * 80}) + "\n"
    (paths.logs / "supervisor.jsonl").write_text(line * 40_000)
    previous = os.umask(0)
    try:
        made = bundle.create(
            config, None, paths, bundle.Live(), bundle.Options(log_bytes=64 * 1024, archive=True)
        )
    finally:
        os.umask(previous)
    assert stat.S_IMODE(made.path.stat().st_mode) == 0o700
    assert stat.S_IMODE(made.path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE((made.path / "logs").stat().st_mode) == 0o700
    modes = {stat.S_IMODE(p.stat().st_mode) for p in made.path.rglob("*") if p.is_file()}
    assert modes == {0o600}
    assert made.archive is not None and stat.S_IMODE(made.archive.stat().st_mode) == 0o600
    log = (made.path / "logs/supervisor.jsonl").read_text().splitlines()
    assert 0 < len(log) <= 64 * 1024 // len(line)
    assert all(json.loads(entry)["event"] == "x" * 80 for entry in log), "no partial first line"
    manifest = json.loads((made.path / "manifest.json").read_text())
    (entry,) = [item for item in manifest["logs"] if item["name"] == "supervisor.jsonl"]
    assert entry["original_bytes"] == len(line) * 40_000 and entry["bytes_read"] <= 64 * 1024
    for wrong in (
        bundle.Options(log_bytes=10),
        bundle.Options(log_bytes=10**12),
        bundle.Options(tasks=0),
        bundle.Options(events=10**9),
    ):
        with pytest.raises(InvalidRequest):
            bundle.create(config, None, paths, bundle.Live(), wrong)


def test_a_corrupt_database_still_yields_a_bundle(
    harness: Build, run: Run, config: Config, paths: AppPaths, work: Path
) -> None:
    async def scenario() -> None:
        async with harness(**ONLY) as h:
            await h.grant(work)
            assert await h.settle(await h.submit(shell(work, "true"))) == "SUCCEEDED"

    run(scenario())
    size = paths.database.stat().st_size
    with paths.database.open("r+b") as stream:
        stream.write(os.urandom(min(size, 8192)))
    made = bundle.create(config, None, paths, bundle.Live(error="not running"), bundle.Options())
    manifest = json.loads((made.path / "manifest.json").read_text())
    assert any("DatabaseError" in problem for problem in manifest["unavailable"])
    names = {item["name"] for item in manifest["files"]}
    assert {"status.json", "doctor.json", "config.json"} <= names and "tasks.json" not in names
    doctor = json.loads((made.path / "doctor.json").read_text())
    database = next(item for item in doctor["checks"] if item["check"] == "database")
    assert database["status"] == "PROBLEM"
    with pytest.raises(StorageError), diagnostics._read_only(paths) as connection:
        inspect.trace(connection, "t-any")


def test_hostile_text_cannot_drive_the_terminal(
    harness: Build,
    run: Run,
    config: Config,
    paths: AppPaths,
    work: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hostile = f"{ESC}[2J{ESC}]0;owned\x07{CSI}31mAPPROVE\u202eEVIL\r"

    async def scenario() -> str:
        async with harness(**ONLY) as h:
            await h.grant(work)
            task = await h.submit(shell(work, "true"))
            assert await h.settle(task) == "SUCCEEDED"
            h.sup.tasks.emit(f"evil.{hostile}", {"reason": hostile, "to": hostile}, task_id=task)
            return task

    task = run(scenario())
    monkeypatch.setenv("SUAR_HOME", str(paths.root))
    for as_json in (False, True):
        assert diagnostics._cmd_trace(argparse.Namespace(id=task, json=as_json), paths) == 0
        printed = capsys.readouterr().out
        assert "evil." in printed and "APPROVE" in printed
        for raw in (ESC, CSI, "\x07", "\u202e", "\r"):
            assert raw not in printed
    assert diagnostics._cmd_metrics(argparse.Namespace(json=False), paths) == 0
    assert ESC not in capsys.readouterr().out
    made = bundle.create(config, None, paths, bundle.Live(), bundle.Options())
    data = contents(made.path)
    for raw in (ESC, CSI, "\u202e"):
        assert raw.encode() not in data


def test_trace_shows_ids_not_content_and_no_credentials(
    harness: Build, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with harness(**ONLY) as h:
            await h.grant(work)
            (work / "PRIVATE-ARGUMENT-MARKER.txt").write_text(OUTPUT)
            script = work / "job.sh"
            script.write_text(f"echo {OUTPUT}\n")
            task = await h.submit(
                shell(work, "cat", "PRIVATE-ARGUMENT-MARKER.txt"), objective=OBJECTIVE
            )
            assert await h.settle(task) == "SUCCEEDED"
            h.sup.tasks.emit("proposal.rejected", {"reason": f"bad token {TOKEN}"}, task_id=task)
            result = await h.rpc("diagnostics.trace", id=task)
            encoded = json.dumps(result)
            for forbidden in (
                OUTPUT,
                OBJECTIVE,
                "PRIVATE-ARGUMENT-MARKER",
                TOKEN,
                "nonce",
                'token"',
            ):
                assert forbidden not in encoded
            arguments = {
                "path": str(script),
                "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
                "interpreter": "sh",
                "cwd": str(work),
            }
            gated = await h.submit(("shell.script", arguments))
            assert await h.settle(gated) == "WAITING_APPROVAL"
            pending = json.dumps(await h.rpc("diagnostics.trace", id=gated))
            nonces = [row["nonce"] for row in h.sup.database.all("SELECT nonce FROM approvals")]
            leases = [row["lease_token"] for row in h.sup.database.all("SELECT * FROM attempts")]
            assert nonces and leases
            for secret in (*nonces, *leases):
                assert secret not in encoded and secret not in pending
            assert OUTPUT not in pending and "job.sh" not in pending, "the preview is not shown"
            for wrong in ("", "x" * 129):
                with pytest.raises(ValueError):
                    await h.rpc("diagnostics.trace", id=wrong)
            with pytest.raises(NotFound):
                await h.rpc("diagnostics.trace", id="'; DROP TABLE tasks; --")
            assert h.sup.tasks.get(task)["state"] == "SUCCEEDED"

    run(scenario())


def test_events_stay_ordered_across_a_crash(
    harness: Build, run: Run, paths: AppPaths, work: Path
) -> None:
    async def scenario() -> None:
        first = harness(**ONLY)
        await first.sup.start()
        await first.grant(work)

        async def die(*_: object) -> None:
            first.crash()
            await asyncio.sleep(3600)

        first.sup.broker._execute = die  # type: ignore[assignment,method-assign]
        task = await first.submit(shell(work, "true"))
        await asyncio.sleep(0.3)
        with diagnostics._read_only(paths) as connection:
            before = inspect.trace(connection, task)["timeline"]
        assert [item["kind"] for item in before][-1] == "action.started"
        async with harness(**ONLY) as second:
            assert await second.settle(task) == "SUCCEEDED"
            result = await second.rpc("diagnostics.trace", id=task)
            timeline = result["timeline"]
            assert timeline[: len(before)] == before, "history before the crash is unchanged"
            sequence = [item["seq"] for item in timeline]
            kinds = [item["kind"] for item in timeline]
            assert sequence == sorted(set(sequence)) and len(sequence) > len(before)
            assert kinds.index("action.started") < kinds.index("action.reconciled")
            times = [item["at"] for item in timeline]
            assert times == sorted(times)
            assert result["attempts"][0]["outcome"] == "INTERRUPTED"
            assert result["actions"][0]["error_class"] == "INTERRUPTED"
            assert result["actions"][1]["state"] == "SUCCEEDED"

    run(scenario())


def test_the_feature_gives_the_model_nothing(harness: Build, run: Run) -> None:
    async def scenario() -> None:
        async with harness(**ONLY) as h:
            (feature,) = h.sup.features
            assert feature.tools == () and feature.context is None
            names = h.sup.broker.registry.names()
            assert not any("diagnos" in name or "trace" in name for name in names)

    run(scenario())


NETWORK_MODULES = {"socket", "ssl", "http", "urllib", "httpcore", "ftplib", "smtplib", "asyncio"}


def imported(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            found |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_the_package_contains_no_network_code() -> None:
    package = Path(suar.diagnostics.__file__).parent
    sources = sorted(package.glob("*.py"))
    assert len(sources) >= 5
    for source in sources:
        for module in imported(source):
            assert module.split(".")[0] not in NETWORK_MODULES, f"{source.name} imports {module}"
            assert not module.startswith(("suar.research", "suar.client", "suar.inference"))
            assert module != "subprocess"
    plug = imported(Path(diagnostics.__file__))
    # The plug talks to the local control socket through the shared client, and nothing else.
    assert {m for m in plug if m.split(".")[0] in NETWORK_MODULES - {"asyncio"}} == set()
    assert not any(module.startswith("suar.research") for module in plug)
