"""Confinement for the external agent and for the tests SUAR runs on its work.

Built on ``suar.adapters.sandbox.wrap`` (the confined posture stays exactly as the core defines
it) with stricter rules appended. The core posture limits writes; a delegation also has to limit
reads, because whatever the agent can read can leave the machine, and whatever a test prints is
sent back to the agent as failure evidence. Both therefore see the same, narrow view:

* data under ``/Users``, ``/Volumes``, the scope's roots and the temporary directories is
  unreadable, except the worktree, the toolchains listed here and the provider's own state;
* writes go to the worktree and a scratch directory only, never to git metadata;
* the only network destination is SUAR's own filtering proxy, when there is one.

Seatbelt resolves a conflict in favour of the later rule only between rules for the same
operation, so every allowance below names the operation its denial named.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path

from suar.adapters.sandbox import GIT_DEFERRED_CODE, SANDBOX_EXEC, TOOL_CACHES, SandboxPlan, wrap
from suar.errors import ToolFailure
from suar.paths import AppPaths
from suar.policy.commands import SENSITIVE_HOME

# Compilers, interpreters and package caches under the home directory. Read-only.
TOOLCHAINS = (
    *TOOL_CACHES,
    ".cargo/bin",
    ".rustup/toolchains",
    ".local/bin",
    ".nvm/versions",
    ".pyenv/versions",
    ".local/share/uv/python",
)
PERSONAL = ("/Users", "/Volumes")
# Shared by every program of every user; what others leave there is none of the agent's business.
SHARED_TEMPORARY = ("/private/tmp", "/private/var/tmp")
KEYCHAINS = "Library/Keychains"
SECURITY_TOOL = "/usr/bin/security"
READ = "file-read* file-read-data"


@dataclass(frozen=True, slots=True)
class Confinement:
    paths: AppPaths
    # Temporary files. Readable and writable.
    scratch: Path
    # The worktree. Writable, except anything named .git.
    writable: tuple[Path, ...] = ()
    readable: tuple[Path, ...] = ()
    # The owner's working areas. Unreadable, except what ``readable`` names inside them.
    private: tuple[str, ...] = ()
    # The provider's own configuration and session store.
    state: tuple[Path, ...] = ()
    # Parts of ``state`` that stay read only.
    frozen: tuple[Path, ...] = ()
    proxy_port: int | None = None
    keychain: bool = False
    # Off only for a throwaway copy that SUAR's own git never reads.
    protect_git: bool = True


def control_socket(paths: AppPaths) -> Path:
    return paths.socket.parent.resolve() / paths.socket.name


def plan(paths: AppPaths, scratch: Path, *, writable_roots: tuple[str, ...] = ()) -> SandboxPlan:
    """The core's confined posture, with no network."""
    return SandboxPlan(
        state_root=paths.root.resolve(),
        socket=control_socket(paths),
        scratch=scratch,
        confined=True,
        writable_roots=writable_roots,
        network=False,
    )


def user_temporary_directory() -> Path | None:
    try:
        value = os.confstr("CS_DARWIN_USER_TEMP_DIR")
    except ValueError, OSError:
        return None
    return Path(value).resolve() if value else None


def toolchain_of(executable: Path, private: tuple[str, ...] = ()) -> tuple[Path, ...]:
    """What an interpreter needs beside itself: its prefix, as named and as it really is.

    ``.venv/bin/python`` needs ``.venv`` and, behind the link, the installation it points to.
    A prefix that is, or contains, the home directory or one of the owner's working areas is
    never opened: such a program gets its own directory, or only itself.
    """
    guarded = [Path.home().resolve(), *(Path(item) for item in private)]

    def too_wide(candidate: Path) -> bool:
        return len(candidate.parts) < 3 or any(
            candidate == item or candidate in item.parents for item in guarded
        )

    found: list[Path] = []
    for binary in (Path(os.path.abspath(executable)), executable.resolve()):
        for candidate in (
            binary.parent.parent.resolve(),
            binary.parent.resolve(),
            binary.resolve(),
        ):
            if not too_wide(candidate):
                found.append(candidate)
                break
    return tuple(dict.fromkeys(found))


def interpreter() -> tuple[Path, tuple[Path, ...]]:
    """This Python, for SUAR's own helper scripts, and what it needs to start with ``-I -S``."""
    return Path(sys.executable).resolve(), (Path(sys.base_prefix).resolve(),)


def _extend(command: list[str], rules: list[str], parameters: dict[str, str]) -> list[str]:
    """Append rules to the profile ``wrap`` produced: sandbox-exec (-D k=v)* -p PROFILE argv."""
    index = 1
    while index < len(command) and command[index] == "-D":
        index += 2
    if command[0] != SANDBOX_EXEC or index + 1 >= len(command) or command[index] != "-p":
        raise ToolFailure("the sandbox command has an unexpected shape", reason="SANDBOX_ERROR")
    defines = [item for name, value in parameters.items() for item in ("-D", f"{name}={value}")]
    profile = "\n".join([command[index + 1], *rules])
    return [*command[:index], *defines, "-p", profile, *command[index + 2 :]]


def ancestry(paths: AppPaths, inside: tuple[Path, ...]) -> tuple[list[str], dict[str, str]]:
    """Let a confined program see that the directories above its own exist, and nothing more.

    The core hides the whole state directory, and a run's directory lies inside it. git (and any
    tool that creates leading directories) calls stat on each parent first and takes a refusal
    for "missing", then fails trying to create it. Metadata of exactly those directories is
    allowed: not their listings, not their other contents.
    """
    root = paths.root.resolve()
    above: dict[str, None] = {}
    for item in inside:
        for parent in item.parents:
            if parent == root or root in parent.parents:
                above[str(parent)] = None
    if not above:
        return [], {}
    parameters = {f"A{index}": value for index, value in enumerate(above)}
    literals = " ".join(f'(literal (param "{name}"))' for name in parameters)
    return [f"(allow file-read-metadata {literals})"], parameters


def sandboxed(
    paths: AppPaths, scratch: Path, writable_roots: tuple[str, ...], argv: list[str]
) -> list[str]:
    """The core's confined posture with no network, for SUAR's own helper programs."""
    rules, parameters = ancestry(paths, (scratch,))
    command = wrap(plan(paths, scratch, writable_roots=writable_roots), argv)
    return _extend(command, rules, parameters) if rules else command


def confine(spec: Confinement, argv: list[str]) -> list[str]:
    parameters: dict[str, str] = {}

    def param(value: Path | str) -> str:
        name = f"C{len(parameters)}"
        parameters[name] = str(value)
        return f'(param "{name}")'

    def subpaths(items: tuple[Path, ...] | list[Path]) -> str:
        return " ".join(f"(subpath {param(item)})" for item in items)

    home = Path.home().resolve()
    hidden = [Path(item) for item in (*PERSONAL, *SHARED_TEMPORARY, *spec.private)]
    if (temporary := user_temporary_directory()) is not None:
        hidden.append(temporary)
    readable = [
        *(home / item for item in TOOLCHAINS),
        *spec.readable,
        *spec.writable,
        spec.scratch,
    ]
    rules = [
        f"(deny file-read-data {subpaths(hidden)})",
        f"(allow {READ} {subpaths(readable)})",
    ]
    if spec.writable:
        rules.append(f"(allow file-write* {subpaths(spec.writable)})")
    # An allowance above may have reopened a credential store that happens to lie inside it.
    rules.append(f"(deny {READ} file-write* {subpaths([home / item for item in SENSITIVE_HOME])})")
    if spec.state:
        rules.append(f"(allow {READ} file-write* {subpaths(spec.state)})")
    if spec.frozen:
        # As named and behind any link, after the allowance it narrows.
        kept = list(dict.fromkeys(p for item in spec.frozen for p in (item, item.resolve())))
        rules.append(f"(deny file-write* {subpaths(kept)})")
    if spec.keychain:
        rules.append(f"(allow {READ} (subpath {param(home / KEYCHAINS)}))")
    else:
        rules.append(f"(deny process-exec (literal {param(SECURITY_TOOL)}))")
    if spec.protect_git:
        # Last, so that no allowance above reaches git metadata: SUAR's own git reads it later.
        rules.append(f"(deny file-write* (regex {GIT_DEFERRED_CODE}))")
    if spec.proxy_port is not None:
        rules.append(f'(allow network-outbound (remote ip "localhost:{spec.proxy_port}"))')
    above, names = ancestry(spec.paths, (spec.scratch, *spec.writable, *spec.readable))
    return _extend(
        wrap(plan(spec.paths, spec.scratch), argv), [*rules, *above], {**parameters, **names}
    )
