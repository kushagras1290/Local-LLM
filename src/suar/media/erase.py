"""Forgetting a file also blanks the copies of its text in the task journal and reports.

The stored source and its citations are deleted by the index. What remains are the passages a
media tool returned: in the action's receipt, and again in the finished task's report. A task
that carries the mark can no longer be turned into a training example (``suar.adapt.erasure``).

Not reached: the model's own summaries, files a task wrote, and older backups.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Final

from suar.adapt.erasure import MEDIA_MARK
from suar.canonical import sha256_text

# The tools whose results quote stored text, and the lists that hold the quotes.
QUOTING_TOOLS: Final = ("document.read", "media.transcribe", "media.frames", "media.timeline")
QUOTE_LISTS: Final = ("passages", "entries")


def _marks(count: int) -> str:
    return ",".join("?" * count)


def _blank(observation: object, texts: list[str] | None) -> bool:
    """Blank the quotes of the forgotten text. ``texts`` None means it cannot be compared."""
    if not isinstance(observation, dict):
        return False
    changed = False
    for key in QUOTE_LISTS:
        items = observation.get(key)
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            quote = item.get("text")
            if not isinstance(quote, str) or quote == MEDIA_MARK:
                continue
            if texts is None or any(quote in text for text in texts):
                item["text"] = MEDIA_MARK
                changed = True
    # A document's title is taken from inside it.
    if changed and "title" in observation:
        observation["title"] = MEDIA_MARK
    return changed


def blank_copies(
    connection: sqlite3.Connection, source_ids: list[str], texts: list[str] | None
) -> int:
    """Run before the sources are deleted, inside that transaction. Returns actions blanked."""
    if not source_ids:
        return 0
    sources = _marks(len(source_ids))
    tasks = [
        str(row[0])
        for row in connection.execute(
            "SELECT t.task_id FROM task_evidence t JOIN evidence e ON e.id=t.evidence_id"  # noqa: S608
            f" WHERE e.source_id IN ({sources})"
            " UNION SELECT r.task_id FROM artifact_refs r JOIN sources s"
            f" ON s.artifact_id=r.artifact_id WHERE s.id IN ({sources})",
            (*source_ids, *source_ids),
        ).fetchall()
    ]
    cited = {
        str(row[0])
        for row in connection.execute(
            f"SELECT id FROM evidence WHERE source_id IN ({sources})",  # noqa: S608
            source_ids,
        ).fetchall()
    }
    total = 0
    for task_id in tasks:
        changed: dict[str, object] = {}
        for row in connection.execute(
            "SELECT a.id,a.receipt_json FROM actions a JOIN action_details d ON d.action_id=a.id"  # noqa: S608
            f" WHERE d.task_id=? AND a.tool_name IN ({_marks(len(QUOTING_TOOLS))})",
            (task_id, *QUOTING_TOOLS),
        ).fetchall():
            receipt = json.loads(row["receipt_json"] or "{}")
            if not _blank(receipt.get("observation"), texts):
                continue
            connection.execute(
                "UPDATE actions SET receipt_json=? WHERE id=?",
                (json.dumps(receipt, ensure_ascii=False), row["id"]),
            )
            changed[str(row["id"])] = receipt["observation"]
        total += len(changed)
        _blank_report(connection, task_id, changed, cited)
    return total


def _blank_report(
    connection: sqlite3.Connection, task_id: str, changed: dict[str, object], cited: set[str]
) -> None:
    row = connection.execute(
        "SELECT report_json FROM reports WHERE task_id=?", (task_id,)
    ).fetchone()
    if row is None:
        return
    report = json.loads(row["report_json"])
    for entry in report.get("actions", []):
        if entry.get("id") in changed:
            entry["result"] = changed[entry["id"]]
    for source in report.get("sources", []):
        if source.get("evidence_id") in cited:
            source["passage"] = source["title"] = MEDIA_MARK
    encoded = json.dumps(report, ensure_ascii=False)
    connection.execute(
        "UPDATE reports SET report_json=?,report_sha256=? WHERE task_id=?",
        (encoded, sha256_text(encoded), task_id),
    )
