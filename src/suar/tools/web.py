"""Internet tools. Every mode has them; the scope decides whether a task may use them."""

from __future__ import annotations

from typing import Annotated, ClassVar

from pydantic import Field

from suar.errors import ToolFailure
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.research.net import Egress, normalize_url
from suar.research.search import RECORDS, Topic, host_of
from suar.research.service import Research
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult

MAX_PAGE_BYTES = 5_000_000
MIN_PAGE_BYTES = 200_000
PASSAGES = 4


def egress_for(context: ToolContext) -> Egress:
    network = context.scope.network
    return Egress(hosts=network.hosts, allow_private=network.allow_private)


class SearchArguments(Arguments):
    query: Annotated[str, Field(min_length=2, max_length=200, pattern=r"^[^\x00-\x1f\x7f]+$")]
    topic: Topic = "web"


class WebSearch(Tool[SearchArguments]):
    name = "web.search"
    output = "public"
    description = (
        "Search the internet. topic is web, reference (encyclopedia), papers, code or packages"
        " (exact package name; answers with the current version from the official registry)."
        " A result with an id such as E1 can be cited as it is. Any other result only points to"
        " a page: open it with web.fetch before relying on it. web covers few sites: if the"
        " results do not answer, use web.fetch on the official website of the thing asked about."
    )
    tags = ("web", "read")
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = 45_000
    example: ClassVar[dict[str, object]] = {"query": "python 3.14 release notes", "topic": "web"}
    arguments = SearchArguments

    def __init__(self, research: Research) -> None:
        self._research = research

    def prepare(self, args: SearchArguments, context: ToolContext) -> Prepared:
        return Prepared(
            facts=Facts(
                self.name,
                "READ",
                # Search providers are not among the hosts a limited scope names.
                confirm=("SEARCH_LEAVES_ALLOWED_HOSTS",) if context.scope.network.hosts else (),
                needs_network=True,
                identity={"query": args.query},
            ),
            preview={
                "summary": "Search the web",
                "query": args.query,
                "topic": args.topic,
                "effect": "READ",
                "disclosure": "the query is sent to public search services",
            },
            timeout_ms=self.timeout_ms,
            budget={"searches": 1},
        )

    async def run(
        self, args: SearchArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        hits, how = await self._research.search(args.query, args.topic, context.cancel)
        allowed = [hit for hit in hits if egress_for(context).allows_host(host_of(hit.url))]
        results: list[dict[str, object]] = []
        for hit in allowed:
            row: dict[str, object] = {"title": hit.title, "url": hit.url, "snippet": hit.snippet}
            if hit.provider in RECORDS:
                row["id"] = self._research.record(
                    hit, task_id=context.task_id, action_id=context.action_id
                )
            results.append(row)
        return ToolResult("SUCCEEDED", {"results": results, **how}, usage={"searches": 1})


class FetchArguments(Arguments):
    url: Annotated[str, Field(min_length=8, max_length=2048)]
    question: Annotated[str, Field(max_length=300)] = ""


class WebFetch(Tool[FetchArguments]):
    name = "web.fetch"
    output = "public"
    description = (
        "Open one web page and return the passages that best match question, each with an id such"
        " as E3 to cite. Use the full URL from a search result or from the owner."
    )
    tags = ("web", "read")
    effect_class: ClassVar[Effect] = "READ"
    timeout_ms = 40_000
    example: ClassVar[dict[str, object]] = {
        "url": "https://docs.python.org/3/whatsnew/3.14.html",
        "question": "when was Python 3.14 released",
    }
    arguments = FetchArguments

    def __init__(self, research: Research) -> None:
        self._research = research

    def prepare(self, args: FetchArguments, context: ToolContext) -> Prepared:
        url = normalize_url(args.url)
        host = host_of(url)
        outside = not egress_for(context).allows_host(host)
        return Prepared(
            facts=Facts(
                self.name,
                "READ",
                forbidden=("HOST_NOT_ALLOWED",) if outside else (),
                needs_network=True,
                identity={"url": url},
            ),
            preview={"summary": "Open a web page", "url": url, "host": host, "effect": "READ"},
            timeout_ms=self.timeout_ms,
            budget={"fetched_bytes": MAX_PAGE_BYTES},
        )

    async def run(
        self, args: FetchArguments, prepared: Prepared, context: ToolContext
    ) -> ToolResult:
        limit = prepared.budget["fetched_bytes"]
        if limit < MIN_PAGE_BYTES:
            raise ToolFailure("the task has used its download budget", reason="BUDGET_EXHAUSTED")
        page = await self._research.read_page(
            args.url,
            args.question,
            egress_for(context),
            task_id=context.task_id,
            action_id=context.action_id,
            max_bytes=limit,
            timeout_s=prepared.timeout_ms / 1000,
            passages=PASSAGES,
            cancel=context.cancel,
        )
        used = page.pop("received_bytes")
        return ToolResult("SUCCEEDED", page, usage={"fetched_bytes": int(str(used))})
