"""Provider-independent external agent interface, a mock, and the real CLI adapters (B32).

An adapter only describes a provider: where its CLI is, which documented non-interactive flags it
needs, which hosts it talks to, what it must be able to read, and how to read its result. Running
it, confining it, timing it out and judging its work are done by SUAR and are the same for every
provider. What a provider prints is recorded and shown as its claim, never used as a result.

The flags used here are the ones each vendor documents for non-interactive use. They have not been
run against a real installation. Before a CLI is used, its own ``--help`` must list every one of
them; an installation that does not is reported and not run.
"""

from __future__ import annotations

import json
import re
import shutil
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar, Final

from suar.adapters.process import ProcessReceipt
from suar.adapters.shell import file_identity, trusted_directories
from suar.coding.confine import interpreter, toolchain_of
from suar.coding.proc import Completed
from suar.coding.proxy import Destination
from suar.coding.settings import CodingSettings
from suar.errors import ToolFailure
from suar.redaction import redact
from suar.research.net import Egress

MESSAGE_CHARS: Final = 2000
PROBE_SECONDS: Final = 20.0
_VERSION: Final = re.compile(r"(\d+\.\d+\.\d+)")
_LIMIT: Final = re.compile(r"(?i)\b(usage|session|weekly|rate)[ -]limit|quota|too many requests")
_AUTH: Final = re.compile(
    r"(?i)not logged in|login expired|/login|codex login|\b401\b|unauthori[sz]ed"
)
MOCK_SCRIPT: Final = Path(__file__).with_name("mock_agent.py")

Probe = Callable[[Path, list[str]], Completed]


@dataclass(frozen=True, slots=True)
class AgentRequest:
    prompt: str
    tree: Path
    scratch: Path
    cycle: int
    session: str | None = None


@dataclass(frozen=True, slots=True)
class AgentReport:
    # None when the CLI ended normally. Otherwise the reason not to call it again.
    failure: str | None
    # What the provider says it did. Shown as a claim; it decides nothing.
    message: str
    session: str | None = None
    usage: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Detection:
    provider: str
    installed: bool
    path: str | None = None
    version: str | None = None
    problems: tuple[str, ...] = ()
    identity: dict[str, object] = field(default_factory=dict)

    @property
    def usable(self) -> bool:
        return self.installed and not self.problems

    def public(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "installed": self.installed,
            "path": self.path,
            "version": self.version,
            "problems": list(self.problems),
        }


def failure_of(text: str) -> str:
    if _LIMIT.search(text):
        return "USAGE_LIMIT"
    if _AUTH.search(text):
        return "NOT_AUTHORIZED"
    return "PROVIDER_ERROR"


def _claim(text: str) -> str:
    return redact(text)[-MESSAGE_CHARS:]


class Agent(ABC):
    name: ClassVar[str]
    label: str
    binary: ClassVar[str]
    # Shown to the owner before every delegation.
    billing: ClassVar[str]
    # Every host the provider needs, port included. Empty: the agent gets no network at all.
    destinations: tuple[Destination, ...] = ()
    keychain: bool = False

    def __init__(self, configured: str | None = None) -> None:
        self._configured = configured

    def egress(self) -> Egress | None:
        """None: public addresses of the declared hosts only."""
        return None

    def locate(self) -> Path | None:
        if self._configured is not None:
            path = Path(self._configured)
            return path if path.is_file() else None
        found = shutil.which(self.binary, path=":".join(trusted_directories()))
        return Path(found) if found else None

    def read_paths(self, binary: Path) -> tuple[Path, ...]:
        return toolchain_of(binary)

    def state_paths(self) -> tuple[Path, ...]:
        """The provider's own configuration and login, which only its CLI should see."""
        return ()

    def frozen_paths(self) -> tuple[Path, ...]:
        """Parts of that state the CLI runs commands or takes instructions from: read only.

        Writable, they would let one delegation run code the next time the owner starts the CLI,
        outside any sandbox.
        """
        return ()

    def environment(self) -> dict[str, str]:
        return {}

    @abstractmethod
    def required_flags(self) -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
        """(help command, flags that its output must list)."""

    @abstractmethod
    def command(self, binary: Path, request: AgentRequest) -> list[str]: ...

    @abstractmethod
    def interpret(self, receipt: ProcessReceipt) -> AgentReport: ...

    def detect(self, probe: Probe) -> Detection:
        binary = self.locate()
        if binary is None:
            return Detection(self.name, False)
        identity = file_identity(binary)
        version = probe(binary, ["--version"])
        found = _VERSION.search(version.text())
        problems: list[str] = []
        if not version.ok or found is None:
            problems.append(f"--version did not answer: {version.error()}")
        for arguments, flags in self.required_flags():
            listed = probe(binary, list(arguments))
            text = listed.text() + listed.stderr.decode("utf-8", "replace")
            if not listed.ok:
                problems.append(f"{' '.join(arguments)} did not answer: {listed.error()}")
                continue
            missing = [
                flag for flag in flags if not re.search(rf"(?<![\w-]){re.escape(flag)}\b", text)
            ]
            if missing:
                problems.append(
                    f"this version does not document {', '.join(missing)}; it will not be run"
                )
        return Detection(
            self.name,
            True,
            str(binary),
            found.group(1) if found else None,
            tuple(problems),
            identity,
        )


class MockAgent(Agent):
    """Follows a plan file. Its 'provider' hosts exist only so that tests can exercise egress."""

    name = "mock"
    label = "mock agent (local script, no provider)"
    binary = "python3"
    billing = "No provider is involved and nothing is billed."

    def __init__(
        self,
        plan: Path,
        destinations: tuple[Destination, ...] = (),
        egress: Egress | None = None,
    ) -> None:
        super().__init__(None)
        self.plan = plan
        self.destinations = destinations
        self._egress = egress
        self.label = (
            "mock agent (local script standing in for a provider)"
            if destinations
            else type(self).label
        )

    def egress(self) -> Egress | None:
        return self._egress

    def locate(self) -> Path | None:
        return interpreter()[0] if self.plan.is_file() else None

    def read_paths(self, binary: Path) -> tuple[Path, ...]:
        return (*interpreter()[1], MOCK_SCRIPT, self.plan.resolve())

    def required_flags(self) -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
        return ()

    def detect(self, probe: Probe) -> Detection:
        binary = self.locate()
        if binary is None:
            return Detection(self.name, False)
        identity: dict[str, object] = {
            "plan": file_identity(self.plan),
            "script": file_identity(MOCK_SCRIPT),
        }
        return Detection(self.name, True, str(self.plan), "mock", (), identity)

    def command(self, binary: Path, request: AgentRequest) -> list[str]:
        script = [str(binary), "-I", "-S", "-B", str(MOCK_SCRIPT)]
        return [*script, str(self.plan), str(request.cycle), str(request.scratch), request.prompt]

    def interpret(self, receipt: ProcessReceipt) -> AgentReport:
        try:
            data = json.loads(receipt.stdout.decode("utf-8", "replace"))
        except ValueError:
            data = None
        if not isinstance(data, dict):
            reason = "GARBAGE_OUTPUT" if receipt.exit_code == 0 else "CRASHED"
            return AgentReport(reason, _claim(receipt.stdout.decode("utf-8", "replace")))
        message = str(data.get("result", ""))
        failure = failure_of(message) if data.get("is_error") or receipt.exit_code != 0 else None
        return AgentReport(failure, _claim(message), str(data.get("session_id") or "") or None)


class ClaudeCode(Agent):
    """Claude Code in print mode: ``claude -p PROMPT --output-format json``."""

    name = "claude_code"
    label = "Claude Code (Anthropic)"
    binary = "claude"
    billing = (
        "Uses the login already stored for the claude CLI. SUAR passes no API key, so usage"
        " counts against that account's plan. SUAR cannot see whether the plan charges for extra"
        " usage: that is decided by the account's own settings."
    )
    destinations: tuple[Destination, ...] = (("api.anthropic.com", 443), ("claude.ai", 443))
    # Never passed: --dangerously-skip-permissions, --allow-dangerously-skip-permissions,
    # --permission-mode bypassPermissions.
    PERMISSION_MODE: ClassVar[str] = "acceptEdits"
    NEVER_TOOLS: ClassVar[tuple[str, ...]] = ("WebFetch", "WebSearch")

    def __init__(self, settings: CodingSettings) -> None:
        super().__init__(settings.claude_code_path)
        self._tools = settings.claude_code_tools
        self._turns = settings.claude_code_max_turns
        self.keychain = settings.claude_code_keychain

    def state_paths(self) -> tuple[Path, ...]:
        home = Path.home()
        return (home / ".claude", home / ".claude.json")

    def frozen_paths(self) -> tuple[Path, ...]:
        names = "settings.json settings.local.json hooks plugins commands agents skills CLAUDE.md"
        # .claude.json names MCP server commands the owner's next session would start. If the CLI
        # turns out to need to write it, the run fails in the open rather than leaving that door.
        home = Path.home()
        return (home / ".claude.json", *(home / ".claude" / name for name in names.split()))

    def environment(self) -> dict[str, str]:
        return {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}

    def required_flags(self) -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
        flags = (
            "--print",
            "--output-format",
            "--permission-mode",
            "--allowedTools",
            "--disallowedTools",
            "--max-turns",
            "--setting-sources",
            "--strict-mcp-config",
            "--resume",
        )
        return ((("--help",), flags),)

    def command(self, binary: Path, request: AgentRequest) -> list[str]:
        # The documented form: claude -p "PROMPT" --output-format json --allowedTools "A,B".
        command = [
            str(binary),
            "--print",
            request.prompt,
            "--output-format",
            "json",
            "--permission-mode",
            self.PERMISSION_MODE,
            "--max-turns",
            str(self._turns),
            # User settings only: hooks and MCP servers named by files in the worktree, which the
            # agent itself could have written in an earlier cycle, are not loaded.
            "--setting-sources",
            "user",
            "--strict-mcp-config",
            "--allowedTools",
            ",".join(self._tools),
            "--disallowedTools",
            ",".join(self.NEVER_TOOLS),
        ]
        if request.session is not None:
            command += ["--resume", request.session]
        return command

    def interpret(self, receipt: ProcessReceipt) -> AgentReport:
        text = receipt.stdout.decode("utf-8", "replace")
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            errors = receipt.stderr.decode("utf-8", "replace")
            if receipt.exit_code == 0:
                return AgentReport("GARBAGE_OUTPUT", _claim(text))
            return AgentReport(failure_of(text + errors), _claim(text or errors))
        message = str(data.get("result", ""))
        failed = bool(data.get("is_error")) or receipt.exit_code != 0
        usage: dict[str, object] = {}
        if data.get("total_cost_usd") is not None:
            usage["provider_reported_cost_usd"] = str(data["total_cost_usd"])
        if isinstance(data.get("usage"), dict):
            usage["tokens"] = {
                str(key): value for key, value in data["usage"].items() if isinstance(value, int)
            }
        session = data.get("session_id")
        return AgentReport(
            failure_of(message) if failed else None,
            _claim(message),
            session if isinstance(session, str) and session else None,
            usage,
        )


class Codex(Agent):
    """Codex in non-interactive mode: ``codex exec --json --sandbox workspace-write PROMPT``."""

    name = "codex"
    label = "Codex CLI (OpenAI)"
    binary = "codex"
    billing = (
        "Uses the ChatGPT sign-in already stored for the codex CLI. SUAR passes no API key, so"
        " usage counts against that plan's allowance. SUAR cannot see whether the plan has"
        " credits or charges beyond it: that is decided by the account's own settings."
    )
    destinations: tuple[Destination, ...] = (("chatgpt.com", 443), ("auth.openai.com", 443))
    # Never passed: --dangerously-bypass-approvals-and-sandbox, --yolo,
    # --dangerously-bypass-hook-trust, --sandbox danger-full-access.
    SANDBOX: ClassVar[str] = "workspace-write"

    def __init__(self, settings: CodingSettings) -> None:
        super().__init__(settings.codex_path)

    def state_paths(self) -> tuple[Path, ...]:
        return (Path.home() / ".codex",)

    def frozen_paths(self) -> tuple[Path, ...]:
        names = "config.toml hooks hooks.json prompts rules skills AGENTS.md"
        return tuple(Path.home() / ".codex" / name for name in names.split())

    def required_flags(self) -> tuple[tuple[tuple[str, ...], tuple[str, ...]], ...]:
        return ((("exec", "--help"), ("--json", "--sandbox", "--cd", "--config")),)

    def command(self, binary: Path, request: AgentRequest) -> list[str]:
        # Every cycle is a new session with the whole request in the prompt, so nothing depends
        # on how a stored session would be resumed.
        return [
            str(binary),
            "exec",
            "--json",
            "--sandbox",
            self.SANDBOX,
            "--config",
            "sandbox_workspace_write.network_access=false",
            "--cd",
            str(request.tree),
            "--",
            request.prompt,
        ]

    def interpret(self, receipt: ProcessReceipt) -> AgentReport:
        message, session, failure = "", None, None
        usage: dict[str, object] = {}
        events = 0
        for line in receipt.stdout.decode("utf-8", "replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            events += 1
            kind = event.get("type")
            item = event.get("item")
            if kind == "thread.started" and isinstance(event.get("thread_id"), str):
                session = event["thread_id"]
            elif kind == "turn.completed" and isinstance(event.get("usage"), dict):
                usage["tokens"] = {
                    str(k): v for k, v in event["usage"].items() if isinstance(v, int)
                }
            elif kind in ("turn.failed", "error"):
                detail = event.get("error", event.get("message", ""))
                text = json.dumps(detail) if isinstance(detail, dict) else str(detail)
                message, failure = text, failure_of(text)
            elif kind == "item.completed" and isinstance(item, dict):
                if item.get("type") == "agent_message" and failure is None:
                    message = str(item.get("text", ""))
        errors = receipt.stderr.decode("utf-8", "replace")
        if events == 0:
            if receipt.exit_code == 0:
                return AgentReport(
                    "GARBAGE_OUTPUT", _claim(receipt.stdout.decode("utf-8", "replace"))
                )
            return AgentReport(failure_of(errors), _claim(errors))
        if failure is None and receipt.exit_code != 0:
            failure = failure_of(errors + message)
        return AgentReport(failure, _claim(message), session, usage)


class Agents:
    """The providers this installation knows, with their detection kept until the CLI changes."""

    def __init__(self, agents: dict[str, Agent], probe: Callable[[Agent], Probe]) -> None:
        self._agents = agents
        self._probe = probe
        self._seen: dict[str, tuple[object, Detection]] = {}

    def names(self) -> tuple[str, ...]:
        return tuple(self._agents)

    def get(self, name: str) -> Agent:
        agent = self._agents.get(name)
        if agent is None:
            raise ToolFailure(
                f"provider {name!r} is not configured (known: {', '.join(self._agents) or 'none'})",
                reason="MISSING_CAPABILITY",
            )
        return agent

    def detect(self, name: str) -> Detection:
        agent = self.get(name)
        binary = agent.locate()
        stamp: object = None
        if binary is not None:
            info = binary.stat()
            stamp = (str(binary), info.st_ino, info.st_size, info.st_mtime_ns)
        cached = self._seen.get(name)
        if cached is not None and cached[0] == stamp and name != MockAgent.name:
            return cached[1]
        detection = agent.detect(self._probe(agent))
        self._seen[name] = (stamp, detection)
        return detection


def default_agents(settings: CodingSettings) -> dict[str, Agent]:
    agents: dict[str, Agent] = {}
    if settings.mock_plan is not None:
        hosts = tuple((host, 443) for host in settings.mock_hosts)
        agents[MockAgent.name] = MockAgent(Path(settings.mock_plan), hosts)
    agents[ClaudeCode.name] = ClaudeCode(settings)
    agents[Codex.name] = Codex(settings)
    return agents
