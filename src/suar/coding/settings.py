"""``[features.coding]``: every limit of a delegation, validated when the supervisor starts."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

AbsolutePath = Annotated[str, Field(pattern=r"^/[^\x00]*$", max_length=4096)]
Host = Annotated[str, Field(pattern=r"^[a-z0-9]([a-z0-9.\-]{0,251}[a-z0-9])?$")]
Glob = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\\]+$")]

ToolRule = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_()* :./\-]{0,99}$")]

DEFAULT_CLAUDE_TOOLS = ("Read", "Edit", "Write", "Glob", "Grep")


class CodingSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # One call to the external agent, and one run of one check.
    agent_timeout_seconds: Annotated[int, Field(ge=1, le=14_400)] = 1800
    test_timeout_seconds: Annotated[int, Field(ge=1, le=7200)] = 900
    # Upper bound for one delegation, whatever the request or the task's budget says.
    max_repair_cycles: Annotated[int, Field(ge=0, le=10)] = 3
    # A regression is run again this many times before it is believed (0: never).
    flaky_reruns: Annotated[int, Field(ge=0, le=3)] = 1
    # Finished worktrees are removed after this long; the patch stays in the artifact store.
    retain_days: Annotated[int, Field(ge=0, le=365)] = 14
    # Added to the built-in protected patterns. Never replaces them.
    protect: tuple[Glob, ...] = ()
    # Toolchains outside the usual places that the agent and the tests may read.
    read_paths: tuple[AbsolutePath, ...] = ()
    max_files: Annotated[int, Field(ge=1, le=200_000)] = 20_000
    max_repository_bytes: Annotated[int, Field(ge=1, le=4 * 1024**3)] = 512 * 1024**2
    # Where to look when a CLI is not on the trusted PATH.
    claude_code_path: AbsolutePath | None = None
    codex_path: AbsolutePath | None = None
    claude_code_tools: tuple[ToolRule, ...] = DEFAULT_CLAUDE_TOOLS
    claude_code_max_turns: Annotated[int, Field(ge=1, le=500)] = 60
    # Claude Code keeps its login in the macOS Keychain. Off: the sandbox hides every keychain
    # and the CLI must find ~/.claude/.credentials.json. On: the login keychain files become
    # readable to the agent process, which can then ask for other items too.
    claude_code_keychain: bool = False
    # A scripted stand-in for a provider: the plan file it follows. Unset: no "mock" provider.
    mock_plan: AbsolutePath | None = None
    mock_hosts: tuple[Host, ...] = ()
