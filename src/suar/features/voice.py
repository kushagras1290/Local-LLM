"""Voice (P8-01, P8-02, P8-04): explicit sessions, on-device speech, spoken report summaries.

The microphone is off unless the owner started a session through ``voice.start``. See
``suar.voice.session`` for the invariants and ``docs/phases/voice.md`` for the owner's view.
"""

from __future__ import annotations

import asyncio
from typing import Annotated, Any, Literal

from pydantic import Field

from suar.features import Add, Feature, Nested, Services
from suar.paths import AppPaths
from suar.supervisor.ipc import Method, Params
from suar.voice import permissions
from suar.voice.session import VoiceManager
from suar.voice.settings import VoiceSettings

SPOKEN_NOTE = (
    "This request was spoken and transcribed on this Mac, so a word may have been misheard."
    " If a name, path or number looks wrong, ask before acting on it."
)
MAX_TRANSCRIPT_CHARS = 8000


class Empty(Params):
    pass


class StartParams(Params):
    # Must be true: a client that sends nothing has not asked for the microphone.
    consent: bool = False
    scope_id: Annotated[str, Field(min_length=1, max_length=128)] = "scope-status"
    mode: Literal["instant", "thinking", "deep_research"] = "instant"
    # Read replies aloud. Omitted: the owner's voice.tts_auto_play setting.
    speak: bool | None = None
    # The chat turn that spoken requests continue from.
    follows: Annotated[str, Field(min_length=1, max_length=128)] | None = None


class FollowParams(Params):
    # The turn now at the end of the chat on screen; null for a new chat.
    task_id: Annotated[str, Field(min_length=1, max_length=128)] | None = None


class ConfirmParams(Params):
    # The owner's corrected wording; omitted to accept the transcript as heard.
    text: Annotated[str, Field(min_length=1, max_length=MAX_TRANSCRIPT_CHARS)] | None = None


def assemble(services: Services, **options: Any) -> tuple[Feature, VoiceManager]:
    """``build`` plus the manager, so tests can drive its clock."""
    settings = services.settings("voice", VoiceSettings)
    manager = VoiceManager(services, settings, **options)

    async def start(params: object) -> dict[str, object]:
        assert isinstance(params, StartParams)  # noqa: S101 - guaranteed by Method
        return await manager.start(
            consent=params.consent,
            scope_id=params.scope_id,
            mode=params.mode,
            speak=params.speak,
            follows=params.follows,
        )

    async def follow(params: object) -> dict[str, object]:
        assert isinstance(params, FollowParams)  # noqa: S101
        return manager.follow(params.task_id)

    async def stop(_: object) -> dict[str, object]:
        return await manager.stop()

    async def status(_: object) -> dict[str, object]:
        return manager.status()

    async def barge_in(_: object) -> dict[str, object]:
        return await manager.interrupt()

    async def confirm(params: object) -> dict[str, object]:
        assert isinstance(params, ConfirmParams)  # noqa: S101 - guaranteed by Method
        return await manager.confirm(params.text)

    async def discard(_: object) -> dict[str, object]:
        return await manager.discard()

    async def check(_: object) -> dict[str, object]:
        report = await asyncio.to_thread(permissions.probe, settings)
        return {"report": report, "checks": permissions.doctor_rows(report, settings)}

    def context(task_id: str, _objective: str) -> list[str]:
        return [SPOKEN_NOTE] if manager.was_spoken(task_id) else []

    feature = Feature(
        "voice",
        methods={
            "voice.start": Method(StartParams, start),
            "voice.stop": Method(Empty, stop),
            "voice.follow": Method(FollowParams, follow),
            "voice.status": Method(Empty, status),
            "voice.barge_in": Method(Empty, barge_in),
            "voice.confirm": Method(ConfirmParams, confirm),
            "voice.discard": Method(Empty, discard),
            "voice.permissions": Method(Empty, check),
        },
        jobs=(manager.run,),
        stop=manager.shutdown,
        on_event=manager.task_changed,
        context=context,
        active=lambda: manager.active,
        status=lambda: manager.status(private=False),
        doctor=lambda: permissions.doctor_rows(permissions.probe(settings), settings),
    )
    return feature, manager


def build(services: Services) -> Feature:
    return assemble(services)[0]


def _call(paths: AppPaths, method: str, **params: object) -> int:
    from suar.cli import show
    from suar.client import Client

    with Client(paths) as client:
        show(client.call(method, **params))
    return 0


def cmd_start(options: Any, paths: AppPaths) -> int:
    # Typing this command is the owner's explicit start.
    params: dict[str, object] = {"consent": True, "scope_id": options.scope, "mode": options.mode}
    if options.speak or options.silent:
        params["speak"] = bool(options.speak)
    return _call(paths, "voice.start", **params)


def cmd_stop(options: Any, paths: AppPaths) -> int:
    return _call(paths, "voice.stop")


def cmd_status(options: Any, paths: AppPaths) -> int:
    return _call(paths, "voice.status")


def cmd_quiet(options: Any, paths: AppPaths) -> int:
    return _call(paths, "voice.barge_in")


def cmd_confirm(options: Any, paths: AppPaths) -> int:
    return _call(paths, "voice.confirm", **({"text": options.text} if options.text else {}))


def cmd_discard(options: Any, paths: AppPaths) -> int:
    return _call(paths, "voice.discard")


def cmd_permissions(options: Any, paths: AppPaths) -> int:
    from suar.cli import printable
    from suar.client import Client

    with Client(paths) as client:
        result = client.call("voice.permissions")
    for row in result["checks"]:
        print(f"{row['status']:<5} {row['check']:<18} {printable(row['detail'])}")  # noqa: T201
    return 0 if all(row["status"] != "FAIL" for row in result["checks"]) else 1


def cli(commands: Any, add: Add, nested: Nested) -> None:
    group = nested("voice", "Talk to SUAR: the microphone is on only between start and stop")
    child = add(group, "start", cmd_start, "Start a voice session and open the microphone")
    child.add_argument("--scope", default="scope-status", help="authorization scope id")
    child.add_argument(
        "--mode", choices=("instant", "thinking", "deep_research"), default="instant"
    )
    speech = child.add_mutually_exclusive_group()
    speech.add_argument("--speak", action="store_true", help="read replies aloud")
    speech.add_argument("--silent", action="store_true", help="never read replies aloud")
    add(group, "stop", cmd_stop, "End the session and close the microphone")
    add(group, "status", cmd_status, "Show the session state and what was heard")
    add(group, "quiet", cmd_quiet, "Stop talking now; tasks keep running")
    child = add(group, "confirm", cmd_confirm, "Submit the held transcript")
    child.add_argument("text", nargs="?", help="corrected wording")
    add(group, "discard", cmd_discard, "Drop the held transcript")
    add(group, "permissions", cmd_permissions, "Check microphone and speech permissions")
