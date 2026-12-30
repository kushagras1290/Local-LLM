"""macOS Seatbelt profiles applied to every process SUAR starts for a task.

Two postures:

* ``confined`` - the action ran without asking. Writes are limited to the scope roots (none for
  read-only actions), credential stores are unreadable, network is off unless the scope and the
  action both call for it.
* ``approved`` - the owner approved this exact command. It gets normal user authority, except that
  SUAR's own state, control socket and code stay out of reach, so no child can approve its own
  actions or edit policy. It cannot start anything outside the sandbox, unless the command is
  itself a launcher the owner approved (``launch``).

Seatbelt is a real kernel-enforced layer, but the tool is undocumented and this is not a claim of
hermetic isolation. Paths are passed as parameters, never interpolated into the profile text.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from pathlib import Path

from suar.policy.commands import LAUNCHERS, PACKAGE_FOLDERS, SENSITIVE_HOME, SENSITIVE_NAMES

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
PACKAGE_ROOT = Path(__file__).resolve().parents[1]
# The virtual environment SUAR runs from: a child that could write there could replace SUAR's code.
RUNTIME_ROOTS = (Path(sys.prefix).resolve(),) if sys.prefix != sys.base_prefix else ()
TOOL_CACHES = (
    ".cargo/registry",
    ".cargo/git",
    ".cache/uv",
    ".npm/_cacache",
    "Library/Caches/go-build",
    "Library/Caches/uv",
    "Library/Caches/pip",
)
CARGO_LOCKS = (".cargo/.package-cache", ".cargo/.package-cache-mutate", ".cargo/.global-cache")
# Matches .git itself too, so it cannot be renamed away, edited and put back.
GIT_DEFERRED_CODE = (
    r'#"/\.[Gg][Ii][Tt]($|/(([Mm]odules|[Ww]orktrees)/.*/)?'
    r'([Hh][Oo][Oo][Kk][Ss](/|$)|[Cc][Oo][Nn][Ff][Ii][Gg](\.lock|\.worktree)?$))"'
)
# Seatbelt has no case-insensitive flag, so each letter is spelled both ways.
SECRET_FILES = re.sub("[a-z]", lambda m: f"[{m[0].upper()}{m[0]}]", SENSITIVE_NAMES)
PUBLIC_FOLDERS = "|".join(PACKAGE_FOLDERS)
# Where the owner's own files live. A plan with ``readable`` hides all of it but what it lists.
OWNER_DATA = ("/Users", "/Volumes", "/private/tmp", "/private/var/folders", "/private/var/tmp")
# A submodule's or worktree's git directory, swapped whole, brings hooks the regex above never sees.
GIT_NESTED = r'#"/\.[Gg][Ii][Tt]/([Mm]odules|[Ww]orktrees)/'


@dataclass(frozen=True, slots=True)
class SandboxPlan:
    state_root: Path
    socket: Path
    scratch: Path
    confined: bool
    writable_roots: tuple[str, ...] = ()
    network: bool = False
    loopback: bool = False
    # Shared package caches feed other projects' builds, so only work the owner approved (an
    # install) may write them.
    tool_caches: bool = False
    # Folders whose secret files stay closed: a command that reads without asking is given these.
    hidden_secrets: tuple[str, ...] = ()
    # When set, the owner's files cannot be read except the listed paths. Confined posture only.
    readable: tuple[str, ...] | None = None
    # The owner approved this exact launcher command. Ignored when confined.
    launch: bool = False


def wrap(plan: SandboxPlan, argv: list[str]) -> list[str]:
    parameters: dict[str, str] = {}
    lines = ["(version 1)", "(allow default)"]

    def param(value: Path | str) -> str:
        name = f"P{len(parameters)}"
        parameters[name] = str(value)
        return f'(param "{name}")'

    home = Path.home()
    if plan.confined or not plan.launch:
        # Each of these starts something outside this sandbox, in either posture.
        lines += ["(deny appleevent-send)", "(deny lsopen)"]
        lines += [f"(deny process-exec (literal {param(item)}))" for item in LAUNCHERS]
    if plan.confined:
        # A signal reaches any process of the owner, including the supervisor.
        lines += ["(deny signal)", "(allow signal (target same-sandbox))"]
        lines.append("(deny file-write*)")
        lines.append(
            '(allow file-write* (literal "/dev/null") (literal "/dev/zero")'
            ' (literal "/dev/tty") (literal "/dev/dtracehelper"))'
        )
        if plan.writable_roots:
            lines += [f"(allow file-write* (subpath {param(r)}))" for r in plan.writable_roots]
            if plan.tool_caches:
                lines += [f"(allow file-write* (subpath {param(home / c)}))" for c in TOOL_CACHES]
                lines += [f"(allow file-write* (literal {param(home / c)}))" for c in CARGO_LOCKS]
            # The owner's next git command would run these outside the sandbox.
            lines.append(f"(deny file-write* (regex {GIT_DEFERRED_CODE}))")
            inside = f'(require-all (vnode-type DIRECTORY) (regex {GIT_NESTED}"))'
            lines.append(f"(deny file-write-unlink {inside})")
            lines.append(f'(deny file-write-create (regex {GIT_NESTED}[^/]+$"))')
        if plan.readable is not None:
            # Same operation name on both sides: Seatbelt lets a later rule win only then.
            hidden = dict.fromkeys((*OWNER_DATA, str(home)))
            lines += [f"(deny file-read* (subpath {param(item)}))" for item in hidden]
            lines += [f"(allow file-read* (subpath {param(item)}))" for item in plan.readable]
        lines += [
            f"(deny file-read* file-write* (subpath {param(home / item)}))"
            for item in SENSITIVE_HOME
        ]
        lines += [
            f"(deny file-read-data (require-all (subpath {param(root)})"
            f' (regex #"/{SECRET_FILES}$") (require-not (regex #"/({PUBLIC_FOLDERS})/"))))'
            for root in plan.hidden_secrets
        ]
    if not plan.network:
        lines.append("(deny network*)")
        if plan.loopback:
            lines.append('(allow network* (local ip "localhost:*"))')
            lines.append('(allow network-outbound (remote ip "localhost:*"))')
    lines += [
        f"(deny file-read* file-write* (subpath {param(plan.state_root)}))",
        f"(deny network-outbound (literal {param(plan.socket)}))",
        *(f"(deny file-write* (subpath {param(r)}))" for r in (PACKAGE_ROOT, *RUNTIME_ROOTS)),
        f"(allow file-read* file-write* (subpath {param(plan.scratch)}))",
    ]
    command = [SANDBOX_EXEC]
    for name, value in parameters.items():
        command += ["-D", f"{name}={value}"]
    return [*command, "-p", "\n".join(lines), *argv]
