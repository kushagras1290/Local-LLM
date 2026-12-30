"""The one network path an external agent has: a local proxy that tunnels only to its provider.

Seatbelt cannot filter by host name, so the agent's sandbox allows exactly one destination, this
proxy on a loopback port, and the proxy accepts ``CONNECT`` only for the hosts the provider
adapter declares. TLS runs end to end through the tunnel: the proxy sees which host and how many
bytes, not the content. Every refused destination is recorded for the report.

``suar.research.net.fetch`` cannot carry a tunnel, so this module opens the upstream socket
itself. It keeps the same guard: the name is resolved once by ``net.resolve``, every address must
be public, and the socket goes to an address that was checked.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import Final

from suar.errors import ToolFailure
from suar.research.net import CONNECT_SECONDS, Egress, resolve

HEAD_BYTES: Final = 8192
HEAD_SECONDS: Final = 10.0
CHUNK: Final = 65536
MAX_DENIED: Final = 50
MAX_TUNNELS: Final = 64
Destination = tuple[str, int]


@dataclass(slots=True)
class EgressLog:
    """What went where. Counts only; the content is encrypted and never stored."""

    connections: dict[str, int] = field(default_factory=dict)
    bytes_out: dict[str, int] = field(default_factory=dict)
    bytes_in: dict[str, int] = field(default_factory=dict)
    denied: list[str] = field(default_factory=list)
    refused: int = 0

    def deny(self, target: str) -> None:
        self.refused += 1
        clean = "".join(c if c.isprintable() else "?" for c in target)[:200]
        if clean not in self.denied and len(self.denied) < MAX_DENIED:
            self.denied.append(clean)

    def public(self) -> dict[str, object]:
        return {
            "allowed": {
                host: {
                    "connections": count,
                    "bytes_sent": self.bytes_out.get(host, 0),
                    "bytes_received": self.bytes_in.get(host, 0),
                }
                for host, count in sorted(self.connections.items())
            },
            "refused_attempts": self.refused,
            "refused_destinations": list(self.denied),
        }


class EgressProxy:
    def __init__(self, destinations: tuple[Destination, ...], egress: Egress | None = None) -> None:
        self._destinations = destinations
        self._egress = egress or Egress(hosts=tuple(host for host, _ in destinations))
        self._server: asyncio.Server | None = None
        self._tunnels: set[asyncio.Task[None]] = set()
        self.log = EgressLog()
        self.port = 0

    def allows(self, host: str, port: int) -> bool:
        return any(
            port == allowed_port and (host == name or host.endswith("." + name))
            for name, allowed_port in self._destinations
        )

    async def __aenter__(self) -> EgressProxy:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0, limit=HEAD_BYTES)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._server is not None:
            self._server.close()
        for tunnel in list(self._tunnels):
            tunnel.cancel()
        await asyncio.gather(*self._tunnels, return_exceptions=True)
        if self._server is not None:
            with contextlib.suppress(OSError):
                await self._server.wait_closed()

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None  # noqa: S101 - start_server runs this in a task
        if len(self._tunnels) >= MAX_TUNNELS:
            writer.close()
            return
        self._tunnels.add(task)
        try:
            await self._serve(reader, writer)
        except OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError:
            pass
        finally:
            self._tunnels.discard(task)
            writer.close()

    async def _reply(self, writer: asyncio.StreamWriter, status: str) -> None:
        writer.write(
            f"HTTP/1.1 {status}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n".encode()
        )
        await writer.drain()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with asyncio.timeout(HEAD_SECONDS):
            head = await reader.readuntil(b"\r\n\r\n")
        words = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")
        if len(words) != 3 or words[0].upper() != "CONNECT":
            # A plain request would put the content in front of the proxy. Tunnels only.
            self.log.deny(" ".join(words[:2]))
            return await self._reply(writer, "405 Method Not Allowed")
        name, _, port_text = words[1].rpartition(":")
        host = name.strip("[]").rstrip(".").lower()
        port = int(port_text) if port_text.isdigit() else -1
        if not self.allows(host, port):
            self.log.deny(words[1])
            return await self._reply(writer, "403 Forbidden")
        try:
            addresses = await resolve(host, port, self._egress)
        except ToolFailure:
            self.log.deny(words[1])
            return await self._reply(writer, "403 Forbidden")
        upstream: tuple[asyncio.StreamReader, asyncio.StreamWriter] | None = None
        for address in addresses:
            try:
                async with asyncio.timeout(CONNECT_SECONDS):
                    upstream = await asyncio.open_connection(address, port)
                break
            except OSError, TimeoutError:
                continue
        if upstream is None:
            return await self._reply(writer, "502 Bad Gateway")
        self.log.connections[host] = self.log.connections.get(host, 0) + 1
        writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
        await writer.drain()
        try:
            await asyncio.gather(
                self._pump(reader, upstream[1], self.log.bytes_out, host),
                self._pump(upstream[0], writer, self.log.bytes_in, host),
            )
        finally:
            upstream[1].close()

    @staticmethod
    async def _pump(
        source: asyncio.StreamReader,
        sink: asyncio.StreamWriter,
        counter: dict[str, int],
        host: str,
    ) -> None:
        try:
            while chunk := await source.read(CHUNK):
                counter[host] = counter.get(host, 0) + len(chunk)
                sink.write(chunk)
                await sink.drain()
        finally:
            with contextlib.suppress(OSError):
                if sink.can_write_eof():
                    sink.write_eof()
