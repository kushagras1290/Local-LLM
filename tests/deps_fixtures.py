"""Fixtures for the dependency tests: a wheel built by hand and a folder that serves as an index."""

from __future__ import annotations

import base64
import hashlib
import zipfile
from pathlib import Path

WHEEL_TAG = "py3-none-any"


def build_wheel(folder: Path, name: str, version: str, body: str = "") -> Path:
    """A pure-Python wheel is a zip with three metadata files; no build tool is needed."""
    folder.mkdir(parents=True, exist_ok=True)
    info = f"{name}-{version}.dist-info"
    files = {
        f"{name}/__init__.py": f'__version__ = "{version}"\n{body}',
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{info}/WHEEL": (
            f"Wheel-Version: 1.0\nGenerator: suar-test\nRoot-Is-Purelib: true\nTag: {WHEEL_TAG}\n"
        ),
        f"{info}/top_level.txt": f"{name}\n",
    }
    record = []
    for path, text in files.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(text.encode()).digest()).rstrip(b"=")
        record.append(f"{path},sha256={digest.decode()},{len(text.encode())}")
    record.append(f"{info}/RECORD,,")
    files[f"{info}/RECORD"] = "\n".join(record) + "\n"
    wheel = folder / f"{name}-{version}-{WHEEL_TAG}.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        for path, text in files.items():
            archive.writestr(zipfile.ZipInfo(path, (2026, 1, 1, 0, 0, 0)), text)
    return wheel


def fake_tools(folder: Path, *names: str) -> Path:
    """Executables that exist but are never run: enough to plan for a tool this Mac lacks."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        tool = folder / name
        tool.write_text("#!/bin/sh\nexit 0\n")
        tool.chmod(0o755)
    return folder
