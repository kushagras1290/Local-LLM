"""Voice session manager (B34): at most one session, started only by the owner.

Privacy invariants, each with a test:

* No helper process, and therefore no microphone, exists unless ``start`` was called with consent.
* A second ``start`` is refused; it never opens a second device.
* The session is over only when the helper process has been reaped. Stop, timeout, sleep, a
  helper crash and supervisor shutdown all go through ``_end``, which kills what does not exit.
* Nothing restarts a session. After any end the owner has to start again.
* A recognised utterance becomes an ordinary task through ``services.submit``. Voice has no
  path to approvals: this module never sees the broker.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import sqlite3
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from suar import features
from suar.errors import Conflict, DeadlineExceeded, InvalidRequest, SuarError
from suar.features import Services
from suar.logs import log
from suar.paths import write_private
from suar.storage.tasks import TERMINAL, new_id
from suar.voice import speech
from suar.voice.errors import HelperProtocolError, PermissionRequired, VoiceError
from suar.voice.helper import Event, HelperProcess
from suar.voice.permissions import explain
from suar.voice.settings import VoiceSettings

_logger = logging.getLogger("suar.voice")

Mode = Literal["instant", "thinking", "deep_research"]
Clock = Callable[[], float]
Argv = Callable[[VoiceSettings, int], list[str]]

TICK_SECONDS = 1.0
START_SECONDS = 45.0
STOP_GRACE_SECONDS = 2.0
HELPER_KEEPALIVE_SECONDS = 10
# The helper enforces the same inactivity limit itself, a little later, in case this process hangs.
HELPER_IDLE_MARGIN_SECONDS = 30
# Wall time running this far ahead of monotonic time means the Mac slept in between.
SLEEP_GAP_SECONDS = 10.0
ECHO_SECONDS = 4.0
SPEAKING_GRACE_SECONDS = 120.0
PS_SECONDS = 5.0
PERMISSION_CODES = frozenset(
    {"MICROPHONE_DENIED", "MICROPHONE_RESTRICTED", "MICROPHONE_NOT_DETERMINED", "SCREEN_LOCKED"}
)
ENDED_BY_HELPER = {
    "timeout": "nothing was said for a while",
    "sleep": "the Mac went to sleep",
    "screen_locked": "the screen was locked",
    "user_switched": "another user took over the screen",
    "device_changed": "the microphone changed or was disconnected",
    "supervisor_silent": "the helper lost contact with the supervisor",
    "max_duration": "the session reached its maximum length",
    "input_ended": "the test audio file ended",
}
APPROVAL_HINT = "That needs your approval on screen. I cannot take approvals by voice."
QUESTION_HINT = "The task has a question for you on screen."
REJECTED_HINT = "I could not accept that request. The reason is on screen."
STATUS_LEAD = {"PARTIAL": "Partly done. ", "FAILED": "That did not work. ", "CANCELLED": ""}
NO_REPORT = "The task finished. Its report is on screen."


def helper_argv(settings: VoiceSettings, timeout_seconds: int) -> list[str]:
    """Fixed argument list for one session. Nothing from a task or a transcript reaches it."""
    argv = [
        str(features.helper("voice")),
        "session",
        "--locale",
        settings.locale,
        "--silence-ms",
        str(settings.end_of_utterance_ms),
        "--idle-seconds",
        str(timeout_seconds + HELPER_IDLE_MARGIN_SECONDS),
        "--keepalive-seconds",
        str(HELPER_KEEPALIVE_SECONDS),
        "--volume",
        str(settings.tts_volume_percent / 100),
    ]
    if settings.permission_identity == "helper":
        argv.append("--own-identity")
    if not settings.barge_in:
        argv.append("--no-barge-in")
    if not settings.echo_cancellation:
        argv.append("--no-echo-cancel")
    if settings.tts_rate_percent is not None:
        argv += ["--rate", str(settings.tts_rate_percent / 100)]
    if settings.tts_voice is not None:
        argv += ["--voice", settings.tts_voice]
    if settings.audio_file is not None:
        argv += ["--audio-file", settings.audio_file]
    return argv


@dataclass(slots=True)
class _Session:
    session_id: str
    scope_id: str
    mode: Mode
    speak: bool
    helper: HelperProcess
    started_utc: str
    last_activity: float
    state: str = "ACTIVATING"
    source: str | None = None
    device: str | None = None
    hearing: bool = False
    partial: str = ""
    held: tuple[int, str] | None = None
    last_seq: int = 0
    spoken_count: int = 0
    end_reason: str | None = None
    # Tasks this session submitted that have not finished: task id -> last state seen.
    pending: dict[str, str] = field(default_factory=dict)
    # Sentences sent to the helper and not yet finished: speak id -> text.
    speaking: dict[str, str] = field(default_factory=dict)
    # Those of them that began to play: the microphone may have heard them.
    started: set[str] = field(default_factory=set)
    said: list[tuple[float, str]] = field(default_factory=list)
    # When the speech now being heard began. An echo is judged against that moment.
    heard_at: float | None = None
    reader: asyncio.Task[None] | None = None
    # The latest chat turn: spoken requests follow it, and the window follows them.
    last_task: str | None = None
    closing: asyncio.Task[None] | None = None


class VoiceManager:
    def __init__(
        self,
        services: Services,
        settings: VoiceSettings,
        *,
        argv: Argv = helper_argv,
        clock: Clock = time.monotonic,
        wall: Clock = time.time,
        start_seconds: float = START_SECONDS,
        stop_grace_seconds: float = STOP_GRACE_SECONDS,
    ) -> None:
        self._services = services
        self._settings = settings
        self._argv = argv
        self._clock = clock
        self._wall = wall
        self._start_seconds = start_seconds
        self._stop_grace = stop_grace_seconds
        self._timeout = services.config.voice.active_session_timeout_seconds
        self._session: _Session | None = None
        self._starting = asyncio.Lock()
        self._review: asyncio.Task[None] | None = None
        self._review_again = False
        self._ticked: tuple[float, float] | None = None
        self._last_end: dict[str, object] | None = None
        # Counts stop requests, so one that arrives while a helper is being started still counts.
        self._stops = 0
        # A helper that was told to die and has not been seen to.
        self._unreaped: HelperProcess | None = None
        self._pid_file = services.paths.run / "voice.pid"

    # -- what others may ask --------------------------------------------------------------------

    @property
    def active(self) -> bool:
        return self._session is not None

    def status(self, *, private: bool = True) -> dict[str, object]:
        """``private`` adds what was heard; it is left out of the general system status."""
        session = self._session
        result: dict[str, object] = {
            "state": session.state if session else "OFF",
            "microphone": self._microphone(session),
            "timeout_seconds": self._timeout,
            "wake_word": self._settings.wake_word,
            "last_end": self._last_end,
        }
        if session is None:
            return result
        result |= {
            "session_id": session.session_id,
            "started_utc": session.started_utc,
            "scope_id": session.scope_id,
            "mode": session.mode,
            "speak": session.speak,
            "source": session.source,
            "device": session.device,
            "helper_pid": session.helper.pid,
            "idle_seconds": int(self._clock() - session.last_activity),
            "pending_tasks": dict(session.pending),
            "awaiting_confirmation": session.held is not None,
            "last_task": session.last_task,
        }
        if private:
            result |= {
                "partial": session.partial,
                "held_transcript": (session.held or (0, None))[1],
            }
        return result

    def follow(self, task_id: str | None) -> dict[str, object]:
        """The owner typed in the chat or started a new one: speech continues from there."""
        if self._session is not None:
            self._session.last_task = task_id
        return self.status()

    def _microphone(self, session: _Session | None) -> str:
        if session is None:
            if self._unreaped is not None and self._unreaped.exit_code is None:
                return "UNKNOWN"
            return "CLOSED"
        if session.source == "file":
            return "CLOSED (reading an audio file)"
        return "OPEN" if session.source == "microphone" else "OPENING"

    async def start(
        self,
        *,
        consent: bool,
        scope_id: str,
        mode: Mode,
        speak: bool | None,
        follows: str | None = None,
    ) -> dict[str, object]:
        if consent is not True:
            raise InvalidRequest("a voice session opens the microphone: it needs consent=true")
        async with self._starting:
            if self._session is not None:
                raise Conflict("a voice session is already active; end it with: suar voice stop")
            if self._unreaped is not None and self._unreaped.exit_code is None:
                raise Conflict(
                    f"the previous voice helper did not exit (process {self._unreaped.pid});"
                    " restart the supervisor"
                )
            self._services.scopes.require_active(scope_id)
            argv = self._argv(self._settings, self._timeout)
            stops = self._stops
            helper = await HelperProcess.spawn(argv)
            if self._stops != stops:
                helper.kill()
                await helper.close(self._stop_grace)
                raise VoiceError("the voice session was stopped while it was starting")
            session = _Session(
                session_id=new_id("v"),
                scope_id=scope_id,
                mode=mode,
                speak=self._services.config.voice.tts_auto_play if speak is None else speak,
                helper=helper,
                started_utc=self._services.database.now(),
                last_activity=self._clock(),
                last_task=follows,
            )
            self._session = session
            try:
                write_private(self._pid_file, str(helper.pid).encode())
                self._emit(session, "ACTIVATING")
                await asyncio.wait_for(self._until_ready(session), self._start_seconds)
            except TimeoutError:
                await self._end(session, "the microphone did not open in time")
                raise DeadlineExceeded(
                    f"the microphone did not open within {int(self._start_seconds)} seconds;"
                    " if macOS asked for permission, answer it and start again"
                ) from None
            except SuarError as error:
                await self._end(session, error.message)
                raise
            except BaseException:
                # Cancelled mid-start: never leave a helper nobody is watching. The session stays
                # registered until the helper is reaped, so no second one can start beside it.
                helper.kill()
                session.closing = asyncio.create_task(self._close(session, "start was cancelled"))
                raise
            if session.closing is not None:
                await self._end(session, "ended while starting")
                raise VoiceError("the voice session ended while it was starting")
            session.last_activity = self._clock()
            session.reader = asyncio.create_task(self._read(session))
            self._sync(session)
            return self.status()

    async def stop(self, reason: str = "stopped by the owner") -> dict[str, object]:
        self._stops += 1
        session = self._session
        if session is not None:
            await self._end(session, reason)
        return self.status() | {"ended": session is not None}

    async def interrupt(self) -> dict[str, object]:
        """Stop talking now. Tasks keep running: silence is not cancellation."""
        session = self._session
        if session is None or not session.speaking:
            return {"interrupted": False}
        await session.helper.send({"cmd": "stop_speaking"})
        return {"interrupted": True}

    async def confirm(self, text: str | None) -> dict[str, object]:
        """Submit the held transcript, as heard or as the owner corrected it on screen."""
        session = self._session
        if session is None or session.held is None:
            raise Conflict("no transcript is waiting for confirmation")
        seq, heard = session.held
        session.held = None
        session.last_activity = self._clock()
        await self._submit(session, speech.clean_transcript(text) if text else heard, seq)
        self._sync(session)
        return self.status()

    async def discard(self) -> dict[str, object]:
        session = self._session
        if session is None or session.held is None:
            raise Conflict("no transcript is waiting for confirmation")
        session.held = None
        self._ignored(session, "discarded_by_owner")
        self._sync(session)
        return self.status()

    # -- starting and ending ---------------------------------------------------------------------

    async def _until_ready(self, session: _Session) -> None:
        async for event in session.helper.events():
            if event["event"] == "ready":
                session.source = str(event.get("source"))
                session.device = str(event["device"]) if "device" in event else None
                return
            if event["event"] == "error":
                code = str(event.get("code"))
                kind = PermissionRequired if code in PERMISSION_CODES else VoiceError
                raise kind(explain(code, self._settings), code=code)
        raise VoiceError("the voice helper exited before the microphone opened")

    async def _end(self, session: _Session, reason: str) -> None:
        """Idempotent and shielded: once begun, closing finishes even if the caller is cancelled."""
        if session.closing is None:
            session.closing = asyncio.create_task(self._close(session, reason))
        await asyncio.shield(session.closing)

    async def _close(self, session: _Session, reason: str) -> None:
        if session.reader is not None:
            session.reader.cancel()
        gone = await session.helper.close(self._stop_grace)
        if gone:
            self._pid_file.unlink(missing_ok=True)
        else:
            self._unreaped = session.helper  # the pid file stays for the next start-up
        if self._session is session:
            self._session = None
        self._last_end = {
            "session_id": session.session_id,
            "reason": reason,
            "ended_utc": self._now(),
            "helper_exited": gone,
        }
        session.state = "ENDED"
        fields = {"reason": reason, "microphone": "CLOSED" if gone else "UNKNOWN"}
        self._emit(session, "ENDED", **fields)
        level = logging.INFO if gone else logging.ERROR
        log(_logger, level, "voice.ended", session_id=session.session_id, **fields)

    async def shutdown(self) -> None:
        await self.stop("the supervisor stopped")
        if self._review is not None:
            self._review.cancel()

    async def recover(self) -> None:
        """After a crash: make sure the previous supervisor's helper really is gone."""
        try:
            pid = int(self._pid_file.read_text("ascii"))
        except OSError, ValueError:
            return
        self._pid_file.unlink(missing_ok=True)
        if pid <= 1 or not await _is_voice_helper(pid):
            return
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
        log(_logger, logging.WARNING, "voice.recovered", pid=pid)
        self._services.tasks.emit(
            "voice.state",
            {"state": "ENDED", "reason": "a helper outlived a crashed supervisor and was stopped"},
        )

    # -- the clock -------------------------------------------------------------------------------

    async def run(self) -> None:
        await self.recover()
        while True:
            await self.tick()
            await asyncio.sleep(TICK_SECONDS)

    async def tick(self) -> None:
        """Everything time-driven: sleep, shutdown, inactivity, and the helper's keepalive."""
        now, wall = self._clock(), self._wall()
        before, self._ticked = self._ticked, (now, wall)
        session = self._session
        if session is None or session.closing is not None:
            return
        slept = before is not None and (wall - before[1]) - (now - before[0]) > SLEEP_GAP_SECONDS
        if slept:
            await self._end(session, ENDED_BY_HELPER["sleep"])
        elif not self._services.paths.socket.exists():
            # The control socket is how the owner sees and stops a session. No socket, no session.
            await self._end(session, "the supervisor is stopping")
        elif session.state == "ACTIVATING":
            await session.helper.send({"cmd": "keepalive"})
        elif self._overdue(session, now):
            await self._end(session, f"nothing was said for {self._timeout} seconds")
        else:
            await session.helper.send({"cmd": "keepalive"})

    def _overdue(self, session: _Session, now: float) -> bool:
        """A reply being read out holds the session open, but not for ever."""
        idle = now - session.last_activity
        if session.speaking:
            return idle >= self._timeout + SPEAKING_GRACE_SECONDS
        return idle >= self._timeout

    # -- what the helper reports -----------------------------------------------------------------

    async def _read(self, session: _Session) -> None:
        reason = "an internal error ended the session"
        try:
            try:
                async for event in session.helper.events():
                    await self._handle(session, event)
                reason = session.end_reason or "the voice helper stopped unexpectedly"
            except HelperProtocolError as error:
                reason = error.message
        finally:
            # Whatever went wrong, nothing is left listening without a reader.
            failure = sys.exception()
            if failure is not None and not isinstance(failure, asyncio.CancelledError):
                name = type(failure).__name__
                log(_logger, logging.ERROR, "voice.reader_failed", error=name)
            await self._end(session, reason)

    async def _handle(self, session: _Session, event: Event) -> None:
        kind = event["event"]
        if kind == "speech_started":
            session.hearing, session.partial = True, ""
            session.heard_at = self._clock()
            session.last_activity = self._clock()
        elif kind == "partial":
            session.partial = str(event.get("text", ""))[: speech.MAX_PARTIAL_CHARS]
        elif kind == "speech_ended":
            session.hearing, session.partial = False, ""
            session.heard_at = None
        elif kind == "utterance":
            await self._utterance(session, event)
        elif kind == "speak_started":
            session.started.add(str(event.get("id")))
        elif kind == "speak_finished":
            speak_id = str(event.get("id"))
            sentence = session.speaking.pop(speak_id, None)
            # One that was cut off part way was still heard by whoever was listening.
            if sentence is not None and (
                event.get("completed") is True or speak_id in session.started
            ):
                self._remember_said(session, sentence)
            session.started.discard(speak_id)
            session.last_activity = self._clock()
        elif kind == "barge_in":
            for speak_id in session.started & session.speaking.keys():
                self._remember_said(session, session.speaking[speak_id])
            session.speaking.clear()
            session.started.clear()
        elif kind == "error":
            code = str(event.get("code"))
            log(_logger, logging.WARNING, "voice.helper_error", code=code)
            if event.get("fatal") is True:
                session.end_reason = explain(code, self._settings)
        elif kind == "ended":
            helper_reason = ENDED_BY_HELPER.get(str(event.get("reason")))
            session.end_reason = session.end_reason or helper_reason
        self._sync(session)

    def _echo_horizon(self, session: _Session) -> float:
        """Sentences that ended before this cannot be part of what is being heard."""
        began = self._clock() if session.heard_at is None else session.heard_at
        return began - ECHO_SECONDS

    def _remember_said(self, session: _Session, sentence: str) -> None:
        horizon = self._echo_horizon(session)
        recent = [(at, said) for at, said in session.said if at >= horizon]
        session.said = [*recent, (self._clock(), sentence)]

    async def _utterance(self, session: _Session, event: Event) -> None:
        seq = event.get("seq")
        if not isinstance(seq, int) or isinstance(seq, bool) or seq <= session.last_seq:
            return  # a repeated or out-of-order line is never a second request
        session.last_seq = seq
        session.hearing, session.partial = False, ""
        session.last_activity = self._clock()
        horizon, session.heard_at = self._echo_horizon(session), None
        text = speech.clean_transcript(str(event.get("text", "")))
        if not text:
            return
        recent = [said for at, said in session.said if at >= horizon]
        if speech.is_echo(text, [*session.speaking.values(), *recent]):
            self._ignored(session, "echo_of_own_speech")
        elif speech.is_phrase(text, self._settings.stop_phrases):
            await self._end(session, "ended by voice command")
        elif (command := self._after_wake_word(text)) is None:
            self._ignored(session, "no_wake_word")
        elif "WAITING_APPROVAL" in session.pending.values() and speech.is_bare_decision(command):
            # Voice is never an approval. The owner decides on screen, bound to the nonce.
            self._ignored(session, "approval_needs_screen")
            await self._say(session, [APPROVAL_HINT])
        elif self._settings.confirm_transcript:
            session.held = (seq, command)
        else:
            await self._submit(session, command, seq)

    def _after_wake_word(self, text: str) -> str | None:
        """With a wake word configured, only utterances that open with it are requests."""
        if self._settings.wake_word is None:
            return text
        return speech.strip_wake_word(text, self._settings.wake_word) or None

    async def _submit(self, session: _Session, text: str, seq: int) -> None:
        """The same door typed input uses. The key makes one utterance exactly one task."""
        if len(session.pending) >= self._settings.max_pending_tasks:
            self._ignored(session, "busy")
            return
        try:
            task = await self._services.submit(
                client_key=f"voice-{session.session_id}-{seq}",
                objective=text,
                scope_id=session.scope_id,
                mode=session.mode,
                chat=True,
                follows=session.last_task,
            )
        except SuarError as error:
            self._ignored(session, "rejected", detail=error.message)
            await self._say(session, [REJECTED_HINT])
            return
        task_id = str(task["task_id"])
        session.last_task = task_id
        session.pending[task_id] = str(task["state"])
        self._services.tasks.emit(
            "voice.submitted", {"session_id": session.session_id, "seq": seq}, task_id=task_id
        )
        log(_logger, logging.INFO, "voice.submitted", task_id=task_id, characters=len(text))

    # -- replies ---------------------------------------------------------------------------------

    def task_changed(self) -> None:
        """Called after every durable event. Cheap, synchronous, and never does the work itself."""
        session = self._session
        if session is None or not session.pending:
            return
        if self._review is not None and not self._review.done():
            self._review_again = True
            return
        self._review = asyncio.get_running_loop().create_task(self._reviewing())

    async def _reviewing(self) -> None:
        self._review_again = True
        while self._review_again:
            self._review_again = False
            session = self._session
            if session is None or session.closing is not None:
                return
            for task_id, seen in list(session.pending.items()):
                state = str(self._services.tasks.get(task_id)["state"])
                if state == seen:
                    continue
                session.pending[task_id] = state
                if state in TERMINAL:
                    del session.pending[task_id]
                    await self._reply(session, task_id, state)
                elif state == "WAITING_APPROVAL":
                    await self._say(session, [APPROVAL_HINT])
                elif state == "WAITING_USER":
                    await self._say(session, [QUESTION_HINT])
            self._sync(session)

    async def _reply(self, session: _Session, task_id: str, state: str) -> None:
        """Speak the report summary of a task this session asked for. Nothing else is read out."""
        row = self._services.database.one(
            "SELECT report_json FROM reports WHERE task_id=?", task_id
        )
        summary = str(json.loads(row["report_json"]).get("summary", "")) if row else ""
        text = STATUS_LEAD.get(state, "") + summary if summary else NO_REPORT
        sentences = speech.spoken_sentences(text, self._settings.max_spoken_chars)
        self._services.tasks.emit(
            "voice.reply",
            {
                "session_id": session.session_id,
                "spoken": session.speak,
                "sentences": len(sentences),
            },
            task_id=task_id,
        )
        await self._say(session, sentences)

    async def _say(self, session: _Session, sentences: list[str]) -> None:
        """One command per sentence, so speech starts at once and can be cut between sentences."""
        if not session.speak or session.hearing or session.closing is not None:
            return
        for sentence in sentences:
            session.spoken_count += 1
            speak_id = f"{session.session_id}-{session.spoken_count}"
            session.speaking[speak_id] = sentence
            if not await session.helper.send({"cmd": "speak", "id": speak_id, "text": sentence}):
                session.speaking.pop(speak_id, None)
                return

    # -- visible state ---------------------------------------------------------------------------

    def _sync(self, session: _Session) -> None:
        """Derive the state a UI shows from what is actually going on, and publish changes."""
        if session.closing is not None or session.state == "ENDED":
            return
        if session.speaking:
            state = "SPEAKING"
        elif session.hearing:
            state = "TRANSCRIBING"
        elif session.held is not None:
            state = "CONFIRMING"
        elif session.pending:
            state = "THINKING"
        else:
            state = "LISTENING"
        if state != session.state:
            session.state = state
            self._emit(session, state)

    def _emit(self, session: _Session, state: str, **extra: object) -> None:
        """Durable and free of transcript text: this is the microphone's audit trail."""
        payload: dict[str, object] = {
            "session_id": session.session_id,
            "state": state,
            "microphone": self._microphone(session),
            **extra,
        }
        try:
            self._services.tasks.emit("voice.state", payload)
        except (sqlite3.Error, SuarError) as error:
            # Recording the change must never stand in the way of making it.
            log(_logger, logging.ERROR, "voice.event_lost", state=state, error=type(error).__name__)

    def _ignored(self, session: _Session, reason: str, **extra: object) -> None:
        self._services.tasks.emit(
            "voice.ignored", {"session_id": session.session_id, "reason": reason, **extra}
        )

    def _now(self) -> str:
        return self._services.database.now()

    def was_spoken(self, task_id: str) -> bool:
        """Whether a task's objective came from a transcript, which survives a restart."""
        row = self._services.database.one(
            "SELECT 1 FROM events WHERE task_id=? AND kind='voice.submitted' LIMIT 1", task_id
        )
        return row is not None


async def _is_voice_helper(pid: int) -> bool:
    """Guards against a recycled pid: only our own helper's session is ours to kill."""
    try:
        marker = f"{features.helper('voice')} session"
        process = await asyncio.create_subprocess_exec(
            "/bin/ps",
            "-o",
            "command=",
            "-p",
            str(pid),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        output, _ = await asyncio.wait_for(process.communicate(), PS_SECONDS)
    except SuarError, OSError:
        return False
    except TimeoutError:
        process.kill()
        return False
    return marker in output.decode("utf-8", "replace")
