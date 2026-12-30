"""Typed error hierarchy matching the C01 wire error contract."""

from __future__ import annotations

from enum import StrEnum


class ErrorCode(StrEnum):
    INVALID_REQUEST = "INVALID_REQUEST"
    UNSUPPORTED_VERSION = "UNSUPPORTED_VERSION"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    PERMISSION_REQUIRED = "PERMISSION_REQUIRED"
    BUSY = "BUSY"
    DEADLINE_EXCEEDED = "DEADLINE_EXCEEDED"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    UNKNOWN_EFFECT = "UNKNOWN_EFFECT"
    RESYNC_REQUIRED = "RESYNC_REQUIRED"
    INTERNAL = "INTERNAL"


class SuarError(Exception):
    """Base error. ``message`` must be safe to show to a client."""

    code: ErrorCode = ErrorCode.INTERNAL
    retryable: bool = False

    def __init__(self, message: str, **details: object) -> None:
        super().__init__(message)
        self.message = message
        self.details = details


class InvalidRequest(SuarError):
    code = ErrorCode.INVALID_REQUEST


class UnsupportedVersion(SuarError):
    code = ErrorCode.UNSUPPORTED_VERSION


class Unauthenticated(SuarError):
    code = ErrorCode.UNAUTHENTICATED


class Forbidden(SuarError):
    code = ErrorCode.FORBIDDEN


class NotFound(SuarError):
    code = ErrorCode.NOT_FOUND


class Conflict(SuarError):
    code = ErrorCode.CONFLICT


class BudgetExhausted(SuarError):
    code = ErrorCode.BUDGET_EXHAUSTED


class Busy(SuarError):
    code = ErrorCode.BUSY
    retryable = True


class DeadlineExceeded(SuarError):
    code = ErrorCode.DEADLINE_EXCEEDED


class ServiceUnavailable(SuarError):
    code = ErrorCode.SERVICE_UNAVAILABLE


class ResyncRequired(SuarError):
    code = ErrorCode.RESYNC_REQUIRED


class ConfigError(SuarError):
    code = ErrorCode.INVALID_REQUEST


class StorageError(SuarError):
    code = ErrorCode.INTERNAL


class MigrationError(StorageError):
    pass


class StaleLease(Conflict):
    """A worker tried to write under a lease that has been fenced."""


class ToolFailure(SuarError):
    """A tool ran, or refused to run, and definitely had no unreported effect."""

    code = ErrorCode.INVALID_REQUEST
