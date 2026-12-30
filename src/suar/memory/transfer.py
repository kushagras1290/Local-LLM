"""The export file: every record of a scope, or of all scopes, in one private JSON document."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from suar.errors import InvalidRequest
from suar.memory.records import HARD_MAX_CHARS, Kind

FORMAT: Final = "suar-memory-export"
VERSION: Final = 1
MAX_FILE_BYTES: Final = 64 * 1024 * 1024
# One control-socket frame is 1 MiB. A page or batch stops well short of it.
PAGE_BYTES: Final = 300_000

Identifier = Annotated[str, Field(min_length=1, max_length=128)]
Timestamp = Annotated[str, Field(min_length=20, max_length=40)]


class ExportedRecord(BaseModel):
    """One record as ``public`` writes it. Import accepts exactly this shape."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    memory_id: Identifier
    scope_id: Identifier
    kind: Kind
    content: Annotated[str, Field(min_length=1, max_length=HARD_MAX_CHARS)]
    origin: Literal["OWNER", "DERIVED"]
    state: Literal["SUGGESTED", "ACTIVE", "SUPERSEDED"]
    confidence_pct: Annotated[int, Field(ge=0, le=100)] | None = None
    created_utc: Timestamp
    updated_utc: Timestamp | None = None
    expires_utc: Timestamp | None = None
    supersedes: Identifier | None = None
    provenance: dict[str, object] = Field(default_factory=dict)


def digest(records: list[dict[str, object]]) -> str:
    """Detects a damaged or hand-edited file. It is not a signature: anyone can recompute it."""
    encoded = json.dumps(records, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8", "surrogatepass")).hexdigest()


def document(
    records: list[dict[str, object]], scope_id: str | None, exported_utc: str
) -> dict[str, object]:
    return {
        "format": FORMAT,
        "version": VERSION,
        "exported_utc": exported_utc,
        "scope": scope_id,
        "count": len(records),
        "records_sha256": digest(records),
        "records": records,
    }


def parse(text: str) -> list[dict[str, object]]:
    """The records of an export file, after checking its shape and digest."""
    try:
        body = json.loads(text)
    except ValueError as error:
        raise InvalidRequest("the file is not JSON") from error
    if not isinstance(body, dict) or body.get("format") != FORMAT:
        raise InvalidRequest("the file is not a SUAR memory export")
    if body.get("version") != VERSION:
        raise InvalidRequest(f"unsupported export version {body.get('version')!r}")
    records = body.get("records")
    if not isinstance(records, list) or not all(isinstance(item, dict) for item in records):
        raise InvalidRequest("the export has no list of records")
    if body.get("records_sha256") != digest(records):
        raise InvalidRequest("the export was changed or damaged: its digest does not match")
    for index, item in enumerate(records, 1):
        try:
            ExportedRecord.model_validate(item)
        except ValidationError as error:
            first = error.errors(include_input=False, include_url=False)[0]
            where = ".".join(str(part) for part in first["loc"])
            raise InvalidRequest(f"record {index}: {where}: {first['msg']}") from error
    return records


def batches(records: list[dict[str, object]]) -> list[list[dict[str, object]]]:
    """Split records so that each batch fits in one frame."""
    found: list[list[dict[str, object]]] = [[]]
    size = 0
    for record in records:
        weight = len(json.dumps(record, ensure_ascii=False).encode())
        if found[-1] and size + weight > PAGE_BYTES:
            found.append([])
            size = 0
        found[-1].append(record)
        size += weight
    return [batch for batch in found if batch]
