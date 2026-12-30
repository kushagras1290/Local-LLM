"""Blocking control-socket client used by the CLI."""

from __future__ import annotations

import socket
import uuid
from collections.abc import Iterator
from typing import Any

from suar import __version__
from suar.errors import ErrorCode, InvalidRequest, ServiceUnavailable, SuarError
from suar.framing import encode, read_frame_sync
from suar.paths import AppPaths

CONNECT_SECONDS = 5.0
REPLY_SECONDS = 60.0


class RemoteError(SuarError):
    """An error reported by the supervisor."""

    def __init__(self, error: dict[str, Any]) -> None:
        super().__init__(str(error.get("message", "request failed")), **error.get("details", {}))
        self.code = ErrorCode(str(error.get("code", "INTERNAL")))
        self.retryable = bool(error.get("retryable"))


class Client:
    def __init__(self, paths: AppPaths) -> None:
        self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._socket.settimeout(CONNECT_SECONDS)
        try:
            token = paths.token.read_text("utf-8")
            self._socket.connect(str(paths.socket))
        except OSError as error:
            self._socket.close()
            raise ServiceUnavailable(
                "the supervisor is not running; start it with: suar service start"
            ) from error
        self._socket.settimeout(REPLY_SECONDS)
        self._stream = self._socket.makefile("rb")
        self._session: str | None = None
        self._events: list[dict[str, Any]] = []
        hello = self.call(
            "hello",
            client="suar-cli",
            client_version=__version__,
            supported_protocols=[1],
            token=token,
        )
        self._session = str(hello["session_id"])

    def __enter__(self) -> Client:
        return self

    def __exit__(self, *_: object) -> None:
        self._stream.close()
        self._socket.close()

    def _read(self) -> dict[str, Any]:
        try:
            message = read_frame_sync(self._stream)
        except (OSError, InvalidRequest) as error:
            raise ServiceUnavailable("lost the connection to the supervisor") from error
        if message is None:
            raise ServiceUnavailable("the supervisor closed the connection")
        return message

    def call(self, method: str, **params: object) -> dict[str, Any]:
        request_id = uuid.uuid4().hex
        request: dict[str, object] = {
            "v": 1,
            "id": request_id,
            "method": method,
            "params": params,
        }
        if self._session is not None:
            request["session"] = self._session
        try:
            self._socket.sendall(encode(request))
        except OSError as error:
            raise ServiceUnavailable("lost the connection to the supervisor") from error
        while (reply := self._read()).get("id") != request_id:
            if reply.get("error"):
                raise RemoteError(reply["error"])
            self._events.append(reply)
        if "error" in reply:
            raise RemoteError(reply["error"])
        result: dict[str, Any] = reply["result"]
        return result

    def events(self, task_id: str, after_seq: int = 0) -> Iterator[dict[str, Any]]:
        """Yield durable events until the task reaches a terminal state."""
        self.call("events.subscribe", task_id=task_id, after_seq=after_seq)
        while True:
            message = self._events.pop(0) if self._events else self._read()
            if message.get("method") == "event":
                yield message["params"]
            elif message.get("method") == "stream.end":
                return
