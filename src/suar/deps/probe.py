"""What is already on this Mac (B30 ``inspect``): toolchains, manifests and lockfiles.

Nothing here runs a program or changes a file, so a plan can be derived again at any moment and
compared with the one the owner saw. Version strings come from ``runner.probe_versions``.
"""

from __future__ import annotations

import hashlib
import os
import platform
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from suar.adapters.shell import trusted_directories
from suar.deps.model import STATE_DIRECTORY, DepsFailure, Ecosystem

MAX_MANIFEST_BYTES: Final = 16 * 1024 * 1024
# Fixed arguments only: a probe never passes anything the project or the model chose.
VERSION_PROBES: Final[dict[str, tuple[str, ...]]] = {
    "uv": ("--version",),
    "python3": ("--version",),
    "cargo": ("--version",),
    "rustc": ("--version",),
    "node": ("--version",),
    "npm": ("--version",),
    "pnpm": ("--version",),
    "swift": ("--version",),
    "brew": ("--version",),
    "git": ("--version",),
}
MANIFESTS: Final[dict[str, Ecosystem]] = {
    "Cargo.toml": "cargo",
    "pyproject.toml": "uv",
    "requirements.txt": "pip",
    "pnpm-lock.yaml": "pnpm",
    "package.json": "npm",
    "Package.swift": "swiftpm",
}
LOCKFILES: Final = (
    "uv.lock",
    "pylock.toml",
    "Cargo.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "Package.resolved",
)
# Project files that can redirect a package manager to another registry or program.
TOOL_CONFIG: Final = (
    ".cargo/config.toml",
    ".cargo/config",
    ".npmrc",
    ".pnpmfile.cjs",
    ".pnpmfile.mjs",
    "uv.toml",
    "pip.conf",
    "rust-toolchain.toml",
    "rust-toolchain",
    ".swiftpm/configuration/mirrors.json",
)
RUST_TOOLCHAIN: Final = "toolchains/rust"
# The only programs ever taken from inside a project, and only from SUAR's own Rust install.
RUST_TOOLS: Final = frozenset({"cargo", "rustc"})
_PYTHON_NAME = re.compile(r"python3\.(\d{1,2})")


@dataclass(frozen=True, slots=True)
class Toolchains:
    """Where each tool was found. A missing tool is simply absent from ``found``."""

    found: dict[str, Path]
    searched: tuple[str, ...]

    def get(self, name: str) -> Path | None:
        return self.found.get(name)

    def missing(self) -> list[str]:
        return sorted(set(VERSION_PROBES) - set(self.found))


def rust_root(project: Path) -> Path:
    """Home of a project-local Rust toolchain: RUSTUP_HOME and CARGO_HOME both live inside."""
    return project / STATE_DIRECTORY / RUST_TOOLCHAIN


def discover(
    project: Path, configured: tuple[str, ...] | None, *, own_rust: bool = False
) -> Toolchains:
    """A project is not trusted to say which programs SUAR runs, so the search stays outside it.

    ``own_rust``: SUAR itself installed Rust inside this project, so cargo and rustc come from it.
    """
    base = configured if configured is not None else trusted_directories()
    local = str(rust_root(project) / "cargo/bin")
    found: dict[str, Path] = {}
    for name in VERSION_PROBES:
        directories = (local, *base) if own_rust and name in RUST_TOOLS else base
        located = shutil.which(name, path=os.pathsep.join(directories))
        if located is not None:
            found[name] = Path(located)
    return Toolchains(found, tuple(base))


def newest_python(toolchains: Toolchains, wanted: str | None = None) -> Path | None:
    """The highest ``python3.N`` by name in the searched folders, or the one asked for.

    Apple's /usr/bin/python3 is old; pip's lockfile support needs a current interpreter.
    Chosen by file name so that planning never has to run anything.
    """
    best: tuple[int, Path] | None = None
    for directory in toolchains.searched:
        folder = Path(directory)
        if not folder.is_dir():
            continue
        for item in folder.iterdir():
            match = _PYTHON_NAME.fullmatch(item.name)
            if match is None or not os.access(item, os.X_OK):
                continue
            if wanted is not None and item.name == f"python{wanted}":
                return item
            minor = int(match.group(1))
            if best is None or minor > best[0]:
                best = (minor, item)
    if wanted is not None:
        return None
    return best[1] if best else toolchains.get("python3")


def executable_identity(path: Path) -> dict[str, object]:
    """Pins the program a plan would run without running it."""
    info = path.resolve().stat()
    return {
        "path": str(path),
        "target": str(path.resolve()),
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
    }


def read_regular(path: Path) -> bytes | None:
    """A manifest's bytes, or None when absent. Links are refused: SUAR restores these files."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise DepsFailure(f"{path.name} is not a regular file", reason="UNSAFE_MANIFEST")
    if info.st_size > MAX_MANIFEST_BYTES:
        raise DepsFailure(f"{path.name} is too large to review", reason="TOO_LARGE")
    return path.read_bytes()


def file_sha256(path: Path) -> str | None:
    data = read_regular(path)
    return None if data is None else hashlib.sha256(data).hexdigest()


def resolve_project(raw: str) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        raise DepsFailure("project must be an absolute path")
    resolved = path.resolve()
    if not resolved.is_dir():
        raise DepsFailure("project is not a directory")
    return resolved


def detect_ecosystem(project: Path) -> Ecosystem:
    present = [eco for name, eco in MANIFESTS.items() if (project / name).is_file()]
    if "pnpm" in present and "npm" in present:
        present.remove("npm")
    if "uv" in present and "pip" in present:
        present.remove("pip")
    if len(present) == 1:
        return present[0]
    if not present:
        raise DepsFailure(
            "the project has no manifest; name the ecosystem", reason="ECOSYSTEM_UNKNOWN"
        )
    raise DepsFailure(
        f"the project has several manifests ({', '.join(present)}); name the ecosystem",
        reason="ECOSYSTEM_AMBIGUOUS",
    )


def inspect_project(project: Path, toolchains: Toolchains) -> dict[str, object]:
    """EnvironmentFacts: what the project declares and what the machine offers."""
    files = {
        name: file_sha256(project / name)
        for name in (*MANIFESTS, *LOCKFILES)
        if (project / name).exists()
    }
    return {
        "project": str(project),
        "architecture": platform.machine(),
        "macos": platform.mac_ver()[0],
        "ecosystems": sorted({eco for name, eco in MANIFESTS.items() if name in files}),
        "manifests": {name: files[name] for name in MANIFESTS if name in files},
        "lockfiles": {name: files[name] for name in LOCKFILES if name in files},
        "tool_config": [name for name in TOOL_CONFIG if (project / name).exists()],
        "toolchains": {name: str(path) for name, path in sorted(toolchains.found.items())},
        "missing": toolchains.missing(),
        "searched": list(toolchains.searched),
    }
