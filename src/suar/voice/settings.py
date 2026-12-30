"""``[features.voice]``: how a session behaves. Whether one may exist is never a setting."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Phrase = Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z' ]{1,39}$")]


class VoiceSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    locale: Annotated[str, Field(pattern=r"^[A-Za-z]{2,3}([_-][A-Za-z0-9]{2,8}){0,2}$")] = "en-US"
    # "helper": macOS asks for, and lists, the voice helper itself. "launcher": the helper uses
    # the permission of whatever app started SUAR (for example Terminal).
    permission_identity: Literal["helper", "launcher"] = "helper"
    # Inside an active session only: when set, an utterance must begin with this phrase.
    wake_word: Phrase | None = None
    stop_phrases: Annotated[list[Phrase], Field(max_length=8)] = ["stop listening"]
    # Hold each transcript for the owner to confirm or correct on screen before it is submitted.
    confirm_transcript: bool = False
    barge_in: bool = True
    echo_cancellation: bool = True
    end_of_utterance_ms: Annotated[int, Field(ge=200, le=5000)] = 900
    # Utterances arriving while this many voice tasks are unfinished are dropped, not queued.
    max_pending_tasks: Annotated[int, Field(ge=1, le=8)] = 2
    max_spoken_chars: Annotated[int, Field(ge=80, le=4000)] = 600
    tts_voice: Annotated[str, Field(pattern=r"^[A-Za-z0-9._\-]{1,120}$")] | None = None
    # Whole percentages: settings are part of the config hash, which has no form for floats.
    tts_rate_percent: Annotated[int, Field(ge=0, le=100)] | None = None
    tts_volume_percent: Annotated[int, Field(ge=0, le=100)] = 100
    # Testing aid: recognise this audio file instead of opening the microphone.
    audio_file: Annotated[str, Field(pattern=r"^/[^\x00]{1,1000}$")] | None = None
