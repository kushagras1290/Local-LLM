"""A recorded desktop for the desktop tests: applications, windows and menus as a fixture file
that the real ``suar-desktop`` binary reads instead of macOS, plus the journal of what it did."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from conftest import Harness
from suar import features
from suar.desktop.helper import FIXTURE_ENV, Helper
from suar.features import Feature, Services
from suar.features.desktop import assemble

ROOT = Path(__file__).resolve().parents[1]
FRAMES = ROOT / "tests/fixtures/desktop"
NOTES = "com.example.notes"
VAULT = "com.1password.1password"
SETTINGS = "com.apple.systempreferences"
SECRET = "hunter2-on-screen"
DESKTOP_TOOLS = (
    "desktop.apps",
    "desktop.open",
    "desktop.observe",
    "desktop.press",
    "desktop.set_value",
    "desktop.menu",
    "desktop.screenshot",
)

Node = dict[str, Any]


def node(role: str, title: str = "", *children: Node, **more: Any) -> Node:
    body: Node = {"role": role, **more}
    if title:
        body["title"] = title
    if children:
        body["children"] = list(children)
    return body


def row(name: str) -> Node:
    """An untitled group, as lists render rows: two rows give two look-alike Delete buttons."""
    return node("AXGroup", "", node("AXStaticText", value=name), node("AXButton", "Delete"))


def notes_window() -> Node:
    return node(
        "AXWindow",
        "Draft",
        node(
            "AXGroup",
            "",
            node("AXStaticText", value="Draft for Asha"),
            node("AXTextField", "Subject", value="Hello", identifier="subject"),
            node("AXTextField", "Password", subrole="AXSecureTextField", value=SECRET),
            node("AXCheckBox", "Pinned", value="0", value_after_press="1"),
        ),
        row("Alpha"),
        row("Beta"),
        node("AXButton", "Save", identifier="save"),
        node("AXButton", "Send", enabled=False),
        node("AXButton", "Stuck", press_result="uncertain"),
        node("AXButton", "Broken", press_result="refused"),
        node("AXTextField", "Amount", value="1", value_after_set="1.00"),
        subrole="AXStandardWindow",
        main=True,
        focused=True,
        frame=[100, 50, 400, 150],
    )


def menu(*titles: str) -> Node:
    return node("AXMenu", "", *(node("AXMenuItem", title) for title in titles))


def notes_menu() -> Node:
    file_menu = node(
        "AXMenu",
        "",
        node("AXMenuItem", "Save"),
        node("AXMenuItem", "Print", enabled=False),
        node("AXMenuItem", "Export", menu("PDF", "Text")),
    )
    return node(
        "AXMenuBar",
        "",
        node("AXMenuBarItem", "Apple", menu("Log Out", "Shut Down")),
        node("AXMenuBarItem", "File", file_menu),
        node("AXMenuBarItem", "Edit", menu("Copy", "Copy")),
    )


def app(bundle_id: str, pid: int, name: str, *windows: Node, **more: Any) -> Node:
    return {
        "bundle_id": bundle_id,
        "pid": pid,
        "started_ms": 1_700_000_000_000 + pid,
        "name": name,
        "windows": list(windows),
        **more,
    }


def default_world() -> Node:
    vault = node("AXWindow", "Vault", node("AXStaticText", value="master key 123"), main=True)
    privacy = node("AXWindow", "Privacy & Security", node("AXButton", "Allow"), main=True)
    return {
        "permissions": {"accessibility": True, "screen_recording": True},
        "locked": False,
        "apps": [
            app(NOTES, 4101, "Notes", notes_window(), active=True, menu=notes_menu()),
            app(VAULT, 4200, "1Password", vault),
            app(SETTINGS, 4300, "System Settings", privacy),
        ],
        "installed": {
            NOTES: {"name": "Notes", "path": "/Applications/Notes.app", "version": "3.0"},
            "com.example.ghost": {"name": "Ghost", "path": "/Applications/Ghost.app", "pid": 4999},
            "com.apple.Terminal": {"name": "Terminal", "path": "/System/Terminal.app"},
        },
        "frame_image": str(FRAMES / "frame.png"),
        "frame_scale": 2.0,
        "frame_points": [100, 50, 400, 150],
    }


class World:
    """One fixture file and its journal, in a directory of their own."""

    def __init__(self, base: Path) -> None:
        self.folder = base / "desk"
        self.folder.mkdir()
        self.file = self.folder / "fixture.json"
        self.journal = self.folder / "journal.jsonl"
        self.state = default_world()
        self.write()

    def write(self) -> None:
        self.file.write_text(json.dumps(self.state | {"journal": str(self.journal)}))

    @property
    def notes(self) -> Node:
        window: Node = self.state["apps"][0]["windows"][0]
        return window

    def find(self, title: str) -> Node:
        """The first node of the Notes window with this title."""
        queue = [self.notes]
        while queue:
            current = queue.pop(0)
            if current.get("title") == title:
                return current
            queue += current.get("children", [])
        raise KeyError(title)

    def events(self, name: str | None = None) -> list[Node]:
        if not self.journal.exists():
            return []
        lines = [json.loads(line) for line in self.journal.read_text().splitlines()]
        return [line for line in lines if name is None or line["event"] == name]

    def commands(self) -> list[str]:
        return [line["name"] for line in self.events("command")]

    def builder(self) -> features.Builder:
        def build(services: Services) -> Feature:
            return assemble(services, Helper(services.paths, fixture=self.file))

        return build

    def helper(self, command: str, request: Node | None = None) -> tuple[int, Node]:
        """Run the binary directly, as the contract tests do. Returns (exit code, document)."""
        argv = [str(features.helper("desktop")), command]
        if request is not None:
            file = self.folder / "request.json"
            file.write_text(json.dumps(request))
            argv += ["--request", str(file)]
        done = subprocess.run(
            argv,
            capture_output=True,
            timeout=30,
            env={"PATH": "/usr/bin:/bin", "HOME": os.environ["HOME"], FIXTURE_ENV: str(self.file)},
        )
        text = done.stdout if done.returncode == 0 else done.stderr
        return done.returncode, json.loads(text)


def receipt(h: Harness, task: str, step: int = 1) -> Node:
    row = h.sup.broker.actions(task)[step - 1]
    body: Node = json.loads(row["receipt_json"] or "{}")
    return body | {"state": row["state"]}


def observation(h: Harness, task: str, step: int = 1) -> Node:
    result: Node = receipt(h, task, step)["observation"]
    return result


async def refs(h: Harness, **arguments: object) -> dict[str, list[str]]:
    """Control name -> refs, from one observation. Refs are numbered alike in every new task."""
    task = await h.submit(("desktop.observe", {"bundle_id": NOTES, **arguments}))
    assert await h.settle(task) == "SUCCEEDED"
    found: dict[str, list[str]] = {}
    for control in observation(h, task)["controls"]:
        found.setdefault(control.get("name", ""), []).append(control["ref"])
    return found
