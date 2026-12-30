"""Sidecar captions (.srt, .vtt): cue times and text exactly as the file gives them."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from typing import Final

MAX_CUES: Final = 20_000
MAX_CUE_CHARS: Final = 2_000
_TIME = r"(?:(\d{1,3}):)?(\d{1,2}):(\d{2})[.,](\d{1,3})"
_TIMING = re.compile(rf"^\s*{_TIME}\s*-->\s*{_TIME}")
_VOICE = re.compile(r"<v(?:\.[^\s>]*)?\s+([^>]{1,80})>")
_TAG = re.compile(r"<[^>]{0,200}>|\{\\[^}]{0,40}\}")
_SKIPPED_BLOCKS = ("NOTE", "STYLE", "REGION")


@dataclass(frozen=True, slots=True)
class Cue:
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True, slots=True)
class Captions:
    format: str
    cues: tuple[Cue, ...]
    # Blocks that looked like cues but had no valid time range.
    malformed: int
    truncated: bool


def _milliseconds(hours: str | None, minutes: str, seconds: str, fraction: str) -> int:
    return (
        int(hours or 0) * 3_600_000
        + int(minutes) * 60_000
        + int(seconds) * 1000
        + int(fraction.ljust(3, "0"))
    )


def _clean(lines: list[str]) -> list[str]:
    cleaned: list[str] = []
    for line in lines:
        # A voice tag names the speaker; the label is kept as the file states it.
        line = _VOICE.sub(lambda match: f"{match.group(1).strip()}: ", line)
        text = " ".join(html.unescape(_TAG.sub("", line)).split())
        if text:
            cleaned.append(text)
    return cleaned


def decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    return data.decode("utf-8-sig", "replace")


def parse_captions(data: bytes) -> Captions:
    """Cues in time order. Lines a rolling caption repeats from the previous cue appear once."""
    text = decode(data).replace("\r\n", "\n").replace("\r", "\n")
    kind = "vtt" if text.lstrip("\ufeff").startswith("WEBVTT") else "srt"
    raw: list[tuple[int, int, list[str]]] = []
    malformed = 0
    for block in re.split(r"\n[ \t]*\n", text):
        lines = [line for line in block.split("\n") if line.strip()]
        if not lines or lines[0].startswith(("WEBVTT", *_SKIPPED_BLOCKS)):
            continue
        at = next((i for i, line in enumerate(lines[:2]) if "-->" in line), None)
        if at is None:
            continue
        match = _TIMING.match(lines[at])
        if match is None:
            malformed += 1
            continue
        start, end = _milliseconds(*match.groups()[:4]), _milliseconds(*match.groups()[4:])
        if end < start:
            malformed += 1
            continue
        raw.append((start, end, _clean(lines[at + 1 :])))
    raw.sort(key=lambda cue: (cue[0], cue[1]))
    cues: list[Cue] = []
    previous: list[str] = []
    for start, end, lines in raw:
        fresh = lines
        for overlap in range(min(len(previous), len(lines)), 0, -1):
            if previous[-overlap:] == lines[:overlap]:
                fresh = lines[overlap:]
                break
        previous = lines
        if fresh:
            cues.append(Cue(start, end, " ".join(fresh)[:MAX_CUE_CHARS]))
    return Captions(kind, tuple(cues[:MAX_CUES]), malformed, len(cues) > MAX_CUES)
