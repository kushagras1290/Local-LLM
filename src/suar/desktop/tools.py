"""The desktop tools (B17-B19). Every one of them reads or changes another application, so
what they return is private and untrusted, and what they change is never granted in advance."""

from __future__ import annotations

import hashlib
import ipaddress
import socket
from pathlib import Path
from typing import Annotated, ClassVar, Final, Literal

from pydantic import Field, model_validator

from suar.adapters.sandbox import PACKAGE_ROOT
from suar.adapters.shell import file_identity
from suar.desktop.errors import DesktopFailure, Interrupted, OutcomeUnknown
from suar.desktop.geometry import to_points
from suar.desktop.protected import PROTECTED_APPS, RUNS_WHAT_IT_OPENS, listed, refusals
from suar.desktop.refs import REF_PATTERN, Handle, reidentify
from suar.desktop.service import MAX_DIMENSION, Desktop
from suar.desktop.settings import BundleId
from suar.desktop.wire import (
    ActReceipt,
    AppInfo,
    Apps,
    Capture,
    ElementInfo,
    Launch,
    Location,
    Tree,
    WindowInfo,
)
from suar.errors import ToolFailure
from suar.policy.commands import is_sensitive, is_within, overlaps
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.redaction import redact
from suar.research.net import normalize_url
from suar.research.search import host_of
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult
from suar.tools.web import egress_for

NO_ROLLBACK: Final = "none; SUAR cannot undo what another application does"
# Pressing one of these changes a visible setting of the control itself. What any other
# control does (send, delete, pay, navigate) cannot be known from here.
TOGGLES: Final = frozenset(
    {
        "AXCheckBox",
        "AXRadioButton",
        "AXDisclosureTriangle",
        "AXPopUpButton",
        "AXMenuButton",
        "AXSwitch",
        "AXToggle",
        "AXTab",
    }
)
MENU_ROLES: Final = frozenset({"AXMenuBarItem", "AXMenuItem"})
APPS_SHOWN: Final = 60
WINDOWS_SHOWN: Final = 10
MENU_DEPTH: Final = 5
MENU_ELEMENTS: Final = 600
WINDOW_ELEMENTS: Final = 400
NO_TEXT: Final = (
    "no text was recognised. The frame may hold only images, or text too small to read."
    " Do not guess what it shows; say so or ask the owner."
)
Title = Annotated[str, Field(max_length=300, pattern=r"^[^\x00-\x1f\x7f]*$")]
OptionalBundle = Annotated[str, Field(pattern=r"^([A-Za-z0-9][A-Za-z0-9.\-_]{0,154})?$")]


def stopped(error: Interrupted, *, acting: bool) -> ToolResult:
    """A helper that was stopped. While it only looked, nothing can have changed."""
    observation: dict[str, object] = {"error": error.message}
    if error.cancelled:
        return ToolResult("CANCELLED", observation, error_class="CANCELLED")
    if acting:
        # The broker records a timeout of a non-read action as an unknown outcome.
        return ToolResult("FAILED", observation, error_class="TIMEOUT")
    return ToolResult("FAILED", observation, error_class="HELPER_TIMEOUT")


def unknown(error: OutcomeUnknown, note: str) -> ToolResult:
    return ToolResult(
        "UNKNOWN",
        {"error": error.message, **error.details, "note": note},
        error_class=str(error.details.get("reason", "OUTCOME_UNKNOWN")),
    )


def brief(element: ElementInfo, limit: int) -> dict[str, object]:
    """One element as the model sees it: only what is set, clipped, with secrets scrubbed."""
    row: dict[str, object] = {"role": element.role.removeprefix("AX")}
    name = element.title or element.description or element.placeholder
    if name:
        row["name"] = redact(name)[:limit]
    if element.secure:
        row["secure"] = "password field: its content is never read or typed"
    elif element.value:
        row["value"] = redact(element.value)[:limit]
    if not element.enabled:
        row["disabled"] = True
    if element.focused:
        row["focused"] = True
    if element.frame is not None:
        row["at"] = list(element.frame)
    return row


def matches(element: ElementInfo, query: str) -> bool:
    if not query:
        return True
    text = " ".join(
        (
            element.role,
            element.title,
            element.description,
            element.placeholder,
            element.identifier,
            element.value or "",
        )
    )
    return query.casefold() in text.casefold()


class DesktopTool[ArgsT: Arguments](Tool[ArgsT]):
    tags = ("desktop",)

    def __init__(self, desktop: Desktop) -> None:
        self._desktop = desktop

    def _refusals(self, bundle_id: str, *, acting: bool) -> tuple[str, ...]:
        settings = self._desktop.settings
        return refusals(
            bundle_id, acting=acting, allowed=settings.apps, extra=settings.protected_apps
        )


# -- applications ------------------------------------------------------------------------------


class NoArguments(Arguments):
    pass


class DesktopApps(DesktopTool[NoArguments]):
    name = "desktop.apps"
    description = (
        "List the applications that are running, with the bundle_id that the other desktop"
        " tools need, and which one is in front."
    )
    effect_class: ClassVar[Effect] = "READ"
    example: ClassVar[dict[str, object]] = {}
    arguments = NoArguments

    def prepare(self, args: NoArguments, context: ToolContext) -> Prepared:
        return Prepared(
            Facts(self.name, "READ"),
            {"summary": "List running applications", "effect": "READ"},
            self.timeout_ms,
        )

    async def run(self, args: NoArguments, prepared: Prepared, context: ToolContext) -> ToolResult:
        with self._desktop.helper.workspace(context.action_id) as scratch:
            try:
                reply = await self._desktop.ask("apps", None, Apps, context, scratch)
            except Interrupted as error:
                return stopped(error, acting=False)
        rows = [
            {
                "bundle_id": app.bundle_id,
                "name": app.name,
                **({"hidden": True} if app.hidden else {}),
                **({"off_limits": True} if self._refusals(app.bundle_id, acting=False) else {}),
            }
            for app in reply.apps[:APPS_SHOWN]
        ]
        return ToolResult("SUCCEEDED", {"frontmost": reply.frontmost, "apps": rows})


class OpenArguments(Arguments):
    bundle_id: BundleId
    files: Annotated[
        tuple[Annotated[str, Field(min_length=1, max_length=4096, pattern=r"^[^\x00]*$")], ...],
        Field(max_length=8),
    ] = ()
    url: Annotated[str, Field(max_length=2048)] = ""

    @model_validator(mode="after")
    def _one_kind(self) -> OpenArguments:
        if self.files and self.url:
            raise ValueError("give files or a url, not both")
        return self


def private_address(host: str) -> bool:
    """True for localhost and literal addresses that are not public. Names are not resolved."""
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return True
    if "%" in host:
        # A browser decodes it, so what it names cannot be known from this spelling.
        return True
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        try:
            # inet_aton reads the short, octal, hex and integer forms that browsers accept.
            address = ipaddress.ip_address(socket.inet_aton(host))
        except OSError:
            return False
    return not address.is_global


class DesktopOpen(DesktopTool[OpenArguments]):
    name = "desktop.open"
    description = (
        "Start an application, or bring it to the front if it is running, by bundle_id."
        " Optionally hand it files inside an authorized root, or one http(s) url. Always needs"
        " the owner's approval. It does not show what the application then displays: use"
        " desktop.observe for that."
    )
    effect_class: ClassVar[Effect] = "EXTERNAL"
    timeout_ms = 40_000
    example: ClassVar[dict[str, object]] = {"bundle_id": "com.apple.TextEdit"}
    arguments = OpenArguments

    def prepare(self, args: OpenArguments, context: ToolContext) -> Prepared:
        # Handing System Settings a file (a profile, say) is a change, not a look.
        forbidden = list(self._refusals(args.bundle_id, acting=bool(args.files)))
        confirm: list[str] = []
        outside: list[str] = []
        files: list[Path] = []
        for raw in args.files:
            path = Path(raw)
            if not path.is_absolute():
                raise ToolFailure("files must be absolute paths")
            resolved = path.resolve()
            if not resolved.is_file():
                raise ToolFailure(f"not a file: {raw}")
            if any(overlaps(resolved, own) for own in (context.paths.root, PACKAGE_ROOT)):
                forbidden.append("SELF_AUTHORIZATION")
            if not is_within(resolved, context.scope.roots):
                outside.append(str(resolved))
            if is_sensitive(resolved):
                confirm.append("SENSITIVE_PATH")
            files.append(resolved)
        url = normalize_url(args.url) if args.url else ""
        if url:
            host = host_of(url)
            if not egress_for(context).allows_host(host):
                forbidden.append("HOST_NOT_ALLOWED")
            if private_address(host) and not context.scope.network.allow_private:
                forbidden.append("PRIVATE_ADDRESS")
        if (files or url) and listed(args.bundle_id, RUNS_WHAT_IT_OPENS):
            # That would run the file, outside the shell policy and the sandbox.
            forbidden.append("WOULD_EXECUTE")
        if forbidden:
            # Refused whatever is installed, so the helper is not even asked where it is.
            location = Location(bundle_id=args.bundle_id, name=args.bundle_id, path="")
        else:
            location = self._desktop.helper.probe("locate", Location, {"bundle_id": args.bundle_id})
        # Starting a program is a change outside SUAR that it cannot take back. What a program
        # does with a document it is handed is not knowable at all.
        effect: Effect = "UNKNOWN" if files else "EXTERNAL"
        what = ", ".join(path.name for path in files) or url
        return Prepared(
            facts=Facts(
                self.name,
                effect,
                forbidden=tuple(dict.fromkeys(forbidden)),
                confirm=tuple(dict.fromkeys(confirm)),
                needs_network=bool(url),
                outside_roots=tuple(outside),
                identity={
                    "application": location.model_dump(include={"bundle_id", "path", "version"}),
                    "files": [file_identity(path) for path in files],
                    "url": url,
                },
            ),
            preview={
                "summary": f"Open {what} with {location.name}" if what else f"Open {location.name}",
                "application": location.path,
                "version": location.version,
                "already_running": bool(location.running),
                "files": [str(path) for path in files],
                "url": url,
                "effect": effect,
                "network": bool(url),
                "reversible": False,
                "rollback": "none; SUAR does not quit applications",
                "cost_minor": 0,
            },
            timeout_ms=self.timeout_ms,
            state={"files": [str(path) for path in files], "url": url},
        )

    async def run(
        self, args: OpenArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        request: dict[str, object] = {
            "bundle_id": args.bundle_id,
            "files": prepared.state["files"],
            "url": prepared.state["url"] or None,
        }
        with self._desktop.helper.workspace(context.action_id) as scratch:
            try:
                launch = await self._desktop.ask("open", request, Launch, context, scratch)
            except Interrupted as error:
                return stopped(error, acting=True)
            except OutcomeUnknown as error:
                return unknown(error, "check whether the application is open before any retry")
        observation: dict[str, object] = {
            "application": launch.app.name,
            "bundle_id": launch.app.bundle_id,
            "pid": launch.app.pid,
            "was_running": launch.was_running,
            "in_front": launch.app.active,
        }
        if launch.documents:
            observation["documents"] = [item.model_dump() for item in launch.documents]
        if launch.documents or launch.url:
            observation["note"] = (
                "the application accepted the request; that it shows the document is only"
                " confirmed where observed is yes. Use desktop.observe to check."
            )
        return ToolResult("SUCCEEDED", observation)


# -- observing ---------------------------------------------------------------------------------


class ObserveArguments(Arguments):
    bundle_id: OptionalBundle = ""
    window: Title = ""
    part: Literal["window", "menu"] = "window"
    query: Annotated[str, Field(max_length=100)] = ""


class DesktopObserve(DesktopTool[ObserveArguments]):
    name = "desktop.observe"
    description = (
        "Read the interface of an application through Accessibility: its focused window (or the"
        " one with the exact title in window) as a list of controls, each with a ref such as"
        " u2.7 for desktop.press and desktop.set_value. bundle_id empty means the application in"
        " front. part=menu lists menu commands instead. query keeps only matching controls."
        " Password fields are listed but never read."
    )
    effect_class: ClassVar[Effect] = "READ"
    example: ClassVar[dict[str, object]] = {"bundle_id": "com.apple.TextEdit", "query": "save"}
    arguments = ObserveArguments

    def prepare(self, args: ObserveArguments, context: ToolContext) -> Prepared:
        self._desktop.require("accessibility")
        forbidden = self._refusals(args.bundle_id, acting=False) if args.bundle_id else ()
        return Prepared(
            Facts(self.name, "READ", forbidden=forbidden, identity=args.model_dump()),
            {
                "summary": f"Read the {args.part} of {args.bundle_id or 'the frontmost app'}",
                "effect": "READ",
            },
            self.timeout_ms,
        )

    async def run(
        self, args: ObserveArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        menu = args.part == "menu"
        request: dict[str, object] = {
            "bundle_id": args.bundle_id or None,
            "window": {"title": args.window} if args.window and not menu else None,
            "part": args.part,
            "max_elements": MENU_ELEMENTS if menu else WINDOW_ELEMENTS,
        }
        if menu:
            request["max_depth"] = MENU_DEPTH
        with self._desktop.helper.workspace(context.action_id) as scratch:
            try:
                tree = await self._desktop.ask("tree", request, Tree, context, scratch)
            except Interrupted as error:
                return stopped(error, acting=False)
        observation: dict[str, object] = {
            "application": {"bundle_id": tree.app.bundle_id, "name": tree.app.name},
        }
        if menu:
            observation |= self._menu(tree, args.query)
        else:
            observation |= self._window(tree, args.query, context)
        if tree.truncated:
            observation["incomplete"] = "the interface is larger than what was read"
        return ToolResult("SUCCEEDED", observation)

    def _window(self, tree: Tree, query: str, context: ToolContext) -> dict[str, object]:
        settings = self._desktop.settings
        number = self._desktop.handles.save(
            tree, task_id=context.task_id, action_id=context.action_id
        )
        chosen = [
            (index, element)
            for index, element in enumerate(tree.elements, start=1)
            if matches(element, query)
        ]
        shown = chosen[: settings.elements_shown]
        window = tree.window
        return {
            "window": window.title if window else "",
            "other_windows": [
                item.title for item in tree.windows if window is None or item.index != window.index
            ][:WINDOWS_SHOWN],
            "controls": [
                {"ref": f"u{number}.{index}", **brief(element, settings.text_chars)}
                for index, element in shown
            ],
            "not_shown": len(chosen) - len(shown),
            "refs_valid_seconds": settings.handle_ttl_seconds,
        }

    def _menu(self, tree: Tree, query: str) -> dict[str, object]:
        titles = {item.path: item.title for item in tree.elements if item.role in MENU_ROLES}
        commands: list[dict[str, object]] = []
        for element in tree.elements:
            # The first menu is the system's own and is never used.
            if element.role != "AXMenuItem" or not element.title or element.path.startswith("0."):
                continue
            parts = element.path.split(".")
            trail = [
                titles[prefix]
                for depth in range(1, len(parts) + 1)
                if (prefix := ".".join(parts[:depth])) in titles
            ]
            if query and query.casefold() not in " ".join(trail).casefold():
                continue
            commands.append({"path": trail, **({} if element.enabled else {"disabled": True})})
        shown = commands[: self._desktop.settings.elements_shown]
        return {"menu_commands": shown, "not_shown": len(commands) - len(shown)}


# -- acting ------------------------------------------------------------------------------------


class PressArguments(Arguments):
    ref: Annotated[str, Field(pattern=REF_PATTERN)]


class SetValueArguments(Arguments):
    ref: Annotated[str, Field(pattern=REF_PATTERN)]
    text: Annotated[str, Field(max_length=4000, pattern=r"^[^\x00]*$")]


class ActingTool[ArgsT: Arguments](DesktopTool[ArgsT]):
    """Press or type by handle. The target is found again in a fresh reading of the window."""

    timeout_ms = 45_000
    operation: ClassVar[Literal["press", "set_value"]]

    def _facts(self, handle: Handle, effect: Effect, extra: dict[str, object]) -> Facts:
        forbidden = list(self._refusals(handle.bundle_id, acting=True))
        if handle.element.secure:
            forbidden.append("SECURE_FIELD")
        return Facts(
            self.name,
            effect,
            forbidden=tuple(forbidden),
            identity={
                "operation": self.operation,
                "bundle_id": handle.bundle_id,
                "pid": handle.pid,
                "started_ms": handle.started_ms,
                "window": handle.window,
                "revision": handle.revision,
                "path": handle.element.path,
                "fingerprint": handle.element.fingerprint,
                "chain": handle.element.chain,
                **extra,
            },
        )

    def _preview(self, handle: Handle, verb: str, effect: Effect) -> dict[str, object]:
        apart: dict[str, object] = {}
        if len(handle.twins) > 1:
            # Otherwise the previews of two "Delete" buttons read exactly the same.
            number = handle.twins.index(handle.element.path) + 1
            apart = {"look_alikes": f"{number} of {len(handle.twins)}", "near": handle.near}
        return {
            **apart,
            "summary": f"{verb} {handle.label()} in {handle.app_name}",
            "application": handle.bundle_id,
            "window": handle.window["title"],
            "control": handle.element.model_dump(
                include={"role", "title", "description", "identifier"}, exclude_defaults=True
            ),
            "effect": effect,
            "reversible": False,
            "rollback": NO_ROLLBACK,
            "cost_minor": 0,
        }

    async def _act(self, handle: Handle, text: str | None, context: ToolContext) -> ToolResult:
        desktop = self._desktop
        with desktop.helper.workspace(context.action_id) as scratch:
            look: dict[str, object] = {
                "bundle_id": handle.bundle_id,
                "pid": handle.pid,
                "window": {"title": handle.window["title"]},
                "max_elements": WINDOW_ELEMENTS,
            }
            try:
                tree = await desktop.ask("tree", look, Tree, context, scratch)
            except Interrupted as error:
                return stopped(error, acting=False)
            element = reidentify(handle, tree, desktop.settings.match)
            if self.operation == "press" and "AXPress" not in element.actions:
                raise DesktopFailure("that control cannot be pressed", reason="ACTION_UNSUPPORTED")
            if self.operation == "set_value" and not element.settable:
                raise DesktopFailure("that control does not accept text", reason="NOT_SETTABLE")
            request: dict[str, object] = {
                "op": self.operation,
                "app": {
                    "bundle_id": handle.bundle_id,
                    "pid": handle.pid,
                    "started_ms": handle.started_ms,
                },
                "window": handle.window,
                "path": element.path,
                "fingerprint": element.fingerprint,
                "chain": element.chain,
                # The helper acts only on the window exactly as it was read a moment ago.
                "expected_revision": tree.revision,
                "max_elements": WINDOW_ELEMENTS,
            }
            if text is not None:
                request["value"] = text
            try:
                receipt = await desktop.ask("act", request, ActReceipt, context, scratch)
            except Interrupted as error:
                return stopped(error, acting=True)
            except OutcomeUnknown as error:
                return unknown(error, "observe the application to see whether it acted")
        return self._result(handle, receipt)

    def _result(self, handle: Handle, receipt: ActReceipt) -> ToolResult:
        after = receipt.after
        before = receipt.before.revision if receipt.before else None
        observation: dict[str, object] = {
            "control": handle.label(),
            "application": handle.app_name,
            "window": handle.window["title"],
            "window_still_there": after.window_present,
            "window_changed": after.revision != before,
        }
        if after.element is not None:
            observation["control_now"] = brief(after.element, self._desktop.settings.text_chars)
        if observation["window_changed"]:
            observation["note"] = "earlier refs no longer apply; call desktop.observe again"
        if receipt.outcome != "done":
            observation["error"] = (
                "the application did not confirm the request; it may or may not have acted"
            )
            return ToolResult("UNKNOWN", observation, error_class="OUTCOME_UNKNOWN")
        if receipt.value_confirmed is False:
            observation["error"] = "the field does not show the text that was set"
            return ToolResult("UNKNOWN", observation, error_class="VALUE_NOT_CONFIRMED")
        return ToolResult("SUCCEEDED", observation)


class DesktopPress(ActingTool[PressArguments]):
    name = "desktop.press"
    description = (
        "Press one control (button, checkbox, link, tab) by the ref that desktop.observe gave."
        " Always needs the owner's approval. If the window changed since it was observed the"
        " press is refused: observe again. Success means the application accepted the press, not"
        " that it did what was hoped: observe to check."
    )
    effect_class: ClassVar[Effect] = "UNKNOWN"
    example: ClassVar[dict[str, object]] = {"ref": "u2.7"}
    arguments = PressArguments
    operation = "press"

    def prepare(self, args: PressArguments, context: ToolContext) -> Prepared:
        self._desktop.require("accessibility")
        handle = self._desktop.handles.lookup(context.task_id, args.ref)
        effect: Effect = "EXTERNAL" if handle.element.role in TOGGLES else "UNKNOWN"
        return Prepared(
            self._facts(handle, effect, {}), self._preview(handle, "Press", effect), self.timeout_ms
        )

    async def run(
        self, args: PressArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        handle = self._desktop.handles.lookup(context.task_id, args.ref)
        return await self._act(handle, None, context)


class DesktopSetValue(ActingTool[SetValueArguments]):
    name = "desktop.set_value"
    description = (
        "Replace the text of one text field by the ref that desktop.observe gave. Always needs"
        " the owner's approval. Never works on password fields."
    )
    effect_class: ClassVar[Effect] = "EXTERNAL"
    example: ClassVar[dict[str, object]] = {"ref": "u2.3", "text": "Quarterly report"}
    arguments = SetValueArguments
    operation = "set_value"

    def prepare(self, args: SetValueArguments, context: ToolContext) -> Prepared:
        self._desktop.require("accessibility")
        handle = self._desktop.handles.lookup(context.task_id, args.ref)
        if not handle.element.settable and not handle.element.secure:
            raise DesktopFailure("that control does not accept text", reason="NOT_SETTABLE")
        digest = hashlib.sha256(args.text.encode()).hexdigest()
        preview = self._preview(handle, "Type into", "EXTERNAL")
        preview |= {"text": args.text, "replaces": "the field's current content"}
        return Prepared(self._facts(handle, "EXTERNAL", {"text": digest}), preview, self.timeout_ms)

    async def run(
        self, args: SetValueArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        handle = self._desktop.handles.lookup(context.task_id, args.ref)
        return await self._act(handle, args.text, context)


class MenuArguments(Arguments):
    bundle_id: BundleId
    path: Annotated[
        tuple[Annotated[str, Field(min_length=1, max_length=200)], ...],
        Field(min_length=2, max_length=6),
    ]


class DesktopMenu(DesktopTool[MenuArguments]):
    name = "desktop.menu"
    description = (
        "Choose a menu command of a running application by its exact titles, for example"
        ' ["File", "Save"]. Titles come from desktop.observe with part=menu. Always needs the'
        " owner's approval. The Apple menu is never used."
    )
    effect_class: ClassVar[Effect] = "UNKNOWN"
    timeout_ms = 45_000
    example: ClassVar[dict[str, object]] = {
        "bundle_id": "com.apple.TextEdit",
        "path": ["File", "Save"],
    }
    arguments = MenuArguments

    def _running(self, bundle_id: str) -> AppInfo:
        running = self._desktop.look("apps", None, Apps)
        instances = [app for app in running.apps if app.bundle_id == bundle_id]
        if len(instances) != 1:
            raise DesktopFailure(
                "the application is not running exactly once",
                reason="APP_NOT_RUNNING" if not instances else "AMBIGUOUS_APP",
            )
        return instances[0]

    def _front_window(self, app: AppInfo) -> WindowInfo | None:
        """The window a menu command would apply to."""
        request: dict[str, object] = {
            "bundle_id": app.bundle_id,
            "pid": app.pid,
            "part": "window",
            "max_elements": 1,
            "max_nodes": 1,
        }
        try:
            return self._desktop.look("tree", request, Tree).window
        except DesktopFailure as failure:
            if failure.details.get("reason") != "WINDOW_NOT_FOUND":
                raise
            return None

    def prepare(self, args: MenuArguments, context: ToolContext) -> Prepared:
        self._desktop.require("accessibility")
        forbidden = list(self._refusals(args.bundle_id, acting=True))
        if args.path[0] in ("Apple", "\uf8ff"):
            forbidden.append("SYSTEM_MENU")
        identity: dict[str, object] = {"bundle_id": args.bundle_id, "path": list(args.path)}
        preview: dict[str, object] = {
            "summary": f"Choose {' > '.join(args.path)} in {args.bundle_id}",
            "application": args.bundle_id,
            "effect": "UNKNOWN",
            "reversible": False,
            "rollback": NO_ROLLBACK,
            "cost_minor": 0,
        }
        state: dict[str, object] = {}
        if not forbidden:
            # A command acts on whatever is in front, so the approval is for that process
            # and that window, not for the application's name.
            app = self._running(args.bundle_id)
            window = self._front_window(app)
            process: dict[str, object] = {
                "bundle_id": app.bundle_id,
                "pid": app.pid,
                "started_ms": app.started_ms,
            }
            identity |= {"process": process, "window": window.identity() if window else None}
            preview["window"] = window.title if window else "no window is open"
            state = {"process": process, "name": app.name}
        return Prepared(
            Facts(self.name, "UNKNOWN", forbidden=tuple(forbidden), identity=identity),
            preview,
            self.timeout_ms,
            state=state,
        )

    async def run(
        self, args: MenuArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        desktop = self._desktop
        request: dict[str, object] = {
            "op": "menu",
            "app": prepared.state["process"],
            "menu_path": list(args.path),
        }
        with desktop.helper.workspace(context.action_id) as scratch:
            try:
                receipt = await desktop.ask("act", request, ActReceipt, context, scratch)
            except Interrupted as error:
                return stopped(error, acting=True)
            except OutcomeUnknown as error:
                return unknown(error, "observe the application to see whether it acted")
        observation: dict[str, object] = {
            "chosen": list(args.path),
            "application": prepared.state["name"],
            "windows_now": list(receipt.after.window_titles[:WINDOWS_SHOWN]),
            "note": "the application accepted the command; observe it to see what it did",
        }
        if receipt.outcome != "done":
            observation["error"] = "the application did not confirm the command"
            return ToolResult("UNKNOWN", observation, error_class="OUTCOME_UNKNOWN")
        return ToolResult("SUCCEEDED", observation)


# -- looking at the screen ---------------------------------------------------------------------


class ScreenshotArguments(Arguments):
    target: Literal["window", "display"] = "window"
    bundle_id: OptionalBundle = ""
    window: Title = ""
    ocr: bool = True

    @model_validator(mode="after")
    def _window_needs_app(self) -> ScreenshotArguments:
        if self.target == "window" and not self.bundle_id:
            raise ValueError("a window capture needs the bundle_id of its application")
        if self.target == "display" and (self.bundle_id or self.window):
            raise ValueError("a display capture takes no bundle_id or window")
        return self


class DesktopScreenshot(DesktopTool[ScreenshotArguments]):
    name = "desktop.screenshot"
    description = (
        "Take one still picture of one application window and read the text in it (OCR), with"
        " where each line is. Prefer desktop.observe: use this only when a window cannot be read"
        " that way. target=display captures the whole screen and always asks the owner first."
        " Each capture is recorded and the picture is deleted after a day."
    )
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = 45_000
    example: ClassVar[dict[str, object]] = {"bundle_id": "com.apple.Preview"}
    arguments = ScreenshotArguments

    def prepare(self, args: ScreenshotArguments, context: ToolContext) -> Prepared:
        self._desktop.require("screen_recording")
        display = args.target == "display"
        forbidden = () if display else self._refusals(args.bundle_id, acting=False)
        hidden = sorted(PROTECTED_APPS | set(self._desktop.settings.protected_apps))
        return Prepared(
            Facts(
                self.name,
                "READ",
                forbidden=forbidden,
                # Every window on the screen ends up in the picture, wanted or not.
                confirm=("CAPTURES_WHOLE_DISPLAY",) if display else (),
                identity=args.model_dump(),
            ),
            {
                "summary": "Capture the whole display"
                if display
                else f"Capture a window of {args.bundle_id}",
                "window": args.window,
                "left_out": f"{len(hidden)} protected applications" if display else "",
                "kept_seconds": self._desktop.settings.frame_ttl_seconds,
                "effect": "READ",
            },
            self.timeout_ms,
        )

    async def run(
        self, args: ScreenshotArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        desktop = self._desktop
        target: dict[str, object] = {"kind": args.target}
        if args.target == "window":
            target |= {"bundle_id": args.bundle_id, "title": args.window or None}
        with desktop.helper.workspace(context.action_id) as scratch:
            request: dict[str, object] = {
                "target": target,
                "out": str(scratch / "frame.png"),
                "ocr": args.ocr,
                "max_dimension": MAX_DIMENSION,
            }
            try:
                capture = await desktop.ask("capture", request, Capture, context, scratch)
            except Interrupted as error:
                desktop.announce(context, {"status": "INTERRUPTED", "target": target})
                return stopped(error, acting=False)
            except (DesktopFailure, OutcomeUnknown) as error:
                reason = str(error.details.get("reason", "FAILED"))
                desktop.announce(context, {"status": "REFUSED", "reason": reason, "target": target})
                if isinstance(error, OutcomeUnknown):
                    raise DesktopFailure(error.message, **error.details) from error
                raise
            try:
                kept = desktop.keep(capture, context, scratch / "frame.png")
            except DesktopFailure as error:
                reason = str(error.details.get("reason", "FAILED"))
                desktop.announce(context, {"status": "REFUSED", "reason": reason, "target": target})
                raise
        frame = capture.frame
        desktop.announce(
            context,
            {
                "status": "CAPTURED",
                "target": kept["source"],
                "artifact_id": kept["artifacts"][0],
                "pixels": [frame.width, frame.height],
                "expires_utc": kept["expires_utc"],
            },
        )
        observation: dict[str, object] = {
            "artifact_id": kept["artifacts"][0],
            "pixels": [frame.width, frame.height],
            "scale": frame.scale,
            "captured_utc": frame.captured_utc,
            "source": kept["source"],
            "deleted_after_utc": kept["expires_utc"],
        }
        if frame.excluded:
            observation["left_out"] = list(frame.excluded)
        if capture.ocr is not None:
            observation |= self._text(capture)
        return ToolResult("SUCCEEDED", observation, artifacts=tuple(kept["artifacts"]))

    def _text(self, capture: Capture) -> dict[str, object]:
        settings = self._desktop.settings
        ocr = capture.ocr
        if ocr is None or not ocr.blocks:
            return {"text": [], "limitation": NO_TEXT}
        sure = [block for block in ocr.blocks if block.confidence >= settings.ocr_min_confidence]
        frame = capture.frame.source.frame_points
        lines: list[dict[str, object]] = []
        for block in sure[: settings.ocr_blocks]:
            line: dict[str, object] = {
                "text": redact(block.text)[: settings.text_chars],
                "confidence": block.confidence,
                "box": list(block.box),
            }
            if frame is not None:
                line["at"] = list(to_points(block.box, frame))
            lines.append(line)
        result: dict[str, object] = {"text": lines, "engine": ocr.engine}
        dropped = len(ocr.blocks) - len(sure)
        if dropped:
            result["unsure_lines_left_out"] = dropped
        if len(sure) > len(lines):
            result["lines_not_shown"] = len(sure) - len(lines)
        if not lines:
            result["limitation"] = NO_TEXT
        return result
