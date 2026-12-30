"""Shared helpers for the MCP tests: a fixture server in a throwaway directory."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from conftest import Harness
from suar.config import Config

FIXTURE = Path(__file__).parent / "fixtures" / "mcp_server.py"
PYTHON = os.path.realpath(sys.executable)


class Server:
    """One configured fixture server named ``fx`` with its own copy of the script."""

    def __init__(self, base: Path, era: str = "dual", **settings: object) -> None:
        self.cwd = base / f"srv-{uuid.uuid4().hex[:6]}"
        self.cwd.mkdir()
        self.script = base / f"server-{uuid.uuid4().hex[:6]}.py"
        shutil.copyfile(FIXTURE, self.script)
        # A unique argument makes this server's processes findable.
        self.marker = f"marker-{uuid.uuid4().hex}"
        self.era = era
        self.settings = settings
        self.limits: dict[str, object] = {"start_timeout_seconds": 10, "call_timeout_seconds": 4}

    def table(self) -> dict[str, object]:
        return {
            "command": [PYTHON, str(self.script), self.era, self.marker],
            "cwd": str(self.cwd),
            **self.settings,
        }

    def config(self, config: Config) -> Config:
        features = {"mcp": {**self.limits, "servers": {"fx": self.table()}}}
        return config.model_copy(update={"features": features})

    def mode(self, name: str) -> None:
        (self.cwd / "mode").write_text(name)

    def running(self) -> list[str]:
        found = subprocess.run(
            ["/usr/bin/pgrep", "-f", self.marker], capture_output=True, text=True, check=False
        )
        return found.stdout.split()


async def approve(h: Harness, **effects: str) -> dict[str, Any]:
    found = await h.rpc("mcp.inspect", server="fx")
    return await h.rpc("mcp.approve", server="fx", pin=found["pin"], effects=effects)


def receipt(h: Harness, task: str, step: int = 0) -> dict[str, Any]:
    row = h.sup.broker.actions(task)[step]
    loaded: dict[str, Any] = json.loads(row["receipt_json"] or "{}")
    return loaded


def state(h: Harness) -> dict[str, Any]:
    rows = h.sup.database.all("SELECT * FROM mcp_servers WHERE name='fx'")
    return dict(rows[0]) if rows else {}
