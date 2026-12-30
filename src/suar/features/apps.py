"""Plug for apps.installed and apps.open: use any application on this Mac."""

from __future__ import annotations

from typing import Annotated, ClassVar
from urllib.parse import urlsplit

from pydantic import Field

from suar.adapters import mac_apps
from suar.features import Feature, Services
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.research.net import Egress
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult

SHOWN = 150
Name = Annotated[str, Field(min_length=1, max_length=120, pattern=r"^[^\x00-\x1f\x7f/]+$")]


class ListArguments(Arguments):
    contains: Annotated[str, Field(max_length=120)] = ""


class AppsInstalled(Tool[ListArguments]):
    name = "apps.installed"
    description = (
        "List the applications installed on this Mac, optionally only names containing a word."
        " Use it when the owner mentions an app, before saying whether they have it."
    )
    tags = ("app", "application", "installed", "have")
    effect_class: ClassVar[Effect] = "READ"
    example: ClassVar[dict[str, object]] = {"contains": "music"}
    arguments = ListArguments

    def prepare(self, args: ListArguments, context: ToolContext) -> Prepared:
        return Prepared(
            facts=Facts(self.name, "READ"),
            preview={"summary": "List installed applications", "effect": "READ"},
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: ListArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        wanted = args.contains.casefold()
        names = sorted(name for name in mac_apps.installed() if wanted in name.casefold())
        return ToolResult("SUCCEEDED", {"apps": names[:SHOWN], "total": len(names)})


class OpenArguments(Arguments):
    app: Name
    url: Annotated[str, Field(max_length=2000, pattern=r"^https?://[^\s]+$")] | None = None


class AppsOpen(Tool[OpenArguments]):
    name = "apps.open"
    output = "trusted"
    description = (
        "Open an installed application by name, in the window already open if it is running."
        " Give url to open a web address in it."
    )
    tags = ("app", "open", "launch", "start", "switch")
    effect_class: ClassVar[Effect] = "REVERSIBLE"
    example: ClassVar[dict[str, object]] = {"app": "Calculator"}
    arguments = OpenArguments

    def prepare(self, args: OpenArguments, context: ToolContext) -> Prepared:
        forbidden: tuple[str, ...] = ()
        if args.url is not None:
            host = urlsplit(args.url).hostname or ""
            if not Egress(hosts=context.scope.network.hosts).allows_host(host):
                forbidden = ("HOST_NOT_ALLOWED",)
        preview: dict[str, object] = {
            "summary": f"Open {args.app}",
            "app": args.app,
            "effect": "REVERSIBLE",
        }
        if args.url is not None:
            preview |= {"url": args.url, "disclosure": "the address is sent to that website"}
        return Prepared(
            facts=Facts(
                self.name,
                "REVERSIBLE",
                forbidden=forbidden,
                # An address can carry data out, so the owner sees every one.
                confirm=("OPENS_YOUR_BROWSER",) if args.url is not None else (),
                needs_network=args.url is not None,
                identity={"app": args.app, "url": args.url or ""},
            ),
            preview=preview,
            timeout_ms=self.timeout_ms,
        )

    async def run(
        self, args: OpenArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        apps = mac_apps.installed()
        name = mac_apps.match(args.app, apps)
        await mac_apps.open_app(apps[name], args.url)
        return ToolResult("SUCCEEDED", {"opened": name})


def build(services: Services) -> Feature:
    return Feature(name="apps", tools=(AppsInstalled(), AppsOpen()))
