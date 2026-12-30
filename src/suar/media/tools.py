"""Tools the model can call for media and documents. All of them only read.

Every tool works on one file inside the scope's roots, reads a private snapshot of it through
the confined helper, keeps what it read in the index, and returns passages that carry an
evidence label and a locator. When nothing could be read the step fails and says what is
missing, so no answer can be built on it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, ClassVar, Final, Literal

from pydantic import Field

from suar.adapters.files import PathText, Target, locate, open_parent, read_regular
from suar.errors import ToolFailure
from suar.media import timeline
from suar.media.captions import parse_captions
from suar.media.documents import text_segments
from suar.media.helper import HelperRun, Lines, run_helper, workspace_for
from suar.media.index import MediaIndex
from suar.media.model import Segment, clean, clock
from suar.media.office import read_office
from suar.media.settings import MIB, MediaSettings
from suar.media.sniff import sniff
from suar.media.staging import Staged, peek, stage
from suar.policy.commands import is_sensitive
from suar.policy.scope import Effect
from suar.policy.service import Facts
from suar.research.extract import PASSAGE_CHARS, split_passages, words
from suar.storage.artifacts import GIB
from suar.storage.tasks import TaskStore
from suar.tools.base import Arguments, Prepared, Tool, ToolContext, ToolResult

PASSAGES: Final = 4
ENTRIES: Final = 8
RESERVE_SECONDS: Final = 1.5
PROGRESS_SECONDS: Final = 1.0
MAX_CAPTION_BYTES: Final = 4 * MIB
MAX_SIDECARS: Final = 8
MAX_TRACKS: Final = 32
CAPTION_TRACKS: Final = frozenset({"clcp", "sbtl", "text"})
SPEECH_METHOD: Final = "apple_speech_on_device"
OCR_METHOD: Final = "apple_vision_ocr"
VISUAL_LIMIT: Final = (
    "Only text read from sampled frames is known. Pictures, charts, gestures and motion were"
    " not analysed, so nothing can be said about them."
)
NOT_SEEN: Final = "What is shown on screen was not analysed. Run media.frames for on-screen text."
NO_SPEAKERS: Final = "Speakers are not identified."
Question = Annotated[str, Field(max_length=300)]
Seconds = Annotated[int, Field(ge=0, le=86_400)]
LinesSink = Callable[[Lines], None]


class PathArguments(Arguments):
    path: PathText


@dataclass(frozen=True, slots=True)
class Env:
    index: MediaIndex
    settings: MediaSettings
    tasks: TaskStore


class Job:
    """One tool call: its file, its time budget, its private workspace."""

    def __init__(self, env: Env, context: ToolContext, prepared: Prepared, path: str) -> None:
        self.env = env
        self.context = context
        self.target: Target = locate(path, context)
        self.name = self.target.parts[-1]
        self._deadline = time.monotonic() + prepared.timeout_ms / 1000 - RESERVE_SECONDS
        self._workspace: Path | None = None
        self._staged: Staged | None = None
        self._reported = 0.0
        self.notes: list[str] = []

    def remaining(self) -> float:
        return self._deadline - time.monotonic()

    def workspace(self) -> Path:
        if self._workspace is None:
            self._workspace = workspace_for(self.context.paths, self.context.action_id)
        return self._workspace

    def close(self) -> None:
        """Staged copies and helper output never outlive the call."""
        if self._workspace is not None:
            shutil.rmtree(self._workspace, ignore_errors=True)
            self._workspace = None

    async def staged(self) -> Staged:
        if self._staged is None:
            settings = self.env.settings
            self._staged = await asyncio.to_thread(
                stage,
                self.target,
                self.workspace(),
                max_bytes=max(settings.max_media_mb, settings.max_document_mb) * MIB,
                max_copy_bytes=settings.max_copy_mb * MIB,
                disk_reserve=self.context.config.resources.disk_reserve_gb * GIB,
                cancel=self.context.cancel,
            )
        return self._staged

    async def helper(
        self,
        command: str,
        options: dict[str, str | int],
        on_lines: LinesSink | None = None,
        *,
        target: Path | None = None,
    ) -> HelperRun:
        staged = await self.staged()
        return await run_helper(
            command,
            target or staged.path,
            options,
            workspace=self.workspace(),
            paths=self.context.paths,
            config=self.context.config,
            memory_mb=self.env.settings.memory_ceiling_mb,
            timeout_s=self.remaining(),
            cancel=self.context.cancel,
            on_lines=on_lines,
        )

    def progress(self, stage_name: str, done: int, total: int, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._reported < PROGRESS_SECONDS:
            return
        self._reported = now
        self.env.tasks.emit(
            "media.progress",
            {"stage": stage_name, "done": done, "total": total},
            task_id=self.context.task_id,
            action_id=self.context.action_id,
        )

    async def item(self, wanted: tuple[str, ...]) -> sqlite3.Row:
        """The index record for this file, created on first sight. No file is read twice:
        one that was hashed before and has not changed is recognised by its inode and times."""
        index, settings = self.env.index, self.env.settings
        row = index.known(peek(self.target))
        if row is None:
            staged = await self.staged()
            sniffed = sniff(staged.head, staged.extension)
            if sniffed.family == "unsupported":
                raise ToolFailure(sniffed.reason, reason="UNSUPPORTED_TYPE", format=sniffed.format)
            limit = settings.max_media_mb if sniffed.family == "media" else settings.max_document_mb
            if staged.size > limit * MIB:
                raise ToolFailure(f"the file is larger than {limit} MB", reason="TOO_LARGE")
            descriptor: dict[str, object] = {"format": sniffed.format}
            if sniffed.family == "media":
                descriptor |= _descriptor(_finished(await self.helper("inspect", {})))
            media_id = index.item(
                staged.sha256,
                self.target.path,
                staged.size,
                sniffed.family,
                descriptor,
                staged.identity,
            )
            row = index.get(media_id)
        else:
            index.touch(row["id"])
        if row["family"] not in wanted:
            tool = "media.transcribe" if row["family"] == "media" else "document.read"
            raise ToolFailure(
                f"this is a {row['family']} file; use {tool}", reason="WRONG_TOOL", use=tool
            )
        return row


def _finished(run: HelperRun) -> dict[str, object]:
    """A short helper call that must run to its end to be of any use."""
    if run.stopped is not None:
        raise ToolFailure("the step was stopped before it could read the file", reason=run.stopped)
    return run.summary


def _descriptor(summary: dict[str, object]) -> dict[str, object]:
    raw = summary.get("tracks")
    tracks = [
        {str(key): value for key, value in track.items() if isinstance(value, str | int | float)}
        for track in (raw if isinstance(raw, list) else [])[:MAX_TRACKS]
        if isinstance(track, dict)
    ]
    found: dict[str, object] = {"duration_ms": _whole(summary.get("duration_ms")), "tracks": tracks}
    if isinstance(summary.get("title"), str):
        found["title"] = clean(str(summary["title"]))[:300]
    return found


def _whole(value: object) -> int:
    return max(0, int(value)) if isinstance(value, int | float) else 0


def _tracks(descriptor: dict[str, object], *kinds: str) -> list[dict[str, object]]:
    raw = descriptor.get("tracks")
    return [t for t in (raw if isinstance(raw, list) else []) if t.get("kind") in kinds]


def _facts(tool: str, context: ToolContext, path: str) -> tuple[Target, Facts]:
    target = locate(path, context)
    device, inode, size, mtime = peek(target)
    identity = {"path": str(target.path), "device": device, "inode": inode, "size": size}
    return target, Facts(
        capability=tool,
        effect="READ",
        confirm=("SENSITIVE_PATH",) if is_sensitive(target.path) else (),
        identity=identity | {"mtime_ns": mtime},
    )


def _prepared(tool: Tool[Any], summary: str, context: ToolContext, path: str) -> Prepared:
    target, facts = _facts(tool.name, context, path)
    preview: dict[str, object] = {
        "summary": summary,
        "path": str(target.path),
        "effect": "READ",
        "processing": "on this Mac only; nothing is uploaded",
    }
    return Prepared(facts=facts, preview=preview, timeout_ms=tool.timeout_ms)


async def _guarded(job: Job, work: Awaitable[ToolResult]) -> ToolResult:
    """Cancellation keeps what was checkpointed and always removes the workspace."""
    try:
        return await work
    except ToolFailure as error:
        if error.details.get("reason") != "CANCELLED":
            raise
        note = "stopped on request; what was read so far is kept"
        return ToolResult("CANCELLED", {"error": note}, error_class="CANCELLED")
    finally:
        job.close()


def _stop_if_cancelled(run: HelperRun) -> None:
    if run.stopped == "CANCELLED":
        raise ToolFailure("cancelled", reason="CANCELLED")


def _coverage(layer: sqlite3.Row, timed: bool = True) -> dict[str, object]:
    done = bool(layer["complete"])
    found: dict[str, object] = {
        "method": layer["method"],
        "status": "complete" if done else "partial",
    }
    if not done and timed:
        found["covered_until"] = clock(layer["covered"])
    return found


def _missing(layer: sqlite3.Row, what: str) -> list[str]:
    """Why a layer is incomplete, in words the model can pass on."""
    notes = json.loads(layer["notes_json"])
    found: list[str] = []
    if not layer["complete"]:
        reasons = {
            "TIMEOUT": "the time allowed for this step ran out",
            "THERMAL": "the Mac was too hot to continue",
            "FRAME_BUDGET": "the frame budget was used up",
        }
        why = reasons.get(str(notes.get("stopped")), "the work was interrupted")
        found.append(
            f"{what} covers only the first {clock(layer['covered'])} of"
            f" {clock(layer['total'])}: {why}. Call the tool again to continue."
        )
    if notes.get("truncated"):
        found.append(f"{what} is too long to index in full; only its beginning can be cited.")
    return found


# -- captions and speech -------------------------------------------------------------------


def _sidecars(job: Job) -> list[tuple[str, bytes]]:
    """Caption files next to the media file: talk.srt or talk.en.vtt for talk.mp4."""
    stem = Path(job.name).stem
    found: list[tuple[str, bytes]] = []
    with open_parent(job.target) as parent:
        names = sorted(
            name
            for name in os.listdir(parent)
            if name.lower().endswith((".srt", ".vtt"))
            and (Path(name).stem == stem or Path(name).stem.startswith(f"{stem}."))
        )
        # The exact name first, then language variants.
        names.sort(key=lambda name: Path(name).stem != stem)
        for name in names[:MAX_SIDECARS]:
            try:
                found.append((name, read_regular(parent, name, MAX_CAPTION_BYTES)))
            except OSError, ToolFailure:
                job.notes.append(f"The caption file {name} could not be read.")
    return found


def _sidecar_variant(data: bytes) -> str:
    return f"sidecar:{hashlib.sha256(data).hexdigest()[:32]}"


async def _visible_layers(job: Job, item: sqlite3.Row) -> list[sqlite3.Row]:
    """The stored layers this reader may see. What was read from the file itself is shared by
    every copy of it; a caption file is only its neighbour, so its text is shown only where that
    same caption file sits beside the media."""
    beside = {_sidecar_variant(data) for _, data in await asyncio.to_thread(_sidecars, job)}
    return [
        layer
        for layer in job.env.index.layers(item["id"])
        if not str(layer["variant"]).startswith("sidecar:") or layer["variant"] in beside
    ]


async def _captions(job: Job, item: sqlite3.Row) -> sqlite3.Row | None:
    """A caption layer from a sidecar file or an embedded track, or None when there is none."""
    index = job.env.index
    for name, data in await asyncio.to_thread(_sidecars, job):
        parsed = parse_captions(data)
        if not parsed.cues:
            job.notes.append(f"The caption file {name} holds no usable cues.")
            continue
        variant = _sidecar_variant(data)
        layer = index.open_layer(item["id"], "CAPTION", variant, f"sidecar_{parsed.format}")
        if not layer["complete"]:
            index.replace_segments(layer["id"], timeline.cue_segments(parsed.cues))
            notes = {"file": name, "malformed": parsed.malformed, "cut": parsed.truncated}
            index.settle(layer["id"], covered=parsed.cues[-1].end_ms, complete=True, notes=notes)
        return index.layer(item["id"], "CAPTION", variant)
    descriptor = json.loads(item["descriptor_json"])
    if not _tracks(descriptor, *CAPTION_TRACKS):
        return None
    layer = index.open_layer(item["id"], "CAPTION", "embedded", "embedded_captions")
    if not layer["complete"]:
        cues: list[Segment] = []

        def collect(lines: Lines) -> None:
            for line in lines:
                if isinstance(line.get("text"), str):
                    start, end = _whole(line.get("start_ms")), _whole(line.get("end_ms"))
                    cues.append(timeline.timed_segment(str(line["text"]), start, end, None))

        try:
            run = await job.helper("captions", {}, collect)
        except ToolFailure as error:
            if error.details.get("reason") not in ("CAPTIONS_UNREADABLE", "NO_CAPTIONS"):
                raise
            job.notes.append("The file has a caption track in a format that could not be read.")
            return None
        _stop_if_cancelled(run)
        if run.stopped is not None or not cues:
            return None
        index.replace_segments(layer["id"], cues)
        index.settle(
            layer["id"],
            covered=max(cue.end_ms or 0 for cue in cues),
            complete=bool(run.summary.get("complete", True)),
            notes={"codec": str(run.summary.get("codec", ""))},
        )
    return index.layer(item["id"], "CAPTION", "embedded")


async def _speech(job: Job, item: sqlite3.Row, locale: str) -> sqlite3.Row:
    """Recognise speech from where the last call stopped. Each finished sentence is committed
    as it arrives, so a timeout, a cancellation or a crash loses at most the sentence in flight."""
    index = job.env.index
    descriptor = json.loads(item["descriptor_json"])
    total = _whole(descriptor.get("duration_ms"))
    if not _tracks(descriptor, "soun"):
        raise ToolFailure(
            "the file has no audio track and no captions, so there is no transcript",
            reason="NO_AUDIO",
            missing=["audio track", "captions"],
        )
    layer = index.open_layer(item["id"], "SPEECH", locale, SPEECH_METHOD, total)
    if layer["complete"]:
        return layer
    layer_id = str(layer["id"])

    def keep(lines: Lines) -> None:
        for line in lines:
            if "progress_ms" in line:
                job.progress("transcribe", _whole(line["progress_ms"]), total)
            elif segments := timeline.speech_segments(line):
                index.append(layer_id, segments, covered=segments[-1].end_ms)

    start = int(layer["covered"])
    run = await job.helper("transcribe", {"locale": locale, "start-ms": start}, keep)
    if run.stopped is None:
        stopped = run.summary.get("stopped")
        index.settle(
            layer_id,
            covered=_whole(run.summary.get("covered_ms")),
            complete=bool(run.summary.get("complete")),
            notes={"stopped": stopped} if stopped else {},
        )
        job.progress("transcribe", _whole(run.summary.get("covered_ms")), total, force=True)
    else:
        index.settle(layer_id, covered=0, complete=False, notes={"stopped": run.stopped})
    _stop_if_cancelled(run)
    refreshed = index.layer(item["id"], "SPEECH", locale)
    assert refreshed is not None  # noqa: S101 - opened above
    return refreshed


class TranscribeArguments(PathArguments):
    question: Question = ""
    language: Annotated[str, Field(pattern=r"^([A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,2})?$")] = ""
    source: Literal["auto", "captions", "speech"] = "auto"


class MediaTool[ArgsT: PathArguments](Tool[ArgsT]):
    output = "private"
    tags = ("media", "read")
    effect_class: ClassVar[Effect] = "READ"
    summary: ClassVar[str]

    def __init__(self, env: Env) -> None:
        self._env = env

    def prepare(self, args: ArgsT, context: ToolContext) -> Prepared:
        return _prepared(self, self.summary, context, args.path)

    async def run(self, args: ArgsT, prepared: Prepared, context: ToolContext) -> ToolResult:
        job = Job(self._env, context, prepared, args.path)
        return await _guarded(job, self.work(args, job))

    async def work(self, args: ArgsT, job: Job) -> ToolResult:
        raise ToolFailure("this tool has no implementation", reason="TOOL_FAILURE")


class MediaInspect(MediaTool[PathArguments]):
    name = "media.inspect"
    description = (
        "Describe one audio or video file inside an authorized root without decoding it:"
        " duration, tracks, and whether captions exist. Nothing is transcribed."
    )
    summary = "Inspect a media file"
    timeout_ms = 120_000
    example: ClassVar[dict[str, object]] = {"path": "/authorized/root/talk.mp4"}
    arguments = PathArguments

    async def work(self, args: PathArguments, job: Job) -> ToolResult:
        item = await job.item(("media",))
        descriptor = json.loads(item["descriptor_json"])
        sidecars = [name for name, _ in await asyncio.to_thread(_sidecars, job)]
        layers = {
            str(layer["kind"]).lower(): _coverage(layer)
            for layer in await _visible_layers(job, item)
        }
        observation: dict[str, object] = {
            "path": str(job.target.path),
            "sha256": item["content_sha256"],
            "size": item["size_bytes"],
            "container": descriptor.get("format"),
            "duration": clock(_whole(descriptor.get("duration_ms"))),
            "duration_ms": _whole(descriptor.get("duration_ms")),
            "tracks": descriptor.get("tracks", []),
            "captions": {
                "sidecar_files": sidecars,
                "embedded_tracks": len(_tracks(descriptor, *CAPTION_TRACKS)),
            },
            "already_read": layers,
        }
        if "title" in descriptor:
            observation["title"] = descriptor["title"]
        return ToolResult("SUCCEEDED", observation)


class MediaTranscribe(MediaTool[TranscribeArguments]):
    name = "media.transcribe"
    description = (
        "Get what is said in an audio or video file inside an authorized root, with times."
        " Uses captions when the file has them, otherwise speech recognition on this Mac."
        " Returns the passages that best match question, each with an id such as E3 to cite."
        " A long file is read in several calls: repeat the call while status is partial."
    )
    summary = "Transcribe a media file on this Mac"
    timeout_ms = 900_000
    example: ClassVar[dict[str, object]] = {
        "path": "/authorized/root/talk.mp4",
        "question": "what is a retry loop",
    }
    arguments = TranscribeArguments

    async def work(self, args: TranscribeArguments, job: Job) -> ToolResult:
        index, settings = job.env.index, job.env.settings
        item = await job.item(("media",))
        descriptor = json.loads(item["descriptor_json"])
        total = _whole(descriptor.get("duration_ms"))
        if total > settings.max_media_minutes * 60_000:
            raise ToolFailure(
                f"the file is longer than {settings.max_media_minutes} minutes", reason="TOO_LONG"
            )
        layer = None if args.source == "speech" else await _captions(job, item)
        if layer is None and args.source == "captions":
            raise ToolFailure(
                "the file has no readable captions", reason="NO_CAPTIONS", missing=["captions"]
            )
        if layer is None:
            layer = await _speech(job, item, args.language or settings.locale)
        spoken = layer["kind"] == "SPEECH"
        how = f"speech recognised on this Mac ({layer['variant']})" if spoken else "captions"
        source_id, _ = index.publish(
            layer,
            path=job.target.path,
            title=f"{job.name}: {how}",
            limit=settings.max_text_chars,
            task_id=job.context.task_id,
            action_id=job.context.action_id,
        )
        layer = index.layer(item["id"], layer["kind"], layer["variant"]) or layer
        missing = _missing(layer, "The transcript")
        if source_id is None:
            raise ToolFailure(
                "no words were recognised in the part that was processed",
                reason="NO_SPEECH",
                missing=["recognisable speech", *missing],
            )
        segments = index.segments(layer["id"])
        observation: dict[str, object] = {
            "path": str(job.target.path),
            "duration": clock(total),
            **_coverage(layer),
            "segments": len(segments),
            "passages": index.cite(
                source_id,
                args.question,
                PASSAGES,
                task_id=job.context.task_id,
                action_id=job.context.action_id,
            ),
            "missing": missing,
            "limitations": [NO_SPEAKERS] if spoken else [],
            "notes": job.notes,
        }
        if doubtful := timeline.uncertain(segments):
            observation["uncertain"] = [
                f"{clock(s.start_ms or 0)}-{clock(s.end_ms or 0, ceil=True)}" for s in doubtful[:6]
            ]
            observation["limitations"] = [
                NO_SPEAKERS,
                f"{len(doubtful)} stretches were recognised with low confidence and may be wrong.",
            ]
        if (
            _tracks(descriptor, "vide")
            and index.layer(item["id"], "SCREEN", _variant(settings)) is None
        ):
            observation["limitations"] = [*observation["limitations"], NOT_SEEN]  # type: ignore[misc]
        return ToolResult("SUCCEEDED", observation)


def _variant(settings: MediaSettings) -> str:
    return f"every-{settings.frame_interval_seconds}s"


class FramesArguments(PathArguments):
    question: Question = ""


class MediaFrames(MediaTool[FramesArguments]):
    name = "media.frames"
    description = (
        "Read the text shown on screen in a video inside an authorized root (slides, code,"
        " titles), with the time each text was visible. Frames are sampled and read by OCR on"
        " this Mac. Returns the passages that best match question, each with an id to cite."
        " It reads text only: it cannot describe pictures, charts or motion."
    )
    summary = "Read on-screen text from a video on this Mac"
    timeout_ms = 900_000
    example: ClassVar[dict[str, object]] = {
        "path": "/authorized/root/talk.mp4",
        "question": "code on the slides",
    }
    arguments = FramesArguments

    async def work(self, args: FramesArguments, job: Job) -> ToolResult:
        index, settings = job.env.index, job.env.settings
        item = await job.item(("media",))
        descriptor = json.loads(item["descriptor_json"])
        total = _whole(descriptor.get("duration_ms"))
        if not _tracks(descriptor, "vide"):
            raise ToolFailure(
                "the file has no video track, so nothing is shown",
                reason="NO_VIDEO",
                missing=["video"],
            )
        if total > settings.max_media_minutes * 60_000:
            raise ToolFailure(
                f"the file is longer than {settings.max_media_minutes} minutes", reason="TOO_LONG"
            )
        layer = index.open_layer(item["id"], "SCREEN", _variant(settings), OCR_METHOD, total)
        if not layer["complete"]:
            layer = await self._sample(job, item, layer, total)
        source_id, _ = index.publish(
            layer,
            path=job.target.path,
            title=f"{job.name}: text on screen, read by OCR",
            limit=settings.max_text_chars,
            task_id=job.context.task_id,
            action_id=job.context.action_id,
        )
        layer = index.layer(item["id"], "SCREEN", _variant(settings)) or layer
        notes = json.loads(layer["notes_json"])
        missing = _missing(layer, "The on-screen text")
        if source_id is None:
            raise ToolFailure(
                "no readable text was found in the sampled frames",
                reason="NO_TEXT",
                missing=["text on screen", *missing],
                limitations=[VISUAL_LIMIT],
            )
        observation: dict[str, object] = {
            "path": str(job.target.path),
            "duration": clock(total),
            **_coverage(layer),
            "sampled_every_seconds": settings.frame_interval_seconds,
            "scenes_with_text": index.segment_count(layer["id"]),
            "scenes_without_text": _whole(notes.get("without_text")),
            "passages": index.cite(
                source_id,
                args.question,
                PASSAGES,
                task_id=job.context.task_id,
                action_id=job.context.action_id,
            ),
            "missing": missing,
            "limitations": [VISUAL_LIMIT],
        }
        return ToolResult("SUCCEEDED", observation)

    async def _sample(
        self, job: Job, item: sqlite3.Row, layer: sqlite3.Row, total: int
    ) -> sqlite3.Row:
        index, settings = job.env.index, job.env.settings
        layer_id = str(layer["id"])
        notes = json.loads(layer["notes_json"])
        blank = _whole(notes.get("without_text"))
        room = settings.max_scenes - _whole(notes.get("scenes"))
        if room <= 0:
            return layer
        seen = 0

        def keep(lines: Lines) -> None:
            nonlocal blank, seen
            for line in lines:
                if "progress_ms" in line:
                    job.progress("frames", _whole(line["progress_ms"]), total)
                elif "scene" in line:
                    seen += 1
                    segment = timeline.scene_segment(line)
                    blank += segment is None
                    index.append(
                        layer_id, [segment] if segment else [], covered=_whole(line.get("end_ms"))
                    )

        options: dict[str, str | int] = {
            "start-ms": int(layer["covered"]),
            "interval-ms": settings.frame_interval_seconds * 1000,
            "max-scenes": room,
            "languages": settings.locale,
        }
        run = await job.helper("frames", options, keep)
        # A slide that stayed up across two calls, or flickered, becomes one entry again.
        index.replace_segments(layer_id, timeline.merge_scenes(index.segments(layer_id)))
        kept: dict[str, object] = {
            "without_text": blank,
            "scenes": _whole(notes.get("scenes")) + seen,
        }
        if run.stopped is None:
            if stopped := run.summary.get("stopped"):
                kept["stopped"] = stopped
            index.settle(
                layer_id,
                covered=_whole(run.summary.get("covered_ms")),
                complete=bool(run.summary.get("complete")),
                notes=kept,
            )
            job.progress("frames", _whole(run.summary.get("covered_ms")), total, force=True)
        else:
            index.settle(layer_id, covered=0, complete=False, notes=kept | {"stopped": run.stopped})
        _stop_if_cancelled(run)
        return index.layer(item["id"], "SCREEN", _variant(settings)) or layer


class TimelineArguments(PathArguments):
    question: Question = ""
    from_seconds: Seconds = 0
    to_seconds: Seconds | None = None


@dataclass(frozen=True, slots=True)
class _Entry:
    kind: str
    source_id: str
    start: int
    end: int
    start_ms: int
    end_ms: int
    text: str


KIND_WORDS: Final = {"CAPTION": "caption", "SPEECH": "speech", "SCREEN": "on screen"}


class MediaTimeline(MediaTool[TimelineArguments]):
    name = "media.timeline"
    description = (
        "Show what was said and what text was on screen in a media file, merged in time order,"
        " from what media.transcribe and media.frames already read. Narrow it with from_seconds"
        " and to_seconds, or with question. Each entry has an id to cite. It processes nothing"
        " new and lists what has not been read."
    )
    summary = "Look up the stored timeline of a media file"
    timeout_ms = 120_000
    example: ClassVar[dict[str, object]] = {
        "path": "/authorized/root/talk.mp4",
        "from_seconds": 60,
        "to_seconds": 120,
    }
    arguments = TimelineArguments

    async def work(self, args: TimelineArguments, job: Job) -> ToolResult:
        index, settings = job.env.index, job.env.settings
        item = await job.item(("media",))
        descriptor = json.loads(item["descriptor_json"])
        total = _whole(descriptor.get("duration_ms"))
        start_ms = args.from_seconds * 1000
        end_ms = total if args.to_seconds is None else args.to_seconds * 1000
        if end_ms < start_ms:
            raise ToolFailure("to_seconds must not be before from_seconds", reason="BAD_RANGE")
        layers = await _visible_layers(job, item)
        entries: list[_Entry] = []
        texts: dict[str, str] = {}
        for layer in layers:
            source_id, _ = index.publish(
                layer,
                path=job.target.path,
                title=f"{job.name}: {KIND_WORDS[layer['kind']]}",
                limit=settings.max_text_chars,
                task_id=job.context.task_id,
                action_id=job.context.action_id,
            )
            if source_id is None:
                continue
            texts[source_id] = index.text(source_id)
            for row in index.window(source_id, start_ms, end_ms):
                entries.append(
                    _Entry(
                        str(layer["kind"]),
                        source_id,
                        row["start_char"],
                        row["end_char"],
                        row["start_ms"],
                        row["end_ms"],
                        texts[source_id][row["start_char"] : row["end_char"]],
                    )
                )
        missing = self._gaps(layers, descriptor, settings)
        if not texts:
            raise ToolFailure(
                "nothing has been read from this file yet; run media.transcribe or media.frames",
                reason="NOT_INDEXED",
                missing=missing,
            )
        entries = _without_echo(entries, settings.merge_tolerance_ms)
        entries.sort(key=lambda entry: (entry.start_ms, entry.kind, entry.start))
        chosen = _choose(entries, args.question)
        shown: list[dict[str, object]] = []
        for entry in chosen:
            # A long unit is cited by its opening lines; the label always covers exact text.
            cut = (
                split_passages(entry.text)[0]
                if len(entry.text) > PASSAGE_CHARS
                else (0, entry.text)
            )
            quoted = index.quote(
                entry.source_id,
                texts[entry.source_id],
                entry.start + cut[0],
                entry.start + cut[0] + len(cut[1]),
                task_id=job.context.task_id,
                action_id=job.context.action_id,
            )
            shown.append({"kind": KIND_WORDS[entry.kind], **quoted})
        observation: dict[str, object] = {
            "path": str(job.target.path),
            "window": f"{clock(start_ms)}-{clock(end_ms, ceil=True)}",
            "entries": shown,
            "entries_in_window": len(entries),
            "missing": missing,
            "limitations": [VISUAL_LIMIT] if _tracks(descriptor, "vide") else [],
        }
        if not args.question and len(entries) > len(chosen):
            observation["next_from_seconds"] = chosen[-1].end_ms // 1000 + 1
        return ToolResult("SUCCEEDED", observation)

    @staticmethod
    def _gaps(
        layers: list[sqlite3.Row], descriptor: dict[str, object], settings: MediaSettings
    ) -> list[str]:
        kinds = {str(layer["kind"]) for layer in layers}
        missing: list[str] = []
        if not kinds & {"CAPTION", "SPEECH"}:
            missing.append("What is said has not been read: media.transcribe was not run.")
        if "SCREEN" not in kinds and _tracks(descriptor, "vide"):
            missing.append("On-screen text has not been read: media.frames was not run.")
        for layer in layers:
            what = "The on-screen text" if layer["kind"] == "SCREEN" else "The transcript"
            missing += _missing(layer, what)
        return missing


def _without_echo(entries: list[_Entry], tolerance_ms: int) -> list[_Entry]:
    """Recognised speech that repeats a caption at the same moment is shown once, as the
    caption. Anything that differs in words or in time stays, attributed to its own source."""
    captions = [entry for entry in entries if entry.kind == "CAPTION"]
    if not captions:
        return entries
    kept: list[_Entry] = []
    for entry in entries:
        echo = entry.kind == "SPEECH" and any(
            abs(entry.start_ms - caption.start_ms) <= tolerance_ms
            and timeline.same_words(_spoken(entry.text), _spoken(caption.text))
            for caption in captions
        )
        if not echo:
            kept.append(entry)
    return kept


def _spoken(text: str) -> str:
    """A stored unit without its "- [00:03-00:06]" opening."""
    return text.split("] ", 1)[1] if "] " in text else text


def _choose(entries: list[_Entry], question: str) -> list[_Entry]:
    """The first entries of the window, or the ones that share most words with the question."""
    wanted = set(words(question))
    if not wanted or len(entries) <= ENTRIES:
        return entries[:ENTRIES]
    scored = sorted(
        range(len(entries)),
        key=lambda position: (-len(wanted & set(words(entries[position].text))), position),
    )
    return [entries[position] for position in sorted(scored[:ENTRIES])]


# -- documents -----------------------------------------------------------------------------


class ReadArguments(PathArguments):
    question: Question = ""
    # A page of a PDF or a slide of a presentation. 0 means the passages that match question.
    page: Annotated[int, Field(ge=0, le=100_000)] = 0


class DocumentRead(MediaTool[ReadArguments]):
    name = "document.read"
    description = (
        "Read a document inside an authorized root: PDF (scanned pages are read by OCR), Word,"
        " Excel, PowerPoint, plain text, Markdown, CSV, HTML, or an image of text. Returns the"
        " passages that best match question, or the text of one page or slide, each with an id"
        " such as E3 to cite and the page it came from. Macros and scripts are never run."
    )
    summary = "Read a document on this Mac"
    tags = ("documents", "read")
    timeout_ms = 300_000
    example: ClassVar[dict[str, object]] = {
        "path": "/authorized/root/report.pdf",
        "question": "revenue in the third quarter",
    }
    arguments = ReadArguments

    async def work(self, args: ReadArguments, job: Job) -> ToolResult:
        index, settings = job.env.index, job.env.settings
        item = await job.item(("pdf", "office", "image", "text"))
        layer = index.open_layer(item["id"], "TEXT", "v1", str(item["family"]))
        if not layer["complete"]:
            layer = await self._extract(job, item, layer)
        notes = json.loads(layer["notes_json"])
        source_id, truncated = index.publish(
            layer,
            path=job.target.path,
            title=str(notes.get("title") or job.name),
            limit=settings.max_text_chars,
            task_id=job.context.task_id,
            action_id=job.context.action_id,
        )
        missing = [str(note) for note in notes.get("missing", [])]
        if not layer["complete"] and item["family"] == "pdf":
            missing.append(
                f"Only pages 1-{layer['covered']} of {layer['total']} were read."
                " Call the tool again to continue."
            )
        if truncated:
            missing.append(
                "The document is too long to index in full; only its beginning can be cited."
            )
        if source_id is None:
            raise ToolFailure(
                "the document holds no readable text", reason="NO_TEXT", missing=["text", *missing]
            )
        observation: dict[str, object] = {
            "path": str(job.target.path),
            "format": notes.get("format", item["family"]),
            "title": notes.get("title") or job.name,
            "status": "complete" if layer["complete"] and not truncated else "partial",
            "passages": self._passages(job, source_id, args),
            "missing": missing,
            "notes": [*(str(note) for note in notes.get("notes", [])), *job.notes],
        }
        if layer["total"]:
            observation["pages"] = layer["total"]
        return ToolResult("SUCCEEDED", observation)

    def _passages(self, job: Job, source_id: str, args: ReadArguments) -> list[dict[str, object]]:
        index = job.env.index
        ids = {"task_id": job.context.task_id, "action_id": job.context.action_id}
        if not args.page:
            return index.cite(source_id, args.question, PASSAGES, **ids)
        text = index.text(source_id)
        shown: list[dict[str, object]] = []
        for row in index.spans(source_id, 0, len(text)):
            locator = json.loads(row["locator_json"])
            if args.page not in (locator.get("page"), locator.get("slide")):
                continue
            unit = text[row["start_char"] : row["end_char"]]
            for offset, passage in split_passages(unit)[:PASSAGES]:
                start = row["start_char"] + offset
                shown.append(index.quote(source_id, text, start, start + len(passage), **ids))
        if not shown:
            raise ToolFailure(
                f"page {args.page} does not exist or holds no readable text",
                reason="NO_TEXT",
                missing=[f"text on page {args.page}"],
            )
        return shown

    async def _extract(self, job: Job, item: sqlite3.Row, layer: sqlite3.Row) -> sqlite3.Row:
        index, settings = job.env.index, job.env.settings
        staged = await job.staged()
        layer_id = str(layer["id"])
        family = str(item["family"])
        kept: dict[str, object] = json.loads(layer["notes_json"]) | {"format": family}
        covered, complete = 0, True
        if family == "pdf":
            covered, complete = await self._pdf(job, layer, kept)
        elif family == "image":
            options: dict[str, str | int] = {
                "max-pixels": settings.max_image_megapixels * 1_000_000,
                "languages": settings.locale,
            }
            summary = _finished(await job.helper("ocr", options))
            segment = timeline.scene_segment({**summary, "start_ms": 0, "end_ms": 0})
            if segment is not None:
                where: dict[str, object] = {"image": True}
                found = Segment(segment.text, where, None, None, segment.confidence, segment.detail)
                index.replace_segments(layer_id, [found])
            kept["notes"] = ["The text was read from the picture by OCR and may contain errors."]
        elif family == "office":
            kind, segments, notes = await asyncio.to_thread(read_office, staged.path, settings)
            index.replace_segments(layer_id, segments)
            kept |= {"format": kind, "notes": notes}
        else:
            data = await asyncio.to_thread(staged.path.read_bytes)
            kind = str(json.loads(item["descriptor_json"]).get("format", "plain"))
            title, segments, notes = text_segments(data, kind, job.name)
            index.replace_segments(layer_id, segments)
            kept |= {"format": kind, "notes": notes}
            # A file name is not stored as the title: another copy may be called something else.
            if title != job.name:
                kept["title"] = title
        index.settle(layer_id, covered=covered, complete=complete, notes=kept)
        return index.layer(item["id"], "TEXT", "v1") or layer

    async def _pdf(self, job: Job, layer: sqlite3.Row, kept: dict[str, object]) -> tuple[int, bool]:
        """Pages are committed as they arrive; a later call continues after the last one."""
        index, settings = job.env.index, job.env.settings
        layer_id = str(layer["id"])
        total = int(layer["total"])

        def keep(lines: Lines) -> None:
            for line in lines:
                number = _whole(line.get("page"))
                if "progress_page" in line:
                    job.progress("pages", _whole(line["progress_page"]), total)
                elif number and isinstance(line.get("text"), str):
                    locator: dict[str, object] = {"page": number}
                    confidence = line.get("confidence")
                    if line.get("method") == "ocr":
                        locator["method"] = "ocr"
                    score = float(confidence) if isinstance(confidence, int | float) else None
                    segment = Segment(str(line["text"]), locator, None, None, score)
                    index.append(layer_id, [segment], covered=number)

        options: dict[str, str | int] = {
            "first-page": int(layer["covered"]) + 1,
            "max-pages": settings.max_pages,
            "max-pixels": min(settings.max_image_megapixels, 16) * 1_000_000,
            "languages": settings.locale,
        }
        run = await job.helper("pdf", options, keep)
        _stop_if_cancelled(run)
        if run.stopped is not None:
            return 0, False
        summary = run.summary
        pages = _whole(summary.get("pages"))
        missing: list[str] = []
        if empty := summary.get("empty_pages"):
            listed = ", ".join(str(n) for n in empty[:20]) if isinstance(empty, list) else ""
            missing.append(f"No text could be read on pages: {listed}.")
        if pages > settings.max_pages:
            missing.append(f"Only the first {settings.max_pages} of {pages} pages are read.")
        notes: list[str] = []
        if recognised := _whole(summary.get("ocr_pages")):
            notes.append(f"{recognised} pages have no text layer and were read by OCR.")
        kept |= {"missing": missing, "notes": notes}
        if isinstance(summary.get("title"), str) and str(summary["title"]).strip():
            kept["title"] = clean(str(summary["title"]))[:300]
        index.set_total(layer_id, pages)
        done = bool(summary.get("complete")) or _whole(summary.get("covered")) >= settings.max_pages
        return _whole(summary.get("covered")), done


def media_tools(env: Env) -> tuple[Tool[Any], ...]:
    return (
        MediaInspect(env),
        MediaTranscribe(env),
        MediaFrames(env),
        MediaTimeline(env),
        DocumentRead(env),
    )
