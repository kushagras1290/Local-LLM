"""What a plan would really touch, in terms policy can enforce.

The adapters only emit safe plans, but nothing here trusts that: every step is judged from its
own argument list and declared writes, with the same command rules ``shell.exec`` uses. A plan
that reaches outside the project is explicit however it was built.
"""

from __future__ import annotations

import ipaddress
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from suar.deps.model import Plan, Step, Target
from suar.policy.commands import WRAPPERS, classify, is_sensitive, is_within
from suar.policy.scope import Effect, Scope
from suar.research.net import Egress

SHELL_PROFILES: Final = (
    ".zshrc",
    ".zshenv",
    ".zprofile",
    ".zlogin",
    ".zlogout",
    ".bashrc",
    ".bash_profile",
    ".bash_login",
    ".profile",
    ".cshrc",
    ".tcshrc",
    ".login",
    ".config/fish",
)
SYSTEM_PROFILES: Final = (
    "/etc/profile",
    "/etc/zshrc",
    "/etc/zshenv",
    "/etc/zprofile",
    "/etc/bashrc",
    "/etc/paths",
    "/etc/paths.d",
)
LOGIN_ITEMS: Final = ("Library/LaunchAgents",)
SYSTEM_LOGIN_ITEMS: Final = ("/Library/LaunchAgents", "/Library/LaunchDaemons")
DOWNLOADERS: Final = frozenset({"curl", "wget", "fetch", "aria2c"})
_PIPE_TO_SHELL = re.compile(r"\|\s*(sudo\s+)?(/\S*/)?(ba|z|da|k|fi|c|tc)?sh\b")
_FETCH_SUBSHELL = re.compile(r"(\$\(|`)\s*(/\S*/)?(curl|wget)\b")
_RANK: Final[dict[str, int]] = {"project": 0, "user": 1, "system": 2}


@dataclass(frozen=True, slots=True)
class Assessment:
    effect: Effect
    forbidden: tuple[str, ...]
    confirm: tuple[str, ...]
    needs_network: bool
    outside_roots: tuple[str, ...]
    # Where the plan really lands, judged from its writes rather than its label.
    target: Target


def _overlaps(path: Path, other: Path) -> bool:
    return path == other or other in path.parents or path in other.parents


def _command_problems(step: Step) -> list[str]:
    found: list[str] = []
    name = Path(step.argv[0]).name
    if not step.argv[0].startswith("/"):
        found.append("RELATIVE_EXECUTABLE")
    if name in WRAPPERS:
        # A shell or launcher can run anything its arguments spell out.
        found.append("SHELL_WRAPPER")
    if name in DOWNLOADERS:
        found.append("UNVERIFIED_DOWNLOAD")
    text = " ".join(step.argv)
    if _PIPE_TO_SHELL.search(text) or _FETCH_SUBSHELL.search(text):
        found.append("REMOTE_SCRIPT")
    return found


def _download_problems(step: Step, plan: Plan) -> list[str]:
    download = step.download
    if download is None:
        return []
    hosts = set(plan.hosts)
    for url in (download.url, download.sha256_url):
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.hostname not in hosts:
            return ["UNVERIFIED_DOWNLOAD"]
    writes = tuple(plan.writes)
    if not is_within(Path(download.destination).resolve(), writes):
        return ["UNVERIFIED_DOWNLOAD"]
    return []


def _is_private_host(host: str) -> bool:
    name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if name == "localhost" or name.endswith(".localhost") or host.count(":") == 1:
        return True
    try:
        return not ipaddress.ip_address(name.strip("[]")).is_global
    except ValueError:
        return False


def _network_problems(plan: Plan, scope: Scope) -> list[str]:
    found: list[str] = []
    if any(step.network for step in plan.steps) and not plan.hosts:
        found.append("UNDECLARED_NETWORK")
    egress = Egress(hosts=scope.network.hosts)
    for host in plan.hosts:
        if _is_private_host(host):
            if not scope.network.allow_private:
                found.append("PRIVATE_REGISTRY")
        elif not egress.allows_host(host):
            found.append("HOST_NOT_ALLOWED")
    return found


def _write_class(path: Path, roots: tuple[str, ...], owner: tuple[str, ...]) -> Target:
    if is_within(path, roots) or is_within(path, owner):
        return "project"
    home = Path.home().resolve()
    return "user" if home in path.parents else "system"


def _write_conditions(path: Path) -> list[str]:
    home = Path.home().resolve()
    found: list[str] = []
    profiles = [home / name for name in SHELL_PROFILES] + [Path(p) for p in SYSTEM_PROFILES]
    if any(_overlaps(path, item) for item in profiles):
        found.append("SHELL_PROFILE_CHANGE")
    items = [home / name for name in LOGIN_ITEMS] + [Path(p) for p in SYSTEM_LOGIN_ITEMS]
    if any(_overlaps(path, item) for item in items):
        found.append("LOGIN_ITEM_CHANGE")
    if is_sensitive(path):
        found.append("SENSITIVE_PATH")
    return found


def assess(plan: Plan, scope: Scope, owner_paths: tuple[str, ...] = ()) -> Assessment:
    """``owner_paths`` are directories the owner configured (a shared cache, a wheel folder)."""
    roots = scope.roots
    forbidden: list[str] = []
    confirm: list[str] = list(plan.confirm)
    outside: list[str] = []
    project = Path(plan.project)
    if not is_within(project, roots):
        outside.append(plan.project)
    for step in plan.steps:
        forbidden += _download_problems(step, plan)
        if not step.argv:
            continue
        forbidden += _command_problems(step)
        facts = classify(list(step.argv), Path(step.argv[0]), project, roots, trusted=True)
        forbidden += facts.forbidden
        # The core asks before any dependency change made through shell.exec. Here the scope's
        # deps.install grant is that consent for project installs; everything else still asks.
        confirm += [item for item in facts.confirm if item != "DEPENDENCY_CHANGE"]
        outside += [item for item in facts.outside_roots if not is_within(Path(item), owner_paths)]
    target: Target = plan.target
    for raw in plan.writes:
        path = Path(raw).resolve()
        confirm += _write_conditions(path)
        landed = _write_class(path, roots, owner_paths)
        if landed != "project":
            outside.append(str(path))
        if _RANK[landed] > _RANK[target]:
            target = landed
    if target == "user":
        confirm.append("GLOBAL_INSTALL")
    elif target == "system":
        confirm.append("SYSTEM_CHANGE")
    forbidden += _network_problems(plan, scope)
    effect: Effect
    if target != "project":
        effect = "UNKNOWN"
    elif plan.action == "reuse" and not plan.writes:
        effect = "READ"
    else:
        effect = "REVERSIBLE"
    return Assessment(
        effect=effect,
        forbidden=tuple(dict.fromkeys(forbidden)),
        confirm=tuple(dict.fromkeys(confirm)),
        needs_network=bool(plan.hosts) and any(step.network for step in plan.steps),
        outside_roots=tuple(dict.fromkeys(outside)),
        target=target,
    )


def command_lines(plan: Plan) -> list[str]:
    """One readable line per step, for the owner's approval dialog."""
    lines: list[str] = []
    for step in plan.steps:
        if step.download is not None:
            lines.append(
                f"[{step.phase}] download {step.download.url} -> {step.download.destination}"
                f" (checked against {step.download.sha256_url})"
            )
        else:
            lines.append(f"[{step.phase}] {shlex.join(step.argv)}")
    return lines


def preview(plan: Plan, assessment: Assessment) -> dict[str, object]:
    return {
        "summary": {
            "install": f"Install dependencies with {plan.ecosystem}",
            "reuse": f"Re-check dependencies already installed with {plan.ecosystem}",
            "blocked": f"Blocked {plan.ecosystem} plan",
        }[plan.action],
        "plan_id": plan.plan_id,
        "project": plan.project,
        "packages": [
            f"{item.name} {item.constraint}".strip() + (f" ({item.reason})" if item.reason else "")
            for item in plan.required
        ],
        "commands": "\n".join(command_lines(plan)),
        "changes": list(plan.writes),
        "where": assessment.target,
        "global_changes": assessment.target != "project",
        "outside_roots": list(assessment.outside_roots),
        "network": assessment.needs_network,
        "hosts": list(plan.hosts),
        "registry": plan.registry,
        "lockfile": plan.lockfile or "none",
        "build_scripts": plan.build_scripts,
        "effect": assessment.effect,
        "reversible": assessment.effect in ("READ", "REVERSIBLE"),
        "rollback": plan.rollback,
        "cost_minor": 0,
    }
