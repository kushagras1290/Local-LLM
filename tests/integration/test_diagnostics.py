"""Diagnostics (B42): bundle, trace, metrics, resource samples, retention, and the commands."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import stat
import subprocess
import sys
import tarfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from conftest import Harness, call, shell
from suar.client import Client, RemoteError
from suar.config import Config
from suar.diagnostics import bundle, inspect, retention
from suar.errors import ConfigError, NotFound, ServiceUnavailable
from suar.features import diagnostics
from suar.paths import AppPaths

Build = Callable[..., Harness]
Run = Callable[[Any], Any]
BIN = Path(sys.executable).parent
ONLY = {"features": [diagnostics.build]}


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def read(directory: Path, name: str) -> Any:
    return json.loads((directory / name).read_text())


def script_step(work: Path, body: str = "echo done\n") -> tuple[str, dict[str, object]]:
    script = work / "job.sh"
    script.write_text(body)
    return "shell.script", {
        "path": str(script),
        "sha256": sha(script.read_bytes()),
        "interpreter": "sh",
        "cwd": str(work),
    }


# -- bundle ------------------------------------------------------------------------------------


def test_bundle_from_a_running_supervisor(
    harness: Build, run: Run, config: Config, paths: AppPaths, work: Path
) -> None:
    async def scenario() -> Path:
        async with harness(**ONLY) as h:
            await h.grant(work)
            task = await h.submit(shell(work, "echo", "visible-output"), objective="Say something")
            assert await h.settle(task) == "SUCCEEDED"
            await h.until(lambda: (paths.logs / retention.RESOURCE_LOG).exists())
            live = bundle.Live(await h.rpc("system.status"), await h.rpc("system.doctor"))
            made = bundle.create(config, None, paths, live, bundle.Options())
            assert made.path.parent == paths.root / "diagnostics" and made.archive is None
            listed = read(made.path, "tasks.json")
            assert listed[0]["task_id"] == task and listed[0]["state"] == "SUCCEEDED"
            assert listed[0]["actions"] == {"shell.exec": {"SUCCEEDED": 1}}
            assert listed[0]["objective_chars"] == len("Say something")
            assert listed[0]["budgets"]["tool_calls"]["spent"] == 1
            status = read(made.path, "status.json")
            assert status["supervisor"] == "running"
            assert status["config_sha256"] == config.digest()
            assert status["reported_by_supervisor"]["features"]["diagnostics"]["bundles"] == 0
            facts = status["read_from_database"]
            assert facts["schema_version"] == facts["expected_schema_version"]
            assert facts["tasks"] == {"SUCCEEDED": 1}
            doctor = read(made.path, "doctor.json")
            assert doctor["source"] == "supervisor"
            assert {"logs_private", "log_size", "incident_hold"} <= {
                row["check"] for row in doctor["checks"]
            }
            return made.path

    directory = run(scenario())
    manifest = read(directory, "manifest.json")
    names = {item["name"] for item in manifest["files"]}
    assert {
        "status.json",
        "doctor.json",
        "config.json",
        "tasks.json",
        "events.jsonl",
        "metrics.json",
        "resources.jsonl",
    } <= names
    for item in manifest["files"]:
        data = (directory / item["name"]).read_bytes()
        assert sha(data) == item["sha256"] and len(data) == item["bytes"]
    assert "nothing in this bundle was sent" in manifest["transmission"]
    everything = b"".join(path.read_bytes() for path in directory.rglob("*") if path.is_file())
    assert b"Say something" not in everything and b"visible-output" not in everything
    events = [json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines()]
    assert [event["seq"] for event in events] == sorted(event["seq"] for event in events)
    assert {"task.submitted", "action.started", "action.finished"} <= {e["kind"] for e in events}
    sample = json.loads((directory / "resources.jsonl").read_text().splitlines()[0])
    assert sample["disk_free_bytes"] > 0 and "thermal" in sample


def test_bundle_when_the_supervisor_is_down(
    harness: Build, run: Run, config: Config, paths: AppPaths, work: Path, base: Path
) -> None:
    async def scenario() -> None:
        async with harness(**ONLY) as h:
            await h.grant(work)
            assert await h.settle(await h.submit(shell(work, "true"))) == "SUCCEEDED"

    run(scenario())
    (paths.logs / "supervisor.jsonl").write_text(
        json.dumps({"ts": "t", "level": "INFO", "event": "supervisor.ready"}) + "\nnot json\n"
    )
    live = bundle.Live(error="the supervisor is not running")
    out = base / "handover"
    made = bundle.create(config, None, paths, live, bundle.Options(output=out, archive=True))
    assert made.path.parent == out and made.path.name.startswith("suar-diagnostics-")
    status = read(made.path, "status.json")
    assert status["supervisor"] == "not running" and status["reported_by_supervisor"] is None
    assert status["read_from_database"]["tasks"] == {"SUCCEEDED": 1}
    assert read(made.path, "doctor.json")["source"] == "local"
    lines = (made.path / "logs/supervisor.jsonl").read_text().splitlines()
    assert json.loads(lines[0])["event"] == "supervisor.ready"
    assert json.loads(lines[1]) == {"unparsed": "not json"}
    assert made.archive is not None and stat.S_IMODE(made.archive.stat().st_mode) == 0o600
    with tarfile.open(made.archive) as archive:
        members = archive.getmembers()
        assert f"{made.path.name}/manifest.json" in {member.name for member in members}
        assert {(member.uname, member.gname, member.uid) for member in members} == {("", "", 0)}


def test_a_failing_doctor_does_not_hide_a_running_supervisor(
    paths: AppPaths, config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Half:
        def __init__(self, _: AppPaths) -> None:
            self.open = False

        def __enter__(self) -> Half:
            self.open = True
            return self

        def __exit__(self, *_: object) -> None:
            self.open = False

        def call(self, method: str) -> dict[str, object]:
            if method == "system.doctor":
                raise RemoteError({"code": "INTERNAL", "message": "internal error"})
            return {"state": "DORMANT"}

    monkeypatch.setattr("suar.client.Client", Half)
    live = diagnostics._live(paths)
    assert live.status == {"state": "DORMANT"} and live.doctor is None
    made = bundle.create(config, None, paths, live, bundle.Options())
    status = read(made.path, "status.json")
    assert status["supervisor"] == "running"
    assert status["supervisor_error"] == "system.doctor failed: internal error"
    assert read(made.path, "doctor.json")["source"] == "local"


def test_bundle_without_any_installation(config: Config, base: Path) -> None:
    empty = AppPaths(base / "none", base / "none" / "logs")
    made = bundle.create(None, "configuration is broken", empty, bundle.Live(), bundle.Options())
    manifest = read(made.path, "manifest.json")
    assert "database: not created yet" in manifest["unavailable"]
    assert read(made.path, "config.json") == {"error": "configuration is broken"}
    assert read(made.path, "doctor.json")["source"] == "local"
    assert "tasks.json" not in {item["name"] for item in manifest["files"]}


# -- trace and metrics -------------------------------------------------------------------------


def test_trace_follows_a_task_by_task_action_or_approval_id(
    harness: Build, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with harness(**ONLY) as h:
            await h.grant(work)
            task = await h.submit(shell(work, "true"), script_step(work))
            assert await h.settle(task) == "WAITING_APPROVAL"
            approval = (await h.decide())["approval_id"]
            assert await h.settle(task) == "SUCCEEDED"
            by_task = await h.rpc("diagnostics.trace", id=task)
            action = by_task["actions"][1]["action_id"]
            assert by_task["requested"] == {"id": task, "kind": "task"}
            for identifier, kind in ((action, "action"), (approval, "approval")):
                other = await h.rpc("diagnostics.trace", id=identifier)
                assert other["requested"] == {"id": identifier, "kind": kind}
                assert other["task"]["task_id"] == task
                assert other["timeline"] == by_task["timeline"]
            sequence = [item["seq"] for item in by_task["timeline"]]
            assert sequence == sorted(sequence) and len(set(sequence)) == len(sequence)
            kinds = [item["kind"] for item in by_task["timeline"]]
            ordered = ["approval.requested", "approval.decided", "action.intent", "action.started"]
            positions = [kinds.index(kind, kinds.index("approval.requested")) for kind in ordered]
            assert positions == sorted(positions)
            started = next(item for item in by_task["timeline"] if item["kind"] == "action.started")
            assert started["step"] == 1 and started["tool"] == "shell.exec"
            assert [item["state"] for item in by_task["actions"]] == ["SUCCEEDED", "SUCCEEDED"]
            assert by_task["actions"][1]["approval_id"] == approval
            (granted,) = by_task["approvals"]
            assert granted["decision"] == "ALLOW" and granted["action_id"] == action
            assert granted["requested_utc"] <= granted["decided_utc"] <= granted["consumed_utc"]
            assert by_task["budgets"]["tool_calls"]["spent"] == 2
            linked = {item["action_id"] for item in by_task["reservations"]}
            assert linked == {item["action_id"] for item in by_task["actions"]}
            assert [item["outcome"] for item in by_task["attempts"]][-1] == "SUCCEEDED"
            encoded = json.dumps(by_task)
            assert (
                "nonce" not in encoded and "job.sh" not in encoded and "lease_token" not in encoded
            )
            with pytest.raises(NotFound):
                await h.rpc("diagnostics.trace", id="t-missing")

    run(scenario())


def test_metrics_carry_denominators_and_say_what_is_unavailable(
    harness: Build, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        replies = (call("system.status"), call("finish", summary="Status read.", evidence=[1]))
        async with harness(*replies, **ONLY) as h:
            await h.grant(work)
            empty = await h.rpc("diagnostics.metrics")
            assert empty["tools"] == {"value": None, "reason": "no actions recorded"}
            assert empty["task_success_ratio"]["value"] is None
            assert empty["inference"]["value"] is None and empty["approvals"]["value"] is None
            good = await h.submit(shell(work, "true"))
            bad = await h.submit(shell(work, "false"))
            assert await h.settle(good) == "SUCCEEDED" and await h.settle(bad) == "FAILED"
            gated = await h.submit(script_step(work))
            assert await h.settle(gated) == "WAITING_APPROVAL"
            waiting = await h.rpc("diagnostics.metrics")
            assert waiting["queue"]["waiting"] == 1
            assert waiting["approvals"]["wait"]["value"] is None
            await h.decide("DENY")
            assert await h.settle(gated) == "FAILED"
            model = await h.submit(program=[], objective="read the status")
            assert await h.settle(model) == "SUCCEEDED"
            result = await h.rpc("diagnostics.metrics")
            shell_tool = result["tools"]["shell.exec"]
            assert shell_tool["success_ratio"] == {"value": 0.5, "of": 2}
            assert shell_tool["states"] == {"SUCCEEDED": 1, "FAILED": 1}
            assert result["tools"]["shell.script"]["success_ratio"] == {"value": 0.0, "of": 1}
            assert result["task_success_ratio"] == {"value": 0.5, "of": 4}
            assert result["approvals"]["by_decision"] == {"DENY": 1}
            assert result["approvals"]["wait"]["samples"] == 1
            # The scripted model reports no timings: that is "unavailable", not zero.
            assert result["inference"]["generations"] == 2
            assert result["inference"]["total_ms"]["value"] is None
            assert result["budgets"]["tool_calls"]["tasks"] == 4
            assert result["budgets"]["tool_calls"]["spent_ratio"]["of"] > 0

    run(scenario())


def test_metrics_report_inference_timings_when_recorded(harness: Build, run: Run) -> None:
    async def scenario() -> None:
        async with harness(**ONLY) as h:
            for total in (100, 300, 200):
                h.sup.tasks.emit(
                    "model.generated",
                    {
                        "total_ms": total,
                        "first_token_ms": 10,
                        "decode_tps": 41.5,
                        "generated_tokens": 7,
                    },
                )
            inference = (await h.rpc("diagnostics.metrics"))["inference"]
            assert inference["generated_tokens"] == 21
            assert inference["total_ms"] == {
                "samples": 3,
                "unit": "ms",
                "median": 200.0,
                "max": 300.0,
                "min": 100.0,
            }
            assert inference["decode_tps"]["unit"] == "tokens/s"

    run(scenario())


# -- samples, retention, hold ------------------------------------------------------------------


def test_resource_samples_are_bounded(paths: AppPaths, monkeypatch: pytest.MonkeyPatch) -> None:
    sampler = retention.Sampler(paths)
    sampler.record()
    first = json.loads(sampler.path.read_text())
    assert first["ts"] == sampler.last_utc and stat.S_IMODE(sampler.path.stat().st_mode) == 0o600
    assert first["swap_used_bytes"] is None or first["swap_used_bytes"] >= 0
    monkeypatch.setattr(retention, "RESOURCE_LOG_MAX_BYTES", 2000)
    for _ in range(40):
        sampler.record()
    lines = sampler.path.read_text().splitlines()
    assert sampler.path.stat().st_size <= 2000 + 400
    assert json.loads(lines[-1])["ts"] == sampler.last_utc
    assert all(json.loads(line)["ts"] for line in lines), "only whole lines are kept"


def old(path: Path, days: float) -> None:
    moment = time.time() - days * 86400
    os.utime(path, (moment, moment))


def make_bundle(paths: AppPaths, name: str, archive: bool = False) -> Path:
    directory = paths.root / "diagnostics" / name
    directory.mkdir(parents=True)
    (directory / "manifest.json").write_text("{}")
    if archive:
        directory.with_name(name + ".tar.gz").write_bytes(b"archive")
    return directory


def seed_logs(paths: AppPaths) -> dict[str, Path]:
    files = {name: paths.logs / name for name in ("supervisor.jsonl.2", "supervisor.jsonl.4")}
    for path in files.values():
        path.write_text("{}\n")
    old(files["supervisor.jsonl.4"], 45)
    files["err"] = paths.logs / "supervisor.err"
    files["err"].write_bytes(b"".join(b"line %07d\n" % n for n in range(200_000)))
    files["live"] = paths.logs / "supervisor.jsonl"
    files["live"].write_text("{}\n")
    old(files["live"], 400)
    files["other"] = paths.logs / "notes.txt"
    files["other"].write_text("the owner's own file")
    old(files["other"], 400)
    return files


def test_retention_expires_bounds_and_prunes(paths: AppPaths) -> None:
    files = seed_logs(paths)
    stamps = [f"2026010{n}T000000000000Z" for n in range(1, 8)]
    made = [make_bundle(paths, name, archive=name.endswith("1T000000000000Z")) for name in stamps]
    stray = paths.root / "diagnostics" / "keep-me"
    stray.mkdir()
    policy = retention.Policy(log_retention_days=30, keep_bundles=5, launchd_log_max_mb=1)
    before = files["err"].stat().st_size
    outcome = retention.apply(paths, policy, hold=False)
    assert outcome["held"] is False and outcome["rotated_logs_removed"] == 1
    assert outcome["bundles_removed"] == 2
    assert outcome["bytes_trimmed"] == before - files["err"].stat().st_size > 0
    assert files["supervisor.jsonl.2"].exists() and not files["supervisor.jsonl.4"].exists()
    assert files["live"].exists() and files["other"].exists(), "only rotated files expire"
    trimmed = files["err"].read_bytes()
    assert len(trimmed) <= 512 * 1024 and trimmed.endswith(b"line 0199999\n")
    assert trimmed.startswith(b"line "), "the cut is on a line boundary"
    assert [item.exists() for item in made] == [False, False, True, True, True, True, True]
    assert not made[0].with_name(stamps[0] + ".tar.gz").exists()
    assert stray.exists()
    assert retention.apply(paths, policy, hold=False)["bundles_removed"] == 0


def test_an_incident_hold_stops_all_pruning(
    harness: Build, run: Run, config: Config, paths: AppPaths
) -> None:
    quick = config.model_copy(
        update={
            "features": {
                "diagnostics": {"keep_bundles": 1, "log_retention_days": 1, "launchd_log_max_mb": 1}
            }
        }
    )

    async def first() -> None:
        async with harness(config=quick, **ONLY) as h:
            assert (await h.rpc("diagnostics.hold")) == {"incident_hold": False, "since": None}
            held = await h.rpc("diagnostics.hold", hold=True)
            assert held["incident_hold"] and held["since"]
            assert (await h.rpc("diagnostics.hold", hold=True))["since"] == held["since"]
            assert h.sup.database.get_meta("incident_hold") == held["since"]
            assert (await h.rpc("system.status"))["features"]["diagnostics"]["incident_hold"]
            doctor = await h.rpc("system.doctor")
            row = next(item for item in doctor["checks"] if item["check"] == "incident_hold")
            assert row["status"] == "OK" and "on since" in row["detail"]

    run(first())
    files = seed_logs(paths)
    bundles = [make_bundle(paths, f"2026010{n}T000000000000Z") for n in (1, 2, 3)]
    size = files["err"].stat().st_size

    async def second() -> None:
        async with harness(config=quick, **ONLY) as h:
            # The supervisor's first housekeeping pass runs the daily hook: the hold survived
            # the restart, so nothing may be touched.
            await asyncio.sleep(0.1)
            h.sup.features[0].daily()  # type: ignore[misc]
            assert all(item.exists() for item in bundles)
            assert files["supervisor.jsonl.4"].exists() and files["err"].stat().st_size == size
            assert (await h.rpc("diagnostics.hold", hold=False))["incident_hold"] is False
            h.sup.features[0].daily()  # type: ignore[misc]
            assert [item.exists() for item in bundles] == [False, False, True]
            assert not files["supervisor.jsonl.4"].exists()
            assert files["err"].stat().st_size < size

    run(second())


def test_settings_are_validated_at_startup(config: Config, paths: AppPaths) -> None:
    for wrong in ({"sample_seconds": 1}, {"keep_bundles": 0}, {"surprise": True}):
        chosen = config.model_copy(update={"features": {"diagnostics": wrong}})
        with pytest.raises(ConfigError, match=r"features\.diagnostics\."):
            Harness(chosen, paths, **ONLY)


# -- the installed commands --------------------------------------------------------------------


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


def test_commands_end_to_end_running_and_stopped(daemon: Daemon, work: Path) -> None:
    daemon.start()
    assert daemon.cli("scope", "grant", "s", "--root", str(work)).returncode == 0
    ran = daemon.cli("exec", "--scope", "s", "--detach", "--cwd", str(work), "--", "echo", "hi")
    task = json.loads(ran.stdout)["task_id"]
    with Client(daemon.paths) as client:
        for _ in client.events(task):
            pass
    trace = daemon.cli("trace", task)
    assert trace.returncode == 0, trace.stderr
    assert "Source: supervisor" in trace.stdout and f"Task {task}  SUCCEEDED" in trace.stdout
    assert "action.finished" in trace.stdout and "step 1 shell.exec" in trace.stdout
    action = json.loads(daemon.cli("trace", task, "--json").stdout)["actions"][0]["action_id"]
    assert f"Trace of action {action}" in daemon.cli("trace", action).stdout
    missing = daemon.cli("trace", "t-nope")
    assert missing.returncode == 2 and "no task, action or approval" in missing.stderr
    metrics = daemon.cli("metrics")
    assert "shell.exec" in metrics.stdout and "success 1.0 of 1" in metrics.stdout
    assert "Inference: unavailable (no model.generated events recorded)" in metrics.stdout
    assert "on since" in daemon.cli("diagnose", "hold", "on").stdout
    assert "is on" in daemon.cli("diagnose", "hold", "status").stdout
    made = daemon.cli("diagnose", "--archive")
    assert made.returncode == 0, made.stderr
    directory = Path(made.stdout.splitlines()[0].removeprefix("Bundle: "))
    assert directory.parent == daemon.paths.root / "diagnostics"
    assert Path(made.stdout.splitlines()[1].removeprefix("Archive: ")).is_file()
    assert read(directory, "status.json")["supervisor"] == "running"
    held = read(directory, "status.json")["read_from_database"]["holds"]["incident_hold"]
    assert held is not None
    assert read(directory, "tasks.json")[0]["task_id"] == task
    assert (directory / "logs/supervisor.jsonl").is_file()

    daemon.stop()
    offline = daemon.cli("trace", task)
    assert offline.returncode == 0, offline.stderr
    assert "Source: database (supervisor not running)" in offline.stdout
    assert "action.finished" in offline.stdout
    assert "success 1.0 of 1" in daemon.cli("metrics").stdout
    assert json.loads(daemon.cli("metrics", "--json").stdout)["queue"]["total"] == 1
    assert "is on" in daemon.cli("diagnose", "hold", "status").stdout
    assert "is off" in daemon.cli("diagnose", "hold", "off").stdout
    again = daemon.cli("diagnose", "--tasks", "5", "--log-bytes", "4096")
    assert again.returncode == 0, again.stderr
    directory = Path(again.stdout.splitlines()[0].removeprefix("Bundle: "))
    status = read(directory, "status.json")
    assert status["supervisor"] == "not running"
    assert status["read_from_database"]["holds"]["incident_hold"] is None
    assert daemon.cli("diagnose", "--log-bytes", "5").returncode == 2


def test_trace_resolves_ids_offline(harness: Build, run: Run, paths: AppPaths, work: Path) -> None:
    async def scenario() -> str:
        async with harness(**ONLY) as h:
            await h.grant(work)
            task = await h.submit(shell(work, "true"))
            assert await h.settle(task) == "SUCCEEDED"
            return task

    task = run(scenario())
    with diagnostics._read_only(paths) as connection:
        result = inspect.trace(connection, task)
        assert result["task"]["state"] == "SUCCEEDED"  # type: ignore[index]
        with pytest.raises(NotFound):
            inspect.trace(connection, "a-unknown")
