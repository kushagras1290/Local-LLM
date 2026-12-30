"""One confined browser for one task, and what SUAR knows about its page (B20).

Nothing here outlives the task: the profile directory is new, holds no owner cookie or login, and
is deleted with the session. Between actions the proxy is shut and scripts are stopped, so a page
that is waiting for an approval cannot load, send or run anything.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import ipaddress
import os
import shutil
import signal
import stat
import time
from collections.abc import AsyncIterator, Coroutine, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import urlsplit

from suar.browser.launch import SWITCHES, kill_all, write_launcher
from suar.browser.page import (
    DESCRIBE_JS,
    INTERACTIVE,
    SIGNALS_JS,
    SNAPSHOT_JS,
    Element,
    safe_name,
    same_element,
    signature,
)
from suar.browser.proxy import USER, EgressProxy, Gate
from suar.browser.settings import BrowserSettings
from suar.errors import ToolFailure
from suar.research.net import Egress, is_public

if TYPE_CHECKING:
    from playwright.async_api import (
        BrowserContext,
        CDPSession,
        Download,
        Frame,
        Locator,
        Page,
        Request,
        Response,
        Route,
    )
    from playwright.async_api._context_manager import PlaywrightContextManager

LAUNCH_MS: Final = 20_000
STEP_MS: Final = 10_000
TOUCH_MS: Final = 5_000
CLOSE_SECONDS: Final = 5.0
MAX_ELEMENTS: Final = 12
MAX_MATCHES: Final = 400
MAX_NOTED: Final = 10
POLL_SECONDS: Final = 0.1
DOWNLOAD_START_SECONDS: Final = 3.0
VIEWPORT: Final = {"width": 1280, "height": 800}
ROLES: Final = (
    "button", "link", "textbox", "searchbox", "checkbox", "radio", "combobox", "option", "tab",
    "menuitem", "switch", "heading", "listitem", "row", "cell", "img", "dialog", "form",
    "navigation", "main", "article",
)  # fmt: skip
By = Literal["role", "text", "label", "test_id", "interactive"]
_SKIPPED_TYPES: Final = frozenset(("media", "font"))
_BLOCKED_ERRORS: Final = (
    "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_BLOCKED_BY_CLIENT",
    "ERR_ADDRESS_UNREACHABLE",
    "ERR_ABORTED",
    "ERR_FAILED",
    "ERR_EMPTY_RESPONSE",
)


@dataclass(frozen=True, slots=True)
class Landing:
    """Where a navigation ended."""

    status: int
    url: str
    download: bool = False


@dataclass(slots=True)
class Effects:
    """What an interaction was seen to cause. ``sent`` is false until the page was touched."""

    sent: bool = False
    navigated: bool = False
    stalled: bool = False
    unfinished: list[str] = field(default_factory=list)


class Session:
    def __init__(self, session_id: str, task_id: str, folder: Path, settings: BrowserSettings):
        self.id = session_id
        self.task_id = task_id
        self.folder = folder
        self.proxy = EgressProxy()
        self.generation = 0
        self.url = "about:blank"
        self.wall: str | None = None
        self.dead: str | None = None
        self.spent = 0
        self.last_used = time.monotonic()
        self.busy = asyncio.Lock()
        self.submitted: list[dict[str, object]] = []
        self.popups: list[str] = []
        self._settings = settings
        self._elements: dict[str, Element] = {}
        self._counter = 0
        self._gate: Gate | None = None
        self._requests = 0
        self._pending: dict[Request, str] = {}
        self._downloads: list[Download] = []
        self._manager: PlaywrightContextManager | None = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._cdp: CDPSession | None = None
        self._driver_pid: int | None = None
        self._closing = False

    # -- lifecycle ---------------------------------------------------------------------------

    async def start(
        self, chromium: Path, browsers: Path, state: Path, switches: tuple[str, ...]
    ) -> None:
        from playwright.async_api import async_playwright

        for name in ("profile", "downloads", "tmp", "home"):
            (self.folder / name).mkdir(mode=0o700, parents=True)
        port = await self.proxy.start()
        launcher = write_launcher(self.folder, chromium, browsers, state, port)
        self._manager = async_playwright()
        driver = await self._manager.start()
        self._driver_pid = _driver_pid(self._manager)
        self._context = await driver.chromium.launch_persistent_context(
            self.folder / "profile",
            executable_path=launcher,
            headless=True,
            # The Seatbelt profile around the whole browser takes the place of Chromium's own.
            chromium_sandbox=False,
            env={
                "HOME": str(self.folder / "home"),
                "TMPDIR": str(self.folder / "tmp"),
                # Chromium on macOS ignores TMPDIR and reads this name instead.
                "MAC_CHROMIUM_TMPDIR": str(self.folder / "tmp"),
                "PATH": "/usr/bin:/bin",
            },
            args=[*SWITCHES, *switches],
            proxy={
                "server": f"http://127.0.0.1:{port}",
                "username": USER,
                "password": self.proxy.token,
            },
            accept_downloads=True,
            downloads_path=self.folder / "downloads",
            service_workers="block",
            viewport={"width": VIEWPORT["width"], "height": VIEWPORT["height"]},
            locale="en-US",
            timeout=LAUNCH_MS,
        )
        self._context.set_default_timeout(STEP_MS)
        self._context.on("close", self._on_closed)
        self._context.on("page", self._on_page)
        await self._context.route("**/*", self._route)
        pages = self._context.pages
        self._page = pages[0] if pages else await self._context.new_page()
        self._page.on("framenavigated", self._on_navigated)
        self._page.on("crash", lambda _: self._died("PAGE_CRASHED"))
        self._page.on("download", self._downloads.append)
        self._page.on("request", self._on_request)
        self._page.on("requestfinished", self._on_done)
        self._page.on("requestfailed", self._on_done)
        self._page.on("response", self._on_response)
        self._cdp = await self._context.new_cdp_session(self._page)
        await self._scripts(False)

    async def close(self) -> int:
        """Stop the browser and remove every trace. Returns the processes that had to be killed."""
        from playwright.async_api import Error as PageError

        self._closing = True
        stopped = False
        with contextlib.suppress(PageError, TimeoutError, OSError):
            async with asyncio.timeout(CLOSE_SECONDS):
                if self._context is not None:
                    await self._context.close()
        with contextlib.suppress(PageError, TimeoutError, OSError):
            async with asyncio.timeout(CLOSE_SECONDS):
                if self._manager is not None:
                    await self._manager.__aexit__()
                stopped = True
        await self.proxy.close()
        left = await kill_all(str(self.folder))
        if not stopped and self._driver_pid is not None:
            # A driver that would not stop is still our child, so the number is still its own.
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(self._driver_pid, signal.SIGKILL)
                left += 1
        shutil.rmtree(self.folder, ignore_errors=True)
        return left

    def _died(self, reason: str) -> None:
        if not self._closing and self.dead is None:
            self.dead = reason

    def _on_closed(self, _: object) -> None:
        self._died("BROWSER_CRASHED")

    @property
    def page(self) -> Page:
        if self._page is None or self.dead is not None:
            raise ToolFailure("the browser stopped; open the page again", reason="BROWSER_CRASHED")
        return self._page

    # -- what the page does on its own -------------------------------------------------------

    def _on_navigated(self, frame: Frame) -> None:
        if self._page is not None and frame == self._page.main_frame:
            self.generation += 1
            self.url = frame.url
            self.wall = None
            self._elements.clear()

    async def _on_page(self, page: Page) -> None:
        """A page may not open more pages: a popup is closed and named, never followed."""
        from playwright.async_api import Error as PageError

        if page is self._page:
            return
        if len(self.popups) < MAX_NOTED:
            self.popups.append(page.url[:300])
        with contextlib.suppress(PageError):
            await page.close()

    def _on_request(self, request: Request) -> None:
        self._pending[request] = f"{request.method} {_brief(request.url)}"

    def _on_done(self, request: Request) -> None:
        self._pending.pop(request, None)

    def _on_response(self, response: Response) -> None:
        method = response.request.method
        if method != "GET" and len(self.submitted) < MAX_NOTED:
            self.submitted.append(
                {"method": method, "url": _brief(response.url), "status": response.status}
            )

    async def _route(self, route: Route) -> None:
        """First look at every request. The proxy decides again, by resolved address."""
        from playwright.async_api import Error as PageError

        reason = self._refusal(route.request)
        with contextlib.suppress(PageError):
            if reason is None:
                await route.continue_()
            else:
                # "aborted" leaves the current document in place instead of an error page.
                await route.abort("aborted" if reason == "NETWORK_CLOSED" else "blockedbyclient")

    def _refusal(self, request: Request) -> str | None:
        gate = self._gate
        if gate is None:
            return "NETWORK_CLOSED"
        parts = urlsplit(request.url)
        if parts.scheme not in ("http", "https"):
            return self._note(request.url, "DESTINATION_BLOCKED")
        self._requests += 1
        if self._requests > self._settings.max_requests:
            return self._note(parts.netloc, "REQUEST_LIMIT")
        kind = request.resource_type
        if kind in _SKIPPED_TYPES or (kind == "image" and not self._settings.load_images):
            return "SKIPPED"
        if parts.scheme == "http" and not gate.plain_http:
            return self._note(parts.netloc, "HTTPS_DOWNGRADE")
        if not _may_reach(gate.egress, parts.hostname or "", parts.port or _PORTS[parts.scheme]):
            return self._note(parts.netloc, "DESTINATION_BLOCKED")
        return None

    def _note(self, host: str, reason: str) -> str:
        self.proxy.note(_brief(host), reason)
        return reason

    # -- one action --------------------------------------------------------------------------

    @contextlib.asynccontextmanager
    async def acting(
        self, egress: Egress | None, *, allowance: int = 0, plain_http: bool = False
    ) -> AsyncIterator[None]:
        """Hold the page for one action. Without ``egress`` the action cannot use the network."""
        async with self.busy:
            self.submitted, self.popups, self._requests, self.spent = [], [], 0, 0
            self.proxy.blocked = []
            gate = None
            if egress is not None:
                gate = self._gate = self.proxy.open(
                    egress, allowance=allowance, plain_http=plain_http
                )
            try:
                await self._scripts(True)
                yield
            finally:
                self.spent = gate.used if gate is not None else 0
                self._gate = None
                self.proxy.shut()
                self.last_used = time.monotonic()
                self._clear_downloads()
                await self._scripts(False)

    async def _scripts(self, running: bool) -> None:
        """Stop the page's scripts between actions, so nothing runs while nobody is watching."""
        from playwright.async_api import Error as PageError

        if self._cdp is not None and self.dead is None:
            with contextlib.suppress(PageError):
                await self._cdp.send("Emulation.setScriptExecutionDisabled", {"value": not running})

    def blocked(self) -> list[dict[str, str]]:
        return list(self.proxy.blocked)

    # -- navigation --------------------------------------------------------------------------

    async def navigate(self, url: str) -> Landing:
        from playwright.async_api import Error as PageError
        from playwright.async_api import TimeoutError as PageTimeout

        try:
            response = await self._within_budget(self.page.goto(url, wait_until="domcontentloaded"))
        except PageTimeout as error:
            raise ToolFailure(f"{_host(url)} took too long", reason="TIMEOUT") from error
        except PageError as error:
            if self._downloads or "Download is starting" in str(error):
                return Landing(200, url, download=True)
            raise self._failure(url, str(error)) from error
        await self.settle()
        status = response.status if response is not None else 200
        if self.exhausted:
            raise self.too_large()
        return Landing(status, self.page.url)

    @property
    def exhausted(self) -> bool:
        return self._gate is not None and self._gate.exhausted

    def too_large(self) -> ToolFailure:
        limit = self._gate.allowance if self._gate is not None else 0
        return ToolFailure(f"the page needs more than {limit} bytes", reason="TOO_LARGE")

    async def _within_budget[T](self, work: Coroutine[Any, Any, T]) -> T:
        """Stop waiting as soon as the transfer allowance is used: nothing more can arrive."""
        job = asyncio.ensure_future(work)
        try:
            while not job.done():
                await asyncio.wait({job}, timeout=POLL_SECONDS)
                if self.exhausted and not job.done():
                    raise self.too_large()
            return job.result()
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    def _failure(self, url: str, detail: str) -> ToolFailure:
        if self.exhausted:
            return self.too_large()
        refused = self.blocked()
        if refused and any(code in detail for code in _BLOCKED_ERRORS):
            last = refused[-1]
            if last["reason"] in ("DNS_FAILURE", "NETWORK_FAILURE"):
                return ToolFailure(f"cannot reach {last['host']}", reason=last["reason"])
            return ToolFailure(
                f"{last['host']} may not be reached from this task",
                reason="DESTINATION_BLOCKED",
                why=last["reason"],
            )
        if "ERR_CERT" in detail or "ERR_SSL" in detail:
            return ToolFailure(f"cannot connect securely to {_host(url)}", reason="TLS_FAILURE")
        return ToolFailure(f"connection to {_host(url)} failed", reason="NETWORK_FAILURE")

    async def settle(self) -> None:
        """Give scripts a bounded time to finish drawing the page."""
        from playwright.async_api import TimeoutError as PageTimeout

        limit = self._settings.settle_ms
        if limit <= 0:
            return
        started = time.monotonic()
        with contextlib.suppress(PageTimeout):
            await self.page.wait_for_load_state("load", timeout=limit)
            left = limit - (time.monotonic() - started) * 1000
            await self.page.wait_for_load_state("networkidle", timeout=max(1.0, left))

    # -- reading -----------------------------------------------------------------------------

    async def signals(self) -> dict[str, object]:
        found: dict[str, object] = await self.page.evaluate(SIGNALS_JS)
        return found

    async def snapshot(self) -> tuple[str, bool]:
        """The document as a reader sees it: rendered, without hidden parts."""
        copy: dict[str, Any] = await self.page.evaluate(SNAPSHOT_JS)
        return str(copy["html"]), bool(copy["complete"])

    async def title(self) -> str:
        return (await self.page.title())[:300]

    async def screenshot(self, *, full_page: bool) -> tuple[bytes, str]:
        limit = self._settings.max_screenshot_bytes
        for kind, mime, quality in (("png", "image/png", None), ("jpeg", "image/jpeg", 60)):
            image = await self.page.screenshot(
                type=kind,  # type: ignore[arg-type]
                quality=quality,
                full_page=full_page,
                animations="disabled",
                caret="hide",
            )
            if len(image) <= limit:
                return image, mime
        raise ToolFailure(f"the screenshot is larger than {limit} bytes", reason="TOO_LARGE")

    # -- elements ----------------------------------------------------------------------------

    def _locator(self, by: str, value: str, name: str) -> Locator:
        page = self.page
        if by == "role":
            return page.get_by_role(value, name=name or None)  # type: ignore[arg-type]
        if by == "text":
            return page.get_by_text(value)
        if by == "label":
            return page.get_by_label(value)
        if by == "test_id":
            return page.get_by_test_id(value)
        return page.locator(INTERACTIVE)

    async def find(self, by: By, value: str, name: str) -> tuple[list[Element], int]:
        """Describe what matches, and remember each element until the page navigates."""
        generation = self.generation
        rows: list[dict[str, object]] = await self._locator(by, value, name).evaluate_all(
            f"(all) => ({DESCRIBE_JS})(all.slice(0, {MAX_MATCHES}))"
        )
        visible = [row for row in rows if row.get("visible")]
        found: list[Element] = []
        marks = [signature(row) for row in visible]
        total, seen = collections.Counter(marks), collections.Counter[str]()
        for row, mark in zip(visible[:MAX_ELEMENTS], marks, strict=False):
            seen[mark] += 1
            self._counter += 1
            index = row.pop("index")
            assert isinstance(index, int)  # noqa: S101 - set by the script above
            twin = (seen[mark], total[mark])
            element = Element(f"e{self._counter}", generation, by, value, name, index, row, twin)
            self._elements[element.ref] = element
            found.append(element)
        return found, len(visible)

    def element(self, ref: str) -> Element:
        element = self._elements.get(ref)
        if element is None or element.generation != self.generation:
            raise ToolFailure(
                f"no element {ref!r} on the current page; run browser.find again",
                reason="ELEMENT_UNKNOWN",
            )
        return element

    async def _resolve(self, element: Element) -> Locator:
        """The same element, or a refusal: the page may have changed since it was described."""
        from playwright.async_api import Error as PageError

        self.element(element.ref)
        locator = self._locator(element.by, element.value, element.name).nth(element.index)
        try:
            rows: list[dict[str, object]] = await locator.evaluate_all(DESCRIBE_JS)
        except PageError:
            rows = []
        if not same_element(element, rows[0] if rows else None):
            raise ToolFailure(
                f"{element.ref} is no longer the element that was found; run browser.find again",
                reason="ELEMENT_CHANGED",
            )
        return locator

    async def click(self, element: Element, effects: Effects) -> None:
        from playwright.async_api import Error as PageError

        locator = await self._resolve(element)
        try:
            await locator.click(trial=True)
        except PageError as error:
            raise ToolFailure(
                f"{element.ref} cannot be clicked: it is hidden, covered or disabled",
                reason="NOT_ACTIONABLE",
            ) from error
        generation = self.generation
        effects.sent = True
        with self._delivering(effects):
            await locator.click(timeout=TOUCH_MS)
        await self._aftermath(generation, effects)

    async def fill(self, element: Element, text: str, submit: bool, effects: Effects) -> None:
        from playwright.async_api import Error as PageError

        locator = await self._resolve(element)
        try:
            ready = await locator.is_visible() and await locator.is_editable()
        except PageError:
            ready = False
        if not ready:
            raise ToolFailure(f"{element.ref} cannot be typed into", reason="NOT_ACTIONABLE")
        generation = self.generation
        effects.sent = True
        with self._delivering(effects):
            await locator.fill(text, timeout=TOUCH_MS)
            if submit:
                await locator.press("Enter", timeout=TOUCH_MS)
        await self._aftermath(generation, effects)

    @contextlib.contextmanager
    def _delivering(self, effects: Effects) -> Iterator[None]:
        """Playwright also waits for what a touch set off; a site that never answers ends that
        wait, and what is still unanswered is reported instead."""
        from playwright.async_api import TimeoutError as PageTimeout

        try:
            yield
        except PageTimeout:
            effects.stalled = True

    async def _aftermath(self, generation: int, effects: Effects) -> None:
        """Wait for what the interaction started, then say what is still in the air."""
        await asyncio.sleep(POLL_SECONDS)
        await self.settle()
        effects.navigated = self.generation != generation
        effects.unfinished = [
            text for text in self._pending.values() if not text.startswith("GET ")
        ]
        if effects.stalled and not effects.unfinished:
            raise ToolFailure("the page did not respond to the touch", reason="TIMEOUT")

    # -- downloads ---------------------------------------------------------------------------

    async def take_download(self, *, expected: bool) -> dict[str, object] | None:
        """The file a navigation or click started, read into memory within the size limit."""
        from playwright.async_api import Error as PageError

        waited = 0.0
        while expected and not self._downloads and waited < DOWNLOAD_START_SECONDS:
            await asyncio.sleep(POLL_SECONDS)
            waited += POLL_SECONDS
        if not self._downloads:
            return None
        download, limit = self._downloads[0], self._settings.max_download_bytes
        large = ToolFailure(f"the download is larger than {limit} bytes", reason="TOO_LARGE")
        waiter = asyncio.ensure_future(download.failure())
        try:
            while not waiter.done():
                await asyncio.wait({waiter}, timeout=POLL_SECONDS)
                if _folder_bytes(self.folder / "downloads") > limit:
                    raise large
            if waiter.result() is not None:
                if self._gate is not None and self._gate.exhausted:
                    raise large
                raise ToolFailure("the download did not complete", reason="INCOMPLETE")
            path = Path(await download.path())
            if _folder_bytes(path.parent) > limit:
                raise large
            data = await asyncio.to_thread(_read_download, path, self.folder / "downloads", limit)
            if len(data) > limit:
                raise large
        except (PageError, OSError) as error:
            raise ToolFailure("the download did not complete", reason="INCOMPLETE") from error
        finally:
            waiter.cancel()
            with contextlib.suppress(PageError):
                await download.cancel()
        return {
            "data": data,
            "filename": safe_name(download.suggested_filename),
            "url": _brief(download.url),
        }

    def _clear_downloads(self) -> None:
        self._downloads.clear()
        for item in (self.folder / "downloads").glob("*"):
            with contextlib.suppress(OSError):
                item.unlink()


_PORTS: Final = {"http": 80, "https": 443}


def _may_reach(egress: Egress, host: str, port: int) -> bool:
    """What can be told from the URL alone. Names are resolved and checked by the proxy."""
    if (host, port) in egress.loopback:
        return True
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return egress.allows_host(host)
    return (egress.allow_private or is_public(literal)) and egress.allows_host(host)


def _host(url: str) -> str:
    return urlsplit(url).hostname or "the site"


def _brief(url: str) -> str:
    """A URL short enough for a receipt, without its query: that part can carry what was typed."""
    return url.split("?", 1)[0].split("#", 1)[0][:300]


def _read_download(path: Path, folder: Path, limit: int) -> bytes:
    """The browser is not trusted to name the file: only a regular file of its own download
    folder is read, and never through a link."""
    if path.parent.resolve() != folder.resolve():
        raise OSError("the download is outside its folder")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError("the download is not a regular file")
        return stream.read(limit + 1)


def _folder_bytes(folder: Path) -> int:
    total = 0
    for item in folder.glob("*"):
        with contextlib.suppress(OSError):
            total += item.stat().st_size
    return total


def _driver_pid(manager: object) -> int | None:
    """Playwright does not publish its driver's pid; without it a hung driver cannot be killed."""
    process = getattr(getattr(getattr(manager, "_client", None), "_transport", None), "_proc", None)
    pid = getattr(process, "pid", None)
    return pid if isinstance(pid, int) else None
