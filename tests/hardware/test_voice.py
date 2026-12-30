"""The real voice helper on this Mac. Select with ``-m hardware``.

Nothing here opens the microphone: speech comes from audio files made with ``/usr/bin/say`` and
goes through the helper's normal pipeline. Replies are synthesised at volume 0.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from conftest import Harness
from suar import features
from suar.config import Config, VoiceConfig
from suar.errors import ToolFailure
from suar.paths import AppPaths

pytestmark = pytest.mark.hardware
Run = Callable[[Any], Any]
SAY = "/usr/bin/say"


@pytest.fixture(scope="module")
def helper() -> Path:
    try:
        path = features.helper("voice")
    except ToolFailure as error:
        pytest.skip(error.message)
    report = json.loads(subprocess.run([path, "status"], capture_output=True, timeout=30).stdout)
    if not report["engine"]["model_installed"]:
        pytest.skip("the on-device speech model for en-US is not installed")
    return path


@pytest.fixture(scope="module")
def audio(tmp_path_factory: pytest.TempPathFactory) -> Callable[[str, str], Path]:
    folder = tmp_path_factory.mktemp("speech")

    def make(name: str, text: str) -> Path:
        path = folder / f"{name}.aiff"
        if not path.exists():
            subprocess.run([SAY, "-o", str(path), text], check=True, timeout=60)
        return path

    return make


class Session:
    def __init__(self, helper: Path, *arguments: str, stdin: int = subprocess.PIPE) -> None:
        self.process = subprocess.Popen(
            [helper, "session", "--volume", "0", *arguments],
            stdin=stdin,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        self.seen: list[dict[str, Any]] = []

    def until(self, event: str, seconds: float = 40) -> dict[str, Any]:
        """Read events up to the first ``event``. The helper must not exit before it."""
        deadline = time.monotonic() + seconds
        assert self.process.stdout is not None
        while time.monotonic() < deadline:
            line = self.process.stdout.readline()
            assert line, f"helper exited before {event}: {self.seen}"
            self.seen.append(json.loads(line))
            if self.seen[-1]["event"] == event:
                return self.seen[-1]
        raise AssertionError(f"no {event} within {seconds}s: {self.seen}")

    def send(self, **command: object) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps(command) + "\n")
        self.process.stdin.flush()

    def texts(self) -> list[str]:
        return [event["text"] for event in self.seen if event["event"] == "utterance"]


@pytest.fixture
def session(helper: Path) -> Iterator[Callable[..., Session]]:
    started: list[Session] = []

    def start(*arguments: str, **options: Any) -> Session:
        started.append(Session(helper, *arguments, **options))
        return started[-1]

    yield start
    for item in started:
        item.process.kill()
        item.process.wait(10)


def gone(pid: int, seconds: float = 5) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        found = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True)
        if not found.stdout.strip() or found.stdout.strip().startswith(b"Z"):
            return True
        time.sleep(0.05)
    return False


def test_status_reads_permissions_without_asking(helper: Path) -> None:
    for extra in ([], ["--own-identity"]):
        done = subprocess.run([helper, "status", *extra], capture_output=True, timeout=30)
        report = json.loads(done.stdout)
        assert done.returncode == 0
        assert report["microphone"] in ("authorized", "denied", "restricted", "not_determined")
        assert report["identity"] == ("helper" if extra else "launcher")
        assert report["engine"] == {
            "name": "speech_transcriber",
            "on_device": True,
            "available": True,
            "locale": "en_US",
            "model_installed": True,
        }
    bad = subprocess.run([helper, "session", "--locale", "; rm -rf /"], capture_output=True)
    assert bad.returncode == 1 and json.loads(bad.stderr)["error"]["code"] == "USAGE"
    assert subprocess.run([helper, "listen-forever"], capture_output=True).returncode == 1


def test_file_speech_becomes_utterances_on_device(
    session: Callable[..., Session], audio: Callable[[str, str], Path]
) -> None:
    spoken = audio(
        "two", "Show me the system status. [[slnc 1800]] Then list the files in the reports folder."
    )
    run = session("--audio-file", str(spoken), "--exit-at-end")
    ready = run.until("ready")
    assert ready["source"] == "file" and ready["on_device"] is True and "device" not in ready
    assert run.until("ended")["reason"] == "input_ended"
    first, second = (text.lower().strip(".") for text in run.texts())
    assert first == "show me the system status"
    assert second == "then list the files in the reports folder"
    events = [event["event"] for event in run.seen]
    assert events.count("speech_started") == 2 and events.index("input_ended") > 0
    assert [e["seq"] for e in run.seen if e["event"] == "utterance"] == [1, 2]
    assert run.process.wait(10) == 0


def test_helper_exits_when_asked_or_abandoned(
    session: Callable[..., Session], audio: Callable[[str, str], Path]
) -> None:
    spoken = str(audio("one", "Show me the system status."))
    asked = session("--audio-file", spoken)
    asked.until("input_ended")
    asked.send(cmd="stop")
    assert asked.until("ended")["reason"] == "stop" and asked.process.wait(10) == 0

    closed = session("--audio-file", spoken)
    closed.until("ready")
    assert closed.process.stdin is not None
    closed.process.stdin.close()
    assert closed.until("ended")["reason"] == "stdin_closed" and closed.process.wait(10) == 0

    # A supervisor that is alive but stuck sends nothing: the helper gives up on its own.
    silent = session("--audio-file", spoken, "--keepalive-seconds", "2")
    began = time.monotonic()
    assert silent.until("ended")["reason"] == "supervisor_silent"
    assert 1.5 < time.monotonic() - began < 6 and silent.process.wait(10) == 0

    idle = session("--audio-file", spoken, "--idle-seconds", "2", "--keepalive-seconds", "60")
    assert idle.until("ended")["reason"] == "timeout" and idle.process.wait(10) == 0


@pytest.mark.parametrize("stdin_survives", [False, True], ids=["pipe-closes", "pipe-held-open"])
def test_helper_dies_with_its_parent(
    helper: Path, audio: Callable[[str, str], Path], tmp_path: Path, stdin_survives: bool
) -> None:
    """SIGKILL the parent; the helper must be gone, even if something still holds its stdin."""
    spoken, output = audio("one", "Show me the system status."), tmp_path / "events"
    read_end, write_end = os.pipe()
    middle_code = (
        "import subprocess, sys, time\n"
        f"stdin = {read_end} if {stdin_survives} else subprocess.PIPE\n"
        f"p = subprocess.Popen([{str(helper)!r}, 'session', '--audio-file', {str(spoken)!r},"
        f" '--keepalive-seconds', '600'], stdin=stdin, stdout=open({str(output)!r}, 'w'),"
        " stderr=subprocess.DEVNULL)\n"
        "print(p.pid, flush=True)\n"
        "time.sleep(120)\n"
    )
    middle = subprocess.Popen(
        [sys.executable, "-c", middle_code], stdout=subprocess.PIPE, text=True, pass_fds=[read_end]
    )
    try:
        assert middle.stdout is not None
        pid = int(middle.stdout.readline())
        deadline = time.monotonic() + 30
        while "input_ended" not in output.read_text():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        assert not gone(pid, 0.5)
        middle.send_signal(signal.SIGKILL)
        middle.wait(10)
        assert gone(pid), "the helper outlived its parent"
        last = json.loads(output.read_text().splitlines()[-1])
        # With stdin still open elsewhere, only the helper's own watch on its parent can end it.
        expected = "parent_exit" if stdin_survives else ("stdin_closed", "parent_exit")
        assert last["event"] == "ended" and last["reason"] in expected
    finally:
        middle.kill()
        os.close(read_end)
        os.close(write_end)
        subprocess.run(["/usr/bin/pkill", "-f", f"{helper} session --audio-file {spoken}"])


def test_speech_is_streamed_and_barge_in_cuts_it(
    session: Callable[..., Session], audio: Callable[[str, str], Path]
) -> None:
    late = audio("late", "[[slnc 2500]] Stop and listen to me now.")
    run = session("--audio-file", str(late), "--realtime")
    run.until("ready")
    for index, sentence in enumerate(
        ("This is a long first sentence that keeps going for quite a while.", "Second.", "Third.")
    ):
        run.send(cmd="speak", id=f"s{index}", text=sentence)
    run.until("barge_in", 20)
    finished = {e["id"]: e for e in run.seen if e["event"] == "speak_finished"}
    assert [e["id"] for e in run.seen if e["event"] == "speak_started"] == ["s0"]
    assert set(finished) == {"s0", "s1", "s2"}
    assert all(e["completed"] is False and e["reason"] == "barge_in" for e in finished.values())
    assert run.until("utterance", 20)["text"].lower().startswith("stop and listen")
    # After the interruption a new sentence is spoken to the end.
    run.until("input_ended", 20)
    run.send(cmd="speak", id="after", text="Short one.")
    done = run.until("speak_finished", 20)
    assert done == {"event": "speak_finished", "id": "after", "completed": True}

    quiet = session("--audio-file", str(late), "--realtime", "--no-barge-in")
    quiet.until("ready")
    quiet.send(cmd="speak", id="long", text="One. Two. Three. Four. Five. Six. Seven. Eight. Nine.")
    assert quiet.until("speak_finished", 30)["completed"] is True
    assert "barge_in" not in [event["event"] for event in quiet.seen]


def test_whole_chain_from_audio_file_to_spoken_report(
    helper: Path,
    audio: Callable[[str, str], Path],
    config: Config,
    paths: AppPaths,
    run: Run,
    work: Path,
) -> None:
    """Real supervisor, real plug, real helper: speech in a file becomes a finished task."""
    spoken = audio("one", "Show me the system status.")
    table = {"audio_file": str(spoken), "tts_volume_percent": 0}
    chosen = config.model_copy(
        update={"features": {"voice": table}, "voice": VoiceConfig(tts_auto_play=True)}
    )

    async def scenario() -> None:
        async with Harness(chosen, paths) as h:
            await h.grant(work)
            status = await h.rpc("voice.start", consent=True, scope_id="s")
            assert status["microphone"] == "CLOSED (reading an audio file)"
            pid = status["helper_pid"]
            await h.until(lambda: h.sup.database.one("SELECT id FROM tasks"), 30)
            task = h.sup.database.one("SELECT * FROM tasks")
            objective = json.loads(task["objective_json"])["original_text"]
            assert objective.lower().strip(".") == "show me the system status"
            assert await h.settle(task["id"]) == "SUCCEEDED"
            kinds = h.kinds(task["id"])
            assert "voice.submitted" in kinds and "voice.reply" in kinds
            states = lambda: [  # noqa: E731
                json.loads(row["payload_json"])["state"]
                for row in h.sup.tasks.events_after(None, 0, 1000)
                if row["kind"] == "voice.state"
            ]
            await h.until(lambda: "SPEAKING" in states() and states()[-1] == "LISTENING", 30)
            assert states()[:2] == ["ACTIVATING", "LISTENING"] and "THINKING" in states()
            await h.rpc("voice.stop")
            assert gone(pid) and states()[-1] == "ENDED"

    run(scenario())
