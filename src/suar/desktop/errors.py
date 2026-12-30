"""Failures of the desktop helper, split by whether anything can have changed."""

from __future__ import annotations

from suar.errors import ErrorCode, SuarError, ToolFailure


class DesktopFailure(ToolFailure):
    """The helper refused or failed before touching anything. ``details['reason']`` says why."""


class OutcomeUnknown(SuarError):
    """The request left SUAR and whether the application acted on it is not known."""

    code = ErrorCode.UNKNOWN_EFFECT


class Interrupted(SuarError):
    """The helper was stopped by a timeout or a cancellation before it answered."""

    code = ErrorCode.DEADLINE_EXCEEDED

    def __init__(self, message: str, *, cancelled: bool) -> None:
        super().__init__(message)
        self.cancelled = cancelled
