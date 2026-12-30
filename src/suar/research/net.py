"""Guarded HTTP fetch (B21, SEC04).

The address check happens inside the connection itself: the name is resolved once, every address is
checked, and the socket is opened to a checked address. A second DNS answer cannot redirect it.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
import socket
import ssl
import zlib
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import httpcore2

from suar.errors import ToolFailure

USER_AGENT: Final = "SUAR/0.2 (local personal agent)"
MAX_URL_CHARS: Final = 2048
MAX_REDIRECTS: Final = 5
MAX_ADDRESSES: Final = 32
CONNECT_SECONDS: Final = 10.0
READ_SECONDS: Final = 20.0
PUBLIC_PORTS: Final = frozenset({80, 443})
REDIRECTS: Final = frozenset({301, 302, 303, 307, 308})
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_SAFE_PATH = "/:@!$&'()*+,;=-._~%"

IpAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class FetchBlocked(ToolFailure):
    """The destination is not one a task may reach."""

    def __init__(self, message: str) -> None:
        super().__init__(message, reason="DESTINATION_BLOCKED")


@dataclass(frozen=True, slots=True)
class Egress:
    """Which destinations are allowed. The default is any public host on a web port."""

    hosts: tuple[str, ...] = ()
    # Exact loopback origins, such as the owner's own SearXNG.
    loopback: tuple[tuple[str, int], ...] = ()
    allow_private: bool = False

    def allows_host(self, host: str) -> bool:
        return not self.hosts or any(
            host == item or host.endswith("." + item.removeprefix("*.")) for item in self.hosts
        )


@dataclass(frozen=True, slots=True)
class FetchReceipt:
    url: str
    final_url: str
    redirects: tuple[str, ...]
    status: int
    media_type: str
    charset: str | None
    body: bytes
    received_bytes: int
    sha256: str
    peer: str
    etag: str | None
    last_modified: str | None


def normalize_url(raw: str) -> str:
    """Canonical http(s) URL without a fragment. Rejects anything parsers disagree about."""
    if len(raw) > MAX_URL_CHARS or re.search(r"[\x00-\x20\x7f\\]", raw):
        raise FetchBlocked("URL is too long or contains spaces or control characters")
    try:
        parts = urlsplit(raw)
        port = parts.port
        host = (parts.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError) as error:
        raise FetchBlocked("URL is not valid") from error
    if parts.scheme.lower() not in ("http", "https"):
        raise FetchBlocked("only http and https URLs can be fetched")
    if parts.username is not None or parts.password is not None:
        raise FetchBlocked("URL may not contain credentials")
    if not host:
        raise FetchBlocked("URL has no host")
    scheme = parts.scheme.lower()
    name = f"[{host}]" if ":" in host else host
    if port is not None and port != {"http": 80, "https": 443}[scheme]:
        name += f":{port}"
    path = quote(parts.path or "/", safe=_SAFE_PATH)
    return urlunsplit((scheme, name, path, quote(parts.query, safe=_SAFE_PATH + "?/[]"), ""))


def is_public(address: IpAddress) -> bool:
    if isinstance(address, ipaddress.IPv6Address):
        inner = address.ipv4_mapped or address.sixtofour
        if inner is None and address in _NAT64:
            inner = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if inner is not None:
            return is_public(inner)
        if address.teredo is not None:
            return False
    return address.is_global and not (
        address.is_multicast or address.is_reserved or address.is_unspecified
    )


async def resolve(host: str, port: int, egress: Egress) -> list[str]:
    """Every address must pass: one private answer among public ones is an attack or a mistake."""
    loop = asyncio.get_running_loop()
    try:
        found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as error:
        raise ToolFailure(f"cannot resolve {host}", reason="DNS_FAILURE") from error
    addresses = list(dict.fromkeys(str(item[4][0]).split("%")[0] for item in found))
    if not addresses or len(addresses) > MAX_ADDRESSES:
        raise ToolFailure(f"cannot resolve {host}", reason="DNS_FAILURE")
    parsed = [ipaddress.ip_address(item) for item in addresses]
    if (host, port) in egress.loopback:
        if not all(item.is_loopback for item in parsed):
            raise FetchBlocked(f"{host} is configured as local but is not")
        return addresses
    if not egress.allow_private:
        if not all(is_public(item) for item in parsed):
            raise FetchBlocked(f"{host} is a private or local address")
        if port not in PUBLIC_PORTS:
            raise FetchBlocked(f"port {port} is not allowed")
    if not egress.allows_host(host):
        raise FetchBlocked(f"{host} is not in this scope's allowed hosts")
    return addresses


class _GuardedBackend(httpcore2.AsyncNetworkBackend):
    def __init__(self, egress: Egress) -> None:
        self._egress = egress
        self._inner = httpcore2.AnyIOBackend()
        self.peer = ""

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 - fixed by the base class
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore2.AsyncNetworkStream:
        failure: Exception | None = None
        for address in await resolve(host, port, self._egress):
            try:
                stream = await self._inner.connect_tcp(
                    address, port, timeout, local_address, socket_options
                )
            except httpcore2.ConnectError as error:
                failure = error
                continue
            self.peer = address
            return stream
        raise failure or httpcore2.ConnectError("no address")


def _header(headers: list[tuple[bytes, bytes]], name: bytes) -> str | None:
    value = next((v for k, v in headers if k.lower() == name), None)
    return value.decode("latin-1").strip() if value is not None else None


async def _read_body(response: httpcore2.Response, limit: int) -> tuple[bytes, int]:
    """Bound both the transferred and the decoded size, so a small bomb cannot expand."""
    encoding = (_header(response.headers, b"content-encoding") or "identity").lower()
    if encoding not in ("identity", "gzip", "x-gzip"):
        raise ToolFailure(f"unsupported content encoding {encoding!r}", reason="BAD_ENCODING")
    declared = _header(response.headers, b"content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise ToolFailure(f"response is larger than {limit} bytes", reason="TOO_LARGE")
    inflate = zlib.decompressobj(31) if encoding != "identity" else None
    body, received = bytearray(), 0
    async for chunk in response.aiter_stream():
        received += len(chunk)
        room = limit + 1 - len(body)
        try:
            body += inflate.decompress(chunk, room) if inflate else chunk[:room]
        except zlib.error as error:
            raise ToolFailure("response is corrupt", reason="BAD_ENCODING") from error
        if len(body) > limit or received > limit:
            raise ToolFailure(f"response is larger than {limit} bytes", reason="TOO_LARGE")
    if inflate is not None and not inflate.eof:
        raise ToolFailure("response ended early", reason="INCOMPLETE")
    return bytes(body), received


def _refuse_status(status: int, headers: list[tuple[bytes, bytes]], url: str) -> None:
    if status < 400:
        return
    reason = {401: "AUTH_REQUIRED", 403: "SITE_REFUSED", 404: "NOT_FOUND", 429: "RATE_LIMITED"}
    details: dict[str, object] = {"reason": reason.get(status, "HTTP_ERROR"), "status": status}
    if retry := _header(headers, b"retry-after"):
        details["retry_after"] = retry[:40]
    raise ToolFailure(f"{urlsplit(url).hostname} answered {status}", **details)


async def fetch(
    url: str,
    egress: Egress,
    *,
    max_bytes: int,
    timeout_s: float,
    accept: str = "text/html,application/xhtml+xml,application/json,text/*;q=0.9,*/*;q=0.5",
    etag: str | None = None,
    last_modified: str | None = None,
    tls: ssl.SSLContext | None = None,
) -> FetchReceipt:
    """GET with no cookies, credentials or caller-supplied headers. A 304 has an empty body."""
    current = original = normalize_url(url)
    trail: list[str] = []
    backend = _GuardedBackend(egress)
    limits = {"connect": CONNECT_SECONDS, "read": READ_SECONDS, "write": 10.0, "pool": 10.0}
    try:
        async with (
            asyncio.timeout(timeout_s),
            httpcore2.AsyncConnectionPool(
                ssl_context=tls or ssl.create_default_context(), network_backend=backend
            ) as pool,
        ):
            while True:
                headers: list[tuple[bytes | str, bytes | str]] = [
                    ("Host", urlsplit(current).netloc),
                    ("User-Agent", USER_AGENT),
                    ("Accept", accept),
                    ("Accept-Encoding", "gzip"),
                ]
                if not trail and etag:
                    headers.append(("If-None-Match", etag))
                if not trail and last_modified:
                    headers.append(("If-Modified-Since", last_modified))
                async with pool.stream(
                    "GET", current, headers=headers, extensions={"timeout": limits}
                ) as response:
                    location = _header(response.headers, b"location")
                    if response.status in REDIRECTS and location:
                        if len(trail) >= MAX_REDIRECTS:
                            raise ToolFailure("too many redirects", reason="REDIRECT_LOOP")
                        target = normalize_url(urljoin(current, location))
                        if current.startswith("https:") and not target.startswith("https:"):
                            raise FetchBlocked("redirect from https to http")
                        trail.append(target)
                        current = target
                        continue
                    _refuse_status(response.status, response.headers, current)
                    body, received = await _read_body(response, max_bytes)
                    declared = _header(response.headers, b"content-type") or ""
                    charset = re.search(r"charset=[\"']?([\w\-]+)", declared, re.I)
                    return FetchReceipt(
                        url=original,
                        final_url=current,
                        redirects=tuple(trail),
                        status=response.status,
                        media_type=declared.split(";")[0].strip().lower(),
                        charset=charset.group(1) if charset else None,
                        body=body,
                        received_bytes=received,
                        sha256=hashlib.sha256(body).hexdigest(),
                        peer=backend.peer,
                        etag=_header(response.headers, b"etag"),
                        last_modified=_header(response.headers, b"last-modified"),
                    )
    except (TimeoutError, httpcore2.TimeoutException) as error:
        raise ToolFailure(
            f"{urlsplit(current).hostname} took too long", reason="TIMEOUT"
        ) from error
    except (httpcore2.NetworkError, httpcore2.ProtocolError, ssl.SSLError, OSError) as error:
        secure = "certificate" in str(error).lower()
        raise ToolFailure(
            f"cannot connect securely to {urlsplit(current).hostname}"
            if secure
            else f"connection to {urlsplit(current).hostname} failed",
            reason="TLS_FAILURE" if secure else "NETWORK_FAILURE",
        ) from error


async def cancellable[T](work: Any, cancel: asyncio.Event) -> T:
    """Abandon network work as soon as the task is cancelled."""
    job: asyncio.Task[T] = asyncio.ensure_future(work)
    stopper = asyncio.create_task(cancel.wait())
    try:
        await asyncio.wait({job, stopper}, return_when=asyncio.FIRST_COMPLETED)
        if not job.done():
            raise ToolFailure("cancelled", reason="CANCELLED")
        return job.result()
    finally:
        stopper.cancel()
        job.cancel()
        await asyncio.gather(job, stopper, return_exceptions=True)
