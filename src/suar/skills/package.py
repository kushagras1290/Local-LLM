"""A skill's files as one hashed unit: reading a directory, checking it, copying it out, diffing."""

from __future__ import annotations

import difflib
import hashlib
import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from suar.canonical import canonical_hash
from suar.redaction import contains_secret
from suar.skills.manifest import (
    COMPONENT,
    MANIFEST_NAME,
    MAX_DEPTH,
    Manifest,
    SkillRejected,
    parse_manifest,
)

PACKAGE_FORMAT: Final = 1
MAX_DIFF_CHARS: Final = 100_000
DIFF_CONTEXT_LINES: Final = 3


@dataclass(frozen=True, slots=True)
class Limits:
    max_files: int
    max_file_bytes: int
    max_package_bytes: int


@dataclass(frozen=True, slots=True)
class Package:
    manifest: Manifest
    # Every file, manifest.json included, by its path inside the package.
    files: Mapping[str, bytes]
    hash: str

    @property
    def size(self) -> int:
        return sum(len(data) for data in self.files.values())


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def package_hash(files: Mapping[str, bytes]) -> str:
    """One digest over every path and every byte. This is what the owner approves."""
    digests = {path: sha256(data) for path, data in files.items()}
    return canonical_hash({"format": PACKAGE_FORMAT, "files": digests})


def _open_folder(name: str | Path, parent: int | None, shown: str) -> int:
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except OSError as error:
        raise SkillRejected(f"{shown}: cannot be opened ({error.strerror})") from error


def _read_regular(name: str, folder: int, shown: str, limit: int) -> bytes:
    """Read one file without following a link, and only if it is an ordinary, unshared file."""
    try:
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
    except OSError as error:
        raise SkillRejected(f"{shown}: cannot be read ({error.strerror})") from error
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise SkillRejected(f"{shown}: is not a regular file")
        if info.st_nlink != 1:
            raise SkillRejected(f"{shown}: is hard-linked to another file")
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise SkillRejected(f"{shown}: is larger than {limit} bytes")
    return data


def _collect(folder: int, prefix: str, depth: int, limits: Limits, files: dict[str, bytes]) -> None:
    """Read everything below an open directory.

    Each entry is opened through its parent's descriptor and never by path, so a folder swapped
    for a link while this runs cannot lead the read anywhere else.
    """
    listed: list[tuple[str, bool]] = []
    with os.scandir(folder) as entries:
        for entry in entries:
            shown = f"{prefix}{entry.name}"
            if not COMPONENT.match(entry.name):
                raise SkillRejected(f"{shown}: hidden or unusual file names are not allowed")
            if entry.is_symlink():
                raise SkillRejected(f"{shown}: symbolic links are not allowed")
            is_folder = entry.is_dir(follow_symlinks=False)
            if not is_folder and not entry.is_file(follow_symlinks=False):
                raise SkillRejected(f"{shown}: is not a regular file")
            listed.append((entry.name, is_folder))
            # One file is the manifest; anything past the limit could not be declared anyway.
            if len(files) + len(listed) > limits.max_files + 1:
                raise SkillRejected(f"more than {limits.max_files} files")
    for name, is_folder in sorted(listed):
        shown = f"{prefix}{name}"
        if not is_folder:
            files[shown] = _read_regular(name, folder, shown, limits.max_file_bytes)
            if sum(len(data) for data in files.values()) > limits.max_package_bytes:
                raise SkillRejected(f"the package is larger than {limits.max_package_bytes} bytes")
            continue
        if depth >= MAX_DEPTH:
            raise SkillRejected(f"{shown}: nested deeper than {MAX_DEPTH} levels")
        child = _open_folder(name, folder, shown)
        try:
            _collect(child, f"{shown}/", depth + 1, limits, files)
        finally:
            os.close(child)


def read_directory(directory: Path, limits: Limits) -> Package:
    """Load a skill from a directory, taking each byte exactly once."""
    try:
        resolved = directory.resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise SkillRejected("cannot open the skill directory") from error
    root = _open_folder(resolved, None, "the skill directory")
    files: dict[str, bytes] = {}
    try:
        _collect(root, "", 1, limits, files)
    except OSError as error:
        raise SkillRejected(f"cannot read the skill directory ({error.strerror})") from error
    finally:
        os.close(root)
    if len({name.casefold() for name in files}) != len(files):
        raise SkillRejected("two files differ only by letter case")
    return build(files, limits)


def build(files: Mapping[str, bytes], limits: Limits | None) -> Package:
    """Check that the files are exactly what the manifest declares.

    ``limits`` is None when loading an already stored package: a later, lower limit must not
    make an approved skill unreadable.
    """
    if MANIFEST_NAME not in files:
        raise SkillRejected(f"there is no {MANIFEST_NAME}")
    manifest = parse_manifest(files[MANIFEST_NAME])
    present, declared = set(files) - {MANIFEST_NAME}, set(manifest.package)
    if hidden := sorted(present - declared):
        raise SkillRejected(f"files not declared in the manifest: {', '.join(hidden[:5])}")
    if missing := sorted(declared - present):
        raise SkillRejected(f"declared files are missing: {', '.join(missing[:5])}")
    if limits is not None:
        if len(present) > limits.max_files:
            raise SkillRejected(f"more than {limits.max_files} files")
        if any(len(data) > limits.max_file_bytes for data in files.values()):
            raise SkillRejected(f"a file is larger than {limits.max_file_bytes} bytes")
        if sum(len(data) for data in files.values()) > limits.max_package_bytes:
            raise SkillRejected(f"the package is larger than {limits.max_package_bytes} bytes")
        for path in sorted(present):
            if contains_secret(files[path].decode("utf-8", "replace")):
                raise SkillRejected(f"{path}: contains a credential")
    if not files[manifest.run.script].strip():
        raise SkillRejected(f"{manifest.run.script}: the script is empty")
    return Package(manifest, dict(files), package_hash(files))


def materialize(package: Package, destination: Path) -> None:
    """Write a private copy to run. The stored package is never executed in place."""
    destination.mkdir(mode=0o700, parents=True)
    for path, data in package.files.items():
        target = destination / path
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)


def _lines(data: bytes) -> list[str] | None:
    try:
        return data.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError:
        return None


def diff(old: Mapping[str, bytes], new: Mapping[str, bytes]) -> dict[str, object]:
    """Per-file unified diff. With nothing to compare against, every file reads as added."""
    entries: list[dict[str, object]] = []
    room = MAX_DIFF_CHARS
    for path in sorted(set(old) | set(new)):
        before, after = old.get(path), new.get(path)
        if before == after:
            continue
        change = "added" if before is None else "removed" if after is None else "modified"
        entry: dict[str, object] = {"path": path, "change": change}
        left, right = _lines(before or b""), _lines(after or b"")
        if left is None or right is None:
            entry["binary"] = True
            entry["sha256"] = [before and sha256(before), after and sha256(after)]
        else:
            text = "".join(
                difflib.unified_diff(
                    left,
                    right,
                    f"a/{path}" if before is not None else "/dev/null",
                    f"b/{path}" if after is not None else "/dev/null",
                    n=DIFF_CONTEXT_LINES,
                )
            )
            if len(text) > room:
                entry["truncated"] = True
                text = text[:room]
            room -= len(text)
            entry["diff"] = text
        entries.append(entry)
    return {"files": entries, "truncated": any("truncated" in entry for entry in entries)}
