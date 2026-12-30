"""Turns raw helper output into stored segments, and merges layers by time (B24, B25)."""

from __future__ import annotations

from typing import Final

from suar.media.captions import Cue
from suar.media.model import Segment
from suar.research.extract import words

MAX_SEGMENT_CHARS: Final = 320
LOW_CONFIDENCE: Final = 0.5
SAME_WORDS: Final = 0.8
_SENTENCE_END = (".", "?", "!")


def _whole(value: object) -> int:
    return max(0, int(value)) if isinstance(value, int | float) else 0


def _mean(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 3) if values else None


def _scores(items: list[dict[str, object]]) -> list[float]:
    found = (item.get("confidence") for item in items)
    return [float(value) for value in found if isinstance(value, int | float)]


def timed_segment(text: str, start: int, end: int, confidence: float | None) -> Segment:
    end = max(start, end)
    return Segment(text, {"start_ms": start, "end_ms": end}, start, end, confidence)


def speech_segments(line: dict[str, object]) -> list[Segment]:
    """One recognised result, split at word boundaries when it runs long. The confidence is
    the recogniser's own, averaged over the words; none is made up when it gives none."""
    text = str(line.get("text", "")).strip()
    raw = line.get("words")
    spoken = [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
    if not text:
        return []
    if len(text) <= MAX_SEGMENT_CHARS or not spoken:
        scores = _scores(spoken)
        return [
            timed_segment(
                text, _whole(line.get("start_ms")), _whole(line.get("end_ms")), _mean(scores)
            )
        ]
    found: list[Segment] = []
    group: list[dict[str, object]] = []
    size = 0
    for index, word in enumerate(spoken):
        group.append(word)
        size += len(str(word.get("text", ""))) + 1
        full = size >= MAX_SEGMENT_CHARS
        pause = size >= MAX_SEGMENT_CHARS // 2 and str(word.get("text", "")).endswith(_SENTENCE_END)
        if full or pause or index == len(spoken) - 1:
            scores = _scores(group)
            found.append(
                timed_segment(
                    " ".join(str(w.get("text", "")) for w in group),
                    _whole(group[0].get("start_ms")),
                    _whole(group[-1].get("end_ms")),
                    _mean(scores),
                )
            )
            group, size = [], 0
    return found


def cue_segments(cues: tuple[Cue, ...]) -> list[Segment]:
    return [
        timed_segment(cue.text, cue.start_ms, cue.end_ms, None) for cue in cues if cue.text.strip()
    ]


def scene_segment(line: dict[str, object]) -> Segment | None:
    """The text Vision read from one distinct picture. None when it read nothing."""
    raw = line.get("lines")
    lines = [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
    text = "\n".join(
        str(item.get("text", "")) for item in lines if str(item.get("text", "")).strip()
    )
    if not text.strip():
        return None
    start, end = _whole(line.get("start_ms")), _whole(line.get("end_ms"))
    end = max(start, end)
    scores = _scores(lines)
    detail: dict[str, object] = {
        "digest": str(line.get("digest", "")),
        "width": _whole(line.get("width")),
        "height": _whole(line.get("height")),
        "boxes": [{"text": i.get("text"), "box": i.get("box")} for i in lines[:200]],
    }
    locator: dict[str, object] = {
        "start_ms": start,
        "end_ms": end,
        "frame": _whole(line.get("scene")),
    }
    return Segment(text, locator, start, end, _mean(scores), detail)


def _normal(text: str) -> str:
    return " ".join(text.split()).casefold()


def merge_scenes(segments: list[Segment]) -> list[Segment]:
    """A slide that stays up, or comes straight back after a flicker, is one entry with its
    whole time range. The same slide shown again later stays a separate entry."""
    merged: list[Segment] = []
    for segment in sorted(segments, key=lambda item: (item.start_ms or 0, item.end_ms or 0)):
        last = merged[-1] if merged else None
        if last is not None and _normal(last.text) == _normal(segment.text):
            end = max(last.end_ms or 0, segment.end_ms or 0)
            locator = {**last.locator, "end_ms": end}
            merged[-1] = Segment(
                last.text, locator, last.start_ms, end, last.confidence, last.detail
            )
        else:
            merged.append(segment)
    return merged


def same_words(first: str, second: str) -> bool:
    """Whether two texts say the same thing, word for word, give or take a little."""
    one, two = set(words(first)), set(words(second))
    if not one or not two:
        return False
    return len(one & two) / len(one | two) >= SAME_WORDS


def uncertain(segments: list[Segment]) -> list[Segment]:
    return [s for s in segments if s.confidence is not None and s.confidence < LOW_CONFIDENCE]
