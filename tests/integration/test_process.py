"""The installed executables, real sockets and real signals."""

from __future__ import annotations

import json
import os
import signal
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from suar.client import Client, RemoteError
from suar.errors import ServiceUnavailable
from suar.paths import AppPaths

BIN = Path(sys.executable).parent


class Daemon:
    def __init__(self, paths: AppPaths) -> None:
        self.paths = paths
        self.env = {**os.environ, "SUAR_HOME": str(paths.root)}
        self.process: subprocess.Popen[bytes] | None = None

    def start(self) -> subprocess.Popen[bytes]:
        self.process = subprocess.Popen(
            [BIN / "suar-supervisor", "--serve"], env=self.env, stderr=subprocess.DEVNULL
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                Client(self.paths).__exit__()
                return self.process
            except ServiceUnavailable:
                time.sleep(0.05)
        raise AssertionError("supervisor did not start")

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
    if instance.process and instance.process.poll() is None:
        instance.process.terminate()
        instance.process.wait(20)


def wait(check: Callable[[], object], seconds: float = 15) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.05)


def test_single_instance_and_clean_shutdown(daemon: Daemon) -> None:
    process = daemon.start()
    second = subprocess.run(
        [BIN / "suar-supervisor", "--serve"], env=daemon.env, capture_output=True, timeout=20
    )
    assert second.returncode == 0 and b"already running" in second.stderr
    with Client(daemon.paths) as client:
        status = client.call("system.status")
        assert status["state"] == "DORMANT" and status["workers"] == {"inference": False}
    assert daemon.paths.socket.stat().st_mode & 0o777 == 0o600
    assert daemon.paths.run.stat().st_mode & 0o777 == 0o700
    process.send_signal(signal.SIGTERM)
    assert process.wait(20) == 0
    assert not daemon.paths.socket.exists() and not daemon.paths.token.exists()


def test_cli_end_to_end(daemon: Daemon, work: Path) -> None:
    daemon.start()
    assert "macos:" in daemon.cli("run", "show system status").stdout
    assert daemon.cli("scope", "grant", "w", "--root", str(work), "--write").returncode == 0
    listed = daemon.cli("exec", "--scope", "w", "--cwd", str(work), "--", "echo", "hi there")
    assert listed.returncode == 0 and "    hi there" in listed.stdout
    gated = daemon.cli("exec", "--scope", "w", "--cwd", str(work), "--", "rm", "nothing")
    assert gated.returncode == 5
    approval = gated.stdout.split("approval: ")[1].split()[0]
    assert daemon.cli("deny", approval).returncode == 0
    assert daemon.cli("system", "stop").returncode == 0
    assert daemon.process and daemon.process.wait(20) == 0
    assert daemon.cli("list").returncode == 2


def test_kill_nine_then_restart_reconciles(daemon: Daemon, work: Path) -> None:
    process = daemon.start()
    (work / "Makefile").write_text("all:\n\t@echo $$$$ > pid; sleep 120\n")
    with Client(daemon.paths) as client:
        client.call(
            "scope.create",
            scope={
                "scope_id": "w",
                "roots": [str(work)],
                "effects": ["READ", "REVERSIBLE"],
                "capabilities": ["shell.exec"],
            },
        )
        step = {"tool": "shell.exec", "args": {"argv": ["make"], "cwd": str(work)}}
        task = client.call(
            "task.submit", client_key="crash-key", objective="x", scope_id="w", program=[step]
        )["task_id"]
        wait(lambda: (work / "pid").exists() and (work / "pid").read_text().strip())
        process.kill()
        process.wait()
    daemon.start()
    with Client(daemon.paths) as client:
        wait(lambda: client.call("task.get", task_id=task)["state"] == "WAITING_USER")
        replay = client.call(
            "task.submit", client_key="crash-key", objective="x", scope_id="w", program=[step]
        )
        assert replay["task_id"] == task and not replay["created"]
        assert client.call("system.status")["recovery"]["actions"]["UNKNOWN"] == 1
    os.kill(int((work / "pid").read_text()), signal.SIGKILL)


def test_crash_loop_suspends_dispatch(daemon: Daemon) -> None:
    now = time.time()
    (daemon.paths.run / "starts.json").write_text(json.dumps([now - n for n in range(5)]))
    daemon.start()
    with Client(daemon.paths) as client:
        status = client.call("system.status")
        assert status["state"] == "DIAGNOSTIC" and "unclean" in status["diagnostic"]
        with pytest.raises(RemoteError, match="unknown method"):
            client.call("task.submit")


def test_corrupt_database_is_preserved_in_diagnostic_mode(daemon: Daemon) -> None:
    daemon.start()
    daemon.cli("system", "stop")
    assert daemon.process
    daemon.process.wait(20)
    damaged = b"not a database at all" * 400
    daemon.paths.database.write_bytes(damaged)
    daemon.start()
    with Client(daemon.paths) as client:
        assert client.call("system.status")["state"] == "DIAGNOSTIC"
    assert daemon.paths.database.read_bytes() == damaged


def test_bad_config_refuses_to_start(daemon: Daemon) -> None:
    daemon.paths.config_file.write_text("schema_version = 1\n[policy]\nallow_all = true\n")
    result = subprocess.run(
        [BIN / "suar-supervisor", "--serve"], env=daemon.env, capture_output=True, timeout=20
    )
    assert result.returncode == 78 and b"policy" in result.stderr


def raw(paths: AppPaths, *messages: object) -> list[dict[str, object]]:
    replies = []
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(10)
        connection.connect(str(paths.socket))
        for message in messages:
            body = message if isinstance(message, bytes) else json.dumps(message).encode()
            connection.sendall(struct.pack(">I", len(body)) + body)
        stream = connection.makefile("rb")
        while header := stream.read(4):
            replies.append(json.loads(stream.read(struct.unpack(">I", header)[0])))
    return replies


def hello(token: str, versions: list[int]) -> dict[str, object]:
    return {
        "v": 1,
        "id": "1",
        "method": "hello",
        "params": {
            "client": "t",
            "client_version": "0",
            "supported_protocols": versions,
            "token": token,
        },
    }


def test_protocol_rejections_leak_nothing(daemon: Daemon) -> None:
    daemon.start()
    token = daemon.paths.token.read_text()

    def code(*messages: object) -> object:
        replies = raw(daemon.paths, *messages)
        assert len(replies) == 1
        error = replies[0]["error"]
        assert isinstance(error, dict) and "Traceback" not in json.dumps(error)
        return error["code"]

    assert code({"v": 1, "id": "1", "method": "task.list", "params": {}}) == "UNAUTHENTICATED"
    assert code(hello("wrong", [1])) == "UNAUTHENTICATED"
    assert code(hello(token, [2])) == "UNSUPPORTED_VERSION"
    assert code({**hello(token, [1]), "v": 9}) == "UNSUPPORTED_VERSION"
    assert code(b"\xff\xff") == "INVALID_REQUEST"
    with Client(daemon.paths) as client:
        client._session = "forged"
        with pytest.raises(RemoteError, match="session"):
            client.call("system.status")


def test_events_replay_without_gaps_or_duplicates(daemon: Daemon) -> None:
    daemon.start()
    with Client(daemon.paths) as client:
        task = client.call("task.submit", client_key="event-key", objective="system status")
        full = list(client.events(task["task_id"]))
    sequence = [event["seq"] for event in full]
    assert sequence == sorted(set(sequence)) and full[-1]["payload"]["to"] == "SUCCEEDED"
    with Client(daemon.paths) as client:
        tail = list(client.events(task["task_id"], sequence[3]))
        assert [event["seq"] for event in tail] == sequence[4:]
        with pytest.raises(RemoteError) as caught:
            client.call("events.subscribe", task_id=task["task_id"], after_seq=10**9)
        assert caught.value.code == "RESYNC_REQUIRED"
