"""The MCP client subset SUAR needs: version agreement, ``tools/list``, ``tools/call``.

Written against revision 2026-07-28, which is stateless: every request carries its protocol
version in ``_meta`` and there is no ``initialize`` handshake. Servers written for 2025-11-25
and earlier still need that handshake, so the client is dual-era as the specification's stdio
binding describes: probe with ``server/discover`` and fall back to ``initialize`` when the
answer is not a recognised modern one. SUAR declares no client capabilities: no sampling, no
roots, no elicitation, no subscriptions. A server can ask for nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from typing import Final

from suar import __version__
from suar.inference.client import Cancelled
from suar.mcp.errors import McpFailure, ProtocolViolation, RemoteError, ServerGone
from suar.mcp.transport import StdioSession

MODERN: Final = "2026-07-28"
LEGACY: Final = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
UNSUPPORTED_VERSION: Final = -32022
METHOD_NOT_FOUND: Final = -32601
PROBE_SECONDS: Final = 3.0
MAX_PAGES: Final = 16
_VERSION_KEY: Final = "io.modelcontextprotocol/protocolVersion"
_CLIENT_KEY: Final = "io.modelcontextprotocol/clientInfo"
_CAPABILITIES_KEY: Final = "io.modelcontextprotocol/clientCapabilities"
_SERVER_KEY: Final = "io.modelcontextprotocol/serverInfo"
CLIENT_INFO: Final[dict[str, object]] = {"name": "suar", "version": __version__}


@dataclass(frozen=True, slots=True)
class Negotiated:
    protocol: str
    # Self-reported by the server: for display and for noticing a change, never for trust.
    server: dict[str, object]


def _text(value: object, limit: int = 300) -> str:
    return str(value)[:limit]


class McpClient:
    def __init__(self, session: StdioSession, deadline: float, cancel: asyncio.Event) -> None:
        self._session = session
        self._deadline = deadline
        self._cancel = cancel
        self._next_id = 0
        self._abandoned: set[int] = set()
        self._modern = True
        # Set once ``tools/call`` is on the wire: from then on a failure may hide an effect.
        self.call_sent = False
        self.list_changed = False

    # -- wire --------------------------------------------------------------------------------

    def _left(self) -> float:
        return self._deadline - asyncio.get_running_loop().time()

    async def _receive(self, within: float) -> dict[str, object]:
        """One message, or TimeoutError, or Cancelled when the task was cancelled."""
        reader = asyncio.ensure_future(self._session.receive())
        stopper = asyncio.ensure_future(self._cancel.wait())
        try:
            done, _ = await asyncio.wait(
                {reader, stopper}, timeout=max(0.0, within), return_when=asyncio.FIRST_COMPLETED
            )
            if reader in done:
                return reader.result()
            if stopper in done:
                raise Cancelled
            raise TimeoutError
        finally:
            for pending in (reader, stopper):
                pending.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.gather(reader, stopper, return_exceptions=True)

    async def _send(self, message: dict[str, object]) -> None:
        try:
            await asyncio.wait_for(self._session.send(message), max(0.01, self._left()))
        except TimeoutError as error:
            raise ServerGone(
                "the server stopped reading its input", reason="MCP_SERVER_EXITED"
            ) from error

    async def _request(
        self, method: str, params: dict[str, object], within: float | None = None
    ) -> dict[str, object]:
        self._next_id += 1
        request_id = self._next_id
        if self._modern:
            meta = {_VERSION_KEY: MODERN, _CLIENT_KEY: CLIENT_INFO, _CAPABILITIES_KEY: {}}
            params = {**params, "_meta": meta}
        await self._send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        ends = asyncio.get_running_loop().time() + min(
            self._left(), within if within is not None else self._left()
        )
        try:
            while True:
                message = await self._receive(ends - asyncio.get_running_loop().time())
                if "method" in message:
                    await self._unsolicited(message)
                elif message.get("id") == request_id:
                    return self._result(message)
                elif message.get("id") not in self._abandoned:
                    raise ProtocolViolation(
                        "the server answered a request that was never sent", reason="MCP_PROTOCOL"
                    )
        except TimeoutError, Cancelled:
            self._abandoned.add(request_id)
            raise

    @staticmethod
    def _result(message: dict[str, object]) -> dict[str, object]:
        error = message.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            raise RemoteError(
                code if isinstance(code, int) else 0,
                _text(error.get("message", "request failed")),
                error.get("data"),
            )
        result = message.get("result")
        if not isinstance(result, dict):
            raise ProtocolViolation(
                "the server's answer has neither a result nor an error", reason="MCP_PROTOCOL"
            )
        return result

    async def _unsolicited(self, message: dict[str, object]) -> None:
        method = message.get("method")
        if "id" not in message:
            if method == "notifications/tools/list_changed":
                self.list_changed = True
            return
        if self._modern:
            # 2026-07-28: servers do not initiate requests. One that does is not the pinned one.
            raise ProtocolViolation(
                "the server sent a request, which this protocol revision forbids",
                reason="MCP_PROTOCOL",
            )
        reply: dict[str, object] = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "ping":
            reply["result"] = {}
        else:
            # Sampling, roots and elicitation were never offered, so they are refused.
            reply["error"] = {"code": METHOD_NOT_FOUND, "message": "not supported by this client"}
        await self._send(reply)

    # -- protocol ----------------------------------------------------------------------------

    async def open(self, pinned: str | None) -> Negotiated:
        """Agree on a revision. ``pinned`` is the one the owner approved, if any."""
        if pinned in LEGACY:
            return await self._initialize()
        try:
            found = await self._request("server/discover", {}, PROBE_SECONDS)
        except RemoteError as error:
            if error.rpc_code == UNSUPPORTED_VERSION:
                raise McpFailure(
                    f"the server does not support MCP {MODERN}", reason="MCP_VERSION"
                ) from error
            return await self._fall_back(pinned)
        except TimeoutError:
            if self._left() <= 0:
                raise
            return await self._fall_back(pinned)
        versions = found.get("supportedVersions")
        if not isinstance(versions, list) or MODERN not in versions:
            raise McpFailure(f"the server does not support MCP {MODERN}", reason="MCP_VERSION")
        meta = found.get("_meta")
        info = meta.get(_SERVER_KEY) if isinstance(meta, dict) else None
        return Negotiated(MODERN, info if isinstance(info, dict) else {})

    async def _fall_back(self, pinned: str | None) -> Negotiated:
        if pinned == MODERN:
            raise McpFailure(
                "the server no longer answers as the approved protocol revision",
                reason="MCP_VERSION",
            )
        return await self._initialize()

    async def _initialize(self) -> Negotiated:
        self._modern = False
        result = await self._request(
            "initialize",
            {"protocolVersion": LEGACY[0], "capabilities": {}, "clientInfo": CLIENT_INFO},
        )
        version = result.get("protocolVersion")
        if version not in LEGACY:
            raise McpFailure(
                f"the server answered with unsupported MCP revision {_text(version, 20)!r}",
                reason="MCP_VERSION",
            )
        await self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        info = result.get("serverInfo")
        return Negotiated(str(version), info if isinstance(info, dict) else {})

    async def list_tools(self) -> list[object]:
        tools: list[object] = []
        cursor: object = None
        for _ in range(MAX_PAGES):
            page = await self._request("tools/list", {} if cursor is None else {"cursor": cursor})
            listed = page.get("tools")
            if not isinstance(listed, list):
                raise ProtocolViolation("tools/list did not return a list", reason="MCP_PROTOCOL")
            tools += listed
            cursor = page.get("nextCursor")
            if not isinstance(cursor, str) or not cursor:
                return tools
        raise McpFailure("the server's tool list does not end", reason="MCP_LIMIT")

    async def call(self, name: str, arguments: dict[str, object]) -> dict[str, object]:
        self.call_sent = True
        try:
            return await self._request("tools/call", {"name": name, "arguments": arguments})
        except (TimeoutError, Cancelled) as error:
            reason = "cancelled" if isinstance(error, Cancelled) else "timed out"
            notice: dict[str, object] = {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": self._next_id, "reason": reason},
            }
            # Best effort: the process is killed right after, whatever it does with this.
            with contextlib.suppress(McpFailure, TimeoutError, OSError):
                await asyncio.wait_for(self._session.send(notice), 0.5)
            raise
