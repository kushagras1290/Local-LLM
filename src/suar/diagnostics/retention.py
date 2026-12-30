"""Resource samples, log retention and the incident hold (B42).

The supervisor's JSON log already rotates by size (``suar.logs``). What this adds: rotated files
expire by age, launchd's own output files are bounded, old bundles are pruned, and none of that
happens while the owner has asked for an incident hold.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from suar.clock import to_iso
from suar.diagnostics.files import is_plain_directory, keep_tail, read_tail, regular_size
from suar.paths import AppPaths, write_private
from suar.resources.governor import sample

HOLD_KEY = "incident_hold"
RESOURCE_LOG = "resources.jsonl"
RESOURCE_LOG_MAX_BYTES = 1024 * 1024
BUNDLE_DIRECTORY = "diagnostics"
DAY_SECONDS = 24 * 3600
MEBIBYTE = 1024 * 1024
LAUNCHD_LOGS = ("supervisor.out", "supervisor.err")
_ROTATED = re.compile(r"^supervisor\.jsonl\.\d+$")
_BUNDLE = re.compile(r"^\d{8}T\d{12}Z$")
_ARCHIVE_SUFFIX = ".tar.gz"


@dataclass(frozen=True, slots=True)
class Policy:
    log_retention_days: int = 30
    keep_bundles: int = 5
    launchd_log_max_mb: int = 5


class Sampler:
    """Appends one pressure sample per call to a private, size-bounded file. No database."""

    def __init__(self, paths: AppPaths) -> None:
        self._paths = paths
        self.last_utc: str | None = None

    @property
    def path(self) -> Path:
        return self._paths.logs / RESOURCE_LOG

    def record(self) -> None:
        # Unavailable measurements stay null (governor.Pressure): never written as zero.
        moment = to_iso(datetime.now(UTC))
        line = json.dumps({"ts": moment, **sample(self._paths.root).as_dict()}) + "\n"
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
        with os.fdopen(os.open(self.path, flags, 0o600), "a", encoding="utf-8") as stream:
            stream.write(line)
            size = stream.tell()
        self.last_utc = moment
        if size > RESOURCE_LOG_MAX_BYTES:
            self._halve()

    def _halve(self) -> None:
        tail = read_tail(self.path, RESOURCE_LOG_MAX_BYTES // 2)
        if tail is not None:
            write_private(self.path, tail[0])


def _stamps(paths: AppPaths) -> dict[str, list[Path]]:
    """Bundles SUAR created in its own folder, by stamp: the directory and/or its archive."""
    folder = paths.root / BUNDLE_DIRECTORY
    found: dict[str, list[Path]] = {}
    if not is_plain_directory(folder):
        return found
    for item in folder.iterdir():
        name = item.name.removesuffix(_ARCHIVE_SUFFIX)
        if not _BUNDLE.match(name):
            continue
        archive = item.name.endswith(_ARCHIVE_SUFFIX)
        # Anything else under such a name (a link, for one) is not ours to count or remove.
        if regular_size(item) is not None if archive else is_plain_directory(item):
            found.setdefault(name, []).append(item)
    return found


def bundles(paths: AppPaths) -> list[str]:
    """Stamps of the bundles kept in SUAR's own folder, oldest first."""
    return sorted(_stamps(paths))


def _prune_bundles(paths: AppPaths, keep: int) -> int:
    found = _stamps(paths)
    expired = sorted(found)[:-keep]
    for name in expired:
        for item in found[name]:
            if item.name.endswith(_ARCHIVE_SUFFIX):
                item.unlink(missing_ok=True)
            else:
                # rmtree refuses a link at the top and does not follow links inside.
                shutil.rmtree(item, ignore_errors=True)
    return len(expired)


def _expire_rotated(paths: AppPaths, days: int, now: float) -> int:
    removed = 0
    for item in paths.logs.iterdir():
        if not _ROTATED.match(item.name) or regular_size(item) is None:
            continue
        if now - item.lstat().st_mtime > days * DAY_SECONDS:
            item.unlink(missing_ok=True)
            removed += 1
    return removed


def apply(
    paths: AppPaths, policy: Policy, *, hold: bool, now: float | None = None
) -> dict[str, object]:
    """Daily housekeeping. Touches only SUAR's log folder and its own bundle folder."""
    if hold:
        return {"held": True, "rotated_logs_removed": 0, "bytes_trimmed": 0, "bundles_removed": 0}
    moment = time.time() if now is None else now
    removed = trimmed = 0
    if is_plain_directory(paths.logs):
        removed = _expire_rotated(paths, policy.log_retention_days, moment)
        limit = policy.launchd_log_max_mb * MEBIBYTE
        for name in LAUNCHD_LOGS:
            size = regular_size(paths.logs / name)
            if size is not None and size > limit:
                trimmed += keep_tail(paths.logs / name, limit // 2)
    return {
        "held": False,
        "rotated_logs_removed": removed,
        "bytes_trimmed": trimmed,
        "bundles_removed": _prune_bundles(paths, policy.keep_bundles),
    }


def log_bytes(paths: AppPaths) -> int:
    """Bytes held by regular files in the log folder."""
    if not is_plain_directory(paths.logs):
        return 0
    return sum(size for item in paths.logs.iterdir() if (size := regular_size(item)) is not None)
