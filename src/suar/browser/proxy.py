"""The browser's only way out: a loopback proxy that applies the fetch broker's rules (B20, B21).

Chromium is started with this proxy as its sole network destination (the Seatbelt profile in
``launch`` denies every other socket), so page loads, sub-requests, redirects, downloads and
WebSockets all arrive here as a host name. The name is resolved once by ``net.resolve``, every
address is checked, and the connection is opened to a checked address: a second DNS answer cannot
redirect it, and each redirect hop is a new request that is checked again.

It sees host and port only for https (the tunnel is opaque). It is closed between actions, so a
page left open cannot talk to anyone while nobody is watching it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import secrets
from dataclasses import dataclass
from typing import Final
from urllib.parse import urlsplit

from suar.errors import ToolFailure
from suar.research.net import CONNECT_SECONDS, Egress, FetchBlocked, normalize_url, resolve

HEAD_LIMIT: Final = 64 * 1024
HEAD_SECONDS: Final = 15.0
IDLE_SECONDS: Final = 45.0
CHUNK: Final = 64 * 1024
MAX_CONNECTIONS: Final = 96
MAX_BLOCKED: Final = 40
USER: Final = "suar"
_HOP_HEADERS: Final = frozenset(
    (b"proxy-authorization", b"proxy-connection", b"connection", b"keep-alive")
)
Stream = tuple[asyncio.StreamReader, asyncio.StreamWriter]


@dataclass(slots=True)
class Gate:
    """What one action may transfer. ``plain_http`` is off when the page was asked for by https."""

    egress: Egress
    allowance: int
    plain_http: bool
    used: int = 0

    @property
    def exhausted(self) -> bool:
        return self.used > self.allowance


class _Refused(ToolFailure):
    """This request does not go out. The reason reaches the browser as a response header."""


class EgressProxy:
    def __init__(self) -> None:
        # Without it any local process, such as a sandboxed command that is only allowed to reach
        # loopback, could borrow this proxy to get online.
        self.token = secrets.token_urlsafe(24)
        self.port = 0
        self.blocked: list[dict[str, str]] = []
        self._expected = b"Basic " + base64.b64encode(f"{USER}:{self.token}".encode())
        self._gate: Gate | None = None
        self._server: asyncio.Server | None = None
        self._live: set[asyncio.Task[None]] = set()

    async def start(self) -> int:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=HEAD_LIMIT)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self.port

    def open(self, egress: Egress, *, allowance: int, plain_http: bool) -> Gate:
        self.blocked = []
        self._gate = Gate(egress, allowance, plain_http)
        return self._gate

    def shut(self) -> None:
        """End the action: nothing new goes out and open connections are dropped."""
        self._gate = None
        for task in self._live:
            task.cancel()

    async def close(self) -> None:
        self.shut()
        if self._server is not None:
            self._server.close()
            self._server = None
        if self._live:
            await asyncio.gather(*self._live, return_exceptions=True)

    def note(self, host: str, reason: str) -> None:
        entry = {"host": host[:200], "reason": reason}
        if entry not in self.blocked and len(self.blocked) < MAX_BLOCKED:
            self.blocked.append(entry)

    # -- one connection ----------------------------------------------------------------------

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None  # noqa: S101 - a stream callback always runs in a task
        self._live.add(task)
        try:
            # A broken or dropped connection has nothing to report.
            with contextlib.suppress(
                OSError,
                TimeoutError,
                ValueError,
                asyncio.IncompleteReadError,
                asyncio.LimitOverrunError,
            ):
                await self._serve(reader, writer)
        finally:
            self._live.discard(task)
            writer.close()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with asyncio.timeout(HEAD_SECONDS):
            head = await reader.readuntil(b"\r\n\r\n")
        lines = head[:-4].split(b"\r\n")
        method, target, version = lines[0].decode("latin-1").split(" ", 2)
        headers = [line.split(b":", 1) for line in lines[1:]]
        if any(len(pair) != 2 for pair in headers) or not version.startswith("HTTP/1."):
            raise ValueError("malformed request")
        offered = next((v.strip() for k, v in headers if k.lower() == b"proxy-authorization"), b"")
        if not secrets.compare_digest(offered, self._expected):
            return await _reply(
                writer, 407, "PROXY_AUTH", b'Proxy-Authenticate: Basic realm="suar"'
            )
        try:
            await self._forward(method, target, version, headers, reader, writer)
        except _Refused as error:
            # Only a tunnel is told why. A plain request gets no answer at all: a made-up
            # response would reach the page as if the site had sent it.
            if method == "CONNECT":
                await _reply(writer, 403, str(error.details["reason"]))
        return None

    async def _forward(
        self,
        method: str,
        target: str,
        version: str,
        headers: list[list[bytes]],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        gate = self._gate
        if gate is None or len(self._live) > MAX_CONNECTIONS:
            raise _Refused("no action is running", reason="NETWORK_CLOSED")
        if gate.exhausted:
            raise _Refused("transfer budget used", reason="BUDGET_EXHAUSTED")
        if method == "CONNECT":
            address = urlsplit(self._checked(f"https://{target}/", target))
            upstream = await self._dial(address.hostname or "", address.port or 443, gate, target)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await _relay(gate, (reader, writer), upstream, first=None)
            return None
        if not target.lower().startswith("http://"):
            raise ValueError("not a proxy request")
        address = urlsplit(self._checked(target, target))
        name = address.netloc
        if not gate.plain_http:
            self.note(name, "HTTPS_DOWNGRADE")
            raise _Refused("plain http from an https page", reason="HTTPS_DOWNGRADE")
        upstream = await self._dial(address.hostname or "", address.port or 80, gate, name)
        path = address.path + (f"?{address.query}" if address.query else "")
        kept = [b"%s:%s" % (k, v) for k, v in headers if k.lower() not in _HOP_HEADERS]
        request = [f"{method} {path} {version}".encode("latin-1"), *kept, b"Connection: close"]
        await _relay(gate, (reader, writer), upstream, first=b"\r\n".join(request) + b"\r\n\r\n")
        return None

    def _checked(self, url: str, shown: str) -> str:
        try:
            return normalize_url(url)
        except FetchBlocked as error:
            self.note(shown, "DESTINATION_BLOCKED")
            raise _Refused(error.message, reason="DESTINATION_BLOCKED") from error

    async def _dial(self, host: str, port: int, gate: Gate, shown: str) -> Stream:
        try:
            addresses = await resolve(host, port, gate.egress)
        except ToolFailure as error:
            reason = str(error.details.get("reason", "DESTINATION_BLOCKED"))
            self.note(shown, reason)
            raise _Refused(error.message, reason=reason) from error
        for address in addresses:
            with contextlib.suppress(OSError, TimeoutError):
                async with asyncio.timeout(CONNECT_SECONDS):
                    return await asyncio.open_connection(address, port, limit=HEAD_LIMIT)
        raise _Refused(f"cannot connect to {host}", reason="NETWORK_FAILURE")


async def _reply(
    writer: asyncio.StreamWriter, status: int, reason: str, extra: bytes = b""
) -> None:
    lines = [f"HTTP/1.1 {status} {reason}".encode(), f"X-Suar-Blocked: {reason}".encode()]
    lines += [extra] if extra else []
    lines += [b"Content-Length: 0", b"Connection: close", b"", b""]
    with contextlib.suppress(OSError):
        writer.write(b"\r\n".join(lines))
        await writer.drain()


async def _pump(gate: Gate, source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    while not gate.exhausted:
        async with asyncio.timeout(IDLE_SECONDS):
            chunk = await source.read(CHUNK)
        if not chunk:
            break
        gate.used += len(chunk)
        sink.write(chunk)
        await sink.drain()
    if sink.can_write_eof():
        sink.write_eof()


async def _response_head(
    gate: Gate, upstream: asyncio.StreamReader, sink: asyncio.StreamWriter
) -> None:
    """Pass the answer's head on with ``Connection: close``.

    Otherwise the browser would reuse this connection for its next plain request, to whatever
    host, and that request would reach this upstream without being checked.
    """
    while True:
        async with asyncio.timeout(IDLE_SECONDS):
            head = await upstream.readuntil(b"\r\n\r\n")
        gate.used += len(head)
        lines = head[:-4].split(b"\r\n")
        status = lines[0].split(b" ", 2)[1:2]
        if status and status[0].startswith(b"1") and status[0] != b"101":
            sink.write(head)
            continue
        kept = [line for line in lines[1:] if line.split(b":", 1)[0].lower() not in _HOP_HEADERS]
        sink.write(b"\r\n".join([lines[0], *kept, b"Connection: close", b"", b""]))
        await sink.drain()
        return


async def _relay(gate: Gate, client: Stream, upstream: Stream, *, first: bytes | None) -> None:
    """Copy both ways until the far side ends. ``first`` marks a plain request to rewrite."""
    try:
        if first is not None:
            gate.used += len(first)
            upstream[1].write(first)
        else:
            await client[1].drain()
        outward = asyncio.create_task(_pump(gate, client[0], upstream[1]))
        try:
            if first is not None:
                await _response_head(gate, upstream[0], client[1])
            await _pump(gate, upstream[0], client[1])
        finally:
            outward.cancel()
            await asyncio.gather(outward, return_exceptions=True)
    finally:
        upstream[1].close()
