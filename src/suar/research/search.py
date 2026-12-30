"""Search providers behind one interface (B22). Free, keyless and official endpoints only."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from email.utils import parsedate_to_datetime
from typing import Final, Literal
from urllib.parse import quote, urlencode, urlsplit
from xml.etree import ElementTree

from suar.errors import ToolFailure
from suar.research.net import FetchReceipt, normalize_url

Topic = Literal["web", "reference", "papers", "code", "packages"]
MAX_HITS: Final = 8
SNIPPET_CHARS: Final = 240
MAX_SEARCH_BYTES: Final = 2_000_000


@dataclass(frozen=True, slots=True)
class SearchHit:
    title: str
    url: str
    snippet: str
    provider: str
    rank: int

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


Get = Callable[[str], Awaitable[FetchReceipt]]
Search = Callable[[Get, str], Awaitable[list[SearchHit]]]


def _clean(value: object, limit: int = SNIPPET_CHARS) -> str:
    return " ".join(re.sub(r"<[^>]{0,200}>", "", str(value or "")).split())[:limit]


def _hits(provider: str, rows: list[tuple[object, object, object]]) -> list[SearchHit]:
    found: dict[str, SearchHit] = {}
    for title, url, snippet in rows:
        try:
            address = normalize_url(str(url))
        except ToolFailure:
            continue
        if address not in found:
            found[address] = SearchHit(
                _clean(title, 160) or address, address, _clean(snippet), provider, len(found) + 1
            )
        if len(found) == MAX_HITS:
            break
    return list(found.values())


def _object(receipt: FetchReceipt) -> dict[str, object]:
    try:
        value = json.loads(receipt.body)
    except ValueError as error:
        raise ToolFailure("provider did not return JSON", reason="FORMAT_DISABLED") from error
    if not isinstance(value, dict):
        raise ToolFailure("provider returned an unexpected shape", reason="FORMAT_DISABLED")
    return value


def _xml(body: bytes) -> ElementTree.Element:
    if b"<!DOCTYPE" in body[:2000] or b"<!ENTITY" in body:
        raise ToolFailure("provider returned unsafe XML", reason="FORMAT_DISABLED")
    try:
        return ElementTree.fromstring(body)  # noqa: S314 - entity declarations are refused above
    except ElementTree.ParseError as error:
        raise ToolFailure("provider did not return XML", reason="FORMAT_DISABLED") from error


def _rows(value: object) -> list[dict[str, object]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def searxng(base: str) -> Search:
    async def search(get: Get, query: str) -> list[SearchHit]:
        reply = _object(await get(f"{base}/search?{urlencode({'q': query, 'format': 'json'})}"))
        rows = [
            (r.get("title"), r.get("url"), r.get("content")) for r in _rows(reply.get("results"))
        ]
        return _hits("searxng", rows)

    return search


async def wikipedia(get: Get, query: str) -> list[SearchHit]:
    options = {"q": query, "limit": str(MAX_HITS)}
    reply = _object(
        await get(f"https://en.wikipedia.org/w/rest.php/v1/search/page?{urlencode(options)}")
    )
    rows: list[tuple[object, object, object]] = [
        (
            page.get("title"),
            "https://en.wikipedia.org/wiki/" + quote(str(page.get("key")), safe="/:()_,"),
            page.get("description") or page.get("excerpt"),
        )
        for page in _rows(reply.get("pages"))
    ]
    return _hits("wikipedia", rows)


async def hacker_news(get: Get, query: str) -> list[SearchHit]:
    options = {"query": query, "tags": "story", "hitsPerPage": str(MAX_HITS)}
    reply = _object(await get(f"https://hn.algolia.com/api/v1/search?{urlencode(options)}"))
    rows: list[tuple[object, object, object]] = [
        (r.get("title"), r.get("url"), f"Shared {str(r.get('created_at'))[:10]}")
        for r in _rows(reply.get("hits"))
        if r.get("url")
    ]
    return _hits("hacker_news", rows)


async def github(get: Get, query: str) -> list[SearchHit]:
    options = {"q": query, "per_page": str(MAX_HITS)}
    reply = _object(await get(f"https://api.github.com/search/repositories?{urlencode(options)}"))
    rows: list[tuple[object, object, object]] = [
        (
            r.get("full_name"),
            r.get("html_url"),
            f"{r.get('description') or ''} ({r.get('stargazers_count')} stars,"
            f" pushed {str(r.get('pushed_at'))[:10]})",
        )
        for r in _rows(reply.get("items"))
    ]
    return _hits("github", rows)


async def stack_overflow(get: Get, query: str) -> list[SearchHit]:
    options = {"q": query, "site": "stackoverflow", "sort": "relevance", "pagesize": str(MAX_HITS)}
    reply = _object(
        await get(f"https://api.stackexchange.com/2.3/search/advanced?{urlencode(options)}")
    )
    rows: list[tuple[object, object, object]] = [
        (r.get("title"), r.get("link"), f"{r.get('answer_count')} answers, score {r.get('score')}")
        for r in _rows(reply.get("items"))
    ]
    return _hits("stack_overflow", rows)


async def arxiv(get: Get, query: str) -> list[SearchHit]:
    terms = " AND ".join(f"all:{word}" for word in re.findall(r"[\w\-]+", query)[:8])
    options = {"search_query": terms, "max_results": str(MAX_HITS)}
    feed = _xml((await get(f"https://export.arxiv.org/api/query?{urlencode(options)}")).body)
    atom = "{http://www.w3.org/2005/Atom}"
    rows: list[tuple[object, object, object]] = [
        (
            entry.findtext(f"{atom}title"),
            (entry.findtext(f"{atom}id") or "").replace("http://", "https://"),
            f"{(entry.findtext(f'{atom}published') or '')[:10]} {entry.findtext(f'{atom}summary')}",
        )
        for entry in feed.iter(f"{atom}entry")
    ]
    return _hits("arxiv", rows)


async def crossref(get: Get, query: str) -> list[SearchHit]:
    options = {"query": query, "rows": str(MAX_HITS), "select": "title,URL,publisher,issued"}
    reply = _object(await get(f"https://api.crossref.org/works?{urlencode(options)}"))
    message = reply.get("message")
    items = _rows(message.get("items")) if isinstance(message, dict) else []
    rows: list[tuple[object, object, object]] = [
        (
            " ".join(map(str, title)) if isinstance(title := r.get("title"), list) else title,
            r.get("URL"),
            r.get("publisher"),
        )
        for r in items
    ]
    return _hits("crossref", rows)


_PRERELEASE = re.compile(r"(?i)(?:a|b|rc|dev|alpha|beta|pre)\.?\d*$")
_FILLER = frozenset(
    "the a of on in for version versions latest current package pypi npm crate".split()
)


def _pypi(body: bytes, name: str) -> tuple[str, str] | None:
    """The newest stable release in PyPI's release feed. The full record can be many megabytes."""
    releases: list[tuple[tuple[int, ...], str, str, str]] = []
    for item in _xml(body).iter("item"):
        version = (item.findtext("title") or "").strip()
        if not version or _PRERELEASE.search(version):
            continue
        try:
            day = parsedate_to_datetime(item.findtext("pubDate") or "").date().isoformat()
        except ValueError:
            day = "an unknown date"
        order = tuple(int(part) for part in re.findall(r"\d+", version))
        releases.append((order, version, day, _clean(item.findtext("description"))))
    if not releases:
        return None
    _, version, day, about = max(releases, key=lambda release: release[0])
    return f"PyPI: {name} {version}", f"Newest stable release, published {day}. {about}"


def _registry(reply: dict[str, object], registry: str, name: str) -> tuple[str, str] | None:
    info = reply.get("crate") or reply
    if not isinstance(info, dict):
        return None
    version = info.get("max_stable_version") or info.get("version")
    if not version:
        return None
    return (
        f"{registry}: {name} {version}",
        f"Newest stable release. {_clean(info.get('description'))}",
    )


async def packages(get: Get, query: str) -> list[SearchHit]:
    """Exact package names on the official registries, whose answer is the current version."""
    names = [w for w in re.findall(r"[A-Za-z0-9@][\w.\-/@]*", query) if len(w) > 1]
    name = next((w for w in names if w.lower() not in _FILLER), "")
    if not name:
        raise ToolFailure("give the exact package name", reason="NO_RESULTS")
    rows: list[tuple[object, object, object]] = []
    for registry, address in (
        ("PyPI", f"https://pypi.org/rss/project/{quote(name, safe='')}/releases.xml"),
        ("npm", f"https://registry.npmjs.org/{quote(name, safe='@')}/latest"),
        ("crates.io", f"https://crates.io/api/v1/crates/{quote(name, safe='')}"),
    ):
        try:
            receipt = await get(address)
        except ToolFailure as error:
            if error.details.get("reason") in ("NOT_FOUND", "TOO_LARGE"):
                continue
            raise
        found = (
            _pypi(receipt.body, name)
            if registry == "PyPI"
            else _registry(_object(receipt), registry, name)
        )
        if found:
            rows.append((found[0], address, found[1]))
    return _hits("packages", rows)


# Their answer is the registry's own record, so it can be cited without opening a page.
RECORDS: Final = frozenset({"packages"})


NAMED: Final[dict[str, Search]] = {
    "wikipedia": wikipedia,
    "hacker_news": hacker_news,
    "github": github,
    "stack_overflow": stack_overflow,
    "arxiv": arxiv,
    "crossref": crossref,
    "packages": packages,
}
# Tried in order until one answers.
ROUTES: Final[dict[Topic, tuple[str, ...]]] = {
    "web": ("searxng", "wikipedia", "hacker_news"),
    "reference": ("wikipedia", "searxng"),
    "papers": ("arxiv", "crossref", "searxng"),
    "code": ("github", "stack_overflow", "searxng"),
    "packages": ("packages", "searxng"),
}


def host_of(url: str) -> str:
    return urlsplit(url).hostname or ""
