"""Deterministic media and document fixtures, generated on this Mac for the media tests."""

from __future__ import annotations

import json
import subprocess
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "tests/fixtures/media_fixture.swift"
TOOL = ROOT / "dist/fixtures/media-fixture"
HELPER = ROOT / "dist/helpers/suar-media"
BUILD_SECONDS = 300
TALK = (
    "Welcome to the retry tutorial. [[slnc 1500]] A retry loop runs the request again after a"
    " failure. [[slnc 1500]] Always wait longer between attempts. That is called exponential"
    " backoff."
)
SLIDES: list[tuple[list[str], float]] = [
    (["Retry tutorial", "Chapter one: why requests fail"], 4),
    (["for attempt in range(3):", "    response = send(request)", "    if response.ok: break"], 4),
    (["for attempt in range(3):", "    response = send(request)", "    if response.ok: break"], 2),
    (["Exponential backoff", "delay = base * 2 ** attempt"], 4),
]


def _newer(target: Path, *sources: Path) -> bool:
    return target.exists() and all(target.stat().st_mtime >= s.stat().st_mtime for s in sources)


def helper() -> Path:
    """The production helper, built on demand."""
    sources = sorted((ROOT / "apps/helpers/media").glob("*.swift"))
    if not _newer(HELPER, *sources):
        subprocess.run(
            ["/bin/sh", str(ROOT / "scripts/build_helper.sh"), "media"],
            check=True,
            capture_output=True,
            timeout=BUILD_SECONDS,
        )
    return HELPER


def tool() -> Path:
    if not _newer(TOOL, SOURCE):
        TOOL.parent.mkdir(parents=True, exist_ok=True)
        command = ["/usr/bin/xcrun", "swiftc", "-O", "-swift-version", "6", "-warnings-as-errors"]
        subprocess.run(
            [*command, "-o", str(TOOL), str(SOURCE)],
            check=True,
            capture_output=True,
            timeout=BUILD_SECONDS,
        )
    return TOOL


def _run(*arguments: str) -> None:
    subprocess.run([str(tool()), *arguments], check=True, capture_output=True, timeout=120)


def speech(path: Path, text: str = TALK) -> Path:
    """Synthetic speech with known words (the system voice)."""
    subprocess.run(["/usr/bin/say", "-o", str(path), text], check=True, timeout=120)
    return path


def video(
    path: Path,
    slides: list[tuple[list[str], float]] | None = None,
    *,
    audio: Path | None = None,
    captions: list[tuple[float, float, str]] | None = None,
    size: tuple[int, int] = (960, 540),
) -> Path:
    spec: dict[str, object] = {
        "width": size[0],
        "height": size[1],
        "fps": 10,
        "slides": [{"lines": lines, "seconds": seconds} for lines, seconds in slides or SLIDES],
    }
    if audio is not None:
        spec["audio"] = str(audio)
    if captions is not None:
        spec["captions"] = [{"start": a, "end": b, "text": text} for a, b, text in captions]
    plan = path.with_suffix(".json")
    plan.write_text(json.dumps(spec))
    _run("video", str(path), str(plan))
    plan.unlink()
    return path


def image(path: Path, *lines: str) -> Path:
    _run("image", str(path), *lines)
    return path


def pdf(path: Path, pages: list[dict[str, list[str]]], title: str = "") -> Path:
    plan = path.with_suffix(".json")
    plan.write_text(json.dumps({"title": title, "pages": pages} if title else {"pages": pages}))
    _run("pdf", str(path), str(plan))
    plan.unlink()
    return path


CONTENT_TYPES = '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>'
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
S = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
P = "http://schemas.openxmlformats.org/presentationml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
RELS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def archive(path: Path, members: dict[str, str | bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("[Content_Types].xml", CONTENT_TYPES)
        for name, data in members.items():
            package.writestr(name, data)
    return path


def docx(path: Path, paragraphs: list[str], **extra: str | bytes) -> Path:
    body = "".join(f"<w:p><w:r><w:t>{_escape(text)}</w:t></w:r></w:p>" for text in paragraphs)
    document = (
        f'<?xml version="1.0"?><w:document xmlns:w="{W}"><w:body>{body}</w:body></w:document>'
    )
    return archive(path, {"word/document.xml": document, **extra})


def xlsx(path: Path, sheets: dict[str, list[list[str]]]) -> Path:
    names = "".join(
        f'<sheet name="{_escape(name)}" sheetId="{n}" r:id="rId{n}"/>'
        for n, name in enumerate(sheets, 1)
    )
    members: dict[str, str | bytes] = {
        "xl/workbook.xml": (
            f'<workbook xmlns="{S}" xmlns:r="{R}"><sheets>{names}</sheets></workbook>'
        ),
        "xl/_rels/workbook.xml.rels": f'<Relationships xmlns="{RELS}">'
        + "".join(
            f'<Relationship Id="rId{n}" Type="sheet" Target="worksheets/sheet{n}.xml"/>'
            for n in range(1, len(sheets) + 1)
        )
        + "</Relationships>",
    }
    for n, rows in enumerate(sheets.values(), 1):
        data = "".join(
            f'<row r="{r}">'
            + "".join(f'<c t="inlineStr"><is><t>{_escape(cell)}</t></is></c>' for cell in row)
            + "</row>"
            for r, row in enumerate(rows, 1)
        )
        members[f"xl/worksheets/sheet{n}.xml"] = (
            f'<worksheet xmlns="{S}"><sheetData>{data}</sheetData></worksheet>'
        )
    return archive(path, members)


def pptx(path: Path, slides: list[list[str]]) -> Path:
    members: dict[str, str | bytes] = {"ppt/presentation.xml": f'<p:presentation xmlns:p="{P}"/>'}
    for n, lines in enumerate(slides, 1):
        text = "".join(f"<a:p><a:r><a:t>{_escape(line)}</a:t></a:r></a:p>" for line in lines)
        members[f"ppt/slides/slide{n}.xml"] = (
            f'<p:sld xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree><p:sp><p:txBody>{text}'
            "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
        )
    return archive(path, members)


_LIBRARY: dict[str, Path] = {}
REPORT = [
    {"text": ["Quarterly report", "Revenue grew 12 percent in the third quarter."]},
    {"scan": ["Scanned appendix", "Signed by the auditor on 4 May 2026"]},
    {},
]


def library() -> dict[str, Path]:
    """The slow fixtures, generated once per test run and copied into each test's folder."""
    if not _LIBRARY:
        import atexit
        import shutil
        import tempfile

        folder = Path(tempfile.mkdtemp(prefix="suar-media-fixtures-")).resolve()
        atexit.register(shutil.rmtree, folder, ignore_errors=True)
        helper()
        audio = speech(folder / "talk.aiff")
        _LIBRARY.update(
            {
                "talk.aiff": audio,
                "talk.mov": video(folder / "talk.mov", audio=audio),
                "silent.mov": video(folder / "silent.mov", [(["Only slides"], 6)]),
                "cc.mov": video(
                    folder / "cc.mov",
                    [(["Captioned"], 6)],
                    captions=[
                        (0.5, 2.5, "Hello from the caption track."),
                        (3.0, 5.0, "Second caption line."),
                    ],
                ),
                "quiet.aiff": speech(folder / "quiet.aiff", "[[slnc 3000]]"),
                "report.pdf": pdf(folder / "report.pdf", REPORT, title="Quarterly report"),
                "invoice.png": image(
                    folder / "invoice.png", "Invoice 4417", "Total due: 1,280.50 EUR"
                ),
            }
        )
    return _LIBRARY


def take(work: Path, name: str, rename: str = "") -> Path:
    """Copy one generated fixture into a test's own folder."""
    import shutil

    return Path(shutil.copy(library()[name], work / (rename or name)))


FAKE = """#!/bin/sh
out=""; start=0; prev=""
for a in "$@"; do
  [ "$prev" = "--out" ] && out="$a"
  [ "$prev" = "--start-ms" ] && start="$a"
  prev="$a"
done
case "$1" in
inspect)
  %(inspect)s
  printf '{"duration_ms":20000,"title":"%%s","tracks":[{"id":1,"kind":"soun",' "$title"
  printf '"codec":"aac","duration_ms":20000}]}'
  ;;
transcribe)
  %(transcribe)s
  ;;
esac
"""
FAKE_TRANSCRIBE = {
    "missing": (
        'printf \'{"error":"SPEECH_MODEL_MISSING","message":"the speech model for en-US is'
        " not installed on this Mac\"}\\n' >&2; exit 1"
    ),
    "denied": (
        'printf \'{"error":"SPEECH_UNAVAILABLE","message":"speech recognition is not'
        " available on this Mac\"}\\n' >&2; exit 1"
    ),
    "hang": (
        'printf \'{"start_ms":0,"end_ms":2000,"text":"First sentence kept."}\\n\' >> "$out";'
        " sleep 600"
    ),
    "resume": (
        'printf \'{"start_ms":%s,"end_ms":20000,"text":"Resumed after %s."}\\n\''
        ' "$start" "$start" >> "$out";'
        ' printf \'{"segments":1,"covered_ms":20000,"duration_ms":20000,"complete":true}\''
    ),
}


def fake_helper(folder: Path, transcribe: str = "missing", inspect: str = 'title=""') -> Path:
    """A stand-in ``suar-media`` for states the real one cannot be put in on demand.

    Point ``SUAR_HELPERS`` at the returned folder. It answers ``inspect`` with one audio track
    and handles ``transcribe`` as named in ``FAKE_TRANSCRIBE``.
    """
    folder.mkdir(exist_ok=True)
    script = folder / "suar-media"
    script.write_text(FAKE % {"inspect": inspect, "transcribe": FAKE_TRANSCRIBE[transcribe]})
    script.chmod(0o755)
    return folder
