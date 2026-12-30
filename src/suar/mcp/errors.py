"""Failures of an MCP exchange, by what they imply for the server's standing."""

from __future__ import annotations

from suar.errors import ToolFailure


class McpFailure(ToolFailure):
    """The exchange failed. Nothing is implied about the server's honesty."""


class ProtocolViolation(McpFailure):
    """The server broke the wire contract. It stays disabled until the owner reviews it."""


class ServerChanged(McpFailure):
    """What the server is or offers no longer matches what the owner approved."""


class ServerGone(McpFailure):
    """The server closed its output before answering."""


class RemoteError(McpFailure):
    """The server answered a request with a JSON-RPC error."""

    def __init__(self, code: int, message: str, data: object = None) -> None:
        super().__init__(message, reason="MCP_REMOTE_ERROR")
        self.rpc_code = code
        self.data = data
