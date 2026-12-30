"""Which task has a browser, and when it is taken away (B20).

A session belongs to one task and dies with it: when the task ends or is cancelled, when it has
sat idle too long, when the browser crashes, and when the supervisor stops. Whatever a previous
supervisor left behind is killed and deleted before the first new session starts.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import shutil
import time
from collections.abc import Callable, Coroutine
from typing import Any, Final

from suar.browser.launch import find_chromium, kill_all
from suar.browser.session import Session
from suar.browser.settings import BrowserSettings
from suar.errors import NotFound, ToolFailure
from suar.logs import log
from suar.paths import AppPaths
from suar.policy.scope import Scope
from suar.research.net import Egress, cancellable
from suar.storage.tasks import TERMINAL, TaskStore, new_id

_logger = logging.getLogger("suar.browser")
REAP_SECONDS: Final = 5.0
# Left for the tool to report and release after the page work was stopped.
MARGIN_SECONDS: Final = 2.0
EgressFor = Callable[[Scope], Egress]


def scope_egress(scope: Scope) -> Egress:
    return Egress(hosts=scope.network.hosts, allow_private=scope.network.allow_private)


class Sessions:
    def __init__(
        self,
        settings: BrowserSettings,
        paths: AppPaths,
        tasks: TaskStore,
        *,
        egress: EgressFor = scope_egress,
        switches: tuple[str, ...] = (),
    ) -> None:
        self.settings = settings
        self.egress = egress
        self.root = paths.staging / "browser"
        self._paths = paths
        self._tasks = tasks
        self._switches = switches
        self._sessions: dict[str, Session] = {}
        self._swept = False
        self._wake = asyncio.Event()
        self.killed = 0

    def peek(self, task_id: str) -> Session | None:
        session = self._sessions.get(task_id)
        return session if session is not None and session.dead is None else None

    def require(self, task_id: str) -> Session:
        session = self.peek(task_id)
        if session is None:
            raise ToolFailure(
                "this task has no open page; use browser.open first", reason="NO_PAGE"
            )
        return session

    def summary(self) -> dict[str, object]:
        return {
            "sessions": [
                {"task_id": s.task_id, "url": s.url[:300], "idle_seconds": self._idle(s)}
                for s in self._sessions.values()
            ],
            "killed_leftovers": self.killed,
        }

    @staticmethod
    def _idle(session: Session) -> int:
        return int(time.monotonic() - session.last_used)

    # -- lifecycle ---------------------------------------------------------------------------

    async def acquire(self, task_id: str) -> Session:
        """This task's browser, started on first use."""
        from playwright.async_api import Error as PageError

        await self.sweep()
        existing = self._sessions.get(task_id)
        if existing is not None and existing.dead is None:
            return existing
        if existing is not None:
            await self.close(task_id, existing.dead or "BROWSER_CRASHED")
        if len(self._sessions) >= self.settings.max_sessions:
            raise ToolFailure(
                "too many browser sessions are open; try again later", reason="BROWSER_BUSY"
            )
        browsers = self.settings.browsers()
        chromium = find_chromium(browsers)
        session_id = new_id("bs")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        session = Session(session_id, task_id, self.root / session_id, self.settings)
        self._sessions[task_id] = session
        try:
            await session.start(chromium, browsers, self._paths.root, self._switches)
        except (PageError, OSError, TimeoutError) as error:
            await self.close(task_id, "START_FAILED")
            log(_logger, logging.ERROR, "browser.start_failed", error=type(error).__name__)
            raise ToolFailure(
                "the browser could not be started", reason="BROWSER_FAILED"
            ) from error
        self._tasks.emit("browser.opened", {"session": session_id}, task_id=task_id)
        return session

    async def close(self, task_id: str, reason: str) -> None:
        session = self._sessions.pop(task_id, None)
        if session is None:
            return
        left = await session.close()
        self.killed += left
        # Staging stays empty between tasks; this fails harmlessly while another session lives.
        with contextlib.suppress(OSError):
            self.root.rmdir()
        log(_logger, logging.INFO, "browser.closed", task_id=task_id, reason=reason, killed=left)
        with contextlib.suppress(NotFound):
            self._tasks.emit(
                "browser.closed", {"session": session.id, "reason": reason}, task_id=task_id
            )

    async def close_all(self) -> None:
        for task_id in list(self._sessions):
            await self.close(task_id, "SUPERVISOR_STOPPED")

    async def sweep(self) -> None:
        """Once per supervisor: nothing started before it may still be running."""
        if self._swept:
            return
        self._swept = True
        if self.root.is_dir():
            self.killed += await kill_all(str(self.root) + "/")
            await asyncio.to_thread(shutil.rmtree, self.root, True)

    def notify(self) -> None:
        self._wake.set()

    async def watch(self) -> None:
        await self.sweep()
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), REAP_SECONDS)
            self._wake.clear()
            await self.reap()

    async def reap(self) -> None:
        for task_id, session in list(self._sessions.items()):
            if session.busy.locked():
                continue
            try:
                ended = self._tasks.get(task_id)["state"] in TERMINAL
            except NotFound:
                ended = True
            if ended:
                await self.close(task_id, "TASK_ENDED")
            elif session.dead is not None:
                await self.close(task_id, session.dead)
            elif self._idle(session) > self.settings.idle_seconds:
                await self.close(task_id, "IDLE")

    # -- running page work -------------------------------------------------------------------

    async def perform[T](
        self,
        task_id: str,
        work: Coroutine[Any, Any, T],
        *,
        timeout_ms: int,
        cancel: asyncio.Event,
    ) -> T:
        """Bound page work in time and tie it to the task. Cancelling closes the browser."""
        from playwright.async_api import Error as PageError

        limit = max(1.0, timeout_ms / 1000 - MARGIN_SECONDS)
        try:
            async with asyncio.timeout(limit):
                done: T = await cancellable(work, cancel)
                return done
        except TimeoutError as error:
            raise ToolFailure("the page took too long", reason="TIMEOUT") from error
        except ToolFailure as error:
            if error.details.get("reason") == "CANCELLED":
                await self.close(task_id, "CANCELLED")
            raise
        except PageError as error:
            session = self._sessions.get(task_id)
            gone = type(error).__name__ == "TargetClosedError"
            if session is not None and (session.dead is not None or gone):
                await self.close(task_id, session.dead or "BROWSER_CRASHED")
                raise ToolFailure(
                    "the browser stopped; open the page again", reason="BROWSER_CRASHED"
                ) from error
            raise ToolFailure("the page could not be handled", reason="PAGE_ERROR") from error
