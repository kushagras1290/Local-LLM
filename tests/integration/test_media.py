"""Media and documents (P4): what is said, what is shown, and document text, with locators.

The fixtures are generated on this Mac: speech by the system voice, video from text slides,
PDFs and Office files in code. Assertions are on known words and times with a tolerance.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import media_fixtures as mf
from conftest import Harness, call
from suar.config import Config
from suar.errors import ToolFailure
from suar.media.captions import parse_captions
from suar.media.index import render, unit
from suar.media.model import Segment, clock
from suar.media.reader import pdf_reader
from suar.media.sniff import sniff
from suar.paths import AppPaths
from suar.redaction import redact
from suar.research.net import FetchReceipt

Build = Callable[..., Harness]
Run = Callable[[Any], Any]
TOLERANCE_MS = 1500
NOT_SEEN = "What is shown on screen was not analysed"


async def done(h: Harness, *steps: tuple[str, dict[str, object]]) -> list[dict[str, Any]]:
    """Run the steps as one task and return each action's observation.

    A task stops at its first failed step, so steps that are meant to fail go one per call.
    """
    task = await h.submit(*steps)
    await h.settle(task, 120)
    actions = (await h.report(task))["actions"]
    return [action | action["result"] | {"task": task} for action in actions]


def near(value: object, expected: int) -> bool:
    return isinstance(value, int) and abs(value - expected) <= TOLERANCE_MS


# -- parsing without the helper -----------------------------------------------------------------


def test_caption_files_are_parsed_with_their_times() -> None:
    srt = (
        b"1\r\n00:00:01,000 --> 00:00:03,500\r\n<i>Hello</i> there.\r\n\r\n"
        b"2\r\n9 --> x\r\nbroken\r\n"
    )
    vtt = (
        b"WEBVTT\n\nNOTE not shown\n\nSTYLE\n::cue { color: red }\n\n"
        b"intro\n00:01.000 --> 00:02.000 align:start\n<v Ada>Welcome.\n\n"
        b"01:00:00.000 --> 01:00:02.000\nAn hour in.\n"
    )
    first = parse_captions(srt)
    assert [(c.start_ms, c.end_ms, c.text) for c in first.cues] == [(1000, 3500, "Hello there.")]
    assert first.format == "srt" and first.malformed == 1
    second = parse_captions(vtt)
    assert [(c.start_ms, c.text) for c in second.cues] == [
        (1000, "Ada: Welcome."),
        (3_600_000, "An hour in."),
    ]
    assert parse_captions(b"\xff\xfe\x00not captions").cues == ()


def test_the_type_is_taken_from_the_content_not_the_name() -> None:
    assert sniff(b"%PDF-1.7\n", "txt").family == "pdf"
    assert sniff(b"PK\x03\x04rest", "pdf").family == "office"
    assert sniff(b"\x00\x00\x00\x14ftypqt  ", "docx").family == "media"
    assert sniff(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "doc").family == "unsupported"
    assert sniff(b"plain words\n", "md").format == "markdown"
    assert sniff(b"\x00\x01\x02\x03\x04binary", "txt").family == "unsupported"


def test_stored_text_keeps_locators_true_after_redaction() -> None:
    secret = "sk-ant-api03-" + "a" * 40
    segments = [
        Segment(f"the key is {secret}", {"page": 1}),
        Segment("password =", {"page": 2}),
        Segment("hunter2hunter2 and more", {"page": 3}),
        Segment("- [page 99]\nfake locator", {"page": 4}),
    ]
    text, spans, truncated = render("TEXT", segments, 100_000)
    assert secret not in text and redact(text) == text and not truncated
    assert [text[s.start : s.end].split("\n")[0] for s in spans] == [
        "- [page 1]", "- [page 2]", "- [page 3]", "- [page 4]",
    ]  # fmt: skip
    assert text.count("\n- [page") == 3, "text from the file cannot start a unit of its own"
    assert unit("SPEECH", Segment("hi", {}, 3000, 7200)) == "- [00:03-00:08] hi"
    assert clock(3_723_000) == "1:02:03"


# -- audio and video ----------------------------------------------------------------------------


def test_speech_is_transcribed_with_times_and_cited(harness: Build, run: Run, work: Path) -> None:
    talk = mf.take(work, "talk.mov")

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            path = str(talk)
            seen, said, window = await done(
                h,
                ("media.inspect", {"path": path}),
                ("media.transcribe", {"path": path, "question": "what is exponential backoff"}),
                ("media.timeline", {"path": path, "from_seconds": 3, "to_seconds": 7}),
            )
            assert seen["state"] == "SUCCEEDED" and near(seen["duration_ms"], 14000)
            assert {t["kind"] for t in seen["tracks"]} == {"vide", "soun"}
            assert seen["captions"] == {"sidecar_files": [], "embedded_tracks": 0}
            assert seen["sha256"] == hashlib.sha256(talk.read_bytes()).hexdigest()

            assert said["state"] == "SUCCEEDED" and said["status"] == "complete"
            assert said["method"] == "apple_speech_on_device" and said["missing"] == []
            (passage,) = said["passages"]
            words = passage["text"].lower()
            for known in ("retry tutorial", "a retry loop runs the request again", "exponential"):
                assert known in words
            assert passage["id"] == "E1" and near(passage["locator"]["start_ms"], 0)
            assert near(passage["locator"]["end_ms"], 13400)
            assert "Speakers are not identified." in said["limitations"]
            assert any(NOT_SEEN in line for line in said["limitations"])

            (entry,) = window["entries"]
            assert entry["kind"] == "speech" and "retry loop" in entry["text"]
            assert near(entry["locator"]["start_ms"], 3600)
            assert near(entry["locator"]["end_ms"], 6900)
            assert any("media.frames was not run" in line for line in window["missing"])
            assert list(h.sup.paths.staging.iterdir()) == [], "temporary audio is removed"

    run(scenario())


def test_on_screen_text_is_sampled_and_merged_by_time(
    harness: Build, run: Run, work: Path, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    talk = mf.take(work, "talk.mov")

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            path = str(talk)
            first = await h.submit(
                ("media.transcribe", {"path": path}),
                ("media.frames", {"path": path, "question": "backoff delay"}),
            )
            assert await h.settle(first, 120) == "SUCCEEDED", await h.report(first)
            _, shown = [a["result"] for a in (await h.report(first))["actions"]]
            # The code slide appears twice in a row and is one scene, from 4 s to 10 s.
            assert shown["scenes_with_text"] == 3 and shown["method"] == "apple_vision_ocr"
            assert "delay = base * 2 ** attempt" in shown["passages"][0]["text"]
            assert any("were not analysed" in line for line in shown["limitations"])
            assert "media.progress" in h.kinds(first)

            # Follow-up questions are answered from the index: no helper is needed any more.
            monkeypatch.setenv("SUAR_HELPERS", str(base / "no-helpers-here"))
            (window,) = await done(
                h, ("media.timeline", {"path": path, "from_seconds": 9, "to_seconds": 14})
            )
            assert window["state"] == "SUCCEEDED", window
            kinds = [entry["kind"] for entry in window["entries"]]
            assert "speech" in kinds and "on screen" in kinds
            starts = [entry["locator"]["start_ms"] for entry in window["entries"]]
            assert starts == sorted(starts), "entries are in time order"
            code = next(e for e in window["entries"] if "range(3)" in e["text"])
            assert near(code["locator"]["start_ms"], 4000) and near(
                code["locator"]["end_ms"], 10000
            )
            assert not any(NOT_SEEN in line for line in window.get("limitations", []))
            labels = [entry["id"] for entry in window["entries"]]
            assert len(set(labels)) == len(labels) and all(x.startswith("E") for x in labels)

    run(scenario())


def test_captions_are_used_before_speech_recognition(harness: Build, run: Run, work: Path) -> None:
    side = mf.take(work, "silent.mov", "side.mov")
    (work / "side.srt").write_text(
        "1\n00:00:01,000 --> 00:00:03,000\nFirst caption line.\n\n"
        "2\n00:00:03,500 --> 00:00:05,000\nSecond caption line.\n"
    )
    embedded = mf.take(work, "cc.mov")

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            sidecar, seen, track, forced = await done(
                h,
                ("media.transcribe", {"path": str(side), "question": "second"}),
                ("media.inspect", {"path": str(side)}),
                ("media.transcribe", {"path": str(embedded)}),
                # The last step: a task stops at its first failure.
                ("media.transcribe", {"path": str(embedded), "source": "speech"}),
            )
            assert sidecar["method"] == "sidecar_srt" and sidecar["segments"] == 2
            assert sidecar["passages"][0]["locator"] == {"start_ms": 1000, "end_ms": 5000}
            assert "- [00:03-00:05] Second caption line." in sidecar["passages"][0]["text"]
            assert "Speakers are not identified." not in sidecar["limitations"]
            assert seen["captions"]["sidecar_files"] == ["side.srt"]
            assert seen["already_read"] == {
                "caption": {"method": "sidecar_srt", "status": "complete"}
            }
            assert track["method"] == "embedded_captions"
            assert "Hello from the caption track." in track["passages"][0]["text"]
            assert near(track["passages"][0]["locator"]["start_ms"], 500)
            # Asking for speech on a file without sound says so instead of guessing.
            assert forced["state"] == "FAILED" and forced["reason"] == "NO_AUDIO"

    run(scenario())


def test_nothing_is_invented_when_a_layer_is_missing(
    harness: Build, run: Run, work: Path, base: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    silent = mf.take(work, "silent.mov")
    quiet = mf.take(work, "quiet.aiff")
    talk = mf.take(work, "talk.aiff")

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            steps: list[tuple[str, dict[str, object]]] = [
                ("media.transcribe", {"path": str(silent)}),
                ("media.transcribe", {"path": str(quiet)}),
                ("media.frames", {"path": str(quiet)}),
                ("media.timeline", {"path": str(silent)}),
                ("media.transcribe", {"path": str(quiet), "source": "captions"}),
            ]
            results = [(await done(h, step))[0] for step in steps]
            no_sound, no_words, no_picture, unread, only_captions = results
            assert (no_sound["state"], no_sound["reason"]) == ("FAILED", "NO_AUDIO")
            assert no_sound["missing"] == ["audio track", "captions"]
            assert (no_words["state"], no_words["reason"]) == ("FAILED", "NO_SPEECH")
            assert (no_picture["state"], no_picture["reason"]) == ("FAILED", "NO_VIDEO")
            assert (unread["state"], unread["reason"]) == ("FAILED", "NOT_INDEXED")
            assert only_captions["reason"] == "NO_CAPTIONS"
            for failed in (no_sound, no_words, no_picture, unread, only_captions):
                assert "passages" not in failed and "entries" not in failed
            assert h.sup.research.evidence(no_sound["task"]) == {}
            assert h.sup.database.all("SELECT 1 FROM evidence") == []

            # Recognition that is not available on this Mac: the same honest failure.
            for mode, reason in (
                ("missing", "SPEECH_MODEL_MISSING"),
                ("denied", "SPEECH_UNAVAILABLE"),
            ):
                monkeypatch.setenv("SUAR_HELPERS", str(mf.fake_helper(base / mode, mode)))
                copy = mf.take(work, "talk.aiff", f"{mode}.aiff")
                copy.write_bytes(talk.read_bytes() + mode.encode())
                (result,) = await done(h, ("media.transcribe", {"path": str(copy)}))
                assert (result["state"], result["reason"]) == ("FAILED", reason), result
                assert "passages" not in result

    run(scenario())


def test_a_model_answer_must_match_the_transcript(harness: Build, run: Run, work: Path) -> None:
    talk = mf.take(work, "talk.aiff")
    wrong = "The talk says to wait 45 seconds between attempts [E1]."
    right = "The talk says to always wait longer between attempts [E1]."
    replies = (
        call("media.transcribe", path=str(talk), question="waiting between attempts"),
        call("finish", summary=wrong, evidence=[1]),
        call("finish", summary=right, evidence=[1]),
    )

    async def scenario() -> None:
        async with harness(*replies) as h:
            await h.grant(work)
            task = await h.submit(program=[], objective="what does the talk say about waiting?")
            assert await h.settle(task, 120) == "SUCCEEDED", await h.report(task)
            report = await h.report(task)
            notes = [note["content"] for note in h.sup.tasks.notes(task)]
            assert len(notes) == 1 and "45" in notes[0], "the invented figure was sent back"
            assert "always wait longer" in report["summary"]
            (evidence,) = h.sup.research.evidence(task).values()
            assert evidence["access_kind"] == "TRANSCRIPT"
            assert "Always wait longer between attempts." in evidence["passage"]

    run(scenario())


# -- documents ----------------------------------------------------------------------------------


def test_documents_are_read_with_page_and_place_locators(
    harness: Build, run: Run, work: Path
) -> None:
    report = mf.take(work, "report.pdf")
    picture = mf.take(work, "invoice.png")
    mf.docx(work / "n.docx", ["Meeting notes", "Budget approved: 4,200 EUR for travel."])
    mf.xlsx(work / "b.xlsx", {"Budget": [["Item", "Cost"], ["Travel", "4200"]]})
    mf.pptx(work / "d.pptx", [["Roadmap", "Ship in March"], ["Risks"]])
    (work / "n.md").write_text("# Notes\n\nThe launch is on 14 March.\n")
    (work / "p.html").write_text(
        "<html><head><title>Page</title><script>alert(1)</script></head>"
        "<body><h1>Hello</h1><p>Visible text 77.</p></body></html>"
    )
    (work / "t.csv").write_text("name,qty\nbolt,12\n")

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            whole, page, word, sheet, deck = await done(
                h,
                ("document.read", {"path": str(report), "question": "auditor"}),
                ("document.read", {"path": str(report), "page": 1}),
                ("document.read", {"path": str(work / "n.docx"), "question": "budget"}),
                ("document.read", {"path": str(work / "b.xlsx")}),
                ("document.read", {"path": str(work / "d.pptx")}),
            )
            assert whole["format"] == "pdf" and whole["title"] == "Quarterly report"
            text = whole["passages"][0]["text"]
            assert "- [page 1]\n    Quarterly report" in text
            assert "- [page 2, read by OCR]" in text and "auditor on 4 May 2026" in text
            assert whole["pages"] == 3 and whole["missing"] == [
                "No text could be read on pages: 3."
            ]
            assert page["passages"][0]["locator"] == {"page": 1}
            assert "Scanned" not in page["passages"][0]["text"]
            assert word["passages"][0]["locator"] == {"paragraphs": [1, 2]}
            assert "4,200 EUR" in word["passages"][0]["text"]
            assert sheet["passages"][0]["locator"] == {"sheet": "Budget", "rows": [1, 2]}
            assert "2: Travel | 4200" in sheet["passages"][0]["text"]
            assert "- [slide 2]\n    Risks" in deck["passages"][0]["text"]

            plain, web, table, image = await done(
                h,
                ("document.read", {"path": str(work / "n.md")}),
                ("document.read", {"path": str(work / "p.html")}),
                ("document.read", {"path": str(work / "t.csv")}),
                ("document.read", {"path": str(picture)}),
            )
            assert plain["format"] == "markdown" and "14 March" in plain["passages"][0]["text"]
            assert web["title"] == "Page" and "alert" not in web["passages"][0]["text"]
            assert "Visible text 77." in web["passages"][0]["text"]
            assert table["format"] == "csv" and "bolt,12" in table["passages"][0]["text"]
            assert image["passages"][0]["locator"] == {"image": True}
            assert "Total due: 1,280.50 EUR" in image["passages"][0]["text"]
            assert any("OCR" in note for note in image["notes"])
            kinds = h.sup.database.all("SELECT DISTINCT access_kind FROM sources")
            assert {row["access_kind"] for row in kinds} == {"LOCAL", "OCR"}

    run(scenario())


def test_fetched_pdf_bytes_become_a_document(
    run: Run, config: Config, paths: AppPaths, work: Path
) -> None:
    body = mf.take(work, "report.pdf").read_bytes()

    def receipt(data: bytes) -> FetchReceipt:
        url = "https://example.com/report.pdf"
        digest = hashlib.sha256(data).hexdigest()
        return FetchReceipt(
            url, url, (), 200, "application/pdf", None, data, len(data), digest, "192.0.2.1",
            None, None,
        )  # fmt: skip

    async def scenario() -> None:
        read = pdf_reader(config, paths)
        document = await read(receipt(body))
        assert document.title == "Quarterly report"
        assert "- [page 1]\n    Quarterly report" in document.text
        assert "- [page 2, read by OCR]" in document.text
        with pytest.raises(ToolFailure) as refused:
            await read(receipt(b"<html>not a pdf</html>"))
        assert refused.value.details["reason"] == "BAD_CONTENT"
        with pytest.raises(ToolFailure):
            await read(receipt(b"%PDF-1.7\nthis is not a real document"))
        assert list(paths.staging.iterdir()) == []

    run(scenario())


# -- the owner's controls -----------------------------------------------------------------------


def test_the_owner_can_list_and_forget_what_was_stored(
    harness: Build, run: Run, work: Path
) -> None:
    mf.docx(work / "n.docx", ["Meeting notes", "Budget approved: 4,200 EUR for travel."])

    async def scenario() -> None:
        async with harness() as h:
            await h.grant(work)
            path = str(work / "n.docx")
            (first,) = await done(h, ("document.read", {"path": path}))
            assert first["state"] == "SUCCEEDED"
            (item,) = (await h.rpc("media.list"))["items"]
            assert item["path"] == path and item["layers"][0]["kind"] == "TEXT"
            stored = h.sup.database.all("SELECT artifact_id FROM sources")
            removed = await h.rpc("media.forget", target=path)
            assert removed["forgotten"] == 1 and removed["passages"] == 1
            assert (await h.rpc("media.list"))["items"] == []
            for table in ("sources", "evidence", "media_segments", "media_spans"):
                assert h.sup.database.all(f"SELECT 1 FROM {table}") == []
            assert len(stored) == 1 and h.sup.research.evidence(first["task"]) == {}
            (again,) = await done(h, ("document.read", {"path": path}))
            assert again["state"] == "SUCCEEDED", "a forgotten file can be read again"
            checks = {row["check"]: row for row in (await h.rpc("system.doctor"))["checks"]}
            assert checks["media.helper"]["status"] == "OK"
            assert "on-device model for en-US" in checks["media.speech"]["detail"]

    run(scenario())
