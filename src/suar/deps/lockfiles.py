"""Lockfile readers: the package inventory, sources and hashes a native solver wrote down.

A constraint is not a pin (C07). What was really selected is only known from the lockfile, so
provenance and the "did this come from the declared registry" check are both read from here.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit

from suar.deps.model import DepsFailure, Package
from suar.deps.probe import read_regular

LOCAL: Final = "local"
MAX_PACKAGES: Final = 20_000
_PNPM_ENTRY = re.compile(r"^  '?((?:@[^@/'\s]+/)?[^@'\s]+)@([^'():\s]+)(?:\([^']*\))?'?:\s*$")
_PNPM_RESOLUTION = re.compile(r"^    resolution: \{(.*)\}\s*$")


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else url


def _table(value: object) -> Mapping[str, object]:
    return value if isinstance(value, dict) else {}


def _rows(value: object) -> list[Mapping[str, object]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _wheel_digest(hashes: list[str]) -> str:
    """One artifact: its own hash. Several wheels: a digest over all of them, order-free."""
    if len(hashes) <= 1:
        return "".join(hashes)
    return "wheels:" + hashlib.sha256("\n".join(sorted(hashes)).encode()).hexdigest()


def _uv_source(source: Mapping[str, object]) -> str:
    for kind in ("registry", "git", "url", "path", "directory"):
        if kind in source:
            return f"{kind}+{source[kind]}"
    for kind in ("editable", "virtual"):
        if kind in source:
            return f"{LOCAL}+{source[kind]}"
    return "unknown"


def _uv(text: str) -> list[Package]:
    found: list[Package] = []
    for row in _rows(tomllib.loads(text).get("package")):
        wheels = [str(w.get("hash", "")) for w in _rows(row.get("wheels")) if w.get("hash")]
        sdist = str(_table(row.get("sdist")).get("hash", ""))
        found.append(
            Package(
                str(row.get("name", "")),
                str(row.get("version", "")),
                _uv_source(_table(row.get("source"))),
                sdist or _wheel_digest(wheels),
            )
        )
    return found


def _pylock(text: str) -> list[Package]:
    found: list[Package] = []
    for row in _rows(tomllib.loads(text).get("packages")):
        files = [*_rows(row.get("wheels")), *_rows([row["sdist"]] if "sdist" in row else [])]
        hashes = [str(_table(item.get("hashes")).get("sha256", "")) for item in files]
        urls = [str(item["url"]) for item in files if "url" in item]
        if "index" in row:
            source = f"registry+{row['index']}"
        elif "vcs" in row:
            source = f"git+{_table(row['vcs']).get('url', '')}"
        elif "directory" in row or "archive" in row:
            source = "path"
        else:
            source = f"registry+{_origin(urls[0])}" if urls else "unknown"
        found.append(
            Package(
                str(row.get("name", "")),
                str(row.get("version", "")),
                source,
                _wheel_digest([f"sha256:{item}" for item in hashes if item]),
            )
        )
    return found


def _cargo(text: str) -> list[Package]:
    return [
        Package(
            str(row.get("name", "")),
            str(row.get("version", "")),
            str(row.get("source", LOCAL)),
            str(row.get("checksum", "")),
        )
        for row in _rows(tomllib.loads(text).get("package"))
    ]


def _npm(text: str) -> list[Package]:
    found: list[Package] = []
    for key, raw in _table(json.loads(text).get("packages")).items():
        row = _table(raw)
        if key == "":
            continue
        resolved = str(row.get("resolved", ""))
        if row.get("link") or (not key.startswith("node_modules/") and "/node_modules/" not in key):
            source = LOCAL
        elif resolved.startswith(("http://", "https://")):
            source = f"registry+{_origin(resolved)}"
        else:
            source = resolved or "bundled"
        found.append(
            Package(
                key.rsplit("node_modules/", 1)[-1],
                str(row.get("version", "")),
                source,
                str(row.get("integrity", "")),
            )
        )
    return found


def _pnpm(text: str) -> list[Package]:
    """The ``packages:`` map of the last YAML document, read line by line (no YAML library).

    An entry this reader cannot make sense of is reported as such, never skipped: the source
    check must see everything the installer will.
    """
    lines = text.split("\n---\n")[-1].splitlines()
    found: list[Package] = []
    inside = False
    current: tuple[str, str] | None = None

    def unread() -> None:
        if current is not None:
            found.append(Package(*current, "unknown"))

    for line in lines:
        if not line.startswith(" ") and line.strip():
            unread()
            inside = line.strip() == "packages:"
            current = None
            continue
        if not inside:
            continue
        if line.startswith("  ") and not line.startswith("   ") and line.strip():
            unread()
            entry = _PNPM_ENTRY.match(line)
            current = None
            if entry:
                current = (entry.group(1), entry.group(2))
            else:
                found.append(Package(line.strip().rstrip(":").strip("'"), "", "unknown"))
        elif current and (resolution := _PNPM_RESOLUTION.match(line)):
            fields = dict(
                (part.split(":", 1)[0].strip(), part.split(":", 1)[1].strip())
                for part in resolution.group(1).split(",")
                if ":" in part
            )
            exotic = next(
                (k for k in ("tarball", "repo", "commit", "directory") if k in fields), ""
            )
            source = f"{exotic}+{fields[exotic]}" if exotic else "registry"
            found.append(Package(*current, source, fields.get("integrity", "")))
            current = None
    unread()
    return found


def _swift(text: str) -> list[Package]:
    found: list[Package] = []
    for pin in _rows(json.loads(text).get("pins")):
        state = _table(pin.get("state"))
        revision = str(state.get("revision", ""))
        found.append(
            Package(
                str(pin.get("identity", "")),
                str(state.get("version") or state.get("branch") or revision),
                f"{pin.get('kind', 'unknown')}+{pin.get('location', '')}",
                revision,
            )
        )
    return found


_READERS: Final[dict[str, Callable[[str], list[Package]]]] = {
    "uv.lock": _uv,
    "pylock.toml": _pylock,
    "Cargo.lock": _cargo,
    "package-lock.json": _npm,
    "pnpm-lock.yaml": _pnpm,
    "Package.resolved": _swift,
}


def read(path: Path) -> tuple[Package, ...]:
    """Every package in a lockfile, sorted. An absent lockfile is an empty inventory."""
    reader = _READERS.get(path.name)
    if reader is None:
        raise DepsFailure(f"no reader for lockfile {path.name}", reason="LOCKFILE_UNREADABLE")
    data = read_regular(path)
    if data is None:
        return ()
    try:
        packages = reader(data.decode("utf-8"))
    except (ValueError, KeyError, TypeError, AttributeError, IndexError) as error:
        raise DepsFailure(
            f"{path.name} cannot be parsed, so what it pins is not known",
            reason="LOCKFILE_UNREADABLE",
        ) from error
    if len(packages) > MAX_PACKAGES:
        raise DepsFailure(f"{path.name} lists too many packages", reason="TOO_LARGE")
    return tuple(sorted(set(packages), key=lambda item: (item.name, item.version, item.source)))


def added(before: tuple[Package, ...], after: tuple[Package, ...]) -> tuple[Package, ...]:
    """Packages that are new or whose version, source or hash changed."""
    known = set(before)
    return tuple(item for item in after if item not in known)


def untrusted(packages: tuple[Package, ...], trusted: tuple[str, ...]) -> tuple[Package, ...]:
    """Packages whose recorded source is not one the plan declared."""
    return tuple(
        item
        for item in packages
        if not any(
            item.source.startswith(entry[:-1]) if entry.endswith("*") else item.source == entry
            for entry in trusted
        )
    )
