"""Dependency plans as data (C07).

A plan is everything an install would do, written down before anything runs: the exact argument
lists, where each one writes, which hosts it may reach, the lockfile it produces and the checks
that prove the result. Its hash is its identity, so an approval covers one exact plan.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from suar.canonical import canonical_hash
from suar.errors import ToolFailure
from suar.tools.base import Arguments

Ecosystem = Literal["uv", "pip", "cargo", "npm", "pnpm", "swiftpm", "brew", "rustup"]
Target = Literal["project", "user", "system"]
Phase = Literal["resolve", "install", "verify"]
ECOSYSTEMS: Final[tuple[Ecosystem, ...]] = (
    "uv",
    "pip",
    "cargo",
    "npm",
    "pnpm",
    "swiftpm",
    "brew",
    "rustup",
)
# Everything a project-local plan creates beyond the ecosystem's own files lives here.
STATE_DIRECTORY: Final = ".suar-deps"
PLAN_ID_PREFIX: Final = "dep-"
PLAN_ID_HEX: Final = 16
SCRATCH: Final = "{scratch}"

NAME_PATTERN: Final = r"^(@[a-z0-9][a-z0-9._\-]*/)?[A-Za-z0-9]([A-Za-z0-9._\-]{0,98}[A-Za-z0-9])?$"
URL_NAME_PATTERN: Final = r"^https://[A-Za-z0-9.\-]+(/[A-Za-z0-9._\-]+){1,6}$"
# Version constraints in any ecosystem's syntax, but nothing a command line could read as a flag,
# a path or a second argument.
CONSTRAINT_PATTERN: Final = r"^[A-Za-z0-9<>=!~^*.,+\- ]{0,80}$"
MODULE_PATTERN: Final = r"^[A-Za-z_@][A-Za-z0-9_.\-/]{0,99}$"
FEATURE_PATTERN: Final = r"^[A-Za-z0-9_][A-Za-z0-9_+.\-/]{0,63}$"


class DepsFailure(ToolFailure):
    """A dependency request that cannot be planned or run. Nothing was changed."""


class Requirement(BaseModel):
    """One package and why it is needed. A constraint is not a pin: the lockfile is."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    name: Annotated[str, Field(min_length=1, max_length=200)]
    constraint: Annotated[str, Field(pattern=CONSTRAINT_PATTERN)] = ""
    reason: Annotated[str, Field(max_length=200)] = ""
    features: Annotated[
        tuple[Annotated[str, Field(pattern=FEATURE_PATTERN)], ...], Field(max_length=16)
    ] = ()


class Need(Arguments):
    """What the task needs. The adapters, not the caller, turn it into commands."""

    project: Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^/[^\x00]*$")]
    ecosystem: Ecosystem | None = None
    packages: Annotated[tuple[Requirement, ...], Field(max_length=32)] = ()
    target: Target = "project"
    registry: Annotated[str | None, Field(max_length=2048, pattern=r"^[^\x00-\x20]+$")] = None
    # Python and Node: modules to import. Cargo and SwiftPM: check, build or test.
    verify: Annotated[
        tuple[Annotated[str, Field(pattern=MODULE_PATTERN)], ...], Field(max_length=16)
    ] = ()
    # Lets package build scripts run (still confined). Off: only prebuilt artifacts install.
    allow_builds: bool = False
    toolchain: Annotated[str | None, Field(pattern=r"^[A-Za-z0-9.\-]{1,40}$")] = None


@dataclass(frozen=True, slots=True)
class Download:
    """A file SUAR fetches itself and checks against the publisher's digest before use."""

    url: str
    sha256_url: str
    destination: str
    max_bytes: int
    executable: bool = True

    def as_dict(self) -> dict[str, object]:
        return {
            "url": self.url,
            "sha256_url": self.sha256_url,
            "destination": self.destination,
            "max_bytes": self.max_bytes,
            "executable": self.executable,
        }


@dataclass(frozen=True, slots=True)
class Step:
    id: str
    phase: Phase
    summary: str
    argv: tuple[str, ...] = ()
    download: Download | None = None
    network: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "phase": self.phase,
            "summary": self.summary,
            "argv": list(self.argv),
            "download": self.download.as_dict() if self.download else None,
            "network": self.network,
        }


@dataclass(frozen=True, slots=True)
class Plan:
    ecosystem: Ecosystem
    target: Target
    project: str
    required: tuple[Requirement, ...]
    steps: tuple[Step, ...] = ()
    # Variables for every step. ``{scratch}`` stands for the action's private directory.
    environment: tuple[tuple[str, str], ...] = ()
    # Every location a step may change, each absolute.
    writes: tuple[str, ...] = ()
    manifests: tuple[str, ...] = ()
    lockfile: str | None = None
    registry: str = ""
    hosts: tuple[str, ...] = ()
    # Lockfile source strings a newly resolved package may carry. A trailing * is a prefix.
    trusted_sources: tuple[str, ...] = ()
    # Proof that the result exists, checked before a recorded capability is reused.
    markers: tuple[str, ...] = ()
    # "unconfined": package code runs with the owner's full rights.
    build_scripts: Literal["blocked", "confined", "unconfined"] = "blocked"
    rollback: str = ""
    # Reasons this plan cannot run at all, each with what the owner can do about it.
    blockers: tuple[str, ...] = ()
    # Owner decisions the plan itself calls for, beyond what its target implies.
    confirm: tuple[str, ...] = ()
    reuse_of: str | None = None
    # File and executable states the plan was derived from.
    preconditions: dict[str, object] = field(default_factory=dict)

    @property
    def action(self) -> Literal["install", "reuse", "blocked"]:
        if self.blockers:
            return "blocked"
        return "reuse" if self.reuse_of else "install"

    @property
    def global_changes(self) -> bool:
        return self.target != "project"

    def body(self) -> dict[str, object]:
        return {
            "ecosystem": self.ecosystem,
            "target": self.target,
            "project": self.project,
            "required": [item.model_dump(mode="json") for item in self.required],
            "action": self.action,
            "steps": [step.as_dict() for step in self.steps],
            "environment": {name: value for name, value in self.environment},
            "writes": list(self.writes),
            "manifests": list(self.manifests),
            "lockfile": self.lockfile,
            "registry": self.registry,
            "hosts": list(self.hosts),
            "trusted_sources": list(self.trusted_sources),
            "markers": list(self.markers),
            "global_changes": self.global_changes,
            "build_scripts": self.build_scripts,
            "cost_limit_minor": 0,
            "verification": [list(s.argv) for s in self.steps if s.phase == "verify"],
            "rollback": self.rollback,
            "blockers": list(self.blockers),
            "confirm": list(self.confirm),
            "reuse_of": self.reuse_of,
            "preconditions": self.preconditions,
        }

    @property
    def sha256(self) -> str:
        return canonical_hash(self.body())

    @property
    def plan_id(self) -> str:
        return PLAN_ID_PREFIX + self.sha256[:PLAN_ID_HEX]

    def as_dict(self) -> dict[str, object]:
        return {"plan_id": self.plan_id, "plan_sha256": self.sha256, **self.body()}


@dataclass(frozen=True, slots=True)
class Package:
    """One resolved package as its lockfile records it."""

    name: str
    version: str
    source: str
    checksum: str = ""

    def as_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "version": self.version,
            "source": self.source,
            "checksum": self.checksum,
        }


def state_directory(project: Path) -> Path:
    return project / STATE_DIRECTORY
