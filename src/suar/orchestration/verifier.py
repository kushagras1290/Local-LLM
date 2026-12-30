"""Deterministic success checks. Model claims are inputs here, never results."""

from __future__ import annotations

import json
import re
import sqlite3

from suar.adapters.files import locate, open_parent, read_regular
from suar.errors import ToolFailure
from suar.orchestration.objective import (
    EvidenceCheck,
    FileContainsCheck,
    FileExistsCheck,
    ObjectiveSpec,
    ReplyCheck,
)
from suar.tools.base import ToolContext

CheckResult = dict[str, object]

# "I deleted it", "I have opened the file": a claim of work in the first person.
_CLAIMS_WORK = re.compile(
    r"(?i)\bI(?:'ve| have| just)? (?:also |now |successfully )?"
    r"(?:created|deleted|removed|moved|renamed|wrote|written|saved|updated|edited|changed|opened|"
    r"played|sent|installed|ran|run|started|stopped|scheduled|downloaded|searched)\b"
)


def _file_check(check: FileExistsCheck | FileContainsCheck, context: ToolContext) -> CheckResult:
    try:
        target = locate(check.path, context)
        with open_parent(target) as parent:
            data = read_regular(parent, target.parts[-1])
    except (ToolFailure, OSError) as error:
        reason = error.message if isinstance(error, ToolFailure) else "file is not readable"
        missing = isinstance(error, FileNotFoundError) or reason == "path does not exist"
        return {
            "id": check.id,
            "status": "FAIL" if missing else "NOT_RUN",
            "reason": "file does not exist" if missing else reason,
        }
    if isinstance(check, FileContainsCheck) and check.text.encode() not in data:
        return {"id": check.id, "status": "FAIL", "reason": "expected text is absent"}
    return {"id": check.id, "status": "PASS"}


def verify(
    spec: ObjectiveSpec,
    actions: list[sqlite3.Row],
    evidence_steps: list[int] | None,
    context: ToolContext,
    reply: str = "",
) -> list[CheckResult]:
    by_step = {int(row["step"]): row for row in actions}
    results: list[CheckResult] = []
    for check in spec.success_checks:
        if isinstance(check, FileExistsCheck | FileContainsCheck):
            results.append(_file_check(check, context))
        elif isinstance(check, ReplyCheck) and evidence_steps is None:
            results.append(
                {"id": check.id, "status": "NOT_RUN", "reason": "the planner did not finish"}
            )
        elif isinstance(check, ReplyCheck) and not any(a["state"] == "SUCCEEDED" for a in actions):
            # Nothing succeeded, so there is nothing to cite: "you declined" is a fine reply.
            claimed = _CLAIMS_WORK.search(reply) and not spec.original_text.rstrip().endswith("?")
            results.append(
                {
                    "id": check.id,
                    "status": "FAIL",
                    "reason": "you have not done that; call the tool first or say you did not",
                }
                if claimed
                else {"id": check.id, "status": "PASS"}
            )
        elif isinstance(check, EvidenceCheck | ReplyCheck):
            cited = evidence_steps or []
            bad = [step for step in cited if step not in by_step]
            failed = [s for s in cited if s in by_step and by_step[s]["state"] != "SUCCEEDED"]
            if evidence_steps is None:
                result: CheckResult = {"status": "NOT_RUN", "reason": "the planner did not finish"}
            elif not cited:
                result = {"status": "FAIL", "reason": "no evidence was cited"}
            elif bad:
                result = {"status": "FAIL", "reason": f"cited steps do not exist: {bad}"}
            elif failed:
                result = {"status": "FAIL", "reason": f"cited steps did not succeed: {failed}"}
            else:
                result = {"status": "PASS"}
            results.append({"id": check.id, **result})
        else:
            expected = len(spec.program)
            done = [row for row in actions if row["state"] == "SUCCEEDED"]
            if len(done) == expected:
                results.append({"id": check.id, "status": "PASS"})
            else:
                last = actions[-1] if actions else None
                receipt = json.loads(last["receipt_json"] or "{}") if last else {}
                results.append(
                    {
                        "id": check.id,
                        "status": "UNKNOWN" if last and last["state"] == "UNKNOWN" else "FAIL",
                        "reason": f"{len(done)} of {expected} steps succeeded"
                        + (
                            f" ({receipt.get('error_class')})" if receipt.get("error_class") else ""
                        ),
                    }
                )
    return results


def final_status(checks: list[CheckResult], actions: list[sqlite3.Row], *, cancelled: bool) -> str:
    """The only rule that decides a task's outcome."""
    if cancelled:
        return "CANCELLED"
    states = {row["state"] for row in actions}
    if "UNKNOWN" in states:
        return "PARTIAL"
    if checks and all(check["status"] == "PASS" for check in checks):
        return "SUCCEEDED"
    return "PARTIAL" if "SUCCEEDED" in states else "FAILED"
