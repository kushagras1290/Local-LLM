"""``[features.desktop]``: what the owner may tune. Nothing here can lift a protection."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

BundleId = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.\-_]{0,154}$")]
BundleIds = Annotated[tuple[BundleId, ...], Field(strict=False, max_length=200)]


class DesktopSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # When not empty, the only applications SUAR may observe, act on, open or capture.
    apps: BundleIds = ()
    # Added to the built-in list of applications that are never touched.
    protected_apps: BundleIds = ()
    # "window": act only if the whole window is as it was observed. "element": also accept a
    # window that changed elsewhere, as long as the element is still uniquely the same one.
    match: Literal["window", "element"] = "window"
    # Long enough for the owner to answer an approval; the window is checked again at dispatch.
    handle_ttl_seconds: Annotated[int, Field(ge=10, le=86_400)] = 900
    elements_shown: Annotated[int, Field(ge=5, le=400)] = 60
    text_chars: Annotated[int, Field(ge=20, le=1000)] = 120
    frame_ttl_seconds: Annotated[int, Field(ge=60, le=30 * 86_400)] = 86_400
    ocr_blocks: Annotated[int, Field(ge=1, le=500)] = 80
    ocr_min_confidence: Annotated[float, Field(ge=0.0, le=1.0)] = 0.3
    helper_timeout_seconds: Annotated[int, Field(ge=2, le=120)] = 20
    # How long `suar desktop grant` waits before it will raise the same system prompt again.
    prompt_cooldown_seconds: Annotated[int, Field(ge=60, le=30 * 86_400)] = 86_400
