"""Media and documents (P4): transcripts, on-screen text, timelines and document text.

Everything is read on this Mac through the ``suar-media`` helper (AVFoundation, Speech, Vision,
PDFKit) and the standard library. Nothing is uploaded and no speech service is ever called.
"""

from __future__ import annotations

import json
import subprocess
from typing import Annotated, Any

from pydantic import Field

from suar import features
from suar.errors import NotFound, ToolFailure
from suar.features import Add, Feature, Nested, Services
from suar.media.helper import HELPER, sweep
from suar.media.index import MediaIndex
from suar.media.settings import MediaSettings
from suar.media.tools import Env, media_tools
from suar.paths import AppPaths
from suar.supervisor.ipc import Method, Params

NAME = "media"
SPEECH_CHECK_SECONDS = 15


class Empty(Params):
    pass


class ForgetParams(Params):
    # A media id from ``media.list``, or the path the file was last read from.
    target: Annotated[str, Field(min_length=1, max_length=4096)]


def _speech(settings: MediaSettings) -> dict[str, object]:
    """Ask the helper which speech models are on this Mac. It never downloads one."""
    try:
        helper = features.helper(HELPER)
    except ToolFailure as error:
        return {"check": "media.speech", "status": "SKIP", "detail": error.message}
    try:
        done = subprocess.run(  # noqa: S603 - our own helper with fixed arguments
            [str(helper), "speech", "-"],
            capture_output=True,
            timeout=SPEECH_CHECK_SECONDS,
            check=False,
            env={"PATH": "/usr/bin:/bin"},
        )
        report = json.loads(done.stdout)
    except OSError, subprocess.TimeoutExpired, ValueError:
        return {"check": "media.speech", "status": "FAIL", "detail": "the helper did not answer"}
    installed = report.get("installed", []) if isinstance(report, dict) else []
    ready = settings.locale in installed
    have = ", ".join(str(item) for item in installed) or "none"
    detail = f"on-device model for {settings.locale}: " + (
        "installed" if ready else f"missing; have {have}"
    )
    return {"check": "media.speech", "status": "PASS" if ready else "FAIL", "detail": detail}


def build(services: Services) -> Feature:
    settings = services.settings(NAME, MediaSettings)
    index = MediaIndex(services.database, services.artifacts, services.research, services.paths)
    # Nothing is running yet, so any staged copy on disk was left by a crash.
    sweep(services.paths)

    def helper_row() -> dict[str, object]:
        try:
            path = features.helper(HELPER)
        except ToolFailure as error:
            return {"check": "media.helper", "status": "FAIL", "detail": error.message}
        return {"check": "media.helper", "status": "PASS", "detail": str(path)}

    async def listing(_: object) -> dict[str, object]:
        return {"items": index.listing()}

    async def forget(params: object) -> dict[str, object]:
        assert isinstance(params, ForgetParams)  # noqa: S101 - validated by the RPC layer
        found = index.find(params.target)
        if not found:
            raise NotFound("nothing is indexed under that id or path")
        removed = [index.forget(media_id) for media_id in found]
        return {
            "forgotten": len(found),
            "sources": sum(item["sources"] for item in removed),
            "passages": sum(item["passages"] for item in removed),
        }

    def daily() -> None:
        index.prune(settings.retention_days)

    def status() -> dict[str, object]:
        return {
            "helper": helper_row()["status"] == "PASS",
            "indexed_files": len(index.listing()),
            "speech_locale": settings.locale,
            "cloud_speech": False,
        }

    return Feature(
        NAME,
        tools=media_tools(Env(index, settings, services.tasks)),
        methods={
            "media.list": Method(Empty, listing),
            "media.forget": Method(ForgetParams, forget),
        },
        daily=daily,
        status=status,
        doctor=lambda: [helper_row(), _speech(settings)],
    )


def cli(commands: Any, add: Add, nested: Nested) -> None:
    def call(method: str, **params: object) -> int:
        from suar.cli import show
        from suar.client import Client

        with Client(AppPaths.default()) as client:
            show(client.call(method, **params))
        return 0

    def listing(options: Any, paths: AppPaths) -> int:
        return call("media.list")

    def forget(options: Any, paths: AppPaths) -> int:
        return call("media.forget", target=options.target)

    group = nested("media", "Transcripts and document text SUAR has stored")
    add(group, "list", listing, "List the files whose text is stored")
    child = add(group, "forget", forget, "Delete everything derived from one file")
    child.add_argument("target", help="media id, or the path the file was read from")
