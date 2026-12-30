"""Chat turns. Each owner message is a task that may follow an earlier one."""

from __future__ import annotations

import json
from dataclasses import dataclass

from suar.errors import NotFound
from suar.storage.tasks import TaskStore

HISTORY_TURNS = 8
SAID_CHARS = 400
REPLY_CHARS = 1200
# Older turns are dropped once the history reaches this, to leave room for the current one.
HISTORY_CHARS = 3200
NOT_FINISHED = "(not finished yet)"


@dataclass(frozen=True, slots=True)
class Turn:
    said: str
    reply: str
    tools: tuple[str, ...] = ()


def chain(tasks: TaskStore, task_id: str, limit: int) -> list[str]:
    """This task and up to ``limit - 1`` turns before it, oldest first. Deleted turns end it."""
    found: list[str] = []
    current: str | None = task_id
    while current is not None and current not in found and len(found) < limit:
        try:
            tasks.get(current)
        except NotFound:
            break
        found.append(current)
        current = tasks.follows(current)
    return found[::-1]


def history(tasks: TaskStore, task_id: str) -> tuple[Turn, ...]:
    """What was said before this task, newest turns first in line for the room there is."""
    turns: list[Turn] = []
    room = HISTORY_CHARS
    for earlier in reversed(chain(tasks, task_id, HISTORY_TURNS + 1)[:-1]):
        said = str(json.loads(tasks.get(earlier)["objective_json"])["original_text"])[:SAID_CHARS]
        row = tasks.db.one("SELECT report_json FROM reports WHERE task_id=?", earlier)
        report = json.loads(row["report_json"]) if row else {}
        asked = [q["question"] for q in tasks.questions(earlier) if q["answer"] is None]
        unfinished = asked[0] if asked else NOT_FINISHED
        reply = str(report.get("summary") or unfinished)[:REPLY_CHARS]
        used = tuple(
            f"{action['tool']} {json.dumps(action['args'], ensure_ascii=False)[:120]}"
            for action in report.get("actions", [])[-4:]
            if action.get("state") == "SUCCEEDED"
        )
        room -= len(said) + len(reply) + sum(map(len, used))
        if room < 0 and turns:
            break
        turns.append(Turn(said, reply, used))
    return tuple(turns[::-1])
