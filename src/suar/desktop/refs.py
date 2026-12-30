"""Element handles (B18): what a snapshot hands out, and finding the same element again.

A handle is a short reference such as ``u2.7`` that belongs to one task. It records which
process, window and element were observed, never a coordinate. Before anything is pressed the
window is read again and the element must be found there by ``reidentify``; the helper then
repeats the check inside the process that acts.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Final, Literal

from suar.clock import after, from_iso
from suar.desktop.errors import DesktopFailure
from suar.desktop.wire import ElementInfo, Tree
from suar.redaction import redact
from suar.storage.db import Database
from suar.storage.tasks import new_id

REF_PATTERN: Final = r"^u[1-9]\d{0,5}\.[1-9]\d{0,3}$"
_REF = re.compile(r"^u(\d+)\.(\d+)$")
Match = Literal["window", "element"]
# What identifies an element. Its value and position are deliberately not part of it.
_KEPT = (
    "path",
    "depth",
    "role",
    "subrole",
    "title",
    "description",
    "identifier",
    "placeholder",
    "secure",
    "enabled",
    "actions",
    "settable",
    "fingerprint",
    "chain",
)
# Pressing one of these reverses its value, so the value is part of what was approved.
STATEFUL: Final = frozenset(
    {"AXCheckBox", "AXRadioButton", "AXSwitch", "AXToggle", "AXDisclosureTriangle"}
)
NEAR_CHARS: Final = 80


@dataclass(frozen=True, slots=True)
class Handle:
    ref: str
    bundle_id: str
    app_name: str
    pid: int
    started_ms: int
    window: dict[str, str]
    revision: str
    unstable: bool
    element: ElementInfo
    # Paths of every element of the snapshot that looked the same, this one included.
    twins: tuple[str, ...]
    # Text beside this element and not beside its look-alikes, to tell them apart.
    near: str = ""

    def label(self) -> str:
        role = self.element.role.removeprefix("AX")
        name = self.element.title or self.element.description or self.element.placeholder
        return f"{role} “{redact(name)[:NEAR_CHARS]}”" if name else f"unnamed {role}"


class Handles:
    def __init__(self, database: Database, ttl_seconds: int) -> None:
        self._db = database
        self._ttl = ttl_seconds

    def save(self, tree: Tree, *, task_id: str, action_id: str) -> int:
        """Store a window snapshot and return its number; element ``n`` is ``u<number>.<n>``."""
        if tree.window is None:
            raise DesktopFailure("only a window snapshot has element handles")
        with self._db.tx() as connection:
            top = self._db.one(
                "SELECT coalesce(max(number),0) AS n FROM desktop_snapshots WHERE task_id=?",
                task_id,
            )
            number = int(top["n"]) + 1 if top else 1
            snapshot_id = new_id("snap")
            connection.execute(
                "INSERT INTO desktop_snapshots(id,task_id,action_id,number,bundle_id,app_name,"
                "pid,started_ms,window_json,revision,unstable,created_utc,expires_utc)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    snapshot_id,
                    task_id,
                    action_id,
                    number,
                    tree.app.bundle_id,
                    tree.app.name,
                    tree.app.pid,
                    tree.app.started_ms,
                    json.dumps(tree.window.identity(), ensure_ascii=False),
                    tree.revision,
                    int(tree.timed_out),
                    self._db.now(),
                    after(self._db.clock(), self._ttl),
                ),
            )
            connection.executemany(
                "INSERT INTO desktop_elements(snapshot_id,number,path,fingerprint,chain,"
                "descriptor_json) VALUES(?,?,?,?,?,?)",
                [
                    (
                        snapshot_id,
                        index,
                        element.path,
                        element.fingerprint,
                        element.chain,
                        json.dumps(_descriptor(element, tree), ensure_ascii=False),
                    )
                    for index, element in enumerate(tree.elements, start=1)
                ],
            )
        return number

    def lookup(self, task_id: str, ref: str) -> Handle:
        """The handle behind a reference, only for the task that was given it, until it expires."""
        found = _REF.match(ref)
        if found is None:
            raise DesktopFailure("ref must look like u2.7", reason="UNKNOWN_REFERENCE")
        stale = DesktopFailure(
            f"{ref} is not a current element of this task; call desktop.observe again",
            reason="STALE_REFERENCE",
        )
        snapshot = self._db.one(
            "SELECT * FROM desktop_snapshots WHERE task_id=? AND number=?",
            task_id,
            int(found[1]),
        )
        if snapshot is None or from_iso(snapshot["expires_utc"]) <= self._db.clock():
            raise stale
        row = self._db.one(
            "SELECT * FROM desktop_elements WHERE snapshot_id=? AND number=?",
            snapshot["id"],
            int(found[2]),
        )
        if row is None:
            raise stale
        twins = self._db.all(
            "SELECT path FROM desktop_elements WHERE snapshot_id=? AND fingerprint=? AND chain=?"
            " ORDER BY number",
            snapshot["id"],
            row["fingerprint"],
            row["chain"],
        )
        descriptor = json.loads(row["descriptor_json"])
        return Handle(
            ref=ref,
            bundle_id=snapshot["bundle_id"],
            app_name=snapshot["app_name"],
            pid=snapshot["pid"],
            started_ms=snapshot["started_ms"],
            window=json.loads(snapshot["window_json"]),
            revision=snapshot["revision"],
            unstable=bool(snapshot["unstable"]),
            element=ElementInfo.model_validate_json(row["descriptor_json"]),
            twins=tuple(str(item["path"]) for item in twins),
            near=str(descriptor.get("near", "")),
        )

    def prune(self) -> int:
        with self._db.tx() as connection:
            return connection.execute(
                "DELETE FROM desktop_snapshots WHERE expires_utc<=?", (self._db.now(),)
            ).rowcount


def _near(element: ElementInfo, tree: Tree) -> str:
    """Static text in the closest container that holds this element and none of its twins."""
    mark = (element.fingerprint, element.chain)
    twins = [
        item.path
        for item in tree.elements
        if (item.fingerprint, item.chain) == mark and item.path != element.path
    ]
    if not twins:
        return ""
    parts = element.path.split(".")
    for depth in range(len(parts) - 1, 0, -1):
        inside = ".".join(parts[:depth]) + "."
        if any(path.startswith(inside) for path in twins):
            break
        for item in tree.elements:
            text = item.value or item.title
            if item.role == "AXStaticText" and text and item.path.startswith(inside):
                return redact(text)[:NEAR_CHARS]
    return ""


def _descriptor(element: ElementInfo, tree: Tree) -> dict[str, object]:
    kept = set(_KEPT) | ({"value"} if element.role in STATEFUL else set())
    return {**element.model_dump(include=kept), "near": _near(element, tree)}


def _changed(reason: str, message: str) -> DesktopFailure:
    return DesktopFailure(f"{message}; call desktop.observe again", reason=reason)


def reidentify(handle: Handle, tree: Tree, match: Match) -> ElementInfo:
    """The element of ``tree`` that is the one ``handle`` was given for, or a refusal.

    ``tree`` was read just now. Anything short of certainty fails: a different process or window,
    a look-alike, a field that became a password field, an element that is disabled.
    """
    app = tree.app
    if (app.bundle_id, app.pid, app.started_ms) != (
        handle.bundle_id,
        handle.pid,
        handle.started_ms,
    ):
        raise _changed("APP_CHANGED", "the application was restarted")
    if tree.window is None or tree.window.identity() != handle.window:
        raise _changed("WINDOW_CHANGED", "a different window is in its place")
    if tree.timed_out or handle.unstable:
        raise _changed("TREE_UNSTABLE", "the window could not be read completely")
    if match == "window":
        if tree.revision != handle.revision:
            raise _changed("STALE_REVISION", "the window changed after it was observed")
        found = [item for item in tree.elements if item.path == handle.element.path]
    else:
        same = [
            item
            for item in tree.elements
            if (item.fingerprint, item.chain) == (handle.element.fingerprint, handle.element.chain)
        ]
        if not same:
            raise _changed("ELEMENT_GONE", "the element is no longer in the window")
        if len(same) > 1 or len(handle.twins) > 1:
            # Look-alikes can only be told apart by position, and positions are only
            # comparable while every one of them is still where it was.
            if tuple(item.path for item in same) != handle.twins:
                raise _changed("AMBIGUOUS_ELEMENT", "several elements now look like that one")
            same = [item for item in same if item.path == handle.element.path]
        found = same
    if len(found) != 1 or (found[0].fingerprint, found[0].chain) != (
        handle.element.fingerprint,
        handle.element.chain,
    ):
        raise _changed("ELEMENT_CHANGED", "the element is no longer where it was")
    element = found[0]
    if element.role in STATEFUL and element.value != handle.element.value:
        raise _changed("ELEMENT_CHANGED", "the control was switched after it was observed")
    if element.secure:
        raise DesktopFailure("SUAR never types into a password field", reason="SECURE_FIELD")
    if not element.enabled:
        raise DesktopFailure("the element is disabled", reason="ELEMENT_DISABLED")
    return element
