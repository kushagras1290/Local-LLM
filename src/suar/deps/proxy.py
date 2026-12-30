"""A loopback CONNECT proxy that lets an install reach its declared registry hosts and no others.

Seatbelt can deny a child all network access but cannot filter by host name. So the child gets
exactly one way out, this proxy's port, and the proxy opens tunnels only to the hosts the plan
declared. Names are resolved and checked by ``suar.research.net.resolve`` (public addresses only,
the answer pinned for the connection); TLS stays end to end between the child and the registry.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from typing import Final

from suar.errors import ToolFailure
from suar.research.net import CONNECT_SECONDS, Egress, resolve

MAX_HEADER_BYTES: Final = 8192
HEADER_SECONDS: Final = 10.0
MAX_TUNNELS: Final = 64
RELAY_BYTES: Final = 65536
HTTPS_PORT: Final = 443
LOOPBACK: Final = "127.0.0.1"


@dataclass(slots=True)
class Traffic:
    """What the install really contacted, for the receipt."""

    allowed: dict[str, int] = field(default_factory=dict)
    denied: dict[str, int] = field(default_factory=dict)
    bytes_out: int = 0
    bytes_in: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "contacted": dict(sorted(self.allowed.items())),
            "refused": dict(sorted(self.denied.items())),
            "bytes_sent": self.bytes_out,
            "bytes_received": self.bytes_in,
        }


def split_host(entry: str) -> tuple[str, int]:
    """``host`` means port 443; ``host:port`` names a local fixture exactly."""
    if entry.count(":") == 1:
        name, port = entry.split(":")
        return name.lower(), int(port)
    return entry.lower(), HTTPS_PORT


class AllowlistProxy:
    def __init__(self, hosts: tuple[str, ...], *, allow_private: bool) -> None:
        self._allowed = {split_host(item) for item in hosts}
        self._allow_private = allow_private
        self._server: asyncio.Server | None = None
        self._tunnels: set[asyncio.Task[None]] = set()
        self.traffic = Traffic()
        self.port = 0

    async def __aenter__(self) -> AllowlistProxy:
        self._server = await asyncio.start_server(self._accept, LOOPBACK, 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self

    async def __aexit__(self, *_: object) -> None:
        if self._server is not None:
            self._server.close()
        for tunnel in list(self._tunnels):
            tunnel.cancel()
        await asyncio.gather(*self._tunnels, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()

    @property
    def url(self) -> str:
        return f"http://{LOOPBACK}:{self.port}"

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None  # noqa: S101 - a server callback always runs in a task
        if len(self._tunnels) >= MAX_TUNNELS:
            writer.close()
            return
        self._tunnels.add(task)
        try:
            await self._serve(reader, writer)
        except OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError:
            return
        finally:
            self._tunnels.discard(task)
            writer.close()
            with contextlib.suppress(OSError, asyncio.CancelledError):
                await writer.wait_closed()

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        async with asyncio.timeout(HEADER_SECONDS):
            head = await reader.readuntil(b"\r\n\r\n")
        if len(head) > MAX_HEADER_BYTES:
            return await self._reply(writer, 431, "Request Header Fields Too Large")
        words = head.split(b"\r\n", 1)[0].decode("latin-1").split()
        if len(words) != 3 or words[0].upper() != "CONNECT":
            # Plain proxied HTTP would let the proxy be pointed anywhere in clear text.
            return await self._reply(writer, 405, "Method Not Allowed")
        try:
            host, port = split_host(words[1])
        except ValueError:
            return await self._reply(writer, 400, "Bad Request")
        label = words[1].lower()
        if (host, port) not in self._allowed:
            self.traffic.denied[label] = self.traffic.denied.get(label, 0) + 1
            return await self._reply(writer, 403, "Forbidden")
        try:
            upstream = await self._open(host, port)
        except ToolFailure, OSError, TimeoutError:
            self.traffic.denied[label] = self.traffic.denied.get(label, 0) + 1
            return await self._reply(writer, 502, "Bad Gateway")
        self.traffic.allowed[label] = self.traffic.allowed.get(label, 0) + 1
        await self._reply(writer, 200, "Connection established")
        await self._relay(reader, writer, *upstream)

    async def _open(
        self, host: str, port: int
    ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Connect to an address the guard has checked, so a second DNS answer cannot redirect."""
        egress = Egress(
            hosts=(host,),
            loopback=((host, port),) if self._allow_private and port != HTTPS_PORT else (),
            allow_private=False,
        )
        failure: OSError | TimeoutError = OSError("no address")
        for address in await resolve(host, port, egress):
            try:
                async with asyncio.timeout(CONNECT_SECONDS):
                    return await asyncio.open_connection(address, port)
            except (OSError, TimeoutError) as error:
                failure = error
        raise failure

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, status: int, reason: str) -> None:
        writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Length: 0\r\n\r\n".encode())
        await writer.drain()

    async def _relay(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        remote_reader: asyncio.StreamReader,
        remote_writer: asyncio.StreamWriter,
    ) -> None:
        async def pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter, out: bool) -> None:
            try:
                while chunk := await source.read(RELAY_BYTES):
                    if out:
                        self.traffic.bytes_out += len(chunk)
                    else:
                        self.traffic.bytes_in += len(chunk)
                    sink.write(chunk)
                    await sink.drain()
            except OSError:
                return
            finally:
                with contextlib.suppress(OSError):
                    if sink.can_write_eof():
                        sink.write_eof()

        try:
            await asyncio.gather(
                pump(reader, remote_writer, True), pump(remote_reader, writer, False)
            )
        finally:
            remote_writer.close()
            with contextlib.suppress(OSError, asyncio.CancelledError):
                await remote_writer.wait_closed()
