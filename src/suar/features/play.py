"""Plug for music.play: find a song on YouTube and open it so that it starts playing."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Annotated, ClassVar
from urllib.parse import quote_plus

from pydantic import Field

from suar.adapters import mac_apps
from suar.errors import ToolFailure
from suar.features import Feature, Services
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.research.net import Egress, fetch
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult

SEARCH_HOST = "www.youtube.com"
PLAYER_URL = "https://music.youtube.com/watch?v="
PLAYER_PREFIX = "https://music.youtube.com/"
PLAYER_APP = "YouTube Music"
# How long a page gets to start sounding before the result says it was not detected.
LISTEN_TRIES = 8
LISTEN_SECONDS = 1.0
MAX_BYTES = 5_000_000
FETCH_SECONDS = 20.0
_VIDEO = re.compile(r'"videoRenderer":\{"videoId":"([A-Za-z0-9_-]{11})"')
_TITLE = re.compile(r'"title":\{"runs":\[\{"text":("(?:[^"\\]|\\.)*")')


def first_video(page: str) -> tuple[str, str]:
    """(video id, title) of the first result, which is data from the internet."""
    video = _VIDEO.search(page)
    if video is None:
        raise ToolFailure("the search returned no video", reason="NOT_FOUND")
    title = _TITLE.search(page, video.end())
    return video[1], str(json.loads(title[1]))[:200] if title else ""


class PlayArguments(Arguments):
    song: Annotated[str, Field(min_length=2, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")]


class MusicPlay(Tool[PlayArguments]):
    name = "music.play"
    output = "public"
    description = (
        "Play a song on YouTube Music, in the tab or app the owner already has. Use this, and not"
        " a shell command, to play music. Say it is playing only if the result says playing is"
        " true; otherwise say you opened it and ask the owner to check."
    )
    tags = ("music", "play", "youtube", "song")
    effect_class: ClassVar[Effect] = "REVERSIBLE"
    timeout_ms = 90_000
    example: ClassVar[dict[str, object]] = {"song": "Tu Chahiye Atif Aslam"}
    arguments = PlayArguments

    def prepare(self, args: PlayArguments, context: ToolContext) -> Prepared:
        allowed = Egress(hosts=context.scope.network.hosts).allows_host(SEARCH_HOST)
        return Prepared(
            facts=Facts(
                self.name,
                "REVERSIBLE",
                forbidden=() if allowed else ("HOST_NOT_ALLOWED",),
                confirm=("OPENS_YOUR_BROWSER",),
                needs_network=True,
                identity={"song": args.song},
            ),
            preview={
                "summary": "Play a song in your browser",
                "song": args.song,
                "effect": "REVERSIBLE",
                "disclosure": "the song name is sent to YouTube",
            },
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: PlayArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        receipt = await fetch(
            f"https://{SEARCH_HOST}/results?search_query={quote_plus(args.song)}",
            Egress(hosts=(SEARCH_HOST,)),
            max_bytes=MAX_BYTES,
            timeout_s=FETCH_SECONDS,
        )
        video, title = first_video(receipt.body.decode("utf-8", "replace"))
        url = PLAYER_URL + video
        already = await mac_apps.playing_audio()
        where = await self._open(url)
        # The check can miss audio that is there, so it only ever confirms: True or unknown.
        playing: bool | None = None
        if not already:
            for _ in range(LISTEN_TRIES):
                await asyncio.sleep(LISTEN_SECONDS)
                if await mac_apps.playing_audio():
                    playing = True
                    break
        return ToolResult(
            "SUCCEEDED", {"opened": url, "title": title, "where": where, "playing": playing}
        )

    async def _open(self, url: str) -> str:
        """The open tab first, then the owner's installed app, then the default browser."""
        apps = mac_apps.installed()
        if browser := await mac_apps.reuse_tab(PLAYER_PREFIX, url, apps):
            return f"the YouTube Music tab already open in {browser}"
        bundle = apps.get(PLAYER_APP)
        await mac_apps.open_app(bundle, url)
        return f"the {PLAYER_APP} app" if bundle else "the web browser"


def build(services: Services) -> Feature:
    return Feature(name="play", tools=(MusicPlay(),))
