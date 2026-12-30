"""What the desktop tools share: the helper, permission state, element handles, capture records.

Nothing here runs on its own. There is no background loop and no event hook: the helper starts
only inside a tool's ``run``, a doctor or status request, or the owner's ``suar desktop`` command.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import time
from pathlib import Path
from typing import Any, Final, Literal

from suar.clock import after
from suar.desktop.errors import DesktopFailure
from suar.desktop.helper import Helper
from suar.desktop.refs import Handles
from suar.desktop.settings import DesktopSettings
from suar.desktop.wire import Capture, Prompted, Status, Wire
from suar.errors import ToolFailure
from suar.features import Services
from suar.logs import log
from suar.redaction import redact
from suar.storage.tasks import new_id
from suar.tools.base import ToolContext

_logger = logging.getLogger("suar.desktop")
Permission = Literal["accessibility", "screen_recording"]
PERMISSIONS: Final[tuple[Permission, ...]] = ("accessibility", "screen_recording")
# After macOS says no, the same question is not asked again for this long (RB09).
DENIAL_MEMORY_SECONDS: Final = 30.0
WALK_DEADLINE_MS: Final = 8000
MAX_FRAME_BYTES: Final = 64 * 1024 * 1024
MAX_DIMENSION: Final = 4096
# The helper returns this much beyond what is shown, so that a secret is matched whole and
# scrubbed before it is clipped.
REDACTION_HEADROOM: Final = 1000
PROMPT_KEY: Final = "desktop.prompted."
EVENT_CAPTURE: Final = "desktop.capture"
WHO: Final = (
    "the app that runs SUAR: the terminal or SUAR.app that started it, which macOS may list"
    " instead of the helper"
)


def instructions(permission: str, pane: str, helper_path: str) -> str:
    name = "Accessibility" if permission == "accessibility" else "Screen Recording"
    return (
        f"{name} access is not granted. Only the owner can allow it: open {pane} and switch on"
        f" {WHO} (helper: {helper_path}). Then run `suar desktop status`. SUAR will not ask"
        " again by itself and will not work around it."
    )


class Desktop:
    def __init__(self, services: Services, settings: DesktopSettings, helper: Helper) -> None:
        self.settings = settings
        self.helper = helper
        self.handles = Handles(services.database, settings.handle_ttl_seconds)
        self._db = services.database
        self._tasks = services.tasks
        self._artifacts = services.artifacts
        self._denied: dict[str, tuple[float, DesktopFailure]] = {}
        self._last: Status | None = None
        self._checked: str | None = None

    # -- the helper --------------------------------------------------------------------------

    def bounds(self) -> dict[str, object]:
        """Limits and application lists sent with every request; the helper enforces them too."""
        return {
            "protected": list(self.settings.protected_apps),
            "allowed": list(self.settings.apps) or None,
            "max_text": self.settings.text_chars + REDACTION_HEADROOM,
            "deadline_ms": WALK_DEADLINE_MS,
        }

    async def ask[W: Wire](
        self,
        command: str,
        request: dict[str, object] | None,
        reply: type[W],
        context: ToolContext,
        scratch: Path,
    ) -> W:
        body = None if request is None else {**self.bounds(), **request}
        try:
            return await self.helper.call(
                command,
                body,
                reply,
                scratch=scratch,
                cancel=context.cancel,
                timeout_s=float(self.settings.helper_timeout_seconds),
            )
        except DesktopFailure as failure:
            raise self._explained(failure) from failure

    def look[W: Wire](self, command: str, request: dict[str, object] | None, reply: type[W]) -> W:
        """A blocking, read-only question asked while an action is being resolved."""
        body = None if request is None else {**self.bounds(), **request}
        try:
            return self.helper.probe(command, reply, body)
        except DesktopFailure as failure:
            raise self._explained(failure) from failure

    def _explained(self, failure: DesktopFailure) -> DesktopFailure:
        details = failure.details
        if details.get("reason") != "PERMISSION_REQUIRED":
            return failure
        permission = str(details.get("permission", ""))
        explained = DesktopFailure(
            instructions(permission, str(details.get("pane", "")), str(details.get("grant_to"))),
            **{**details, "next": "do not retry; tell the owner, or use another kind of tool"},
        )
        self._denied[permission] = (time.monotonic(), explained)
        log(_logger, logging.WARNING, "desktop.permission_denied", permission=permission)
        return explained

    def require(self, permission: Permission) -> None:
        """Fail at once, without starting the helper, while a recent refusal still stands."""
        remembered = self._denied.get(permission)
        if remembered is None:
            return
        when, failure = remembered
        if time.monotonic() - when > DENIAL_MEMORY_SECONDS:
            del self._denied[permission]
            return
        raise DesktopFailure(failure.message, **failure.details)

    # -- permission state (RB09) -------------------------------------------------------------

    def probe(self) -> Status:
        """Ask the helper what it may do. Looks only: this never raises a system prompt."""
        status = self.helper.probe("status", Status)
        self._last, self._checked = status, self._db.now()
        for permission in PERMISSIONS:
            if getattr(status.permissions, permission).granted:
                self._denied.pop(permission, None)
        return status

    def status(self) -> dict[str, object]:
        """Last known state for ``suar system status``. Cheap: it never starts the helper."""
        row = self._db.one("SELECT count(*) AS n, max(captured_utc) AS last FROM desktop_captures")
        body: dict[str, object] = {
            "helper": "built" if self.helper.built() else "missing",
            "checked_utc": self._checked,
            "captures": int(row["n"]) if row else 0,
            "last_capture_utc": row["last"] if row else None,
            "background_capture": False,
        }
        for permission in PERMISSIONS:
            known = self._last and getattr(self._last.permissions, permission).granted
            body[permission] = "unknown" if self._last is None else "granted" if known else "denied"
        return body

    def describe(self) -> dict[str, object]:
        """Fresh state with what the owner has to do, for ``suar desktop status``."""
        if not self.helper.built():
            return {"helper": "missing", "fix": "run scripts/build_helper.sh desktop"}
        status = self.probe()
        todo = [
            instructions(permission, grant.pane, status.helper.path)
            for permission in PERMISSIONS
            if not (grant := getattr(status.permissions, permission)).granted
        ]
        if status.session.locked:
            todo.append("The screen is locked: unlock it before a desktop task can act.")
        return {**status.model_dump(), "todo": todo}

    def doctor(self) -> list[dict[str, object]]:
        if not self.helper.built():
            detail = "not built; run scripts/build_helper.sh desktop"
            return [{"check": "desktop.helper", "status": "FAIL", "detail": detail}]
        try:
            status = self.probe()
        except ToolFailure as error:
            return [{"check": "desktop.helper", "status": "FAIL", "detail": error.message}]
        rows: list[dict[str, object]] = [
            {
                "check": "desktop.helper",
                "status": "PASS",
                "detail": f"{status.helper.path} on macOS {status.os_version}",
            }
        ]
        for permission in PERMISSIONS:
            grant = getattr(status.permissions, permission)
            rows.append(
                {
                    "check": f"desktop.{permission}",
                    "status": "PASS" if grant.granted else "FAIL",
                    "detail": "granted"
                    if grant.granted
                    else f"not granted; the owner allows it in {grant.pane} for {WHO}",
                }
            )
        return rows

    async def prompt(self, permission: Permission, *, again: bool) -> dict[str, object]:
        """Raise the macOS prompt once, at the owner's request, and remember that it was shown."""
        status = await asyncio.to_thread(self.probe)
        grant = getattr(status.permissions, permission)
        if grant.granted:
            return {"permission": permission, "granted": True, "prompted": False}
        todo = instructions(permission, grant.pane, status.helper.path)
        key = PROMPT_KEY + permission
        shown = self._db.get_meta(key)
        now = self._db.clock().timestamp()
        if shown and not again and now - float(shown) < self.settings.prompt_cooldown_seconds:
            return {
                "permission": permission,
                "granted": False,
                "prompted": False,
                "reason": "macOS was already asked to show this prompt; it does not show a"
                " refused prompt twice",
                "todo": todo,
            }
        self._db.set_meta(key, str(now))
        answer = await asyncio.to_thread(
            self.helper.probe, "request", Prompted, argument=permission
        )
        log(_logger, logging.INFO, "desktop.permission_prompted", permission=permission)
        return {
            "permission": permission,
            "granted": answer.granted,
            "prompted": True,
            "todo": None if answer.granted else todo,
        }

    # -- captures ----------------------------------------------------------------------------

    def announce(self, context: ToolContext, payload: dict[str, object]) -> None:
        """The visible record: one event for every attempt to look at the screen."""
        self._tasks.emit(
            EVENT_CAPTURE, payload, task_id=context.task_id, action_id=context.action_id
        )

    def keep(self, capture: Capture, context: ToolContext, file: Path) -> dict[str, Any]:
        """Move a frame from the helper's scratch file into the artifact store, with its expiry."""
        if capture.frame.path != str(file):
            raise DesktopFailure("the helper named a file it was not given", reason="HELPER_FAILED")
        frame = _read_frame(file)
        expires = after(self._db.clock(), self.settings.frame_ttl_seconds)
        kept = [self._store(frame, "image/png", f"screen:{context.action_id}", context)]
        if capture.ocr is not None:
            text = redact(capture.ocr.model_dump_json()).encode()
            kept.append(
                self._store(text, "application/json", f"screen-text:{context.action_id}", context)
            )
        source = capture.frame.source.model_dump(exclude_none=True)
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE artifact_refs SET expires_utc=? WHERE task_id=? AND purpose IN (?,?)",
                (
                    expires,
                    context.task_id,
                    f"screen:{context.action_id}",
                    f"screen-text:{context.action_id}",
                ),
            )
            connection.execute(
                "INSERT INTO desktop_captures(id,task_id,action_id,artifact_id,sha256,target_json,"
                "width,height,scale,captured_utc,expires_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    new_id("cap"),
                    context.task_id,
                    context.action_id,
                    kept[0],
                    self._artifacts.describe(kept[0])["sha256"],
                    json.dumps(source, ensure_ascii=False),
                    capture.frame.width,
                    capture.frame.height,
                    capture.frame.scale,
                    self._db.now(),
                    expires,
                ),
            )
        return {"artifacts": kept, "expires_utc": expires, "source": source}

    def _store(self, data: bytes, mime: str, purpose: str, context: ToolContext) -> str:
        return self._artifacts.put(
            data, mime=mime, task_id=context.task_id, action_id=context.action_id, purpose=purpose
        )

    def captures(self, limit: int) -> list[dict[str, object]]:
        rows = self._db.all(
            "SELECT * FROM desktop_captures ORDER BY captured_utc DESC LIMIT ?", limit
        )
        return [
            {
                "id": row["id"],
                "task_id": row["task_id"],
                "action_id": row["action_id"],
                "artifact_id": row["artifact_id"],
                "target": json.loads(row["target_json"]),
                "pixels": [row["width"], row["height"]],
                "captured_utc": row["captured_utc"],
                "expires_utc": row["expires_utc"],
                "removed_utc": row["removed_utc"],
            }
            for row in rows
        ]

    # -- upkeep ------------------------------------------------------------------------------

    def daily(self) -> None:
        """Forget expired handles and release frames past their time. Starts no helper."""
        now = self._db.now()
        self.handles.prune()
        with self._db.tx() as connection:
            due = self._db.all(
                "SELECT id,task_id,action_id FROM desktop_captures"
                " WHERE removed_utc IS NULL AND expires_utc<=?",
                now,
            )
            for row in due:
                connection.execute(
                    "DELETE FROM artifact_refs WHERE task_id=? AND purpose IN (?,?)",
                    (
                        row["task_id"],
                        f"screen:{row['action_id']}",
                        f"screen-text:{row['action_id']}",
                    ),
                )
                connection.execute(
                    "UPDATE desktop_captures SET removed_utc=? WHERE id=?", (now, row["id"])
                )
        if due:
            # The store deletes what nothing refers to any more.
            self._artifacts.gc()
            log(_logger, logging.INFO, "desktop.frames_expired", count=len(due))


def _read_frame(file: Path) -> bytes:
    """The bytes of a regular file, never following a link the helper may have left there."""
    try:
        descriptor = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise DesktopFailure("the captured frame is not a file", reason="HELPER_FAILED")
            data = stream.read(MAX_FRAME_BYTES + 1)
    except OSError as error:
        raise DesktopFailure("the captured frame cannot be read", reason="HELPER_FAILED") from error
    if len(data) > MAX_FRAME_BYTES:
        raise DesktopFailure("the captured frame is too large to keep", reason="TOO_LARGE")
    return data
