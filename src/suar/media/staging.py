"""A private snapshot of the owner's file for the helper to read.

The file is opened once, without following a link, from an authorized root. The helper then
reads a copy-on-write clone of that exact open file, so nothing swapped in at the same path
afterwards can be read instead, and the content cannot change half-way through.
"""

from __future__ import annotations

import asyncio
import ctypes
import errno
import hashlib
import os
import re
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from suar.adapters.files import Target, open_parent
from suar.errors import ToolFailure
from suar.media.sniff import HEAD_BYTES

CHUNK: Final = 4 * 1024 * 1024
_SUFFIX = re.compile(r"^\.[A-Za-z0-9]{1,8}$")
_NO_CLONE = frozenset({errno.EXDEV, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL})
_libc = ctypes.CDLL(None, use_errno=True)


@dataclass(frozen=True, slots=True)
class Staged:
    path: Path
    size: int
    sha256: str
    head: bytes
    extension: str
    # (device, inode, size, mtime_ns) of the owner's file when it was opened.
    identity: Identity
    copied: bool


Identity = tuple[int, int, int, int]


def peek(target: Target) -> Identity:
    """(device, inode, size, mtime_ns) of a regular file, read without following a link."""
    with open_parent(target) as parent:
        try:
            info = os.stat(target.parts[-1], dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError as error:
            raise ToolFailure("path does not exist", reason="NOT_FOUND") from error
    if not stat.S_ISREG(info.st_mode):
        raise ToolFailure("path is not a regular file", reason="NOT_A_FILE")
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)


def clone(source: int, folder: int, name: str) -> None:
    """Copy-on-write clone of an open file. Raises ``OSError`` when the volume cannot."""
    result = _libc.fclonefileat(
        ctypes.c_int(source), ctypes.c_int(folder), os.fsencode(name), ctypes.c_uint32(0)
    )
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _copy(source: int, folder: int, name: str, size: int, cancel: asyncio.Event) -> None:
    descriptor = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=folder,
    )
    with os.fdopen(descriptor, "wb") as out:
        offset = 0
        while offset < size:
            if cancel.is_set():
                raise ToolFailure("cancelled", reason="CANCELLED")
            data = os.pread(source, min(CHUNK, size - offset), offset)
            if not data:
                break
            out.write(data)
            offset += len(data)


def _digest(path: Path, cancel: asyncio.Event) -> tuple[str, bytes]:
    hasher = hashlib.sha256()
    head = b""
    with path.open("rb") as stream:
        while data := stream.read(CHUNK):
            if cancel.is_set():
                raise ToolFailure("cancelled", reason="CANCELLED")
            head = head or data[:HEAD_BYTES]
            hasher.update(data)
    return hasher.hexdigest(), head


def stage(
    target: Target,
    workspace: Path,
    *,
    max_bytes: int,
    max_copy_bytes: int,
    disk_reserve: int,
    cancel: asyncio.Event,
) -> Staged:
    """Snapshot the file into ``workspace``. Blocking: call it from a thread."""
    name = target.parts[-1] if target.parts else ""
    suffix = Path(name).suffix
    staged = f"input{suffix.lower()}" if _SUFFIX.match(suffix) else "input"
    folder = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        with open_parent(target) as parent:
            try:
                source = os.open(
                    name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent
                )
            except FileNotFoundError as error:
                raise ToolFailure("path does not exist", reason="NOT_FOUND") from error
            except PermissionError as error:
                raise ToolFailure(
                    "macOS does not let SUAR read this file", reason="PERMISSION_DENIED"
                ) from error
            except OSError as error:
                reason = "path is a symbolic link" if error.errno == errno.ELOOP else "cannot open"
                raise ToolFailure(reason, reason="NOT_A_FILE") from error
        try:
            info = os.fstat(source)
            if not stat.S_ISREG(info.st_mode):
                raise ToolFailure("path is not a regular file", reason="NOT_A_FILE")
            if info.st_size > max_bytes:
                raise ToolFailure(
                    f"the file is larger than {max_bytes // (1024 * 1024)} MB", reason="TOO_LARGE"
                )
            copied = False
            try:
                clone(source, folder, staged)
            except OSError as error:
                if error.errno not in _NO_CLONE:
                    raise ToolFailure(
                        "cannot snapshot the file", reason="STAGING_FAILED"
                    ) from error
                if info.st_size > max_copy_bytes:
                    raise ToolFailure(
                        "the file is on a volume that cannot be snapshotted and is too large to"
                        " copy; move it to the internal disk",
                        reason="TOO_LARGE",
                    ) from error
                if shutil.disk_usage(workspace).free - info.st_size < disk_reserve:
                    raise ToolFailure("not enough free disk space", reason="DISK_FULL") from error
                _copy(source, folder, staged, info.st_size, cancel)
                copied = True
        finally:
            os.close(source)
    finally:
        os.close(folder)
    path = workspace / staged
    after = path.lstat()
    if not stat.S_ISREG(after.st_mode) or after.st_size != info.st_size:
        raise ToolFailure("the file changed while it was being read", reason="STALE_REVISION")
    path.chmod(0o600)
    identity = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    digest, head = _digest(path, cancel)
    return Staged(path, info.st_size, digest, head, suffix.lower().lstrip("."), identity, copied)
