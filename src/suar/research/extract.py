"""Readable text from fetched documents, and the passages that matter for a question."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Final

from suar.errors import ToolFailure

MAX_TEXT_CHARS: Final = 400_000
MAX_DEPTH: Final = 200
PASSAGE_CHARS: Final = 700
_SKIP = frozenset(
    "script style noscript template svg nav footer aside form iframe object button select".split()
)
_VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())
_BLOCK = frozenset(
    "p div section article main header li ul ol table tr h1 h2 h3 h4 h5 h6 pre blockquote dt dd br"
    " figcaption".split()
)
_DATE_META = frozenset(
    ("article:published_time", "date", "dc.date", "datepublished", "article:modified_time")
)
_WORD = re.compile(r"[a-z0-9]+(?:[.\-][a-z0-9]+)*")
STOP_WORDS = frozenset(
    "a an and are as at be by do does did for from has have how in is it its of on or that the this"
    " to was were what when where which who why will with you your latest current about".split()
)


@dataclass(frozen=True, slots=True)
class Document:
    title: str
    text: str
    published: str | None = None
    publisher: str | None = None


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.title: list[str] = []
        self.meta: dict[str, str] = {}
        self._open: list[str] = []
        self._skipping = 0
        self._size = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        if tag == "meta":
            name = values.get("property") or values.get("name") or values.get("itemprop") or ""
            if name.lower() not in self.meta and len(self.meta) < 200:
                self.meta[name.lower()] = values.get("content", "")[:500]
        if tag == "time" and "datetime" in values:
            self.meta.setdefault("time", values["datetime"][:40])
        if tag in _BLOCK:
            self.parts.append("\n")
        if tag in _VOID or len(self._open) >= MAX_DEPTH:
            return
        self._open.append(tag)
        hidden = (
            "hidden" in values
            or values.get("aria-hidden") == "true"
            or re.search(
                r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0",
                values.get("style", ""),
            )
        )
        if self._skipping or tag in _SKIP or hidden:
            self._skipping += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in _BLOCK:
            self.parts.append("\n")
        if tag not in self._open:
            return
        while self._open:
            closed = self._open.pop()
            self._skipping = max(0, self._skipping - 1)
            if closed == tag:
                break

    def handle_data(self, data: str) -> None:
        if self._open and self._open[-1] == "title" and not self._skipping:
            self.title.append(data)
        elif not self._skipping and self._size < MAX_TEXT_CHARS:
            self._size += len(data)
            self.parts.append(data)


def _tidy(text: str) -> str:
    lines = (re.sub(r"[ \t\r\f\v\u00a0]+", " ", line).strip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()[:MAX_TEXT_CHARS]


def _flatten(value: object, prefix: str = "") -> list[str]:
    if isinstance(value, dict):
        return [line for key, item in value.items() for line in _flatten(item, f"{prefix}{key}.")]
    if isinstance(value, list):
        return [
            line for i, item in enumerate(value[:500]) for line in _flatten(item, f"{prefix}{i}.")
        ]
    return [f"{prefix.rstrip('.')}: {value}"]


def extract(body: bytes, media_type: str, charset: str | None, url: str) -> Document:
    """Text only. Nothing in the document runs, and hidden text is dropped."""
    try:
        raw = body.decode(charset or "utf-8", "replace")
    except LookupError:
        raw = body.decode("utf-8", "replace")
    looks_html = raw[:1000].lstrip().lower().startswith(("<!doctype html", "<html"))
    if media_type in ("text/html", "application/xhtml+xml") or (not media_type and looks_html):
        reader = _Reader()
        reader.feed(raw)
        reader.close()
        meta = reader.meta
        title = " ".join("".join(reader.title).split()) or meta.get("og:title", "")
        published = next((meta[key] for key in _DATE_META if meta.get(key)), None)
        return Document(
            title[:300] or url,
            _tidy("".join(reader.parts)),
            (published or meta.get("time") or None),
            meta.get("og:site_name") or None,
        )
    if media_type.endswith(("json", "+json")):
        try:
            return Document(url, "\n".join(_flatten(json.loads(raw)))[:MAX_TEXT_CHARS])
        except (ValueError, RecursionError) as error:
            raise ToolFailure("the page is not valid JSON", reason="BAD_CONTENT") from error
    if media_type.startswith("text/") or media_type.endswith("xml"):
        return Document(url, _tidy(raw))
    raise ToolFailure(f"cannot read {media_type or 'this file type'}", reason="UNSUPPORTED_TYPE")


def words(text: str) -> list[str]:
    return [word for word in _WORD.findall(text.lower()) if word not in STOP_WORDS]


def split_passages(text: str) -> list[tuple[int, str]]:
    """(offset, passage) pairs that follow line breaks where possible."""
    found: list[tuple[int, str]] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + PASSAGE_CHARS)
        if end < len(text):
            cut = max(text.rfind("\n", start, end), text.rfind(". ", start, end) + 1)
            if cut > start + PASSAGE_CHARS // 3:
                end = cut
        piece = text[start:end]
        if piece.strip():
            found.append((start + len(piece) - len(piece.lstrip()), piece.strip()))
        start = end
    return found


def best_passages(text: str, question: str, count: int) -> list[tuple[int, str]]:
    """BM25 over one document, returned in reading order. No question means the opening."""
    passages = split_passages(text)
    query = set(words(question))
    if not query or len(passages) <= count:
        return passages[:count]
    bags = [Counter(words(piece)) for _, piece in passages]
    average = sum(sum(bag.values()) for bag in bags) / len(bags) or 1.0
    scores: list[tuple[float, int]] = []
    for index, bag in enumerate(bags):
        size, score = sum(bag.values()), 0.0
        for word in query:
            if hits := bag[word]:
                holders = sum(1 for other in bags if other[word])
                rarity = math.log(1 + (len(bags) - holders + 0.5) / (holders + 0.5))
                score += rarity * hits * 2.2 / (hits + 1.2 * (0.25 + 0.75 * size / average))
        # A tie goes to the earlier passage: pages put the answer near the top.
        scores.append((-score, index))
    chosen = sorted(index for _, index in sorted(scores)[:count])
    return [passages[index] for index in chosen]
