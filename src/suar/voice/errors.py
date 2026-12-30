"""Voice failures, mapped to the wire error codes."""

from __future__ import annotations

from suar.errors import ErrorCode, SuarError


class VoiceError(SuarError):
    code = ErrorCode.SERVICE_UNAVAILABLE


class PermissionRequired(VoiceError):
    """macOS has not granted what the session needs. Only the owner can change that."""

    code = ErrorCode.PERMISSION_REQUIRED


class HelperProtocolError(VoiceError):
    """The helper wrote something that is not its protocol; the session is ended."""

    code = ErrorCode.INTERNAL
