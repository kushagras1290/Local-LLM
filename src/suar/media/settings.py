"""``[features.media]``: budgets for media and document work. Every value has a hard ceiling."""

from __future__ import annotations

from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

MIB: Final = 1024 * 1024


class MediaSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # Speech language when a tool call does not name one. The model must already be on this Mac.
    locale: Annotated[str, Field(pattern=r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8}){0,2}$")] = "en-US"
    # Hard constraint: audio is never sent to a speech service. The only accepted value is False.
    cloud_speech: Literal[False] = False
    max_media_mb: Annotated[int, Field(ge=1, le=262144)] = 16384
    max_media_minutes: Annotated[int, Field(ge=1, le=1440)] = 360
    max_document_mb: Annotated[int, Field(ge=1, le=1024)] = 64
    # A file on another volume cannot be snapshotted for free; it is copied up to this size.
    max_copy_mb: Annotated[int, Field(ge=1, le=65536)] = 2048
    memory_ceiling_mb: Annotated[int, Field(ge=64, le=16384)] = 2048
    frame_interval_seconds: Annotated[int, Field(ge=1, le=600)] = 2
    max_scenes: Annotated[int, Field(ge=1, le=5000)] = 300
    max_pages: Annotated[int, Field(ge=1, le=10000)] = 500
    max_image_megapixels: Annotated[int, Field(ge=1, le=400)] = 40
    # Limits on what an Office file may expand to.
    max_archive_mb: Annotated[int, Field(ge=1, le=4096)] = 256
    max_archive_entries: Annotated[int, Field(ge=1, le=100000)] = 5000
    max_compression_ratio: Annotated[int, Field(ge=10, le=10000)] = 200
    max_text_chars: Annotated[int, Field(ge=1000, le=1_500_000)] = 1_000_000
    # A caption and recognised speech this close in time, saying the same, are shown once.
    merge_tolerance_ms: Annotated[int, Field(ge=0, le=60000)] = 1500
    # Derived transcripts and text are deleted this long after their last use. 0 keeps them.
    retention_days: Annotated[int, Field(ge=0, le=3650)] = 30
