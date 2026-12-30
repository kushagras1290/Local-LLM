"""Fixture site and harness wiring shared by the browser tests."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from conftest import Harness
from suar import features
from suar.browser.manager import Sessions, scope_egress
from suar.browser.settings import BrowserSettings
from suar.features import Feature, Services
from suar.features import browser as plug
from suar.policy.scope import Scope
from suar.research.net import Egress

Page = tuple[int, dict[str, str], bytes]
Pages = Callable[[str], dict[str, Page]]
FAST = {"settle_ms": 1500}
FORM = b"""<html><head><title>Feedback</title></head><body><p>Tell us what you think of it.</p>
<form method="post" action="ACTION"><label>Comment <input name="comment"></label>
<button type="submit">Send</button></form><a href="/two">Second page</a>
<a href="/file" download>Get the file</a></body></html>"""


def html(body: bytes, status: int = 200, **headers: str) -> Page:
    return status, {"Content-Type": "text/html", **headers}, body


@contextlib.asynccontextmanager
async def site(pages: Pages) -> AsyncIterator[tuple[str, list[str]]]:
    """A fixture site that also reads request bodies. ``/hang`` never answers."""
    seen: list[str] = []
    served: dict[str, Page] = {}

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            method, target = head.split(" ")[:2]
            length = next(
                (int(line.split(":")[1]) for line in head.split("\r\n")
                 if line.lower().startswith("content-length:")), 0,
            )  # fmt: skip
            body = (await reader.readexactly(length)).decode() if length else ""
            seen.append(f"{method} {target} {body}".strip() + "\n" + head)
            path = target.split("?")[0]
            if path == "/hang":
                await asyncio.sleep(60)
            status, headers, content = served.get(path, (404, {}, b"nothing here"))
            lines = [f"HTTP/1.1 {status} X", f"Content-Length: {len(content)}"]
            lines += [f"{key}: {value}" for key, value in headers.items()]
            writer.write("\r\n".join([*lines, "Connection: close", "", ""]).encode() + content)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        base = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        served.update(pages(base))
        yield base, seen
    finally:
        server.close()


def lines(seen: list[str]) -> list[str]:
    """Request lines without the favicon the browser asks for on its own."""
    first = [entry.split("\n")[0] for entry in seen]
    return [line for line in first if "favicon" not in line]


def browser(box: dict[str, Any], base: str, **settings: Any) -> features.Builder:
    """The shipped feature, except that this one fixture origin on loopback may be reached."""
    port = int(base.rsplit(":", 1)[1])

    def egress(scope: Scope) -> Egress:
        return dataclasses.replace(scope_egress(scope), loopback=(("127.0.0.1", port),))

    def build(services: Services) -> Feature:
        chosen = BrowserSettings(**(FAST | settings))
        box["sessions"] = Sessions(chosen, services.paths, services.tasks, egress=egress)
        return plug.feature(services, box["sessions"])

    return build


async def grant(h: Harness, work: Path, **extra: Any) -> None:
    await h.grant(work, network={"enabled": True}, **extra)


def receipts(h: Harness, task: str) -> list[tuple[str, dict[str, Any]]]:
    return [
        (row["state"], json.loads(row["receipt_json"] or "{}"))
        for row in h.sup.broker.actions(task)
    ]
