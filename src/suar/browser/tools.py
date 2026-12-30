"""Browser tools (B20, P3-03). Reading is READ; touching a page is EXTERNAL.

A click on a plain link is carried out as a navigation to the link's address, so it can do no
more than ``browser.open`` and stays READ. Every other click, and all typing, is EXTERNAL: only
the page knows what its scripts do with it, so each one needs the owner's approval of that exact
element on that exact page.
"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Coroutine
from typing import Annotated, Any, ClassVar, Self

from pydantic import Field, model_validator

from suar.browser.manager import Sessions
from suar.browser.page import HANDOFF, HARD_WALLS, TEASER_CHARS, WALL_TEXT, Element, classify
from suar.browser.session import ROLES, By, Effects, Landing, Session
from suar.errors import ToolFailure
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.research.extract import extract
from suar.research.net import FetchBlocked, normalize_url
from suar.research.search import host_of
from suar.research.service import Research
from suar.storage.db import Database
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult

MIN_PAGE_BYTES = 200_000
PASSAGES = 4
OPEN_TIMEOUT_MS = 60_000
LOCAL_TIMEOUT_MS = 20_000
_STATUS_REASONS = {403: "SITE_REFUSED", 404: "NOT_FOUND", 429: "RATE_LIMITED"}
Text = Annotated[str, Field(min_length=1, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")]
Ref = Annotated[str, Field(pattern=r"^e[1-9][0-9]{0,5}$")]


class _BrowserTool[ArgsT: Arguments](Tool[ArgsT]):
    # Loaded with no login and no cookie of the owner's: anyone could have fetched the same.
    output = "public"
    tags = ("web", "browser")

    def __init__(self, sessions: Sessions, research: Research, database: Database) -> None:
        self._sessions = sessions
        self._research = research
        self._db = database

    def _outside(self, url: str, context: ToolContext) -> tuple[str, ...]:
        allowed = self._sessions.egress(context.scope).allows_host(host_of(url))
        return () if allowed else ("HOST_NOT_ALLOWED",)

    def _allowance(self, prepared: Prepared) -> int:
        limit = prepared.budget.get("fetched_bytes", 0)
        if limit < MIN_PAGE_BYTES:
            raise ToolFailure("the task has used its download budget", reason="BUDGET_EXHAUSTED")
        return limit

    async def _stage(
        self, session: Session, context: ToolContext, expected: bool
    ) -> ToolResult | None:
        """Keep a file the page started downloading. It is stored, never opened or run."""
        found = await session.take_download(expected=expected)
        if found is None:
            return None
        data = found.pop("data")
        assert isinstance(data, bytes)  # noqa: S101 - read by take_download
        artifact = context.artifacts.put(
            data,
            mime="application/octet-stream",
            task_id=context.task_id,
            purpose=f"download {found['filename']}",
            action_id=context.action_id,
        )
        observation: dict[str, object] = {
            "download": {
                **found,
                "artifact_id": artifact,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            },
            "note": "the file was stored as an artifact; it was not opened or run",
        }
        return ToolResult(
            "SUCCEEDED", observation, (artifact,), usage={"fetched_bytes": session.spent}
        )

    async def _read(
        self, session: Session, status: int, question: str, context: ToolContext
    ) -> dict[str, object]:
        """Turn the rendered page into a stored source and citable passages, or name its wall."""
        signals = await session.signals()
        wall = session.wall = classify(status, session.url, signals)
        if wall in HARD_WALLS:
            raise ToolFailure(f"{WALL_TEXT[wall]}. {HANDOFF}", reason=wall, url=session.url[:300])
        if status >= 400 and wall is None:
            raise ToolFailure(
                f"{host_of(session.url)} answered {status}",
                reason=_STATUS_REASONS.get(status, "HTTP_ERROR"),
                status=status,
            )
        html, complete = await session.snapshot()
        try:
            url = normalize_url(session.url)
        except FetchBlocked as error:
            raise ToolFailure("the page did not load", reason="NETWORK_FAILURE") from error
        document = await asyncio.to_thread(extract, html.encode(), "text/html", "utf-8", url)
        text = document.text.strip()
        if wall == "PAYWALL" and (status == 402 or len(text) < TEASER_CHARS):
            raise ToolFailure(f"{WALL_TEXT[wall]}. {HANDOFF}", reason=wall, url=url)
        if not text:
            raise ToolFailure("the page shows no readable text", reason="NO_TEXT")
        digest = hashlib.sha256(html.encode()).hexdigest()
        # Reading a page twice without a change in between is one source, not two.
        known = self._db.one(
            "SELECT s.id FROM sources s JOIN artifact_refs r ON r.artifact_id=s.artifact_id"
            " WHERE s.canonical_url=? AND s.content_sha256=? AND r.task_id=?",
            url,
            digest,
            context.task_id,
        )
        source = (
            str(known["id"])
            if known is not None
            else self._research.add_source(
                kind="FETCHED",
                url=url,
                document=document,
                digest=digest,
                task_id=context.task_id,
                action_id=context.action_id,
            )
        )
        page = self._research.cite(
            source, question, task_id=context.task_id, action_id=context.action_id, count=PASSAGES
        )
        page["rendered"] = True
        if wall == "PAYWALL":
            page["limited"] = "only the part shown before the paywall was read"
        if not complete:
            page["limited"] = "the page is very large; only its first part was read"
        return page | _notes(session)


def _notes(session: Session) -> dict[str, object]:
    notes: dict[str, object] = {}
    if blocked := session.blocked():
        notes["blocked_requests"] = blocked
    if session.popups:
        notes["popups_closed"] = list(session.popups)
    return notes


# -- open and read ---------------------------------------------------------------------------


class OpenArguments(Arguments):
    url: Annotated[str, Field(min_length=8, max_length=2048)]
    question: Annotated[str, Field(max_length=300)] = ""


class BrowserOpen(_BrowserTool[OpenArguments]):
    name = "browser.open"
    description = (
        "Open a web page in a real browser and return the passages that best match question, each"
        " with an id such as E3 to cite. Slower than web.fetch: use it when web.fetch says the page"
        " has no readable text or needs a browser. If it fails with AUTH_REQUIRED, CAPTCHA,"
        " MFA_REQUIRED or PAYWALL, do not try to get around it: ask the owner with ask_user, or"
        " finish and say what could not be read."
    )
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = OPEN_TIMEOUT_MS
    example: ClassVar[dict[str, object]] = {
        "url": "https://playwright.dev/python/docs/intro",
        "question": "how is it installed",
    }
    arguments = OpenArguments

    def prepare(self, args: OpenArguments, context: ToolContext) -> Prepared:
        url = normalize_url(args.url)
        return Prepared(
            facts=Facts(
                self.name,
                "READ",
                forbidden=self._outside(url, context),
                needs_network=True,
                identity={"url": url},
            ),
            preview={
                "summary": "Open a web page in the browser",
                "url": url,
                "host": host_of(url),
                "effect": "READ",
            },
            timeout_ms=self.timeout_ms,
            budget={"fetched_bytes": self._sessions.settings.action_bytes},
        )

    async def run(
        self, args: OpenArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        return await _visit(self, normalize_url(args.url), args.question, prepared, context)


async def _visit(
    tool: _BrowserTool[OpenArguments] | _BrowserTool[ClickArguments],
    url: str,
    question: str,
    prepared: Prepared,
    context: ToolContext,
) -> ToolResult:
    """Navigate and read. Shared by ``browser.open`` and a click on a plain link."""
    sessions = tool._sessions
    allowance = tool._allowance(prepared)
    session = await sessions.acquire(context.task_id)

    async def work() -> ToolResult:
        egress = sessions.egress(context.scope)
        async with session.acting(egress, allowance=allowance, plain_http=url.startswith("http:")):
            landing: Landing = await session.navigate(url)
            if staged := await tool._stage(session, context, landing.download):
                return staged
            page = await tool._read(session, landing.status, question, context)
        return ToolResult("SUCCEEDED", page, usage={"fetched_bytes": session.spent})

    return await sessions.perform(
        context.task_id, work(), timeout_ms=prepared.timeout_ms, cancel=context.cancel
    )


class ReadArguments(Arguments):
    question: Annotated[str, Field(max_length=300)] = ""


class BrowserRead(_BrowserTool[ReadArguments]):
    name = "browser.read"
    description = (
        "Read the page that is open now, as it looks after a click or after typing, and return"
        " the passages that best match question with ids to cite."
    )
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = LOCAL_TIMEOUT_MS
    example: ClassVar[dict[str, object]] = {"question": "what does the result say"}
    arguments = ReadArguments

    def prepare(self, args: ReadArguments, context: ToolContext) -> Prepared:
        session = self._sessions.require(context.task_id)
        return Prepared(
            facts=Facts(self.name, "READ", identity={"session": session.id}),
            preview={"summary": "Read the open web page", "url": session.url[:300]},
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: ReadArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        session = self._sessions.require(context.task_id)

        async def work() -> dict[str, object]:
            async with session.acting(None):
                return await self._read(session, 200, args.question, context)

        page = await self._sessions.perform(
            context.task_id, work(), timeout_ms=prepared.timeout_ms, cancel=context.cancel
        )
        return ToolResult("SUCCEEDED", page)


# -- find ------------------------------------------------------------------------------------


class FindArguments(Arguments):
    role: Annotated[str, Field(max_length=20)] = ""
    name: Annotated[str, Field(max_length=200)] = ""
    text: Annotated[str, Field(max_length=200)] = ""
    label: Annotated[str, Field(max_length=200)] = ""
    test_id: Annotated[str, Field(max_length=200)] = ""

    @model_validator(mode="after")
    def _one_way(self) -> Self:
        chosen = [key for key in ("role", "text", "label", "test_id") if getattr(self, key)]
        if len(chosen) > 1:
            raise ValueError("give only one of role, text, label or test_id")
        if self.role and self.role not in ROLES:
            raise ValueError(f"role must be one of: {', '.join(ROLES)}")
        if self.name and not self.role:
            raise ValueError("name narrows a role; give role too")
        return self

    def locator(self) -> tuple[By, str]:
        if self.role:
            return "role", self.role
        if self.text:
            return "text", self.text
        if self.label:
            return "label", self.label
        if self.test_id:
            return "test_id", self.test_id
        return "interactive", ""


class BrowserFind(_BrowserTool[FindArguments]):
    name = "browser.find"
    description = (
        "List elements of the open page: by role (button, link, textbox, ...) with an optional"
        " name, by visible text, by form label, or by test_id. With no arguments it lists the"
        " links, buttons and fields. Each result has a ref such as e2 for browser.click or"
        " browser.type."
    )
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = LOCAL_TIMEOUT_MS
    example: ClassVar[dict[str, object]] = {"role": "button", "name": "Search"}
    arguments = FindArguments

    def prepare(self, args: FindArguments, context: ToolContext) -> Prepared:
        session = self._sessions.require(context.task_id)
        return Prepared(
            facts=Facts(self.name, "READ", identity={"session": session.id}),
            preview={"summary": "Look for elements on the open web page", "url": session.url[:300]},
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: FindArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        session = self._sessions.require(context.task_id)
        by, value = args.locator()

        async def work() -> dict[str, object]:
            async with session.acting(None):
                found, total = await session.find(by, value, args.name)
                return {
                    "url": session.url[:300],
                    "title": await session.title(),
                    "matches": total,
                    "elements": [element.shown() for element in found],
                }

        observation = await self._sessions.perform(
            context.task_id, work(), timeout_ms=prepared.timeout_ms, cancel=context.cancel
        )
        return ToolResult("SUCCEEDED", observation)


# -- click and type --------------------------------------------------------------------------


def _pin(session: Session, element: Element) -> dict[str, object]:
    """Everything an approval is bound to: this element, on this page, in this session."""
    return {
        "session": session.id,
        "generation": session.generation,
        "page": session.url,
        "ref": element.ref,
        "element": element.signature,
    }


def _touch_preview(session: Session, element: Element, summary: str) -> dict[str, object]:
    number, total = element.twin
    return {
        # Otherwise the previews of two "Delete" buttons read exactly the same.
        **({"look_alikes": f"{number} of {total}"} if total > 1 else {}),
        "summary": summary,
        "page": session.url[:300],
        "element": element.facts.get("name", ""),
        "kind": element.facts.get("role") or element.facts.get("tag", ""),
        "form_sends_to": str(element.facts.get("form_action", ""))[:300],
        "effect": "EXTERNAL",
        "disclosure": "the page decides what this does: it can submit a form, send what was typed"
        " or change something on the site",
    }


def _uncertain(effects: Effects, error: ToolFailure) -> ToolResult:
    """The page was touched and then something went wrong: nobody knows if it took effect."""
    return ToolResult(
        "UNKNOWN",
        {
            "error": error.message,
            "note": "the page was touched before this failed; check what the site recorded"
            " before doing it again",
        },
        error_class=str(error.details.get("reason", "PAGE_ERROR")),
    )


class ClickArguments(Arguments):
    ref: Ref
    question: Annotated[str, Field(max_length=300)] = ""


class BrowserClick(_BrowserTool[ClickArguments]):
    name = "browser.click"
    description = (
        "Click an element found by browser.find. A link is followed and its page is returned like"
        " browser.open. A button or any other control needs the owner's approval, because it can"
        " submit or change something."
    )
    effect_class: ClassVar[Effect] = "EXTERNAL"
    timeout_ms = OPEN_TIMEOUT_MS
    example: ClassVar[dict[str, object]] = {"ref": "e2"}
    arguments = ClickArguments

    def prepare(self, args: ClickArguments, context: ToolContext) -> Prepared:
        session = self._sessions.require(context.task_id)
        element = session.element(args.ref)
        budget = {"fetched_bytes": self._sessions.settings.action_bytes}
        if element.link is not None:
            url = normalize_url(element.link)
            return Prepared(
                facts=Facts(
                    self.name,
                    "READ",
                    forbidden=self._outside(url, context),
                    needs_network=True,
                    identity=_pin(session, element) | {"url": url},
                ),
                preview={"summary": "Follow a link", "url": url, "host": host_of(url)},
                timeout_ms=self.timeout_ms,
                budget=budget,
            )
        return Prepared(
            facts=Facts(
                self.name,
                "EXTERNAL",
                forbidden=("ACCESS_CONTROL",) if session.wall in HARD_WALLS else (),
                needs_network=True,
                identity=_pin(session, element),
            ),
            preview=_touch_preview(session, element, "Click on a web page"),
            timeout_ms=self.timeout_ms,
            budget=budget,
        )

    async def run(
        self, args: ClickArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        session = self._sessions.require(context.task_id)
        element = session.element(args.ref)
        if element.link is not None:
            return await _visit(self, normalize_url(element.link), args.question, prepared, context)
        effects = Effects()

        async def work() -> ToolResult:
            async with session.acting(
                self._sessions.egress(context.scope),
                allowance=self._allowance(prepared),
                plain_http=session.url.startswith("http:"),
            ):
                await session.click(element, effects)
                return await _touched(self, session, context, effects)

        return await _guarded(self._sessions, context, prepared, work(), effects)


class TypeArguments(Arguments):
    ref: Ref
    text: Annotated[str, Field(max_length=2000, pattern=r"^[^\x00-\x08\x0b-\x1f\x7f]*$")]
    submit: bool = False


class BrowserType(_BrowserTool[TypeArguments]):
    name = "browser.type"
    description = (
        "Type text into a field found by browser.find, replacing what is there. submit presses"
        " Enter afterwards. Needs the owner's approval. Passwords, codes and card numbers are"
        " never typed: those fields are refused."
    )
    effect_class: ClassVar[Effect] = "EXTERNAL"
    timeout_ms = OPEN_TIMEOUT_MS
    example: ClassVar[dict[str, object]] = {"ref": "e3", "text": "release notes", "submit": True}
    arguments = TypeArguments

    def prepare(self, args: TypeArguments, context: ToolContext) -> Prepared:
        session = self._sessions.require(context.task_id)
        element = session.element(args.ref)
        if not element.facts.get("editable"):
            raise ToolFailure(f"{args.ref} is not a text field", reason="NOT_A_FIELD")
        forbidden: tuple[str, ...] = ()
        if element.secret:
            forbidden = ("SECRET_FIELD",)
        elif session.wall in HARD_WALLS:
            forbidden = ("ACCESS_CONTROL",)
        preview = _touch_preview(session, element, "Type into a web page")
        return Prepared(
            facts=Facts(
                self.name,
                "EXTERNAL",
                forbidden=forbidden,
                needs_network=True,
                identity=_pin(session, element),
            ),
            preview=preview | {"text": args.text, "then_press_enter": args.submit},
            timeout_ms=self.timeout_ms,
            budget={"fetched_bytes": self._sessions.settings.action_bytes},
        )

    async def run(
        self, args: TypeArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        session = self._sessions.require(context.task_id)
        element = session.element(args.ref)
        if element.secret or not element.facts.get("editable"):
            raise ToolFailure(f"{args.ref} may not be typed into", reason="SECRET_FIELD")
        effects = Effects()

        async def work() -> ToolResult:
            async with session.acting(
                self._sessions.egress(context.scope),
                allowance=self._allowance(prepared),
                plain_http=session.url.startswith("http:"),
            ):
                await session.fill(element, args.text, args.submit, effects)
                return await _touched(self, session, context, effects)

        return await _guarded(self._sessions, context, prepared, work(), effects)


async def _touched(
    tool: _BrowserTool[ClickArguments] | _BrowserTool[TypeArguments],
    session: Session,
    context: ToolContext,
    effects: Effects,
) -> ToolResult:
    """Report what was observed after touching the page, not what was hoped for."""
    usage = {"fetched_bytes": session.spent}
    observation: dict[str, object] = {
        "url": session.url[:300],
        "navigated": effects.navigated,
        "requests_sent": list(session.submitted),
        **_notes(session),
    }
    if effects.unfinished:
        observation["unanswered"] = effects.unfinished[:5]
        observation["note"] = (
            "the site had not answered when the wait ended; check what it recorded before"
            " doing this again"
        )
        return ToolResult("UNKNOWN", observation, error_class="NO_ANSWER", usage=usage)
    observation["title"] = await session.title()
    if staged := await tool._stage(session, context, False):
        return staged
    wall = session.wall = classify(200, session.url, await session.signals())
    if wall is not None:
        observation["wall"] = wall
        observation["note"] = f"{WALL_TEXT[wall]}. {HANDOFF}"
    return ToolResult("SUCCEEDED", observation, usage=usage)


async def _guarded(
    sessions: Sessions,
    context: ToolContext,
    prepared: Prepared,
    work: Coroutine[Any, Any, ToolResult],
    effects: Effects,
) -> ToolResult:
    try:
        return await sessions.perform(
            context.task_id, work, timeout_ms=prepared.timeout_ms, cancel=context.cancel
        )
    except ToolFailure as error:
        if not effects.sent:
            raise
        return _uncertain(effects, error)


# -- screenshot ------------------------------------------------------------------------------


class ScreenshotArguments(Arguments):
    full_page: bool = False


class BrowserScreenshot(_BrowserTool[ScreenshotArguments]):
    name = "browser.screenshot"
    description = (
        "Save a picture of the open page as an artifact for the owner. It returns the artifact"
        " id, not the picture: use browser.read to read the page."
    )
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = LOCAL_TIMEOUT_MS
    example: ClassVar[dict[str, object]] = {"full_page": False}
    arguments = ScreenshotArguments

    def prepare(self, args: ScreenshotArguments, context: ToolContext) -> Prepared:
        session = self._sessions.require(context.task_id)
        return Prepared(
            facts=Facts(self.name, "READ", identity={"session": session.id}),
            preview={"summary": "Take a picture of the open web page", "url": session.url[:300]},
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: ScreenshotArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        session = self._sessions.require(context.task_id)

        async def work() -> tuple[bytes, str, str]:
            async with session.acting(None):
                image, mime = await session.screenshot(full_page=args.full_page)
                return image, mime, await session.title()

        image, mime, title = await self._sessions.perform(
            context.task_id, work(), timeout_ms=prepared.timeout_ms, cancel=context.cancel
        )
        artifact = context.artifacts.put(
            image,
            mime=mime,
            task_id=context.task_id,
            purpose=f"screenshot {context.action_id[-8:]}",
            action_id=context.action_id,
        )
        observation: dict[str, object] = {
            "artifact_id": artifact,
            "mime": mime,
            "bytes": len(image),
            "sha256": hashlib.sha256(image).hexdigest(),
            "url": session.url[:300],
            "title": title,
        }
        return ToolResult("SUCCEEDED", observation, (artifact,))
