"""What a file is, decided from its first bytes. The name is only a hint between text formats."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

Family = Literal["media", "pdf", "office", "image", "text", "unsupported"]
HEAD_BYTES: Final = 4096
_QUICKTIME_ATOMS = (b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot")
_IMAGE_BRANDS = (b"heic", b"heix", b"hevc", b"mif1", b"msf1", b"avif")
_TEXT_FORMATS = {
    "md": "markdown", "markdown": "markdown", "csv": "csv", "tsv": "tsv", "htm": "html",
    "html": "html", "xhtml": "html", "srt": "captions", "vtt": "captions", "json": "json",
}  # fmt: skip


@dataclass(frozen=True, slots=True)
class Sniffed:
    family: Family
    format: str
    # Why an unsupported file is not read, in words for the owner.
    reason: str = ""


_BOMS = ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16"), (b"\xfe\xff", "utf-16"))


def _text(head: bytes, extension: str) -> Sniffed:
    encoding = next((name for mark, name in _BOMS if head.startswith(mark)), None)
    if encoding is None:
        encoding = "utf-8"
        if b"\0" in head:
            return Sniffed("unsupported", "binary", "the file is not text and not a known format")
    try:
        # The last bytes may cut a character in half.
        opening = head.decode(encoding, "strict" if len(head) < HEAD_BYTES else "ignore")
    except UnicodeDecodeError:
        return Sniffed("unsupported", "binary", "the file is not text and not a known format")
    start = opening.lstrip("\ufeff \t\r\n").lower()
    if start.startswith(("<!doctype html", "<html")):
        return Sniffed("text", "html")
    if start.startswith("webvtt"):
        return Sniffed("text", "captions")
    if start.startswith("{\\rtf"):
        return Sniffed("unsupported", "rtf", "RTF is not read; save it as .docx or plain text")
    return Sniffed("text", _TEXT_FORMATS.get(extension, "plain"))


def sniff(head: bytes, extension: str = "") -> Sniffed:
    """Classify by content. ``extension`` is lower case without the dot."""
    if not head:
        return Sniffed("unsupported", "empty", "the file is empty")
    if b"%PDF-" in head[:1024]:
        return Sniffed("pdf", "pdf")
    if head.startswith(b"PK\x03\x04"):
        return Sniffed("office", "zip")
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return Sniffed(
            "unsupported", "ole2", "legacy Office files are not read; save as .docx, .xlsx or .pptx"
        )
    if head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF8", b"II*\0", b"MM\0*", b"BM")):
        return Sniffed("image", "image")
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return Sniffed("image", "image")
    if head[4:8] == b"ftyp":
        still = head[8:12] in _IMAGE_BRANDS
        return Sniffed("image", "image") if still else Sniffed("media", "mpeg4")
    if head[4:8] in _QUICKTIME_ATOMS:
        return Sniffed("media", "quicktime")
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return Sniffed("media", "wave")
    if head[:4] == b"FORM" and head[8:12] in (b"AIFF", b"AIFC"):
        return Sniffed("media", "aiff")
    if head.startswith((b"caff", b"fLaC", b"ID3", b"#!AMR")):
        return Sniffed("media", "audio")
    if len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0 and extension in ("mp3", "aac"):
        return Sniffed("media", "audio")
    if head.startswith(b"\x1a\x45\xdf\xa3") or (head[:4] == b"RIFF" and head[8:12] == b"AVI "):
        return Sniffed(
            "unsupported", "container", "this video container is not supported; convert it to .mp4"
        )
    return _text(head, extension)
