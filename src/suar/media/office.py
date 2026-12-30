"""DOCX, XLSX and PPTX text with the standard library. These files are zip archives of XML.

Nothing is extracted to disk, no macro or script is run, no external link is followed, and an
archive that expands beyond its limits is refused before its content is parsed.
"""

from __future__ import annotations

import posixpath
import re
import zipfile
from pathlib import Path
from typing import Final
from xml.etree import ElementTree

from suar.errors import ToolFailure
from suar.media.model import Segment, clean
from suar.media.settings import MIB, MediaSettings

MAX_PART_BYTES: Final = 64 * MIB
ROWS_PER_UNIT: Final = 40
PARAGRAPHS_PER_UNIT: Final = 12
MAX_CELL_CHARS: Final = 500
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_REL = "{http://schemas.openxmlformats.org/package/2006/relationships}"
_MAIN_PARTS = {
    "word/document.xml": "docx",
    "xl/workbook.xml": "xlsx",
    "ppt/presentation.xml": "pptx",
}
_NUMBERED = re.compile(r"(\d+)\.xml$")


def _bomb(message: str) -> ToolFailure:
    return ToolFailure(message, reason="ARCHIVE_LIMIT")


class Package:
    """An OOXML archive opened under limits. Member names never touch the filesystem."""

    def __init__(self, path: Path, settings: MediaSettings) -> None:
        self._budget = settings.max_archive_mb * MIB
        try:
            self._zip = zipfile.ZipFile(path)
        except (zipfile.BadZipFile, OSError) as error:
            raise ToolFailure("the file is not a valid Office archive", reason="CORRUPT") from error
        entries = self._zip.infolist()
        if len(entries) > settings.max_archive_entries:
            self._zip.close()
            raise _bomb(f"the archive has more than {settings.max_archive_entries} entries")
        declared = 0
        for entry in entries:
            name = entry.filename
            unsafe = name.startswith(("/", "\\")) or ".." in name.replace("\\", "/").split("/")
            if unsafe or "\0" in name or re.match(r"^[A-Za-z]:", name):
                self._zip.close()
                raise ToolFailure("the archive holds an unsafe path", reason="ARCHIVE_PATH")
            if entry.flag_bits & 0x1:
                self._zip.close()
                raise ToolFailure("the document is password-protected", reason="DOCUMENT_LOCKED")
            ratio = entry.file_size / max(entry.compress_size, 1)
            if entry.file_size > MIB and ratio > settings.max_compression_ratio:
                self._zip.close()
                raise _bomb("an archive entry expands suspiciously far")
            declared += entry.file_size
        if declared > self._budget:
            self._zip.close()
            raise _bomb(f"the archive expands beyond {settings.max_archive_mb} MB")
        self.names = frozenset(entry.filename for entry in entries)
        self.format = next((kind for part, kind in _MAIN_PARTS.items() if part in self.names), "")
        self.has_macros = any(name.endswith("vbaProject.bin") for name in self.names)

    def close(self) -> None:
        self._zip.close()

    def __enter__(self) -> Package:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def read(self, name: str) -> bytes:
        """Decompress one member under the remaining budget, whatever its header claims."""
        limit = min(MAX_PART_BYTES, self._budget)
        try:
            with self._zip.open(name) as stream:
                data = stream.read(limit + 1)
        except (zipfile.BadZipFile, KeyError, OSError, EOFError, ValueError) as error:
            raise ToolFailure(f"the document part {name} is damaged", reason="CORRUPT") from error
        except NotImplementedError as error:
            raise ToolFailure("unsupported compression in the archive", reason="CORRUPT") from error
        if len(data) > limit:
            raise _bomb("the document expands beyond its size limit")
        self._budget -= len(data)
        return data

    def xml(self, name: str) -> ElementTree.Element:
        data = self.read(name)
        if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
            raise ToolFailure("the document declares XML entities", reason="FORMAT_DISABLED")
        try:
            return ElementTree.fromstring(data)  # noqa: S314 - entity declarations refused above
        except ElementTree.ParseError as error:
            raise ToolFailure(f"the document part {name} is damaged", reason="CORRUPT") from error

    def targets(self, part: str) -> dict[str, str]:
        """Relationship id -> member name. External targets are never followed."""
        folder, name = posixpath.split(part)
        rels = posixpath.join(folder, "_rels", f"{name}.rels")
        if rels not in self.names:
            return {}
        found: dict[str, str] = {}
        for item in self.xml(rels).iter(f"{_REL}Relationship"):
            if item.get("TargetMode") == "External":
                continue
            target = item.get("Target", "")
            member = posixpath.normpath(
                target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target)
            )
            if member in self.names:
                found[item.get("Id", "")] = member
        return found

    def numbered(self, prefix: str) -> list[str]:
        """Members such as ppt/slides/slide3.xml, in numeric order."""
        chosen = [name for name in self.names if name.startswith(prefix) and _NUMBERED.search(name)]
        return sorted(chosen, key=lambda name: int(_NUMBERED.search(name).group(1)))  # type: ignore[union-attr]


def _paragraph(node: ElementTree.Element) -> str:
    parts: list[str] = []
    for item in node.iter():
        if item.tag == f"{_W}t":
            parts.append(item.text or "")
        elif item.tag in (f"{_W}tab", f"{_W}br", f"{_W}cr"):
            parts.append("\t" if item.tag == f"{_W}tab" else "\n")
    return "".join(parts)


def _docx(package: Package) -> list[Segment]:
    body = package.xml("word/document.xml").find(f"{_W}body")
    lines: list[str] = []
    for block in body if body is not None else ():
        if block.tag == f"{_W}p":
            lines.append(_paragraph(block))
        elif block.tag == f"{_W}tbl":
            for row in block.iter(f"{_W}tr"):
                cells = [
                    "".join(_paragraph(p) for p in cell.iter(f"{_W}p")).strip()
                    for cell in row.iter(f"{_W}tc")
                ]
                lines.append(" | ".join(cells))
    kept = [(number, line) for number, line in enumerate(lines, 1) if line.strip()]
    segments: list[Segment] = []
    for start in range(0, len(kept), PARAGRAPHS_PER_UNIT):
        chunk = kept[start : start + PARAGRAPHS_PER_UNIT]
        locator: dict[str, object] = {"paragraphs": [chunk[0][0], chunk[-1][0]]}
        segments.append(Segment(clean("\n".join(line for _, line in chunk)), locator))
    return segments


def _shared_strings(package: Package) -> list[str]:
    if "xl/sharedStrings.xml" not in package.names:
        return []
    root = package.xml("xl/sharedStrings.xml")
    return ["".join(t.text or "" for t in item.iter(f"{_S}t")) for item in root.iter(f"{_S}si")]


def _cell(cell: ElementTree.Element, strings: list[str]) -> str:
    kind = cell.get("t", "n")
    if kind == "inlineStr":
        return "".join(t.text or "" for t in cell.iter(f"{_S}t"))
    value = cell.findtext(f"{_S}v") or ""
    if kind == "s":
        return strings[int(value)] if value.isdigit() and int(value) < len(strings) else ""
    if kind == "b":
        return "TRUE" if value == "1" else "FALSE"
    # A formula is shown as its stored result; it is never evaluated here.
    return value


def _xlsx(package: Package) -> list[Segment]:
    strings = _shared_strings(package)
    workbook = package.xml("xl/workbook.xml")
    targets = package.targets("xl/workbook.xml")
    segments: list[Segment] = []
    for sheet in workbook.iter(f"{_S}sheet"):
        member = targets.get(sheet.get(f"{_R}id", ""))
        if member is None:
            continue
        title = clean(sheet.get("name", "sheet"))[:80]
        rows: list[tuple[int, str]] = []
        for position, row in enumerate(package.xml(member).iter(f"{_S}row"), 1):
            number = int(row.get("r", "0")) if row.get("r", "").isdigit() else position
            cells = [_cell(cell, strings).strip()[:MAX_CELL_CHARS] for cell in row.iter(f"{_S}c")]
            if any(cells):
                rows.append((number, " | ".join(cells)))
        for start in range(0, len(rows), ROWS_PER_UNIT):
            chunk = rows[start : start + ROWS_PER_UNIT]
            locator: dict[str, object] = {"sheet": title, "rows": [chunk[0][0], chunk[-1][0]]}
            text = "\n".join(f"{number}: {line}" for number, line in chunk)
            segments.append(Segment(clean(text), locator))
    return segments


def _drawing_text(root: ElementTree.Element) -> str:
    lines = ["".join(t.text or "" for t in p.iter(f"{_A}t")) for p in root.iter(f"{_A}p")]
    return "\n".join(line for line in lines if line.strip())


def _pptx(package: Package) -> list[Segment]:
    segments: list[Segment] = []
    for number, member in enumerate(package.numbered("ppt/slides/slide"), 1):
        text = _drawing_text(package.xml(member))
        notes = next(
            (name for name in package.targets(member).values() if "notesSlide" in name), None
        )
        if notes is not None:
            spoken = _drawing_text(package.xml(notes))
            text = f"{text}\nSpeaker notes:\n{spoken}" if spoken.strip() else text
        if text.strip():
            segments.append(Segment(clean(text), {"slide": number}))
    return segments


def read_office(path: Path, settings: MediaSettings) -> tuple[str, list[Segment], list[str]]:
    """(format, units, notes). Raises ``ToolFailure`` for anything unsafe or unreadable."""
    with Package(path, settings) as package:
        if not package.format or "[Content_Types].xml" not in package.names:
            raise ToolFailure(
                "the archive is not a Word, Excel or PowerPoint document", reason="UNSUPPORTED_TYPE"
            )
        reader = {"docx": _docx, "xlsx": _xlsx, "pptx": _pptx}[package.format]
        try:
            segments = reader(package)
        except RecursionError as error:
            raise ToolFailure("the document is nested too deeply", reason="CORRUPT") from error
        notes = ["The file holds macros. They were not run."] if package.has_macros else []
        return package.format, segments, notes
