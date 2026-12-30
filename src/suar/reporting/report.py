"""Evidence-backed task reports built only from durable records (B39)."""

from __future__ import annotations

import json

from suar.clock import from_iso
from suar.errors import NotFound
from suar.orchestration.objective import OWNER_CHECKS, ObjectiveSpec
from suar.research.service import Research
from suar.storage.artifacts import ArtifactStore
from suar.storage.db import Database
from suar.storage.tasks import TaskStore
from suar.tools.broker import Broker


class Reporter:
    def __init__(
        self,
        database: Database,
        tasks: TaskStore,
        broker: Broker,
        artifacts: ArtifactStore,
        research: Research,
    ) -> None:
        self._db = database
        self._tasks = tasks
        self._broker = broker
        self._artifacts = artifacts
        self._research = research

    def _sources(self, task_id: str) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        """Claims, and the sources they cite. Addresses come only from stored receipts."""
        links = self._db.all(
            "SELECT c.id,c.claim_text,c.assessment,l.evidence_id FROM claims c"
            " LEFT JOIN claim_evidence l ON l.claim_id=c.id WHERE c.task_id=? ORDER BY c.rowid",
            task_id,
        )
        claims: dict[str, dict[str, object]] = {}
        used: dict[str, list[str]] = {}
        for row in links:
            evidence = used.setdefault(row["id"], [])
            claims[row["id"]] = {
                "text": row["claim_text"],
                "assessment": row["assessment"],
                "evidence": evidence,
            }
            if row["evidence_id"]:
                evidence.append(row["evidence_id"])
        cited = {item for items in used.values() for item in items}
        sources = [
            {
                "label": f"E{number}",
                "evidence_id": row["evidence_id"],
                "title": row["title"],
                "url": row["canonical_url"],
                "published": row["published_utc"],
                "retrieved": row["retrieved_utc"],
                "kind": row["access_kind"],
                "passage": row["passage"],
            }
            for number, row in self._research.evidence(task_id).items()
            if row["evidence_id"] in cited
        ]
        return list(claims.values()), sources

    def build(
        self,
        task_id: str,
        status: str,
        checks: list[dict[str, object]],
        summary: str,
        limitations: list[str],
    ) -> dict[str, object]:
        task = self._tasks.get(task_id)
        spec = ObjectiveSpec.model_validate_json(task["objective_json"])
        actions: list[dict[str, object]] = []
        unresolved: list[str] = []
        errors: list[str] = []
        changed: list[str] = []
        for row in self._broker.actions(task_id):
            receipt = json.loads(row["receipt_json"] or "{}")
            observation = receipt.get("observation") or {}
            entry: dict[str, object] = {
                "id": row["id"],
                "step": row["step"],
                "tool": row["tool_name"],
                "args": json.loads(row["args_redacted_json"]),
                "effect": row["effect"],
                "state": row["state"],
                "approved_by_owner": row["approval_id"] is not None,
                "artifacts": receipt.get("artifacts", []),
                "result": observation,
            }
            for key in ("exit_code", "error_class", "owner_resolution", "reasons"):
                if receipt.get(key) is not None:
                    entry[key] = receipt[key]
            actions.append(entry)
            if row["state"] == "UNKNOWN":
                unresolved.append(
                    f"step {row['step']} ({row['tool_name']}) may or may not have taken effect"
                )
            if observation.get("unresolved_descendants"):
                unresolved.append(
                    f"step {row['step']} left processes running:"
                    f" {observation['unresolved_descendants']}"
                )
            if row["state"] == "CANCELLED" and receipt.get("exit_code") is None:
                if row["intent_utc"] and row["effect"] != "READ":
                    unresolved.append(f"step {row['step']} was stopped and may be partly done")
            if observation.get("error"):
                errors.append(f"step {row['step']}: {observation['error']}")
            if row["state"] == "SUCCEEDED" and row["tool_name"].startswith("files."):
                changed += [
                    str(observation[key])
                    for key in ("path", "destination", "trashed_to")
                    if key in observation and row["effect"] != "READ"
                ]
        artifacts: list[dict[str, object]] = []
        for item in self._artifacts.for_task(task_id):
            intact = self._artifacts.is_intact(item["id"])
            artifacts.append(
                {
                    "id": item["id"],
                    "sha256": item["sha256"],
                    "size": item["size_bytes"],
                    "purpose": item["purpose"],
                    "available": intact,
                }
            )
            if not intact:
                unresolved.append(f"artifact {item['id']} is missing or damaged")
        owner_checked = any(check.kind in OWNER_CHECKS for check in spec.success_checks)
        if not spec.program and not owner_checked:
            limitations = [
                *limitations,
                "No owner-supplied check was given. The cited steps ran as recorded, but whether"
                " they satisfy the objective is the model's judgement.",
            ]
        claims, sources = self._sources(task_id)
        elapsed = self._db.clock() - from_iso(task["created_utc"])
        return {
            "task_id": task_id,
            "objective": spec.original_text,
            "status": status,
            "mode": task["mode"],
            "summary": summary,
            "verification": "program"
            if spec.program
            else "owner_check"
            if owner_checked
            else "evidence_only",
            "duration_ms": int(elapsed.total_seconds() * 1000),
            "actions": actions,
            "checks": checks,
            "artifacts": artifacts,
            "files_changed": list(dict.fromkeys(changed)),
            "evidence_ids": [source["evidence_id"] for source in sources],
            "claims": claims,
            "sources": sources,
            "errors": errors,
            "unresolved": unresolved,
            "assumptions": list(spec.assumptions),
            "limitations": limitations,
            "budget": self._tasks.budgets(task_id),
            "cost": {"mandatory_paid_calls": 0, "external_delegation": False},
        }

    def load(self, task_id: str) -> dict[str, object]:
        row = self._db.one("SELECT report_json FROM reports WHERE task_id=?", task_id)
        if row is None:
            self._tasks.get(task_id)
            raise NotFound("the task has no report yet")
        report: dict[str, object] = json.loads(row["report_json"])
        return report


def _inline(value: object) -> str:
    text = str(value).replace("`", "'")
    return " ".join(text.split())


def _output(result: dict[str, object]) -> list[str]:
    """The last step's result, indented so its content cannot pass for report structure."""
    streams = [str(result[key]) for key in ("stdout", "stderr", "text") if result.get(key)]
    if not streams and not result.get("log_id"):
        streams = [f"{key}: {value}" for key, value in result.items() if value is not None]
    body = [f"    {line}" for text in streams for line in text.splitlines()]
    return ["", "## Output", "", *body] if body else []


def render_markdown(report: dict[str, object]) -> str:
    lines = [
        f"# {report['status']}: {_inline(report['objective'])}",
        "",
        f"Task `{report['task_id']}`, {report['mode']} mode, {report['duration_ms']} ms",
        "",
        str(report["summary"]),
        "",
        "## Checks",
    ]
    for check in report["checks"]:  # type: ignore[attr-defined]
        reason = f": {_inline(check['reason'])}" if check.get("reason") else ""
        lines.append(f"- {check['status']} `{check['id']}`{reason}")
    lines += ["", "## Actions"]
    for action in report["actions"]:  # type: ignore[attr-defined]
        approved = ", approved by owner" if action["approved_by_owner"] else ""
        error = f" ({action['error_class']})" if action.get("error_class") else ""
        lines.append(
            f"{action['step']}. {action['state']}{error} `{action['tool']}`"
            f" `{_inline(json.dumps(action['args'], ensure_ascii=False))[:300]}`{approved}"
        )
    conflicts = [c for c in report.get("claims", []) if c["assessment"] == "CONFLICTED"]  # type: ignore[attr-defined]
    if conflicts:
        lines += ["", "## Sources disagree", *(f"- {_inline(item['text'])}" for item in conflicts)]
    if report.get("sources"):
        lines += ["", "## Sources"]
        for item in report["sources"]:  # type: ignore[attr-defined]
            dated = f", dated {item['published']}" if item["published"] else ""
            lines.append(
                f"- [{item['label']}] {_inline(item['title'])}, {item['url'] or 'local file'}"
                f" (read {item['retrieved'][:10]}{dated})"
            )
    if report["verification"] == "program" and report["actions"]:
        lines += _output(report["actions"][-1]["result"])  # type: ignore[index]
    for title, key in (
        ("Files changed", "files_changed"),
        ("Errors", "errors"),
        ("Unresolved", "unresolved"),
        ("Limitations", "limitations"),
    ):
        items = report[key]
        if items:
            lines += ["", f"## {title}", *(f"- {_inline(item)}" for item in items)]  # type: ignore[attr-defined]
    return "\n".join(lines) + "\n"
