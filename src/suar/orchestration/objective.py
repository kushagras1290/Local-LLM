"""Objective specification and deterministic intake (B04)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from suar.errors import InvalidRequest
from suar.redaction import contains_secret

MAX_OBJECTIVE_CHARS = 8000


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ProgramStep(_Model):
    tool: str
    args: dict[str, object]


class FileExistsCheck(_Model):
    kind: Literal["file_exists"] = "file_exists"
    id: str
    path: str


class FileContainsCheck(_Model):
    kind: Literal["file_contains"] = "file_contains"
    id: str
    path: str
    text: Annotated[str, Field(min_length=1, max_length=4096)]


class ProgramCompletedCheck(_Model):
    kind: Literal["program_completed"] = "program_completed"
    id: str = "program-completed"


class EvidenceCheck(_Model):
    """The planner's finish must cite actions that really succeeded."""

    kind: Literal["evidence"] = "evidence"
    id: str = "evidence-cited"


class ReplyCheck(_Model):
    """A chat turn: answering is enough, but work may not be claimed without doing it."""

    kind: Literal["reply"] = "reply"
    id: str = "replied"


Check = Annotated[
    FileExistsCheck | FileContainsCheck | ProgramCompletedCheck | EvidenceCheck | ReplyCheck,
    Field(discriminator="kind"),
]
OWNER_CHECKS = ("file_exists", "file_contains")


class ObjectiveSpec(_Model):
    original_text: str
    normalized_goal: str
    success_checks: tuple[Check, ...]
    assumptions: tuple[str, ...] = ()
    # A fixed list of steps runs without waking the model.
    program: tuple[ProgramStep, ...] = ()


_STATUS = re.compile(
    r"(?i)^\s*(show|get|check|report)?\s*(me\s+)?(the\s+)?system\s+status\s*[.?!]?\s*$"
)


def compile_objective(
    text: str,
    *,
    program: list[object] | None = None,
    checks: list[object] | None = None,
    chat: bool = False,
) -> ObjectiveSpec:
    if not text.strip():
        raise InvalidRequest("objective is empty")
    if len(text) > MAX_OBJECTIVE_CHARS:
        raise InvalidRequest(f"objective is longer than {MAX_OBJECTIVE_CHARS} characters")
    if contains_secret([text, program or [], checks or []]):
        # Everything here is stored with the task, so it must be clean before it is accepted.
        raise InvalidRequest("objective contains a credential; remove it")
    steps: list[object] = list(program or [])
    if not steps and not chat and _STATUS.match(text):
        steps = [{"tool": "system.status", "args": {}}]
    owner_checks = list(checks or [])
    kind = "program_completed" if steps else "reply" if chat else "evidence"
    built_in: dict[str, object] = {"kind": kind}
    try:
        spec = ObjectiveSpec.model_validate(
            {
                "original_text": text,
                "normalized_goal": " ".join(text.split()),
                "success_checks": [*owner_checks, built_in],
                "program": steps,
            }
        )
    except ValidationError as error:
        first = error.errors(include_input=False, include_url=False)[0]
        raise InvalidRequest(f"invalid objective: {first['msg']}") from error
    ids = [check.id for check in spec.success_checks]
    if len(set(ids)) != len(ids):
        raise InvalidRequest("check ids must be unique")
    for check in spec.success_checks:
        if isinstance(check, FileExistsCheck | FileContainsCheck):
            if not Path(check.path).is_absolute():
                raise InvalidRequest("check paths must be absolute")
    return spec
