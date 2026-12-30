"""What the helper answers (C06). Its output is validated like any other untrusted input."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Rect = tuple[int, int, int, int]
Path_ = Annotated[str, Field(pattern=r"^\d{1,4}(\.\d{1,4}){0,99}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{16,64}$")]
Text = Annotated[str, Field(max_length=4096)]


class Wire(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class AppInfo(Wire):
    bundle_id: Annotated[str, Field(min_length=1, max_length=200)]
    name: Text
    pid: Annotated[int, Field(ge=0)]
    started_ms: int
    active: bool = False
    hidden: bool = False
    policy: str = "regular"


class Apps(Wire):
    apps: tuple[AppInfo, ...]
    frontmost: str | None = None


class Location(Wire):
    bundle_id: str
    name: Text
    path: Text
    version: Text = ""
    running: tuple[int, ...] = ()


class WindowInfo(Wire):
    index: int
    title: Text = ""
    role: Text = ""
    subrole: Text = ""
    identifier: Text = ""
    main: bool = False
    focused: bool = False
    minimized: bool = False
    frame: Rect | None = None

    def identity(self) -> dict[str, str]:
        return {
            "title": self.title,
            "role": self.role,
            "subrole": self.subrole,
            "identifier": self.identifier,
        }


class ElementInfo(Wire):
    path: Path_
    depth: int
    role: Text
    subrole: Text = ""
    title: Text = ""
    description: Text = ""
    identifier: Text = ""
    placeholder: Text = ""
    value: Text | None = None
    secure: bool
    enabled: bool
    focused: bool = False
    actions: tuple[Text, ...] = ()
    settable: bool = False
    fingerprint: Digest
    chain: Digest
    frame: Rect | None = None


class Tree(Wire):
    app: AppInfo
    part: Literal["window", "menu"]
    window: WindowInfo | None = None
    windows: tuple[WindowInfo, ...] = ()
    revision: Digest
    elements: tuple[ElementInfo, ...]
    visited: int
    truncated: bool
    timed_out: bool


class Observed(Wire):
    revision: Digest
    element: ElementInfo


class After(Wire):
    window_present: bool = False
    revision: Digest | None = None
    element: ElementInfo | None = None
    window_titles: tuple[Text, ...] = ()


class ActReceipt(Wire):
    op: Literal["press", "set_value", "menu"]
    outcome: Literal["done", "uncertain"]
    detail: Text = ""
    before: Observed | None = None
    after: After = After()
    value_confirmed: bool | None = None


class Document(Wire):
    path: Text
    observed: Literal["yes", "no", "unverified"]


class Launch(Wire):
    app: AppInfo
    location: Location
    was_running: bool
    documents: tuple[Document, ...] = ()
    url: Text | None = None


class OcrBlock(Wire):
    text: Text
    confidence: Annotated[float, Field(ge=0, le=1)]
    box: tuple[float, float, float, float]


class Ocr(Wire):
    engine: Text
    revision: int
    width: int
    height: int
    blocks: tuple[OcrBlock, ...]


class FrameSource(Wire):
    kind: Literal["window", "display"]
    window_id: int | None = None
    display_id: int | None = None
    title: Text = ""
    bundle_id: Text = ""
    pid: int | None = None
    frame_points: Rect | None = None


class FrameInfo(Wire):
    path: Text
    width: Annotated[int, Field(gt=0, le=65536)]
    height: Annotated[int, Field(gt=0, le=65536)]
    scale: Annotated[float, Field(gt=0, le=16)]
    captured_utc: Text
    source: FrameSource
    excluded: tuple[Text, ...] = ()


class Capture(Wire):
    frame: FrameInfo
    ocr: Ocr | None = None


class Grant(Wire):
    granted: bool
    all_applications: bool | None = None
    pane: Text
    settings_url: Text


class Permissions(Wire):
    accessibility: Grant
    screen_recording: Grant


class Session(Wire):
    gui: bool
    locked: bool


class HelperIdentity(Wire):
    identifier: Text
    path: Text


class Status(Wire):
    contract: int
    fixture: bool = False
    helper: HelperIdentity
    os_version: Text
    per_application_access: bool
    session: Session
    permissions: Permissions


class Prompted(Wire):
    requested: Literal["accessibility", "screen_recording"]
    granted: bool
