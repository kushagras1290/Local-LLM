"""Which active skills fit an objective (B10): deterministic word overlap, a few results."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from suar.research.extract import words
from suar.skills.manifest import Manifest

NAME_WEIGHT: Final = 3
TAG_WEIGHT: Final = 3
WORD_WEIGHT: Final = 1
MAX_OBJECTIVE_CHARS: Final = 4000
NOTE_CHARS: Final = 240
_SPACE = re.compile(r"\s+")
_SPLIT = re.compile(r"[._\-]+")


@dataclass(frozen=True, slots=True)
class Candidate:
    manifest: Manifest
    hash: str
    # "owner" only when the owner said they wrote it. Anything else is someone else's text.
    source: str

    @property
    def trusted_text(self) -> bool:
        return self.source == "owner"


def _score(wanted: frozenset[str], candidate: Candidate) -> int:
    manifest = candidate.manifest
    names = set(_SPLIT.split(manifest.name))
    tags = {part for tag in manifest.tags for part in _SPLIT.split(tag)}
    score = NAME_WEIGHT * len(wanted & names) + TAG_WEIGHT * len(wanted & (tags - names))
    if candidate.trusted_text:
        # A description nobody vouched for could be stuffed with words to match everything.
        described = set(words(manifest.description)) - names - tags
        score += WORD_WEIGHT * len(wanted & described)
    return score


def rank(objective: str, candidates: list[Candidate], limit: int) -> list[Candidate]:
    """Best matches first; ties by name, so the same question always gets the same answer."""
    text = objective[:MAX_OBJECTIVE_CHARS]
    wanted = frozenset(part for word in words(text) for part in (word, *_SPLIT.split(word)))
    scored = [(_score(wanted, item), item) for item in candidates]
    scored = [pair for pair in scored if pair[0] > 0]
    scored.sort(key=lambda pair: (-pair[0], pair[1].manifest.name))
    return [item for _, item in scored[:limit]]


def _inputs(manifest: Manifest) -> str:
    """Names and types only: both are checked identifiers, safe to show whoever wrote them."""
    parts = [
        f"{name}: {spec.type}{' (required)' if name in manifest.inputs.required else ''}"
        for name, spec in manifest.inputs.properties.items()
    ]
    return ", ".join(parts) or "none"


def note(candidate: Candidate) -> str:
    """One line for the planner. Text the owner did not write is left out of it."""
    manifest = candidate.manifest
    head = f"Approved skill {manifest.name} {manifest.version}"
    if candidate.trusted_text:
        described = _SPACE.sub(" ", manifest.description).strip()[:NOTE_CHARS]
        head = f"{head}: {described}"
    else:
        head = f"{head} (description withheld, not written by the owner; skill.find shows it)"
    return f'{head} Run it with skill.run, skill "{manifest.name}", inputs {{{_inputs(manifest)}}}.'


def entry(candidate: Candidate) -> dict[str, object]:
    """A skill.find result. This is tool output, so the description is data, not an instruction."""
    manifest = candidate.manifest
    return {
        "name": manifest.name,
        "version": manifest.version,
        "hash": candidate.hash,
        "description": manifest.description,
        "description_written_by_owner": candidate.trusted_text,
        "tags": list(manifest.tags),
        "inputs": manifest.input_schema(),
        "path_inputs": manifest.path_inputs(),
        "effect": manifest.effect,
        "network": manifest.network.enabled,
        "limitations": manifest.limitations,
    }
