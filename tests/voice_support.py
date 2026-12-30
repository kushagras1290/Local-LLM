"""A scripted stand-in for the native voice helper, and a clock the tests control.

The stand-in is a real child process that speaks the helper's protocol. It records every start in
``starts.log``, so "the microphone was never opened" is checked against what was actually run.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from conftest import Harness, Reply
from suar.config import Config, VoiceConfig
from suar.features import Feature, Services
from suar.features import voice as plug
from suar.paths import AppPaths
from suar.voice.session import VoiceManager

AUTHORIZED: dict[str, object] = {
    "microphone": "authorized",
    "speech_recognition": "not_determined",
    "identity": "helper",
    "engine": {
        "name": "speech_transcriber",
        "on_device": True,
        "available": True,
        "locale": "en_US",
        "model_installed": True,
    },
    "input_device": {"name": "Fake Microphone", "in_use": False},
    "screen_locked": False,
}

SCRIPT = r'''
import json, os, sys, threading, time
from pathlib import Path

here = Path(__file__).resolve().parent
plan = json.loads((here / "plan.json").read_text()) if (here / "plan.json").exists() else {}


def emit(**event):
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def record(name, entry):
    with open(here / name, "a") as log:
        log.write(json.dumps(entry) + "\n")


if sys.argv[1] == "status":
    record("probes.log", {"argv": sys.argv[1:]})
    if "status" not in plan:
        sys.stderr.write(json.dumps({"error": {"code": "USAGE", "message": "no status"}}))
        sys.exit(1)
    print(json.dumps(plan["status"]))
    sys.exit(0)

record("starts.log", {"pid": os.getpid(), "argv": sys.argv[1:], "env": sorted(os.environ)})
if plan.get("error"):
    emit(event="error", code=plan["error"], message="refused", fatal=True)
    emit(event="ended", reason="error")
    sys.exit(3)
if plan.get("hang"):
    time.sleep(600)
inbox = here / "inject.jsonl"
seen = len(inbox.read_bytes().split(b"\n")) - 1 if inbox.exists() else 0
emit(event="ready", source=plan.get("source", "microphone"), device="Fake Microphone")


def puppet():
    """Replays lines the test appends, byte for byte, as if the helper had written them."""
    global seen
    while True:
        lines = inbox.read_bytes().split(b"\n")[:-1] if inbox.exists() else []
        for line in lines[seen:]:
            if line.startswith(b"EXIT"):
                os._exit(int(line[4:]))
            sys.stdout.buffer.write(line + b"\n")
            sys.stdout.buffer.flush()
        seen = len(lines)
        time.sleep(0.005)


threading.Thread(target=puppet, daemon=True).start()
for line in sys.stdin:
    command = json.loads(line)
    if command["cmd"] == "keepalive":
        continue
    record("commands.log", command)
    if command["cmd"] == "speak":
        emit(event="speak_started", id=command["id"])
        if plan.get("auto_speak", True):
            emit(event="speak_finished", id=command["id"], completed=True)
    elif command["cmd"] == "stop" and not plan.get("stubborn"):
        emit(event="ended", reason="stop")
        sys.exit(0)
if plan.get("stubborn"):
    time.sleep(600)
'''


class FakeHelper:
    def __init__(self, folder: Path) -> None:
        self.folder = folder
        folder.mkdir()
        script = folder / "suar-voice"
        script.write_text(f"#!{sys.executable}\n{SCRIPT}")
        script.chmod(0o755)
        self.plan(status=AUTHORIZED)

    def plan(self, **plan: object) -> None:
        (self.folder / "plan.json").write_text(json.dumps(plan))

    def _log(self, name: str) -> list[dict[str, Any]]:
        path = self.folder / name
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def starts(self) -> list[dict[str, Any]]:
        return self._log("starts.log")

    def probes(self) -> list[dict[str, Any]]:
        return self._log("probes.log")

    def commands(self, name: str | None = None) -> list[dict[str, Any]]:
        return [c for c in self._log("commands.log") if name is None or c["cmd"] == name]

    def inject(self, **event: object) -> None:
        self.raw(json.dumps(event).encode())

    def raw(self, line: bytes) -> None:
        with open(self.folder / "inject.jsonl", "ab") as inbox:
            inbox.write(line + b"\n")

    def crash(self, code: int = 9) -> None:
        self.raw(b"EXIT%d" % code)

    @staticmethod
    def alive(pid: int) -> bool:
        """Asks the process table, like the owner would. An unreaped zombie holds no device."""
        done = subprocess.run(
            ["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=10
        )
        return bool(done.stdout.strip()) and not done.stdout.strip().startswith("Z")

    def running(self) -> list[int]:
        return [start["pid"] for start in self.starts() if self.alive(start["pid"])]

    def cleanup(self) -> None:
        for pid in self.running():
            os.kill(pid, signal.SIGKILL)


class Clock:
    """Monotonic and wall time that move only when a test says so."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.asleep = 0.0

    def monotonic(self) -> float:
        return self.now

    def wall(self) -> float:
        return 1_800_000_000.0 + self.now + self.asleep

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def sleep(self, seconds: float) -> None:
        """The Mac sleeps: wall time passes, monotonic time does not."""
        self.asleep += seconds


class Voice:
    """One supervisor with the real voice plug, the scripted helper and a controlled clock."""

    def __init__(self, config: Config, paths: AppPaths, fake: FakeHelper) -> None:
        self.config = config
        self.paths = paths
        self.fake = fake
        self.clock = Clock()
        self.manager: VoiceManager

    def harness(
        self, *replies: Reply, core: VoiceConfig | None = None, **settings: object
    ) -> Harness:
        """``settings`` is the ``[features.voice]`` table; ``core`` replaces ``[voice]``."""
        update: dict[str, Any] = {"features": {"voice": settings}}
        if core is not None:
            update["voice"] = core
        config = self.config.model_copy(update=update)

        def build(services: Services) -> Feature:
            feature, self.manager = plug.assemble(
                services,
                clock=self.clock.monotonic,
                wall=self.clock.wall,
                start_seconds=3.0,
                stop_grace_seconds=1.0,
            )
            return feature

        return Harness(config, self.paths, *replies, features=[build])

    def states(self, harness: Harness) -> list[str]:
        return [payload["state"] for payload in self.events(harness, "voice.state")]

    @staticmethod
    def events(harness: Harness, kind: str) -> list[dict[str, Any]]:
        rows = harness.sup.tasks.events_after(None, 0, 10000)
        return [json.loads(row["payload_json"]) for row in rows if row["kind"] == kind]

    @staticmethod
    def tasks(harness: Harness) -> list[dict[str, Any]]:
        rows = harness.sup.database.all("SELECT * FROM tasks ORDER BY rowid")
        return [
            {
                "id": row["id"],
                "state": row["state"],
                "scope": row["scope_id"],
                "mode": row["mode"],
                "objective": json.loads(row["objective_json"])["original_text"],
            }
            for row in rows
        ]

    async def start(self, harness: Harness, **params: object) -> dict[str, Any]:
        return await harness.rpc("voice.start", consent=True, scope_id="s", **params)

    async def say(self, harness: Harness, text: str, seq: int) -> str:
        """The owner speaks; returns the id of the task it became."""
        before = len(self.tasks(harness))
        self.fake.inject(event="utterance", seq=seq, text=text)
        await harness.until(lambda: len(self.tasks(harness)) > before)
        return str(self.tasks(harness)[-1]["id"])


@pytest.fixture(name="voice")
def voice_fixture(
    config: Config, paths: AppPaths, base: Path, monkeypatch: pytest.MonkeyPatch
) -> Any:
    fake = FakeHelper(base / "helpers")
    monkeypatch.setenv("SUAR_HELPERS", str(fake.folder))
    yield Voice(config, paths, fake)
    fake.cleanup()
