"""Text files read in Python: plain text, Markdown, CSV, HTML, captions (B26)."""

from __future__ import annotations

from typing import Final

from suar.media.captions import decode
from suar.media.model import Segment, clean
from suar.research.extract import extract

LINES_PER_UNIT: Final = 40
MAX_LINE_CHARS: Final = 2000


def text_segments(data: bytes, kind: str, name: str) -> tuple[str, list[Segment], list[str]]:
    """(title, units, notes). HTML loses scripts, styles and hidden text, as on the web."""
    notes: list[str] = []
    title = name
    if kind == "html":
        page = extract(data, "text/html", None, name)
        title, text = page.title or name, page.text
    else:
        text = decode(data)
        if "\ufffd" in text:
            notes.append("Some bytes are not valid text and are shown as \ufffd.")
    lines = clean(text).split("\n")
    if any(len(line) > MAX_LINE_CHARS for line in lines):
        notes.append(f"Lines longer than {MAX_LINE_CHARS} characters were cut.")
    segments: list[Segment] = []
    for start in range(0, len(lines), LINES_PER_UNIT):
        chunk = [line[:MAX_LINE_CHARS] for line in lines[start : start + LINES_PER_UNIT]]
        if any(line.strip() for line in chunk):
            locator: dict[str, object] = {"lines": [start + 1, start + len(chunk)]}
            segments.append(Segment("\n".join(chunk), locator))
    return title, segments, notes
