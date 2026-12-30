"""Shared shapes: one stored unit of text and where in the file it came from."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from typing import Literal

LayerKind = Literal["CAPTION", "SPEECH", "SCREEN", "TEXT"]


@dataclass(frozen=True, slots=True)
class Segment:
    """Text exactly as it was read, with a locator: a time range, a page, a slide, lines."""

    text: str
    locator: dict[str, object]
    start_ms: int | None = None
    end_ms: int | None = None
    confidence: float | None = None
    # Extra facts that are stored but not shown inline: OCR boxes, a frame digest, word times.
    detail: dict[str, object] = field(default_factory=dict)


def clean(text: str) -> str:
    """Drop control and invisible formatting characters; keep line breaks and tabs."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(
        c for c in text if c in "\n\t" or unicodedata.category(c) not in ("Cc", "Cf", "Co", "Cs")
    )


def clock(milliseconds: int, *, ceil: bool = False) -> str:
    """Whole seconds as mm:ss, or h:mm:ss from one hour on. An end time rounds up."""
    seconds = -(-milliseconds // 1000) if ceil else milliseconds // 1000
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"
