"""MCP plug: the owner's local stdio servers as pinned third-party tools (B41, P7-04).

Tools are built once, at start-up, from the pins stored in the database. Approving a server or
changing its pin while the supervisor runs therefore takes effect at the next start: the tool
set a task can see never changes underneath it.
"""

from __future__ import annotations

import sys
from contextlib import closing
from typing import Annotated, Any

from pydantic import Field

from suar.errors import InvalidRequest
from suar.features import Add, Feature, Nested, Services
from suar.mcp.schema import DESCRIPTION_CHARS, plain
from suar.mcp.service import EFFECTS, Inspection, McpService, McpSettings
from suar.mcp.tool import build_tools
from suar.paths import AppPaths
from suar.storage.db import connect
from suar.supervisor.ipc import Method, Params

ServerName = Annotated[str, Field(min_length=1, max_length=32)]
Result = dict[str, object]


class Empty(Params):
    """A method that takes no parameters."""


class ServerParams(Params):
    server: ServerName


class ApproveParams(ServerParams):
    pin: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    # Tool name -> effect class. A tool left out stays UNKNOWN and is asked about every time.
    effects: Annotated[dict[str, str], Field(default_factory=dict, max_length=64)]


def _inspection(found: Inspection) -> Result:
    return {
        "protocol": found.protocol,
        "server_info": {key: plain(found.server.get(key, ""), 80) for key in ("name", "version")},
        "pin": found.pin,
        "tools": [
            {
                "name": plain(tool.name, 128),
                "description": plain(tool.description, DESCRIPTION_CHARS),
                "definition_sha256": tool.sha256,
                "usable": tool.unusable is None,
                "unusable_because": tool.unusable,
            }
            for tool in found.tools
        ],
    }


def build(services: Services) -> Feature:
    settings = services.settings("mcp", McpSettings)
    service = McpService(
        settings, services.config, services.paths, services.database, services.tasks
    )
    tools = build_tools(service)
    loaded = {tool.server: tool.pin for tool in tools}

    def listing() -> list[Result]:
        states = {state.name: state for state in service.states()}
        rows: list[Result] = []
        for name in sorted(settings.servers.keys() | states.keys()):
            state, configured = states.get(name), name in settings.servers
            blocked = service.standing(name, state.pin) if state and configured else None
            rows.append(
                {
                    "server": name,
                    "configured": configured,
                    "state": "UNAPPROVED" if state is None else state.status,
                    "blocked": blocked,
                    "disabled_reason": state.disabled_reason if state else None,
                    "pin": state.pin if state else None,
                    "protocol": state.protocol if state else None,
                    "tools": [f"mcp.{name}.{tool.name}" for tool in state.tools] if state else [],
                    "effects": state.effects if state else {},
                    "loaded": state is not None and loaded.get(name) == state.pin,
                }
            )
        return rows

    async def list_servers(_: object) -> Result:
        return {"servers": listing()}

    async def inspect(params: object) -> Result:
        assert isinstance(params, ServerParams)  # noqa: S101 - guaranteed by Method
        found = await service.inspect(params.server)
        state = service.state(params.server)
        return {
            **_inspection(found),
            "approved_pin": state.pin if state else None,
            "differs_from_approved": state is not None and state.pin != found.pin,
        }

    async def approve(params: object) -> Result:
        assert isinstance(params, ApproveParams)  # noqa: S101 - guaranteed by Method
        state = await service.approve(params.server, params.pin, params.effects)
        return {
            "server": state.name,
            "pin": state.pin,
            "tools": [f"mcp.{state.name}.{tool.name}" for tool in state.tools if not tool.unusable],
            # The registry is fixed while the supervisor runs.
            "restart_required": loaded.get(state.name) != state.pin,
        }

    async def revoke(params: object) -> Result:
        assert isinstance(params, ServerParams)  # noqa: S101 - guaranteed by Method
        return {"server": params.server, "revoked": service.revoke(params.server)}

    def doctor() -> list[Result]:
        """Runs on a worker thread, so it reads through a connection of its own."""
        with closing(connect(services.paths.database, read_only=True)) as connection:
            stored = {
                row["name"]: row
                for row in connection.execute(
                    "SELECT name,state,pin_sha256,launch_sha256,disabled_reason FROM mcp_servers"
                )
            }
        rows: list[Result] = []
        for name in sorted(settings.servers):
            row = stored.get(name)
            if row is None:
                status, detail = "SKIP", f"not approved; review it with: suar mcp inspect {name}"
            elif row["state"] != "APPROVED":
                status, detail = "FAIL", f"disabled: {row['disabled_reason']}"
            elif row["launch_sha256"] != service.launch_digest(name):
                status, detail = "FAIL", "its program, arguments or files changed since approval"
            elif loaded.get(name) != row["pin_sha256"]:
                status, detail = "SKIP", "approved; its tools load at the next start"
            else:
                status, detail = "PASS", "APPROVED"
            rows.append({"check": f"mcp:{name}", "status": status, "detail": detail})
        return rows

    return Feature(
        "mcp",
        tools=tools,
        methods={
            "mcp.list": Method(Empty, list_servers),
            "mcp.inspect": Method(ServerParams, inspect),
            "mcp.approve": Method(ApproveParams, approve),
            "mcp.revoke": Method(ServerParams, revoke),
        },
        status=lambda: {"servers": len(settings.servers), "tools": len(tools)},
        doctor=doctor,
    )


# -- command line ----------------------------------------------------------------------------


def _say(text: object) -> None:
    from suar.cli import printable

    sys.stdout.write(printable(text) + "\n")


def _show_inspection(found: dict[str, Any]) -> None:
    info = found["server_info"]
    _say(f"Server reports: {info['name']} {info['version']} (MCP {found['protocol']})")
    for tool in found["tools"]:
        note = "" if tool["usable"] else f"  [not exposed: {tool['unusable_because']}]"
        _say(f"  {tool['name']}{note}")
        _say(f"      says: {tool['description'] or '(no description)'}")
        _say(f"      definition {tool['definition_sha256'][:16]}")
    _say(f"Pin: {found['pin']}")
    if found["differs_from_approved"]:
        _say("This differs from what you approved earlier.")


def _cmd_list(options: Any, paths: AppPaths) -> int:
    from suar.cli import show
    from suar.client import Client

    with Client(paths) as client:
        show(client.call("mcp.list")["servers"])
    return 0


def _cmd_inspect(options: Any, paths: AppPaths) -> int:
    from suar.cli import show
    from suar.client import Client

    with Client(paths) as client:
        found = client.call("mcp.inspect", server=options.server)
    if options.json:
        show(found)
    else:
        _show_inspection(found)
    return 0


def _effects(pairs: list[str]) -> dict[str, str]:
    effects: dict[str, str] = {}
    for pair in pairs:
        tool, _, effect = pair.partition("=")
        if not tool or effect not in EFFECTS:
            raise InvalidRequest(
                f"--effect takes TOOL=CLASS with CLASS one of {', '.join(EFFECTS)}"
            )
        effects[tool] = effect
    return effects


def _cmd_approve(options: Any, paths: AppPaths) -> int:
    """Approve exactly the pin the owner reviewed: typed after ``inspect``, or confirmed here."""
    from suar.client import Client

    effects = _effects(options.effect)
    with Client(paths) as client:
        pin = options.pin
        if pin is None:
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                raise InvalidRequest(
                    "not a terminal: pass --pin with the value from: suar mcp inspect"
                )
            found = client.call("mcp.inspect", server=options.server)
            _show_inspection(found)
            answer = input("Let SUAR offer exactly these tools to tasks you authorize? [y/N] ")
            if answer.strip().lower() != "y":
                _say("Nothing was approved.")
                return 1
            pin = found["pin"]
        done = client.call("mcp.approve", server=options.server, pin=pin, effects=effects)
    _say(f"Approved {options.server} at pin {done['pin'][:16]}: {', '.join(done['tools'])}")
    if done["restart_required"]:
        _say("The tools load when the supervisor next starts: suar system stop, then start it.")
    return 0


def _cmd_revoke(options: Any, paths: AppPaths) -> int:
    from suar.client import Client

    with Client(paths) as client:
        revoked = client.call("mcp.revoke", server=options.server)["revoked"]
    _say("Revoked." if revoked else "That server was not approved.")
    return 0


def cli(commands: Any, add: Add, nested: Nested) -> None:
    group = nested("mcp", "Local MCP servers: inspect, pin and revoke")
    add(group, "list", _cmd_list, "Show configured servers and their pins")
    child = add(group, "inspect", _cmd_inspect, "Start a server confined and show what it offers")
    child.add_argument("server")
    child.add_argument("--json", action="store_true")
    child = add(group, "approve", _cmd_approve, "Pin a server's tools so tasks may be offered them")
    child.add_argument("server")
    child.add_argument("--pin", help="the pin shown by inspect; skips the interactive review")
    child.add_argument(
        "--effect",
        action="append",
        default=[],
        metavar="TOOL=CLASS",
        help="classify a tool (READ, REVERSIBLE, IRREVERSIBLE, EXTERNAL); default UNKNOWN",
    )
    add(group, "revoke", _cmd_revoke, "Forget a server's pin").add_argument("server")
