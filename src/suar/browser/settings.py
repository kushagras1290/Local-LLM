"""``[features.browser]``: limits of the browser tools. Authority stays in the task's scope."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


class BrowserSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    # Where scripts/setup_browser.sh put Chromium. Default: .tools/playwright beside the code.
    browsers_path: str | None = None
    max_sessions: Annotated[int, Field(ge=1, le=8)] = 2
    # A page left alone this long is closed; it covers the wait for an approval.
    idle_seconds: Annotated[int, Field(ge=10, le=86400)] = 900
    # Transfer allowed to one action, taken from the task's download budget.
    action_bytes: Annotated[int, Field(ge=200_000, le=200_000_000)] = 25_000_000
    max_download_bytes: Annotated[int, Field(ge=1, le=200_000_000)] = 20_000_000
    max_screenshot_bytes: Annotated[int, Field(ge=10_000, le=50_000_000)] = 5_000_000
    max_requests: Annotated[int, Field(ge=1, le=5000)] = 400
    # How long a page may keep loading after its document arrived before it is read as it is.
    settle_ms: Annotated[int, Field(ge=0, le=30_000)] = 4000
    load_images: bool = True

    def browsers(self) -> Path:
        if self.browsers_path is not None:
            return Path(self.browsers_path).expanduser()
        return Path(__file__).resolve().parents[3] / ".tools" / "playwright"
