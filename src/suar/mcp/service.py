"""Configured servers, the owner's pins, and the confined process each exchange runs in (B41).

A server is usable only while three things match what the owner approved: how it is launched
(command, directory, environment and the bytes of the files on its command line), the protocol
revision and identity it reports, and every tool definition it advertises. Any difference
disables it until the owner inspects and approves it again.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from suar.adapters.sandbox import SandboxPlan, wrap
from suar.adapters.shell import minimal_environment
from suar.config import Config
from suar.errors import ConfigError, Conflict, InvalidRequest, NotFound
from suar.inference.client import Cancelled
from suar.mcp.client import LEGACY, McpClient, Negotiated
from suar.mcp.errors import McpFailure, ServerGone
from suar.mcp.schema import PinnedTool, digest, pin_digest, pin_tools
from suar.mcp.transport import StdioSession
from suar.paths import AppPaths
from suar.policy.commands import overlaps
from suar.policy.scope import Effect
from suar.storage.db import Database
from suar.storage.tasks import TaskStore, new_id

MIB: Final = 1024 * 1024
MAX_HASHED_FILE: Final = 16 * MIB
SERVER_NAME: Final = r"^[a-z][a-z0-9_\-]{0,31}$"
ENV_NAME: Final = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"
EFFECTS: Final[tuple[Effect, ...]] = ("READ", "REVERSIBLE", "IRREVERSIBLE", "EXTERNAL", "UNKNOWN")
Argument = Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[^\x00]*$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ServerSettings(_Strict):
    """One local stdio server. There is deliberately no URL, header or token field."""

    command: Annotated[list[Argument], Field(min_length=1, max_length=64)]
    cwd: Annotated[str, Field(min_length=1, max_length=4096)]
    env: dict[str, Annotated[str, Field(max_length=4096, pattern=r"^[^\x00]*$")]] = Field(
        default_factory=dict
    )
    # Both default to the tightest setting: no network, nothing writable but a scratch folder.
    network: bool = False
    write: bool = False

    @field_validator("command")
    @classmethod
    def _absolute_program(cls, value: list[str]) -> list[str]:
        if not Path(value[0]).is_absolute():
            raise ValueError("the program must be an absolute path")
        return value

    @field_validator("cwd")
    @classmethod
    def _absolute_directory(cls, value: str) -> str:
        if not Path(value).is_absolute():
            raise ValueError("cwd must be an absolute path")
        return value

    @field_validator("env")
    @classmethod
    def _plain_names(cls, value: dict[str, str]) -> dict[str, str]:
        for name in value:
            if not re.match(ENV_NAME, name):
                raise ValueError(f"not an environment variable name: {name!r}")
        return value


class McpSettings(_Strict):
    start_timeout_seconds: Annotated[int, Field(ge=1, le=120)] = 15
    call_timeout_seconds: Annotated[int, Field(ge=1, le=3600)] = 60
    max_message_bytes: Annotated[int, Field(ge=4096, le=16 * MIB)] = MIB
    max_exchange_bytes: Annotated[int, Field(ge=4096, le=64 * MIB)] = 4 * MIB
    servers: dict[str, ServerSettings] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _names(self) -> McpSettings:
        for name in self.servers:
            if not re.match(SERVER_NAME, name):
                raise ValueError(f"server name {name!r} must match {SERVER_NAME}")
        if self.max_exchange_bytes < self.max_message_bytes:
            raise ValueError("max_exchange_bytes must be at least max_message_bytes")
        return self


@dataclass(frozen=True, slots=True)
class Inspection:
    """What a server reports right now."""

    protocol: str
    server: dict[str, object]
    tools: tuple[PinnedTool, ...]
    pin: str
    launch: str


@dataclass(frozen=True, slots=True)
class ServerState:
    """The owner's stored decision about one server."""

    name: str
    status: Literal["APPROVED", "DISABLED"]
    pin: str
    launch: str
    protocol: str
    server: dict[str, object]
    tools: tuple[PinnedTool, ...]
    effects: dict[str, Effect]
    approved_utc: str
    disabled_reason: str | None


def _file_identity(path: Path) -> str:
    """Content hash of a launch file; a very large one is pinned by its metadata instead."""
    info = path.stat()
    if info.st_size > MAX_HASHED_FILE:
        return f"stat:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class McpService:
    def __init__(
        self,
        settings: McpSettings,
        config: Config,
        paths: AppPaths,
        database: Database,
        tasks: TaskStore,
    ) -> None:
        self.settings = settings
        self._config = config
        self._paths = paths
        self._db = database
        self._tasks = tasks
        self._hashes: dict[tuple[str, int, int, int], str] = {}
        for name, server in settings.servers.items():
            # A server that could write SUAR's state could approve itself.
            for own in (paths.root, paths.logs):
                if overlaps(Path(server.cwd), own):
                    raise ConfigError(f"features.mcp.servers.{name}.cwd overlaps SUAR's own files")

    # -- launch identity ---------------------------------------------------------------------

    def server(self, name: str) -> ServerSettings:
        found = self.settings.servers.get(name)
        if found is None:
            raise NotFound(f"no MCP server {name!r} in the configuration")
        return found

    def _launch_files(self, server: ServerSettings) -> dict[str, str]:
        """The program and every argument that names a file: the server's 'package'."""
        cwd = Path(server.cwd)
        files: dict[str, str] = {}
        for index, argument in enumerate(server.command):
            path = Path(argument) if Path(argument).is_absolute() else cwd / argument
            try:
                resolved = path.resolve()
                info = resolved.stat()
            except OSError:
                if index == 0:
                    files[argument] = "missing"
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            key = (str(resolved), info.st_ino, info.st_size, info.st_mtime_ns)
            if key not in self._hashes:
                self._hashes[key] = _file_identity(resolved)
            files[str(resolved)] = self._hashes[key]
        return files

    def launch_digest(self, name: str) -> str:
        server = self.server(name)
        return digest(
            {
                "command": server.command,
                "cwd": server.cwd,
                "env": server.env,
                "network": server.network,
                "write": server.write,
                "files": self._launch_files(server),
            }
        )

    # -- stored decisions --------------------------------------------------------------------

    @staticmethod
    def _state(row: sqlite3.Row) -> ServerState:
        return ServerState(
            name=row["name"],
            status=row["state"],
            pin=row["pin_sha256"],
            launch=row["launch_sha256"],
            protocol=row["protocol_version"],
            server=json.loads(row["server_info_json"]),
            tools=pin_tools(json.loads(row["tools_json"])),
            effects=json.loads(row["effects_json"]),
            approved_utc=row["approved_utc"],
            disabled_reason=row["disabled_reason"],
        )

    def state(self, name: str) -> ServerState | None:
        row = self._db.one("SELECT * FROM mcp_servers WHERE name=?", name)
        return None if row is None else self._state(row)

    def states(self) -> list[ServerState]:
        return [self._state(row) for row in self._db.all("SELECT * FROM mcp_servers ORDER BY name")]

    def standing(self, name: str, pin: str) -> str | None:
        """Why a tool pinned at ``pin`` may not run now, or None. Reads only."""
        state = self.state(name)
        if name not in self.settings.servers:
            return "MCP_SERVER_NOT_CONFIGURED"
        if state is None or state.status != "APPROVED":
            return "MCP_SERVER_NOT_APPROVED"
        if state.pin != pin:
            return "MCP_PIN_CHANGED_RESTART_SUAR"
        if state.launch != self.launch_digest(name):
            return "MCP_SERVER_CHANGED"
        return None

    def disable(
        self, name: str, reason: str, *, task_id: str | None = None, action_id: str | None = None
    ) -> None:
        """Take a server out of use until the owner approves it again. Idempotent."""
        with self._db.tx() as connection:
            changed = connection.execute(
                "UPDATE mcp_servers SET state='DISABLED',disabled_utc=?,disabled_reason=?"
                " WHERE name=? AND state='APPROVED'",
                (self._db.now(), reason[:300], name),
            ).rowcount
            if changed:
                self._tasks.emit(
                    "mcp.server_disabled",
                    {"server": name, "reason": reason[:300]},
                    task_id=task_id,
                    action_id=action_id,
                )

    def revoke(self, name: str) -> bool:
        with self._db.tx() as connection:
            removed = connection.execute("DELETE FROM mcp_servers WHERE name=?", (name,)).rowcount
            if removed:
                self._tasks.emit("mcp.server_revoked", {"server": name})
        return bool(removed)

    # -- exchanges ---------------------------------------------------------------------------

    def _command(self, name: str, scratch: Path, network: bool) -> tuple[list[str], Path]:
        """The confined command line: no SUAR state, no credential stores, declared reach only."""
        server = self.server(name)
        cwd = Path(server.cwd).resolve()
        if not cwd.is_dir():
            raise McpFailure("the server's working directory is missing", reason="MCP_START_FAILED")
        if not os.access(server.command[0], os.X_OK):
            raise McpFailure("the server's program is missing", reason="MCP_START_FAILED")
        plan = SandboxPlan(
            state_root=self._paths.root.resolve(),
            socket=self._paths.socket.parent.resolve() / self._paths.socket.name,
            scratch=scratch,
            confined=True,
            writable_roots=(str(cwd),) if server.write else (),
            network=network and self._config.network.enabled,
        )
        return wrap(plan, list(server.command)), cwd

    @asynccontextmanager
    async def session(
        self, name: str, scratch: Path, *, network: bool
    ) -> AsyncIterator[StdioSession]:
        """One server process for one exchange, stopped when the block ends."""
        argv, cwd = self._command(name, scratch, network)
        opened = await StdioSession.start(
            argv,
            cwd=cwd,
            # Nothing is inherited from the supervisor; the owner's declared values come last.
            env={**minimal_environment(scratch), **self.server(name).env},
            max_message_bytes=self.settings.max_message_bytes,
            max_total_bytes=self.settings.max_exchange_bytes,
        )
        try:
            yield opened
        finally:
            await opened.close(self._config.execution.cancel_grace_seconds)

    async def inspect(self, name: str) -> Inspection:
        """Ask the server what it is and offers. Stores nothing."""
        launch = self.launch_digest(name)
        try:
            negotiated, tools = await self._describe(name, None)
        except ServerGone:
            # Some pre-2026 servers exit on a method they do not know. Try them the old way.
            negotiated, tools = await self._describe(name, LEGACY[0])
        return Inspection(
            negotiated.protocol,
            negotiated.server,
            tools,
            pin_digest(negotiated.protocol, negotiated.server, tools),
            launch,
        )

    async def _describe(
        self, name: str, pinned: str | None
    ) -> tuple[Negotiated, tuple[PinnedTool, ...]]:
        server = self.server(name)
        scratch = self._paths.staging / new_id("mcp")
        scratch.mkdir(mode=0o700, parents=True)
        deadline = asyncio.get_running_loop().time() + self.settings.start_timeout_seconds
        try:
            async with self.session(name, scratch.resolve(), network=server.network) as session:
                client = McpClient(session, deadline, asyncio.Event())
                negotiated = await client.open(pinned)
                return negotiated, pin_tools(await client.list_tools())
        except TimeoutError as error:
            raise McpFailure("the server did not answer in time", reason="MCP_TIMEOUT") from error
        except Cancelled as error:
            raise McpFailure("the inspection was cancelled", reason="MCP_TIMEOUT") from error
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    async def approve(self, name: str, pin: str, effects: dict[str, str]) -> ServerState:
        """Pin exactly what the owner reviewed. A server that answers differently is refused."""
        live = await self.inspect(name)
        if live.pin != pin:
            raise Conflict(
                "the server no longer offers what you reviewed; inspect it again",
                reason="MCP_PIN_MISMATCH",
            )
        usable = {tool.name for tool in live.tools if tool.unusable is None}
        for tool, effect in effects.items():
            if tool not in usable:
                raise InvalidRequest(f"{name} has no usable tool {tool!r}")
            if effect not in EFFECTS:
                raise InvalidRequest(f"{effect!r} is not an effect class")
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO mcp_servers(name,state,pin_sha256,launch_sha256,protocol_version,"
                "server_info_json,tools_json,effects_json,approved_utc)"
                " VALUES(?,'APPROVED',?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE SET"
                " state='APPROVED',pin_sha256=excluded.pin_sha256,"
                "launch_sha256=excluded.launch_sha256,protocol_version=excluded.protocol_version,"
                "server_info_json=excluded.server_info_json,tools_json=excluded.tools_json,"
                "effects_json=excluded.effects_json,approved_utc=excluded.approved_utc,"
                "disabled_utc=NULL,disabled_reason=NULL",
                (
                    name,
                    live.pin,
                    live.launch,
                    live.protocol,
                    json.dumps({key: live.server.get(key) for key in ("name", "version")}),
                    json.dumps([tool.definition for tool in live.tools], ensure_ascii=False),
                    json.dumps(effects, sort_keys=True),
                    self._db.now(),
                ),
            )
            self._tasks.emit("mcp.server_approved", {"server": name, "pin": live.pin})
        state = self.state(name)
        assert state is not None  # noqa: S101 - written in the transaction above
        return state
