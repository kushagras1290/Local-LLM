"""Best-effort secret scrubbing applied before logging, persistence and model context.

Pattern redaction cannot recognise every unknown secret; it is one layer, not a guarantee.

Tool output is hostile input: every pattern must scan in linear time. A repeat that can restart at
each character of a long run needs a bound, or one base64 blob freezes the supervisor.
"""

from __future__ import annotations

import re

MARK = "[REDACTED]"

_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S
    ),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bglpat-[A-Za-z0-9_\-]{16,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{20,}"),
    re.compile(r"\bxox[abeoprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}"),
    re.compile(r"\beyJ[A-Za-z0-9_\-]{8,8192}+\.[A-Za-z0-9_\-]{8,}+\.[A-Za-z0-9_\-]{8,}"),
)
_BEARER = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9+/_\-.=]{12,}")
_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]{0,31}://)[^\s/@:]+:[^\s/@]+@")
_ASSIGNMENT = re.compile(
    r"(?i)((?:password|passwd|secret|api[_-]?key|access[_-]?key|auth[_-]?token"
    r"|access[_-]?token|private[_-]?key)[A-Z0-9_\-]{0,64}[\"']?\s*[:=]\s*[\"']?)([^\s\"',;]{6,})"
)


def redact(text: str) -> str:
    for pattern in _PATTERNS:
        text = pattern.sub(MARK, text)
    text = _BEARER.sub(rf"\1 {MARK}", text)
    text = _URL_CREDENTIALS.sub(rf"\1{MARK}@", text)
    return _ASSIGNMENT.sub(rf"\1{MARK}", text)


def redact_value(value: object) -> object:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: redact_value(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [redact_value(item) for item in value]
    return value


def contains_secret(value: object) -> bool:
    return redact_value(value) != value
