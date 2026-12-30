"""Where recognised text sits (B19). Boxes are fractions of the frame, origin at the top left."""

from __future__ import annotations

from suar.desktop.errors import DesktopFailure

Box = tuple[float, float, float, float]
Rect = tuple[int, int, int, int]


def to_pixels(box: Box, width: int, height: int) -> Rect:
    x, y, w, h = box
    return (round(x * width), round(y * height), round(w * width), round(h * height))


def to_points(box: Box, frame: Rect, current: Rect | None = None) -> Rect:
    """Screen points of a box, given where the captured content was on screen.

    ``current`` is where that content is now. A frame only maps onto the screen while the window
    has not moved or resized, so a different rectangle is an error, not an approximation.
    """
    if current is not None and current != frame:
        raise DesktopFailure(
            "the window moved or resized after the capture; capture again",
            reason="FRAME_CHANGED",
        )
    x, y, w, h = box
    left, top, width, height = frame
    return (round(left + x * width), round(top + y * height), round(w * width), round(h * height))
