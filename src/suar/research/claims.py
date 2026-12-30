"""Deterministic citation checks. The model writes sentences; this decides what they rest on."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Final

from suar.research.extract import words

_CITE = re.compile(r"\[(E\d{1,4}(?:\s*[,;]\s*E?\d{1,4})*)\]")
_NUMBER = re.compile(r"\d+(?:[.,:\-/]\d+)*")
_URL = re.compile(r"https?://[^\s)\]>\"']+")
MIN_SHARED_WORDS: Final = 0.35


@dataclass(frozen=True, slots=True)
class Claim:
    text: str
    numbers: tuple[int, ...]
    problem: str | None


def sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?\]])\s+(?=[A-Z0-9\"'*\-])|\n+", text)
    return [part.strip(" -*") for part in parts if re.search(r"\w", part)]


def cited(text: str) -> tuple[int, ...]:
    found = [int(n) for group in _CITE.findall(text) for n in re.findall(r"\d+", group)]
    return tuple(dict.fromkeys(found))


def _figures(text: str) -> set[str]:
    return {item.replace(",", "").strip(".-/:") for item in _NUMBER.findall(text)}


def _parts(figure: str) -> set[str]:
    return {part.lstrip("0") or "0" for part in re.split(r"[-/:]", figure) if part}


def _unsupported(claim: str, support: str) -> list[str]:
    """Figures the passage does not contain. A date may be written another way: 3 March 2026."""
    whole = _figures(support)
    loose = whole | {part for figure in whole for part in _parts(figure)}
    return sorted(f for f in _figures(claim) if f not in whole and not _parts(f) <= loose)


def assess(
    summary: str,
    evidence: Mapping[int, sqlite3.Row],
    computed: Collection[str] = (),
) -> list[Claim]:
    """One claim per sentence that cites something or states a figure.

    ``computed`` holds results of the calculator: figures worked out from a passage, not in it.
    """
    worked_out = set().union(*(_figures(result) for result in computed)) if computed else set()
    claims: list[Claim] = []
    for sentence in sentences(summary):
        numbers = cited(sentence)
        # Digits inside an address are not a figure.
        plain = _URL.sub("", _CITE.sub("", sentence))
        bare = re.sub(r"^\s*Q\d+[:.)]\s*", "", plain).strip()
        if not numbers:
            if _figures(bare) - worked_out:
                claims.append(Claim(bare, (), "states a figure without a citation"))
            continue
        missing = [n for n in numbers if n not in evidence]
        if missing:
            claims.append(
                Claim(bare, numbers, f"cites evidence that does not exist: E{missing[0]}")
            )
            continue
        support = " ".join(
            f"{evidence[n]['passage']} {evidence[n]['title']} {evidence[n]['published_utc'] or ''}"
            for n in numbers
        )
        absent = [f for f in _unsupported(bare, support) if f not in worked_out]
        mentioned, known = set(words(bare)), set(words(support))
        shared = len(mentioned & known) / len(mentioned) if mentioned else 1.0
        problem = None
        if absent:
            problem = f"says {absent[0]}, which is not in the cited passage"
        # A sentence stating a calculated result words it as a sum, not as the passage does.
        elif shared < MIN_SHARED_WORDS and not _figures(bare) & worked_out:
            problem = "is not about what the cited passage says"
        claims.append(Claim(bare, numbers, problem))
    return claims


def check_citations(
    summary: str,
    conflicts: tuple[str, ...],
    unresolved: tuple[int, ...],
    evidence: Mapping[int, sqlite3.Row],
    questions: list[str],
    computed: Collection[str] = (),
) -> dict[str, object]:
    claims = assess(summary, evidence, computed)
    problems = [f'"{claim.text[:80]}" {claim.problem}' for claim in claims if claim.problem]
    if not any(claim.numbers for claim in claims):
        advice = "cite the passages you used, for example [E1]"
        if not evidence:
            advice = "search results are not evidence: open a page with web.fetch, then cite it"
        problems.insert(0, advice)
    for text in conflicts:
        known = {evidence[n]["source_id"] for n in cited(text) if n in evidence}
        if len(known) < 2:
            problems.append("each conflict must cite two different sources")
    for number in range(1, len(questions) + 1):
        answered = any(
            re.match(rf"\W*Q{number}\b", line) and cited(line) for line in summary.splitlines()
        )
        if not answered and number not in unresolved:
            problems.append(f"Q{number} has no cited line; answer it or list it in unresolved")
    if problems:
        return {"id": "citations", "status": "FAIL", "reason": "; ".join(problems[:3])}
    return {"id": "citations", "status": "PASS"}


def remove_unknown_links(text: str, evidence: Mapping[int, sqlite3.Row]) -> str:
    """The report prints addresses from the store. One the model typed must match it."""
    known = {str(row["canonical_url"]).rstrip("/") for row in evidence.values()}

    def keep(match: re.Match[str]) -> str:
        return match.group(0) if match.group(0).rstrip("/.,") in known else "[link removed]"

    return _URL.sub(keep, text)
