"""Voice sessions against a scripted helper: lifecycle, timeouts, one session, crash and stop."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conftest import call
from suar.client import Client
from suar.config import VoiceConfig
from suar.errors import (
    Conflict,
    DeadlineExceeded,
    Forbidden,
    InvalidRequest,
    NotFound,
    ServiceUnavailable,
)
from suar.paths import AppPaths
from suar.voice import permissions, speech
from suar.voice.errors import PermissionRequired
from suar.voice.settings import VoiceSettings
from voice_support import AUTHORIZED, FakeHelper, Voice, voice_fixture

__all__ = ["voice_fixture"]
Run = Callable[[Any], Any]
FINISH = call("finish", summary="The system is healthy. Nothing needs attention.", evidence=[1])


def test_session_lifecycle_submits_once_and_speaks_the_summary(
    voice: Voice, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with voice.harness(call("system.status"), FINISH) as h:
            await h.grant(work)
            assert (await h.rpc("voice.status"))["state"] == "OFF"
            status = await voice.start(h, speak=True, mode="thinking")
            assert status["state"] == "LISTENING" and status["microphone"] == "OPEN"
            assert status["device"] == "Fake Microphone" and len(voice.fake.starts()) == 1
            pid = status["helper_pid"]

            voice.fake.inject(event="speech_started", at=0.1)
            voice.fake.inject(event="partial", text="say hello to")
            await h.until(lambda: voice.manager.status()["partial"] == "say hello to")
            assert voice.manager.status()["state"] == "TRANSCRIBING"
            task = await voice.say(h, "say hello to the team", seq=1)
            assert voice.tasks(h) == [
                {
                    "id": task,
                    "state": voice.tasks(h)[0]["state"],
                    "scope": "s",
                    "mode": "thinking",
                    "objective": "say hello to the team",
                }
            ]
            assert await h.settle(task) == "SUCCEEDED"
            await h.until(lambda: len(voice.fake.commands("speak")) == 2)
            assert [c["text"] for c in voice.fake.commands("speak")] == [
                "The system is healthy.",
                "Nothing needs attention.",
            ]
            await h.until(lambda: voice.manager.status()["state"] == "LISTENING")
            assert voice.states(h) == [
                "ACTIVATING",
                "LISTENING",
                "TRANSCRIBING",
                "THINKING",
                "SPEAKING",
                "LISTENING",
            ]
            # The planner is told the request was dictated; the trace links session and task.
            assert "spoken and transcribed" in str(h.model.seen[0])
            assert "voice.submitted" in h.kinds(task) and "voice.reply" in h.kinds(task)

            stopped = await h.rpc("voice.stop")
            assert stopped["state"] == "OFF" and stopped["ended"]
            assert stopped["microphone"] == "CLOSED" and not voice.fake.alive(pid)
            ended = voice.events(h, "voice.state")[-1]
            assert ended["state"] == "ENDED" and ended["microphone"] == "CLOSED"
            assert voice.fake.commands("stop") and not voice.fake.running()
            assert not (await h.rpc("voice.stop"))["ended"]

    run(scenario())


def test_replies_are_silent_unless_the_owner_asked(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with voice.harness(call("system.status"), FINISH) as h:
            await h.grant(work)
            assert not (await voice.start(h))["speak"]  # voice.tts_auto_play defaults to off
            task = await voice.say(h, "say hello", seq=1)
            assert await h.settle(task) == "SUCCEEDED"
            await h.until(lambda: voice.manager.status()["state"] == "LISTENING")
            assert voice.fake.commands("speak") == []
            assert voice.events(h, "voice.reply")[0]["spoken"] is False

        configured = VoiceConfig(tts_auto_play=True)
        async with voice.harness(call("system.status"), FINISH, core=configured) as h:
            assert (await voice.start(h))["speak"]
            # A task the owner typed finishes during the session: voice does not read it out.
            typed = await h.submit(objective="typed request", program=[])
            assert await h.settle(typed) == "SUCCEEDED"
            await asyncio.sleep(0.2)
            assert voice.fake.commands("speak") == []

    run(scenario())


def test_only_one_session_can_exist(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with voice.harness() as h:
            await h.grant(work)
            results = await asyncio.gather(
                *(voice.start(h) for _ in range(5)), return_exceptions=True
            )
            assert sum(isinstance(r, dict) for r in results) == 1
            assert sum(isinstance(r, Conflict) for r in results) == 4
            with pytest.raises(Conflict, match="already active"):
                await voice.start(h)
            assert len(voice.fake.starts()) == 1 and len(voice.fake.running()) == 1
            await h.rpc("voice.stop")
            # A new session is possible only after the first helper is gone.
            await voice.start(h)
            assert len(voice.fake.starts()) == 2 and len(voice.fake.running()) == 1
        assert not voice.fake.running()

    run(scenario())


def test_start_needs_consent_and_a_usable_scope(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with voice.harness() as h:
            await h.grant(work)
            with pytest.raises(InvalidRequest, match="consent"):
                await h.rpc("voice.start", scope_id="s")
            with pytest.raises(InvalidRequest, match="consent"):
                await h.rpc("voice.start", consent=False, scope_id="s")
            with pytest.raises(NotFound):
                await h.rpc("voice.start", consent=True, scope_id="nope")
            await h.rpc("scope.revoke", scope_id="s")
            with pytest.raises(Forbidden):
                await voice.start(h)
            assert voice.fake.starts() == [] and voice.states(h) == []

    run(scenario())


def test_inactivity_timeout_with_a_controlled_clock(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        core = VoiceConfig(active_session_timeout_seconds=60)
        async with voice.harness(core=core) as h:
            await h.grant(work)
            pid = (await voice.start(h))["helper_pid"]
            voice.clock.advance(59)
            await voice.manager.tick()
            assert voice.manager.status()["state"] == "LISTENING"
            # Speech counts as activity and restarts the countdown.
            voice.fake.inject(event="speech_started", at=1.0)
            await h.until(lambda: voice.manager.status()["state"] == "TRANSCRIBING")
            voice.fake.inject(event="speech_ended", recognised=False)
            await h.until(lambda: voice.manager.status()["state"] == "LISTENING")
            voice.clock.advance(59)
            await voice.manager.tick()
            assert voice.manager.active and voice.manager.status()["idle_seconds"] == 59
            voice.clock.advance(1)
            await voice.manager.tick()
            assert not voice.manager.active and not voice.fake.alive(pid)
            status = await h.rpc("voice.status")
            assert status["state"] == "OFF" and status["microphone"] == "CLOSED"
            assert status["last_end"]["reason"] == "nothing was said for 60 seconds"
            assert status["last_end"]["helper_exited"] is True
            # Nothing restarts a session by itself.
            voice.clock.advance(3600)
            await voice.manager.tick()
            assert len(voice.fake.starts()) == 1

    run(scenario())


def test_a_running_task_does_not_keep_the_microphone_open(
    voice: Voice, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        core = VoiceConfig(active_session_timeout_seconds=60)
        async with voice.harness(core=core) as h:  # the scripted model never answers
            await h.grant(work)
            await voice.start(h)
            task = await voice.say(h, "take a long time", seq=1)
            await h.until(lambda: voice.manager.status()["state"] == "THINKING")
            voice.clock.advance(61)
            await voice.manager.tick()
            assert not voice.manager.active and not voice.fake.running()
            assert h.sup.tasks.get(task)["state"] not in ("CANCELLED", "FAILED")

    run(scenario())


def test_sleep_ends_the_session_and_does_not_resume_it(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with voice.harness() as h:
            await h.grant(work)
            await voice.start(h)
            await voice.manager.tick()
            voice.clock.advance(1)
            await voice.manager.tick()
            assert voice.manager.active
            voice.clock.sleep(1800)
            voice.clock.advance(1)
            await voice.manager.tick()
            assert not voice.manager.active and not voice.fake.running()
            assert voice.manager.status()["last_end"]["reason"] == "the Mac went to sleep"
            voice.clock.advance(5)
            await voice.manager.tick()
            assert len(voice.fake.starts()) == 1

    run(scenario())


def test_helper_crash_ends_the_session(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with voice.harness() as h:
            await h.grant(work)
            await voice.start(h)
            voice.fake.crash()
            await h.until(lambda: not voice.manager.active)
            status = await h.rpc("voice.status")
            assert status["state"] == "OFF"
            assert status["last_end"]["reason"] == "the voice helper stopped unexpectedly"
            assert voice.states(h)[-1] == "ENDED" and not voice.fake.running()
            # The helper reports why it ended itself, for example the device going away.
            await voice.start(h)
            voice.fake.inject(event="ended", reason="device_changed")
            voice.fake.crash(0)
            await h.until(lambda: not voice.manager.active)
            assert "microphone changed" in voice.manager.status()["last_end"]["reason"]
            assert len(voice.fake.starts()) == 2

    run(scenario())


def test_stop_kills_a_helper_that_will_not_exit(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        voice.fake.plan(stubborn=True)
        async with voice.harness() as h:
            await h.grant(work)
            pid = (await voice.start(h))["helper_pid"]
            started = time.monotonic()
            stopped = await h.rpc("voice.stop")
            assert stopped["state"] == "OFF" and not voice.fake.alive(pid)
            assert stopped["last_end"]["helper_exited"] is True
            assert 0.9 < time.monotonic() - started < 5

    run(scenario())


def test_supervisor_shutdown_closes_the_session(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with voice.harness() as h:
            await h.grant(work)
            first = (await voice.start(h))["helper_pid"]
        assert not voice.fake.alive(first)
        # The control socket disappearing is enough: nobody could see or stop the session.
        async with voice.harness() as h:
            second = (await voice.start(h))["helper_pid"]
            h.sup.paths.socket.unlink()
            await voice.manager.tick()
            assert not voice.manager.active and not voice.fake.alive(second)
            assert voice.manager.status()["last_end"]["reason"] == "the supervisor is stopping"

    run(scenario())


def test_dormant_always_means_no_session(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with voice.harness() as h:
            await h.grant(work)
            assert (await h.rpc("system.status"))["state"] == "DORMANT"
            await voice.start(h)
            system = await h.rpc("system.status")
            assert system["state"] == "ACTIVE"
            assert system["features"]["voice"]["microphone"] == "OPEN"
            assert "partial" not in system["features"]["voice"]
            await h.rpc("voice.stop")
            system = await h.rpc("system.status")
            assert system["state"] == "DORMANT" and not voice.fake.running()
            assert system["features"]["voice"]["microphone"] == "CLOSED"

    run(scenario())


def test_start_that_never_becomes_ready_is_abandoned(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        voice.fake.plan(hang=True)
        async with voice.harness() as h:
            await h.grant(work)
            with pytest.raises(DeadlineExceeded, match="answer it and start again"):
                await voice.start(h)
            assert not voice.manager.active and not voice.fake.running()
            assert voice.states(h) == ["ACTIVATING", "ENDED"]

    run(scenario())


def test_barge_in_stops_speech_but_not_the_work(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        voice.fake.plan(auto_speak=False)
        async with voice.harness(call("system.status"), FINISH) as h:
            await h.grant(work)
            await voice.start(h, speak=True)
            first = await voice.say(h, "say hello", seq=1)
            assert await h.settle(first) == "SUCCEEDED"
            await h.until(lambda: voice.manager.status()["state"] == "SPEAKING")
            speaking = voice.fake.commands("speak")
            assert len(speaking) == 2

            # The owner starts talking: the helper cuts playback and reports it.
            for command in speaking:
                voice.fake.inject(
                    event="speak_finished", id=command["id"], completed=False, reason="barge_in"
                )
            voice.fake.inject(event="barge_in")
            voice.fake.inject(event="speech_started", at=5.0)
            await h.until(lambda: voice.manager.status()["state"] == "TRANSCRIBING")
            second = await voice.say(h, "show system status", seq=2)
            assert await h.settle(second) == "SUCCEEDED"
            assert h.sup.tasks.get(first)["state"] == "SUCCEEDED"

            # The on-screen "stop talking" control: silence, and the session and tasks live on.
            await h.until(lambda: len(voice.fake.commands("speak")) > 2)
            assert (await h.rpc("voice.barge_in")) == {"interrupted": True}
            await h.until(lambda: voice.fake.commands("stop_speaking"))
            assert voice.fake.commands("stop_speaking") == [{"cmd": "stop_speaking"}]
            assert voice.manager.active and "task.cancel_requested" not in h.kinds(second)
            assert not any(
                row["cancel_requested"] for row in h.sup.database.all("SELECT * FROM tasks")
            )

    run(scenario())


def test_a_repeated_utterance_line_is_one_task(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with voice.harness(call("system.status"), FINISH) as h:
            await h.grant(work)
            await voice.start(h)
            for _ in range(3):
                voice.fake.inject(event="utterance", seq=1, text="say hello")
            voice.fake.inject(event="utterance", seq=2, text="say goodbye")
            await h.until(lambda: len(voice.tasks(h)) == 2)
            voice.fake.inject(event="utterance", seq=1, text="say hello")
            voice.fake.inject(event="utterance", seq="3", text="not a number")
            voice.fake.inject(event="utterance", seq=True, text="not a number")
            voice.fake.inject(event="speech_ended", recognised=False)
            await asyncio.sleep(0.3)
            assert [task["objective"] for task in voice.tasks(h)] == ["say hello", "say goodbye"]
            assert len(voice.events(h, "voice.submitted")) == 2

    run(scenario())


def test_stray_audio_cannot_flood_the_queue(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with voice.harness(max_pending_tasks=2) as h:  # the model never answers
            await h.grant(work)
            await voice.start(h)
            for seq in range(1, 7):
                voice.fake.inject(event="utterance", seq=seq, text=f"television line {seq}")
            await h.until(lambda: len(voice.events(h, "voice.ignored")) == 4)
            assert len(voice.tasks(h)) == 2
            assert {e["reason"] for e in voice.events(h, "voice.ignored")} == {"busy"}

    run(scenario())


def test_wake_word_only_filters_inside_a_session(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        async with voice.harness(call("system.status"), FINISH, wake_word="computer") as h:
            await h.grant(work)
            await asyncio.sleep(0.2)
            # Configuring a wake word starts nothing: there is no listener outside a session.
            assert voice.fake.starts() == [] and voice.fake.probes() == []
            await voice.start(h)
            voice.fake.inject(event="utterance", seq=1, text="what a nice day outside")
            voice.fake.inject(event="utterance", seq=2, text="computers are everywhere")
            voice.fake.inject(event="utterance", seq=3, text="Computer.")
            await h.until(lambda: len(voice.events(h, "voice.ignored")) == 3)
            assert voice.tasks(h) == []
            task = await voice.say(h, "Computer, say hello", seq=4)
            assert h.sup.tasks.get(task)["scope_id"] == "s"
            assert voice.tasks(h)[0]["objective"] == "say hello"
            # Ending the session by voice needs no wake word, and only ever closes the microphone.
            voice.fake.inject(event="utterance", seq=5, text="Stop listening.")
            await h.until(lambda: not voice.manager.active)
            assert voice.manager.status()["last_end"]["reason"] == "ended by voice command"
            assert not voice.fake.running()

    run(scenario())


def test_own_speech_is_not_taken_as_a_request(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        voice.fake.plan(auto_speak=False)
        async with voice.harness(call("system.status"), FINISH) as h:
            await h.grant(work)
            await voice.start(h, speak=True)
            task = await voice.say(h, "say hello", seq=1)
            assert await h.settle(task) == "SUCCEEDED"
            await h.until(lambda: len(voice.fake.commands("speak")) == 2)
            voice.fake.inject(event="utterance", seq=2, text="the system is healthy nothing needs")
            await h.until(lambda: len(voice.events(h, "voice.ignored")) == 1)
            assert voice.events(h, "voice.ignored")[0]["reason"] == "echo_of_own_speech"
            assert len(voice.tasks(h)) == 1

    run(scenario())


def test_transcript_can_be_corrected_on_screen_before_it_is_submitted(
    voice: Voice, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        async with voice.harness(call("system.status"), FINISH, confirm_transcript=True) as h:
            await h.grant(work)
            await voice.start(h)
            with pytest.raises(Conflict):
                await h.rpc("voice.confirm")
            voice.fake.inject(event="utterance", seq=1, text="delete the reports folder")
            await h.until(lambda: voice.manager.status()["state"] == "CONFIRMING")
            status = await h.rpc("voice.status")
            assert status["held_transcript"] == "delete the reports folder"
            assert voice.tasks(h) == []
            await h.rpc("voice.discard")
            assert voice.tasks(h) == [] and voice.manager.status()["state"] == "LISTENING"

            voice.fake.inject(event="utterance", seq=2, text="list the reports folder")
            await h.until(lambda: voice.manager.status()["state"] == "CONFIRMING")
            await h.rpc("voice.confirm", text="list the exports folder")
            assert [task["objective"] for task in voice.tasks(h)] == ["list the exports folder"]
            voice.fake.inject(event="utterance", seq=3, text="say hello")
            await h.until(lambda: voice.manager.status()["held_transcript"] == "say hello")
            await h.rpc("voice.confirm")
            assert [task["objective"] for task in voice.tasks(h)][1] == "say hello"

    run(scenario())


def test_helper_arguments_come_from_settings_only(voice: Voice, run: Run, work: Path) -> None:
    async def scenario() -> None:
        core = VoiceConfig(active_session_timeout_seconds=120)
        options = {
            "locale": "en-GB",
            "barge_in": False,
            "tts_volume_percent": 50,
            "tts_rate_percent": 40,
        }
        async with voice.harness(core=core, permission_identity="launcher", **options) as h:
            await h.grant(work)
            await voice.start(h)
            # Settings are part of the configuration hash every task records.
            await voice.say(h, "show system status", seq=1)
            start = voice.fake.starts()[0]
            assert start["argv"] == [
                "session", "--locale", "en-GB", "--silence-ms", "900", "--idle-seconds", "150",
                "--keepalive-seconds", "10", "--volume", "0.5", "--no-barge-in", "--rate", "0.4",
            ]  # fmt: skip
            # The helper inherits no SUAR state and nothing from the caller's environment.
            assert not [name for name in start["env"] if name.startswith(("SUAR", "PYTHON"))]
        async with voice.harness(audio_file="/tmp/x.aiff") as h:
            status = await voice.start(h)
            assert voice.fake.starts()[1]["argv"][-3:] == [
                "--own-identity",
                "--audio-file",
                "/tmp/x.aiff",
            ]
            assert status["microphone"] == "OPEN"  # the stand-in claims a microphone

    run(scenario())


def test_permission_states_are_explained_without_prompting(
    voice: Voice, run: Run, work: Path
) -> None:
    settings = VoiceSettings()

    def rows(**changed: object) -> dict[str, tuple[str, str]]:
        voice.fake.plan(status=AUTHORIZED | changed)
        found = permissions.doctor_rows(permissions.probe(settings), settings)
        return {str(row["check"]): (str(row["status"]), str(row["detail"])) for row in found}

    healthy = rows()
    assert {status for status, _ in healthy.values()} == {"PASS"}
    assert "no audio leaves this Mac" in healthy["voice_speech"][1]
    denied = rows(microphone="denied")["voice_microphone"]
    assert denied[0] == "FAIL" and "Privacy & Security > Microphone" in denied[1]
    assert "suar-voice" in denied[1] and "keep working" in denied[1]
    unasked = rows(microphone="not_determined")["voice_microphone"]
    assert unasked[0] == "SKIP" and "answer the prompt once" in unasked[1]
    assert rows(microphone="restricted")["voice_microphone"][0] == "FAIL"
    engine = dict(AUTHORIZED["engine"])  # type: ignore[call-overload]
    missing = rows(engine=engine | {"model_installed": False})["voice_speech"]
    assert missing[0] == "FAIL" and "install-model" in missing[1]
    assert rows(engine=engine | {"locale": None})["voice_speech"][0] == "FAIL"
    assert rows(engine=engine | {"available": False})["voice_speech"][0] == "FAIL"
    # Every look used the read-only status command; none started a session.
    assert voice.fake.starts() == [] and len(voice.fake.probes()) == 7
    assert all(probe["argv"][0] == "status" for probe in voice.fake.probes())

    voice.fake.plan()  # the status command fails
    assert permissions.doctor_rows(permissions.probe(settings), settings)[0]["status"] == "FAIL"
    (voice.fake.folder / "suar-voice").unlink()
    absent = permissions.doctor_rows(permissions.probe(settings), settings)
    assert absent == [
        {
            "check": "voice_helper",
            "status": "SKIP",
            "detail": "the voice helper is not built; run scripts/build_helper.sh voice",
        }
    ]

    async def scenario() -> None:
        async with voice.harness() as h:
            await h.grant(work)
            doctor = await h.rpc("system.doctor")
            assert {"check": "voice_helper", "status": "UNAVAILABLE"}.items() <= doctor["checks"][
                -1
            ].items()
            with pytest.raises(Exception, match="not built"):
                await voice.start(h)
            assert not voice.manager.active

    run(scenario())


def test_denied_microphone_fails_clearly_and_is_not_retried(
    voice: Voice, run: Run, work: Path
) -> None:
    async def scenario() -> None:
        voice.fake.plan(error="MICROPHONE_DENIED", status=AUTHORIZED | {"microphone": "denied"})
        async with voice.harness() as h:
            await h.grant(work)
            with pytest.raises(PermissionRequired) as denied:
                await voice.start(h)
            assert "System Settings > Privacy & Security > Microphone" in denied.value.message
            assert denied.value.code == "PERMISSION_REQUIRED"
            assert denied.value.details == {"code": "MICROPHONE_DENIED"}
            assert voice.states(h) == ["ACTIVATING", "ENDED"]
            # No loop: time passing and status checks never start the helper again.
            for _ in range(5):
                voice.clock.advance(30)
                await voice.manager.tick()
            checks = (await h.rpc("voice.permissions"))["checks"]
            assert [row["status"] for row in checks] == ["PASS", "FAIL", "PASS"]
            assert len(voice.fake.starts()) == 1 and not voice.fake.running()
            assert (await h.rpc("voice.status"))["state"] == "OFF"

    run(scenario())


def test_spoken_text_is_short_and_free_of_code_and_secrets() -> None:
    summary = (
        "Created **report.md** in `~/work`. See [the docs](https://example.com/a?b=c).\n"
        "```python\nprint('secret')\n```\n"
        "Token: api_key=abcdef123456 was found.\n\n" + "More detail follows here. " * 40
    )
    sentences = speech.spoken_sentences(summary, 200)
    joined = " ".join(sentences)
    assert sentences[0] == "Created report.md in ~/work."
    assert "print" not in joined and "abcdef123456" not in joined and "https://" not in joined
    assert "Code is on screen." in sentences and sentences[-1] == speech.MORE
    assert sum(map(len, sentences[:-1])) <= 260
    assert speech.spoken_sentences("", 200) == []
    assert speech.spoken_sentences("Done [[volm 1.0]] now. [[rate 900", 200) == ["Done now."]
    assert speech.strip_wake_word("Hey computer: open it", "hey computer") == "open it"
    assert speech.strip_wake_word("computers", "computer") is None
    assert speech.is_bare_decision("Yes, please!") and not speech.is_bare_decision("yes delete it")


class Daemon:
    """The installed supervisor as a real process, with the scripted helper."""

    def __init__(self, paths: AppPaths, fake: FakeHelper) -> None:
        self.paths = paths
        self.env = {**os.environ, "SUAR_HOME": str(paths.root), "SUAR_HELPERS": str(fake.folder)}
        paths.config_file.write_text("schema_version = 1\n[resources]\ndisk_reserve_gb = 0\n")
        self.process = self.start()

    def start(self) -> subprocess.Popen[bytes]:
        binary = Path(sys.executable).parent / "suar-supervisor"
        process = subprocess.Popen([binary, "--serve"], env=self.env, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                Client(self.paths).__exit__()
                return process
            except ServiceUnavailable:
                time.sleep(0.05)
        process.kill()
        raise AssertionError("supervisor did not start")

    def cli(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        binary = Path(sys.executable).parent / "suar"
        return subprocess.run(
            [binary, *arguments], env=self.env, capture_output=True, text=True, timeout=40
        )


def wait(check: Callable[[], object], seconds: float = 15) -> None:
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.05)


def test_killed_supervisor_cannot_leave_a_helper_behind(voice: Voice) -> None:
    daemon = Daemon(voice.paths, voice.fake)
    try:
        with Client(voice.paths) as client:
            status = client.call("voice.start", consent=True)
            assert status["state"] == "LISTENING"
            assert client.call("system.status")["state"] == "ACTIVE"
        pid = status["helper_pid"]
        assert (
            voice.fake.alive(pid) and int(voice.paths.run.joinpath("voice.pid").read_text()) == pid
        )
        daemon.process.send_signal(signal.SIGKILL)
        daemon.process.wait(10)
        # Nothing asked the helper to stop: it notices that its supervisor is gone.
        wait(lambda: not voice.fake.alive(pid), 5)

        # A helper that ignores everything is found and killed by the next supervisor.
        voice.fake.plan(stubborn=True)
        daemon.process = daemon.start()
        with Client(voice.paths) as client:
            stuck = client.call("voice.start", consent=True)["helper_pid"]
        daemon.process.send_signal(signal.SIGKILL)
        daemon.process.wait(10)
        time.sleep(0.5)
        assert voice.fake.alive(stuck)
        daemon.process = daemon.start()
        wait(lambda: not voice.fake.alive(stuck), 10)
        with Client(voice.paths) as client:
            assert client.call("voice.status")["state"] == "OFF"
            assert client.call("system.status")["state"] == "DORMANT"
    finally:
        daemon.process.kill()
        daemon.process.wait(10)


def test_cli_starts_stops_and_checks(voice: Voice) -> None:
    daemon = Daemon(voice.paths, voice.fake)
    try:
        assert '"state": "OFF"' in daemon.cli("voice", "status").stdout
        started = daemon.cli("voice", "start", "--speak")
        assert started.returncode == 0 and '"microphone": "OPEN"' in started.stdout
        assert '"speak": true' in started.stdout
        again = daemon.cli("voice", "start")
        assert again.returncode == 2 and "already active" in again.stderr
        checks = daemon.cli("voice", "permissions")
        assert checks.returncode == 0 and "voice_microphone" in checks.stdout
        assert daemon.cli("voice", "quiet").returncode == 0
        stopped = daemon.cli("voice", "stop")
        assert '"ended": true' in stopped.stdout and not voice.fake.running()
        assert daemon.cli("system", "stop").returncode == 0
        assert daemon.process.wait(20) == 0
    finally:
        daemon.process.kill()
        daemon.process.wait(10)
