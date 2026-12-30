"""Shared helpers for the privacy tests: a local page server and row counting."""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from conftest import Harness
from suar.paths import AppPaths
from suar.privacy.holdings import INTERNAL

MARKER = "zebraquartz"
PAGES = {
    "/notes": b"<html><head><title>Widget notes</title></head><body><p>Widget 4.2 requires"
    b" 512 MB of memory and was released in November.</p></body></html>",
    "/blog": b"<html><head><title>Widget blog</title></head><body><p>In our tests Widget 4.2"
    b" requires 900 MB of memory on a busy day.</p></body></html>",
}


@contextlib.asynccontextmanager
async def site() -> AsyncIterator[str]:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(OSError, asyncio.IncompleteReadError):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            body = PAGES.get(head.split(" ")[1])
            status = "200 OK" if body is not None else "404 X"
            body = body or b""
            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Type: text/html\r\nContent-Length: {len(body)}"
                "\r\nConnection: close\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    try:
        yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    finally:
        server.close()


async def online(h: Harness, work: Path, scope_id: str = "s") -> None:
    await h.grant(work, scope_id=scope_id, network={"enabled": True, "allow_private": True})


async def done(h: Harness, *steps: tuple[str, dict[str, object]], **extra: object) -> str:
    task = await h.submit(*steps, **extra)
    state = await h.settle(task)
    assert state in ("SUCCEEDED", "PARTIAL", "FAILED"), state
    return task


def tables(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name")
    return [str(row[0]) for row in rows if not INTERNAL.match(str(row[0]))]


def columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')]


def rows_naming(h: Harness, task_id: str) -> dict[str, int]:
    """Rows in any table whose task column names this task."""
    connection = h.sup.database.connection
    found: dict[str, int] = {}
    for table in tables(connection):
        for column in ("task_id", "retry_of"):
            if column in columns(connection, table):
                count = connection.execute(
                    f'SELECT count(*) FROM "{table}" WHERE {column}=?',
                    (task_id,),
                ).fetchone()[0]
                if count:
                    found[f"{table}.{column}"] = count
    if connection.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
        found["tasks.id"] = 1
    return found


def on_disk(paths: AppPaths, text: str) -> list[str]:
    """Database files (main and write-ahead log) that still contain the text."""
    needle = text.encode()
    return [
        item.name
        for item in sorted(paths.data.glob("suar.db*"))
        if item.is_file() and needle in item.read_bytes()
    ]


async def plan(h: Harness, **selector: Any) -> dict[str, Any]:
    return await h.rpc("privacy.plan", selector=selector)


async def purge(h: Harness, **selector: Any) -> dict[str, Any]:
    shown = await plan(h, **selector)
    return await h.rpc("privacy.purge", selector=selector, token=shown["token"])
