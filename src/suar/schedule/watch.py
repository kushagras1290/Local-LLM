"""Change detection for the two triggers: file metadata under a scope root, and page text.

Neither reads more than it needs. The file watch never opens a file's content; the page watch
compares the text that the guarded fetch already extracted and stored as a source.
"""

from __future__ import annotations

import email.utils
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from suar.canonical import sha256_text
from suar.errors import SuarError
from suar.policy.commands import is_within
from suar.policy.scope import Scope

FILE_CAPABILITY: Final = "files.list"
MAX_SECTIONS: Final = 5000
MAX_EXCERPTS: Final = 5
EXCERPT_CHARS: Final = 300
MAX_NAMES: Final = 20
MAX_DEPTH: Final = 64
NAME_CHARS: Final = 200
MIN_RETRY_SECONDS: Final = 60
_OPEN: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
# Text that changes on every load without the page having changed.
_VOLATILE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d{1,9})?(?:Z|[+-]\d{2}:?\d{2})?"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?(?:\s?[AaPp]\.?[Mm]\.?)?"
    r"|\b\d{1,4}\s+(?:second|minute|hour|day|week|month|year)s?\s+ago\b"
)


class WatchFailure(SuarError):
    """A check could not be made. The baseline stays as it was."""


Snapshot = dict[str, str]
Section = tuple[str, str]


# -- files ---------------------------------------------------------------------------------------


def watched_path(scope: Scope, raw: str) -> Path:
    """The real location of a watched path, which must lie inside the scope's roots.

    The scheduler reads only what ``files.list`` would show a task, so the scope must grant it.
    """
    if FILE_CAPABILITY not in scope.capabilities:
        raise WatchFailure(f"the scope does not grant {FILE_CAPABILITY}")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise WatchFailure("the watched path must be absolute and may not contain '..'")
    try:
        resolved = path.resolve(strict=True)
    except OSError as error:
        raise WatchFailure(f"the watched path cannot be read: {error.strerror}") from error
    if not is_within(resolved, scope.roots):
        raise WatchFailure("the watched path is outside the scope's roots")
    return resolved


def _entry(info: os.stat_result) -> str:
    kind = "d" if stat.S_ISDIR(info.st_mode) else "l" if stat.S_ISLNK(info.st_mode) else "f"
    return f"{kind}:{info.st_size}:{info.st_mtime_ns}"


def fingerprint(path: Path, max_entries: int) -> Snapshot:
    """Name, size and modification time of everything under ``path``. Links are not followed."""
    found: Snapshot = {}

    def walk(directory: int, prefix: str, depth: int) -> None:
        # One open directory per level: an unbounded tree exhausts descriptors, then the stack.
        if depth > MAX_DEPTH:
            raise WatchFailure(f"folders are nested deeper than {MAX_DEPTH}; choose another")
        with os.scandir(directory) as entries:
            names = sorted(entry.name for entry in entries)
        for name in names:
            if len(found) >= max_entries:
                raise WatchFailure(
                    f"more than {max_entries} files to watch; choose a smaller folder"
                )
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            where = f"{prefix}{name}"
            if not stat.S_ISDIR(info.st_mode):
                found[where] = _entry(info)
                continue
            found[where + "/"] = "d"
            child = os.open(name, _OPEN | os.O_DIRECTORY, dir_fd=directory)
            try:
                walk(child, where + "/", depth + 1)
            finally:
                os.close(child)

    try:
        descriptor = os.open(path, _OPEN)
        try:
            info = os.fstat(descriptor)
            if stat.S_ISDIR(info.st_mode):
                walk(descriptor, "", 1)
            else:
                found[path.name] = _entry(info)
        finally:
            os.close(descriptor)
    except OSError as error:
        raise WatchFailure(f"the watched path cannot be read: {error.strerror}") from error
    return found


def changed_names(before: Snapshot, after: Snapshot) -> list[str]:
    names = sorted(
        name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
    )
    return [name[:NAME_CHARS] for name in names]


# -- pages ---------------------------------------------------------------------------------------


def sections(text: str) -> list[Section]:
    """(hash, excerpt) for each line of extracted text, ignoring clock times and "ago" counters."""
    found: list[Section] = []
    for line in text.splitlines():
        stable = " ".join(_VOLATILE.sub(" ", line).split())
        if stable:
            found.append((sha256_text(stable)[:16], " ".join(line.split())[:EXCERPT_CHARS]))
        if len(found) >= MAX_SECTIONS:
            break
    return found


def content_hash(parts: list[Section]) -> str:
    return sha256_text("\n".join(digest for digest, _ in parts))


def difference(before: list[str], after: list[Section]) -> dict[str, object]:
    """What the owner is told about a change: a few new lines and how much went away."""
    old = set(before)
    new = {digest for digest, _ in after}
    added = [excerpt for digest, excerpt in after if digest not in old]
    return {
        "added": len(added),
        "removed": len(old - new),
        "excerpts": added[:MAX_EXCERPTS],
    }


def retry_after_seconds(value: object, now: datetime, ceiling: int) -> int | None:
    """A Retry-After header as seconds from now: a count or an HTTP date. None when unusable."""
    text = str(value).strip() if value is not None else ""
    if not text:
        return None
    if text.isdigit():
        seconds = int(text[:9])
    else:
        try:
            moment = email.utils.parsedate_to_datetime(text)
        except TypeError, ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        seconds = int((moment - now).total_seconds())
    return min(max(seconds, MIN_RETRY_SECONDS), ceiling)
