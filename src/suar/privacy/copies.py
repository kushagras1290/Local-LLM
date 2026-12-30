"""Older copies of purged records: backups, set-aside data folders, bundles and logs.

A snapshot is verified by hash and cannot be edited, so the only honest choices are to delete
it whole or to say exactly what it still holds. This module counts; ``remove`` deletes.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import stat
import tarfile
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

from suar.paths import AppPaths, write_private

Entry = dict[str, object]
# Task, action and approval ids as ``storage.tasks.new_id`` writes them.
IDENTIFIER = re.compile(rb"[a-z]{1,16}-[0-9a-f]{32}")
MAX_SCAN_BYTES = 64 * 1024 * 1024
BUNDLES = "diagnostics"
REPLACED = "data.replaced-*"


def _own_directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()


def _regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(path.lstat().st_mode)
    except OSError:
        return False


def tree_size(path: Path) -> tuple[int, int]:
    """(files, bytes) under a path, not following links."""
    if _regular(path):
        return 1, path.lstat().st_size
    files = size = 0
    for folder, _, names in os.walk(path):
        for name in names:
            try:
                info = (Path(folder) / name).lstat()
            except OSError:
                continue
            files += 1
            size += info.st_size
    return files, size


def _held(database: Path, tasks: frozenset[str], scopes: frozenset[str]) -> tuple[int, int] | None:
    """How many of the given tasks and scopes a database copy still holds; None if unreadable."""
    if not _regular(database):
        return None
    try:
        uri = f"{database.absolute().as_uri()}?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as connection:
            held = {str(row[0]) for row in connection.execute("SELECT id FROM tasks")}
            granted = {str(row[0]) for row in connection.execute("SELECT id FROM scopes")}
    except sqlite3.Error:
        return None
    return len(held & tasks), len(granted & scopes)


def _mentions(data: bytes, wanted: frozenset[bytes]) -> int:
    return len(wanted.intersection(IDENTIFIER.findall(data)))


def _bundle_mentions(path: Path, wanted: frozenset[bytes]) -> int | None:
    """Distinct purged ids named in a bundle folder or archive; None if it cannot be read."""
    found: set[bytes] = set()
    try:
        if _own_directory(path):
            for folder, _, names in os.walk(path):
                for name in names:
                    item = Path(folder) / name
                    if _regular(item) and item.lstat().st_size <= MAX_SCAN_BYTES:
                        found |= wanted.intersection(IDENTIFIER.findall(item.read_bytes()))
        elif _regular(path):
            with tarfile.open(path, mode="r:gz") as archive:
                for member in archive:
                    if member.isreg() and member.size <= MAX_SCAN_BYTES:
                        stream = archive.extractfile(member)
                        if stream is not None:
                            found |= wanted.intersection(IDENTIFIER.findall(stream.read()))
    except OSError, tarfile.TarError, EOFError:
        return None
    return len(found)


def _children(folder: Path) -> Iterator[Path]:
    if _own_directory(folder):
        yield from sorted(folder.iterdir())


def survey(paths: AppPaths, tasks: frozenset[str], scopes: frozenset[str]) -> list[Entry]:
    """Every older copy, with how many of the purged records each still holds."""
    entries: list[Entry] = []
    snapshots = [("backup", item) for item in _children(paths.backups)]
    snapshots += [("replaced", item) for item in sorted(paths.root.glob(REPLACED))]
    for kind, item in snapshots:
        if not _own_directory(item):
            continue
        counted = _held(item / "suar.db", tasks, scopes)
        _, size = tree_size(item)
        entries.append(
            {
                "kind": kind,
                "name": item.name,
                "bytes": size,
                "readable": counted is not None,
                "tasks_held": counted[0] if counted else 0,
                "scopes_held": counted[1] if counted else 0,
            }
        )
    wanted = frozenset(item.encode() for item in tasks)
    for item in _children(paths.root / BUNDLES):
        named = _bundle_mentions(item, wanted)
        _, size = tree_size(item)
        entries.append(
            {
                "kind": "bundle",
                "name": item.name,
                "bytes": size,
                "readable": named is not None,
                "tasks_held": named or 0,
                "scopes_held": 0,
            }
        )
    return entries


def holds_something(entry: Entry) -> bool:
    """An unreadable copy is treated as holding the records: it cannot be shown not to."""
    return bool(entry["tasks_held"] or entry["scopes_held"] or not entry["readable"])


def _target(paths: AppPaths, entry: Entry) -> Path | None:
    name = str(entry["name"])
    if "/" in name or name in ("", ".", ".."):
        return None
    if entry["kind"] == "backup":
        return paths.backups / name
    if entry["kind"] == "bundle":
        return paths.root / BUNDLES / name
    if entry["kind"] == "replaced" and name.startswith("data.replaced-"):
        return paths.root / name
    return None


def discard(path: Path) -> None:
    """Delete a file or folder of ours. A link is removed, never followed."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISDIR(info.st_mode):
        shutil.rmtree(path)
    else:
        path.unlink()


def remove(paths: AppPaths, entries: list[Entry]) -> list[str]:
    removed: list[str] = []
    for entry in entries:
        target = _target(paths, entry)
        if target is None:
            continue
        discard(target)
        removed.append(f"{entry['kind']}:{entry['name']}")
    return removed


def _log_files(paths: AppPaths) -> list[Path]:
    return [item for item in _children(paths.logs) if _regular(item)]


def log_mentions(paths: AppPaths, tasks: frozenset[str]) -> dict[str, int]:
    """Log lines that name a purged task (by its id, or the id of nothing else we can tell)."""
    wanted = frozenset(item.encode() for item in tasks)
    files = lines = 0
    for item in _log_files(paths):
        with item.open("rb") as stream:
            hits = sum(1 for line in stream if _mentions(line, wanted))
        files += bool(hits)
        lines += hits
    return {"files": files, "lines": lines}


def scrub_logs(paths: AppPaths, tasks: frozenset[str]) -> int:
    """Rewrite each log without the lines naming a purged task. Supervisor stopped only."""
    wanted = frozenset(item.encode() for item in tasks)
    removed = 0
    for item in _log_files(paths):
        with item.open("rb") as stream:
            lines = stream.readlines()
        kept = [line for line in lines if not _mentions(line, wanted)]
        if len(kept) != len(lines):
            write_private(item, b"".join(kept))
            removed += len(lines) - len(kept)
    return removed
