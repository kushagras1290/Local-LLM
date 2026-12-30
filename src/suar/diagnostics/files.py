"""File access for diagnostics: regular files only, never through a symbolic link."""

from __future__ import annotations

import os
import stat
from pathlib import Path


def is_plain_directory(path: Path) -> bool:
    """A real directory of ours: not a link that could lead pruning somewhere else."""
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()


def regular_size(path: Path) -> int | None:
    """Size of a regular file, or None for anything else (links, devices, missing)."""
    try:
        info = path.lstat()
    except OSError:
        return None
    return info.st_size if stat.S_ISREG(info.st_mode) else None


def read_tail(path: Path, limit: int) -> tuple[bytes, int] | None:
    """The last ``limit`` bytes from a line boundary, and the file's full size."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            return None
        start = max(0, info.st_size - limit)
        stream.seek(start)
        data = stream.read(limit)
    if start:
        # The cut usually lands inside a line; a partial line could hide half a secret.
        _, _, data = data.partition(b"\n")
    return data, info.st_size


def write_new(path: Path, data: bytes) -> None:
    """Create an owner-only file. Fails rather than follow a link or replace anything."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
        stream.write(data)


def keep_tail(path: Path, keep: int) -> int:
    """Shrink a file in place to its newest ``keep`` bytes. Returns the bytes removed.

    In place, because launchd keeps writing to the same open file; a replaced file would
    receive nothing.
    """
    tail = read_tail(path, keep)
    if tail is None:
        return 0
    data, size = tail
    if size <= keep:
        return 0
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_APPEND | os.O_CLOEXEC
    with os.fdopen(os.open(path, flags), "wb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            return 0
        stream.truncate(0)
        stream.write(data)
    return size - len(data)
