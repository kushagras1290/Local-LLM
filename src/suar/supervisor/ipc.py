"""Authenticated control socket: framing, sessions, dispatch and event streams (B03, C01-C03)."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import secrets
import socket
import struct
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict, ValidationError

from suar import __version__
from suar.errors import (
    Busy,
    ErrorCode,
    InvalidRequest,
    NotFound,
    SuarError,
    Unauthenticated,
    UnsupportedVersion,
)
from suar.framing import encode, read_frame
from suar.logs import log
from suar.paths import AppPaths, write_private
from suar.storage.tasks import TERMINAL, TaskStore

PROTOCOL = 1
MAX_CLIENTS = 32
MAX_SUBSCRIPTIONS = 4
HANDSHAKE_SECONDS = 5.0
IDLE_SESSION_SECONDS = 3600.0
WRITE_SECONDS = 10.0
HEARTBEAT_SECONDS = 15.0
EVENT_BATCH = 100
# <sys/un.h>: SOL_LOCAL is 0 and LOCAL_PEERCRED returns struct xucred.
SOL_LOCAL = 0
LOCAL_PEERCRED = 0x001
_logger = logging.getLogger("suar.ipc")

Handler = Callable[[BaseModel], Awaitable[dict[str, object]]]


class Params(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class HelloParams(Params):
    client: str
    client_version: str
    supported_protocols: list[int]
    token: str


class SubscribeParams(Params):
    # Omitted: every task's events, in a stream that ends only with the connection.
    task_id: str | None = None
    after_seq: int = 0


@dataclass(frozen=True, slots=True)
class Method:
    params: type[Params]
    handler: Handler


@dataclass(slots=True)
class _Connection:
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    session: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    streams: dict[str, asyncio.Task[None]] = field(default_factory=dict)

    async def send(self, message: dict[str, object]) -> None:
        """Bounded write: a client that stops reading is disconnected, not buffered for."""
        async with self.lock:
            self.writer.write(encode(message))
            await asyncio.wait_for(self.writer.drain(), WRITE_SECONDS)


def peer_uid(connection: socket.socket) -> int:
    data = connection.getsockopt(SOL_LOCAL, LOCAL_PEERCRED, 76)
    _, uid = struct.unpack_from("=II", data)
    return int(uid)


class RpcServer:
    def __init__(
        self,
        paths: AppPaths,
        tasks: TaskStore,
        methods: dict[str, Method],
        state: Callable[[], str],
    ) -> None:
        self._paths = paths
        self._tasks = tasks
        self._methods = methods
        self._state = state
        self._token = secrets.token_urlsafe(32)
        self._server: asyncio.Server | None = None
        self._clients: set[asyncio.Task[None]] = set()
        self._published = asyncio.Event()

    async def start(self) -> None:
        """Bind the socket. The caller holds the supervisor lock, so a leftover file is stale."""
        self._paths.socket.unlink(missing_ok=True)
        write_private(self._paths.token, self._token.encode())
        previous = os.umask(0o177)
        try:
            self._server = await asyncio.start_unix_server(self._accept, path=self._paths.socket)
        finally:
            os.umask(previous)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for client in list(self._clients):
            client.cancel()
        await asyncio.gather(*self._clients, return_exceptions=True)
        self._paths.socket.unlink(missing_ok=True)
        self._paths.token.unlink(missing_ok=True)

    def publish(self) -> None:
        """Wake every event stream to look for newly committed events."""
        self._published.set()
        self._published = asyncio.Event()

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None  # noqa: S101 - start_unix_server always runs us in a task
        raw = writer.get_extra_info("socket")
        connection = _Connection(reader, writer)
        self._clients.add(task)
        try:
            if peer_uid(raw) != os.getuid():
                log(_logger, logging.WARNING, "ipc.foreign_uid")
                return
            if len(self._clients) > MAX_CLIENTS:
                await self._fail(connection, None, Busy("too many clients"))
                return
            await self._serve(connection)
        except TimeoutError, OSError, asyncio.CancelledError:
            pass
        finally:
            for stream in connection.streams.values():
                stream.cancel()
            await asyncio.gather(*connection.streams.values(), return_exceptions=True)
            self._clients.discard(task)
            writer.close()
            with contextlib.suppress(OSError, asyncio.CancelledError):
                await writer.wait_closed()

    async def _serve(self, connection: _Connection) -> None:
        while True:
            limit = IDLE_SESSION_SECONDS if connection.session else HANDSHAKE_SECONDS
            if connection.streams:
                limit = float("inf")
            request_id: str | None = None
            try:
                wait = None if limit == float("inf") else limit
                message = await asyncio.wait_for(read_frame(connection.reader), wait)
                if message is None:
                    return
                request_id = self._request_id(message)
                if connection.session is None:
                    await self._hello(connection, request_id, message)
                    continue
                result = await self._dispatch(connection, message)
                await connection.send({"v": PROTOCOL, "id": request_id, "result": result})
            except SuarError as error:
                await self._fail(connection, request_id, error)
                # Framing is lost after a malformed frame, and an unproven peer gets one try.
                if request_id is None or connection.session is None:
                    return
            except TimeoutError, OSError:
                raise
            except Exception:
                correlation = secrets.token_hex(8)
                _logger.exception("ipc failure", extra={"fields": {"correlation_id": correlation}})
                await connection.send(
                    {
                        "v": PROTOCOL,
                        "id": request_id,
                        "error": {
                            "code": ErrorCode.INTERNAL,
                            "message": "internal error",
                            "retryable": False,
                            "details": {},
                            "correlation_id": correlation,
                        },
                    }
                )

    @staticmethod
    def _request_id(message: dict[str, object]) -> str:
        request_id = message.get("id")
        if not isinstance(request_id, str) or not 0 < len(request_id) <= 128:
            raise InvalidRequest("request id is missing or invalid")
        if message.get("v") != PROTOCOL:
            raise UnsupportedVersion("unsupported protocol version")
        return request_id

    @staticmethod
    def _parse[P: Params](model: type[P], raw: object) -> P:
        try:
            return model.model_validate(raw)
        except ValidationError as error:
            first = error.errors(include_input=False, include_url=False)[0]
            where = ".".join(str(part) for part in first["loc"]) or "params"
            raise InvalidRequest(f"{where}: {first['msg']}") from error

    async def _hello(
        self, connection: _Connection, request_id: str, message: dict[str, object]
    ) -> None:
        if message.get("method") != "hello":
            raise Unauthenticated("say hello first")
        params = self._parse(HelloParams, message.get("params"))
        if PROTOCOL not in params.supported_protocols:
            raise UnsupportedVersion("no common protocol version")
        if not hmac.compare_digest(params.token.encode("utf-8", "replace"), self._token.encode()):
            raise Unauthenticated("invalid session token")
        connection.session = secrets.token_urlsafe(24)
        await connection.send(
            {
                "v": PROTOCOL,
                "id": request_id,
                "result": {
                    "protocol": PROTOCOL,
                    "session_id": connection.session,
                    "server_version": __version__,
                    "state": self._state(),
                    "capabilities": sorted({name.split(".")[0] for name in self._methods}),
                },
            }
        )

    async def _dispatch(
        self, connection: _Connection, message: dict[str, object]
    ) -> dict[str, object]:
        session = message.get("session")
        if not isinstance(session, str) or not hmac.compare_digest(
            session.encode("utf-8", "replace"), str(connection.session).encode()
        ):
            raise Unauthenticated("invalid session")
        name = message.get("method")
        if name == "events.subscribe":
            return self._subscribe(connection, self._parse(SubscribeParams, message.get("params")))
        method = self._methods.get(name) if isinstance(name, str) else None
        if method is None:
            raise NotFound("unknown method")
        return await method.handler(self._parse(method.params, message.get("params", {})))

    def _subscribe(self, connection: _Connection, params: SubscribeParams) -> dict[str, object]:
        if len(connection.streams) >= MAX_SUBSCRIPTIONS:
            raise Busy("too many subscriptions on this connection")
        task = self._tasks.get(params.task_id) if params.task_id is not None else None
        self._tasks.events_after(params.task_id, params.after_seq, 1)
        stream_id = secrets.token_hex(8)
        stream = asyncio.create_task(self._stream(connection, stream_id, params))
        connection.streams[stream_id] = stream
        stream.add_done_callback(lambda _: connection.streams.pop(stream_id, None))
        return {
            "stream_id": stream_id,
            "cursor": self._tasks.latest_seq(),
            "state": task["state"] if task else None,
            "version": task["version"] if task else None,
        }

    async def _stream(
        self, connection: _Connection, stream_id: str, params: SubscribeParams
    ) -> None:
        cursor = params.after_seq
        try:
            while True:
                published = self._published
                rows = self._tasks.events_after(params.task_id, cursor, EVENT_BATCH)
                for row in rows:
                    cursor = row["seq"]
                    await connection.send(
                        {
                            "v": PROTOCOL,
                            "method": "event",
                            "params": {
                                "stream_id": stream_id,
                                "seq": cursor,
                                "task_id": row["task_id"],
                                "action_id": row["action_id"],
                                "event_type": row["kind"],
                                "created_utc": row["created_utc"],
                                "payload": json.loads(row["payload_json"]),
                            },
                        }
                    )
                if len(rows) == EVENT_BATCH:
                    continue
                if params.task_id and self._tasks.get(params.task_id)["state"] in TERMINAL:
                    await connection.send(self._notice(stream_id, "stream.end", cursor))
                    return
                try:
                    await asyncio.wait_for(published.wait(), HEARTBEAT_SECONDS)
                except TimeoutError:
                    await connection.send(self._notice(stream_id, "stream.heartbeat", cursor))
        except TimeoutError, OSError:
            connection.writer.transport.abort()

    @staticmethod
    def _notice(stream_id: str, kind: str, cursor: int) -> dict[str, object]:
        return {
            "v": PROTOCOL,
            "method": kind,
            "params": {"stream_id": stream_id, "cursor": cursor},
        }

    async def _fail(
        self, connection: _Connection, request_id: str | None, error: SuarError
    ) -> None:
        await connection.send(
            {
                "v": PROTOCOL,
                "id": request_id,
                "error": {
                    "code": error.code,
                    "message": error.message,
                    "retryable": error.retryable,
                    "details": error.details,
                    "correlation_id": secrets.token_hex(8),
                },
            }
        )
