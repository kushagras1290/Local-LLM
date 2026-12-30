"""Structured JSON logs with redaction at ingestion and size-bounded rotation."""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from suar.clock import to_iso
from suar.redaction import redact, redact_value

LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 5


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "ts": to_iso(datetime.fromtimestamp(record.created, UTC)),
            "level": record.levelname,
            "logger": record.name,
            "event": redact(record.getMessage()),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            entry.update({str(k): redact_value(v) for k, v in fields.items()})
        if record.exc_info:
            entry["exception"] = redact(self.formatException(record.exc_info))
        return json.dumps(entry, ensure_ascii=False, default=str)


class _PrivateRotatingHandler(RotatingFileHandler):
    def _open(self):  # type: ignore[no-untyped-def]
        descriptor = os.open(self.baseFilename, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        return os.fdopen(descriptor, self.mode, encoding=self.encoding)


def configure(log_dir: Path | None) -> None:
    root = logging.getLogger("suar")
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.propagate = False
    handler: logging.Handler
    if log_dir is None:
        handler = logging.StreamHandler()
    else:
        handler = _PrivateRotatingHandler(
            log_dir / "supervisor.jsonl",
            maxBytes=LOG_MAX_BYTES,
            backupCount=LOG_BACKUPS,
            encoding="utf-8",
        )
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)


def log(logger: logging.Logger, level: int, event: str, **fields: object) -> None:
    logger.log(level, event, extra={"fields": fields})
