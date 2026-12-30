"""Read-only views of the task database for bundles, metrics and traces (B42).

Everything here returns identifiers, states, counts, hashes and times. Objective text, tool
arguments, observations, previews, questions, answers, notes and report bodies are never read
into a result, so a bundle cannot leak what a task was about.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
from collections.abc import Callable
from datetime import datetime

from suar.clock import from_iso
from suar.errors import NotFound

MAX_METRIC_ROWS = 5000
MAX_TRACE_EVENTS = 5000
MAX_LIST_ITEMS = 20
MAX_VALUE_CHARS = 200
# Event payload keys that carry short typed data. Anything else is dropped and counted.
PAYLOAD_KEYS = frozenset(
    {
        "from",
        "to",
        "tool",
        "verdict",
        "reasons",
        "reason",
        "status",
        "error_class",
        "state",
        "attempt",
        "mode",
        "scope_id",
        "report",
        "approval_id",
        "decision",
        "seconds",
        "units",
        "questions",
        "finish_reason",
        "prompt_tokens",
        "generated_tokens",
        "reasoning_tokens",
        "first_token_ms",
        "total_ms",
        "decode_tps",
        "peak_memory_bytes",
    }
)
TERMINAL_ACTIONS = ("SUCCEEDED", "FAILED", "UNKNOWN", "CANCELLED")

Row = dict[str, object]
Clean = Callable[[str], str]


def _identity(text: str) -> str:
    return text


def unavailable(reason: str) -> Row:
    """A measurement that could not be made is reported as such, never as zero."""
    return {"value": None, "reason": reason}


def _scalar(value: object, clean: Clean) -> object:
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, str):
        text = clean(value)
        return text if len(text) <= MAX_VALUE_CHARS else f"{text[:MAX_VALUE_CHARS]}[...]"
    return None


def filter_payload(raw: str, clean: Clean = _identity) -> tuple[Row, int]:
    """Keep allow-listed keys with scalar values. Returns the kept part and how many were cut."""
    try:
        payload = json.loads(raw)
    except ValueError:
        return {}, 1
    if not isinstance(payload, dict):
        return {}, 1
    kept: Row = {}
    dropped = 0
    for key, value in payload.items():
        if key not in PAYLOAD_KEYS:
            dropped += 1
        elif isinstance(value, list):
            items = [_scalar(item, clean) for item in value[:MAX_LIST_ITEMS]]
            kept[key] = [item for item in items if item is not None]
        elif isinstance(value, dict):
            # Only budget units look like this: kind -> integer.
            kept[key] = {
                clean(str(name)): amount
                for name, amount in list(value.items())[:MAX_LIST_ITEMS]
                if isinstance(amount, int | float) and not isinstance(amount, bool)
            }
        else:
            kept[key] = _scalar(value, clean)
    return kept, dropped


def schema_version(connection: sqlite3.Connection) -> int | None:
    row = connection.execute("SELECT max(version) AS v FROM schema_migrations").fetchone()
    return None if row is None or row["v"] is None else int(row["v"])


def task_counts(connection: sqlite3.Connection) -> dict[str, int]:
    rows = connection.execute("SELECT state,count(*) AS n FROM tasks GROUP BY state").fetchall()
    return {str(row["state"]): int(row["n"]) for row in rows}


def _task_row(connection: sqlite3.Connection, task: sqlite3.Row) -> Row:
    task_id = task["id"]
    actions: dict[str, dict[str, int]] = {}
    for row in connection.execute(
        "SELECT a.tool_name,a.state,count(*) AS n FROM actions a JOIN action_details d"
        " ON d.action_id=a.id WHERE d.task_id=? GROUP BY a.tool_name,a.state",
        (task_id,),
    ):
        actions.setdefault(str(row["tool_name"]), {})[str(row["state"])] = int(row["n"])
    attempts = connection.execute(
        "SELECT count(*) AS n FROM attempts WHERE task_id=?", (task_id,)
    ).fetchone()
    pending = connection.execute(
        "SELECT count(*) AS n FROM approvals WHERE task_id=? AND decision='PENDING'"
        " AND consumed_utc IS NULL",
        (task_id,),
    ).fetchone()
    unknown = connection.execute(
        "SELECT a.id FROM actions a JOIN action_details d ON d.action_id=a.id"
        " WHERE d.task_id=? AND a.state='UNKNOWN' ORDER BY d.step",
        (task_id,),
    ).fetchall()
    return {
        "task_id": task_id,
        "state": task["state"],
        "mode": task["mode"],
        "scope_id": task["scope_id"],
        "version": task["version"],
        "created_utc": task["created_utc"],
        "updated_utc": task["updated_utc"],
        "deadline_utc": task["deadline_utc"],
        "cancel_requested": bool(task["cancel_requested"]),
        "objective_hash": task["objective_hash"],
        "objective_chars": task["objective_chars"],
        "attempts": int(attempts["n"]),
        "actions": actions,
        "budgets": budgets(connection, str(task_id)),
        "pending_approvals": int(pending["n"]),
        "unknown_actions": [str(row["id"]) for row in unknown],
    }


_TASK_COLUMNS = (
    "id,state,mode,scope_id,version,created_utc,updated_utc,deadline_utc,cancel_requested,"
    "objective_hash,length(json_extract(objective_json,'$.original_text')) AS objective_chars"
)


def recent_tasks(connection: sqlite3.Connection, limit: int) -> list[Row]:
    rows = connection.execute(
        f"SELECT {_TASK_COLUMNS} FROM tasks ORDER BY rowid DESC LIMIT ?",  # noqa: S608 - constant
        (limit,),
    ).fetchall()
    return [_task_row(connection, row) for row in rows]


def budgets(connection: sqlite3.Connection, task_id: str) -> dict[str, dict[str, int]]:
    return {
        str(row["kind"]): {
            "limit": int(row["limit_units"]),
            "spent": int(row["spent_units"]),
            "reserved": int(row["reserved_units"]),
        }
        for row in connection.execute(
            "SELECT * FROM budgets WHERE task_id=? ORDER BY kind", (task_id,)
        )
    }


def recent_events(
    connection: sqlite3.Connection, limit: int, clean: Clean = _identity
) -> tuple[list[Row], int]:
    """The newest events, oldest first, with filtered payloads."""
    rows = connection.execute(
        "SELECT * FROM (SELECT * FROM events ORDER BY seq DESC LIMIT ?) ORDER BY seq", (limit,)
    ).fetchall()
    return _events(rows, clean)


def _events(rows: list[sqlite3.Row], clean: Clean) -> tuple[list[Row], int]:
    found: list[Row] = []
    dropped = 0
    for row in rows:
        payload, cut = filter_payload(row["payload_json"], clean)
        dropped += cut
        found.append(
            {
                "seq": row["seq"],
                "created_utc": row["created_utc"],
                "kind": clean(str(row["kind"])),
                "task_id": row["task_id"],
                "action_id": row["action_id"],
                "payload": payload,
            }
        )
    return found, dropped


# -- metrics -----------------------------------------------------------------------------------


def _spread(values: list[float], unit: str) -> Row:
    return {
        "samples": len(values),
        "unit": unit,
        "median": round(statistics.median(values), 1),
        "max": round(max(values), 1),
        "min": round(min(values), 1),
    }


def _milliseconds(start: str, end: str) -> float | None:
    try:
        first, last = from_iso(start), from_iso(end)
    except ValueError:
        return None
    return _span(first, last)


def _span(first: datetime, last: datetime) -> float:
    return (last - first).total_seconds() * 1000


def _tool_reliability(connection: sqlite3.Connection) -> Row:
    tools: dict[str, dict[str, int]] = {}
    for row in connection.execute(
        "SELECT tool_name,state,count(*) AS n FROM actions GROUP BY tool_name,state"
    ):
        tools.setdefault(str(row["tool_name"]), {})[str(row["state"])] = int(row["n"])
    report: Row = {}
    for name, states in sorted(tools.items()):
        finished = sum(states.get(state, 0) for state in TERMINAL_ACTIONS)
        succeeded = states.get("SUCCEEDED", 0)
        report[name] = {
            "states": states,
            # Refused proposals are CANCELLED: they count, because they are what the owner saw.
            "finished": finished,
            "succeeded": succeeded,
            "success_ratio": {"value": round(succeeded / finished, 4), "of": finished}
            if finished
            else unavailable("no finished actions"),
        }
    return report or unavailable("no actions recorded")


def _approval_waits(connection: sqlite3.Connection) -> Row:
    requested: dict[str, str] = {}
    for row in connection.execute(
        "SELECT created_utc,json_extract(payload_json,'$.approval_id') AS approval FROM events"
        " WHERE kind='approval.requested' ORDER BY seq DESC LIMIT ?",
        (MAX_METRIC_ROWS,),
    ):
        if isinstance(row["approval"], str):
            requested[row["approval"]] = str(row["created_utc"])
    rows = connection.execute(
        "SELECT id,decision,decided_utc FROM approvals ORDER BY rowid DESC LIMIT ?",
        (MAX_METRIC_ROWS,),
    ).fetchall()
    if not rows:
        return unavailable("no approvals recorded")
    waits = [
        wait
        for row in rows
        if row["decided_utc"] and row["id"] in requested
        if (wait := _milliseconds(requested[row["id"]], row["decided_utc"])) is not None
    ]
    decisions: dict[str, int] = {}
    for row in rows:
        decisions[str(row["decision"])] = decisions.get(str(row["decision"]), 0) + 1
    return {
        "approvals": len(rows),
        "by_decision": decisions,
        "wait": _spread(waits, "ms") if waits else unavailable("no approval has been decided"),
    }


def _inference(connection: sqlite3.Connection) -> Row:
    series: dict[str, list[float]] = {"total_ms": [], "first_token_ms": [], "decode_tps": []}
    tokens = generations = 0
    for row in connection.execute(
        "SELECT payload_json FROM events WHERE kind='model.generated' ORDER BY seq DESC LIMIT ?",
        (MAX_METRIC_ROWS,),
    ):
        try:
            payload = json.loads(row["payload_json"])
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        generations += 1
        for key, values in series.items():
            value = payload.get(key)
            if isinstance(value, int | float) and not isinstance(value, bool):
                values.append(float(value))
        generated = payload.get("generated_tokens")
        tokens += generated if isinstance(generated, int) else 0
    if not generations:
        return unavailable("no model.generated events recorded")
    units = {"total_ms": "ms", "first_token_ms": "ms", "decode_tps": "tokens/s"}
    return {
        "generations": generations,
        "generated_tokens": tokens,
        **{
            key: _spread(values, units[key])
            if values
            else unavailable("the runtime did not report this timing")
            for key, values in series.items()
        },
    }


def _budget_use(connection: sqlite3.Connection) -> Row:
    rows = connection.execute(
        "SELECT kind,count(*) AS tasks,sum(limit_units) AS allowed,sum(spent_units) AS spent,"
        "sum(reserved_units) AS reserved FROM budgets GROUP BY kind ORDER BY kind"
    ).fetchall()
    if not rows:
        return unavailable("no tasks recorded")
    return {
        str(row["kind"]): {
            "tasks": int(row["tasks"]),
            "limit": int(row["allowed"]),
            "spent": int(row["spent"]),
            "reserved": int(row["reserved"]),
            "spent_ratio": {"value": round(row["spent"] / row["allowed"], 4), "of": row["allowed"]}
            if row["allowed"]
            else unavailable("the limit is zero"),
        }
        for row in rows
    }


def _task_outcomes(counts: dict[str, int]) -> Row:
    finished = sum(counts.get(state, 0) for state in ("SUCCEEDED", "PARTIAL", "FAILED"))
    if not finished:
        return unavailable("no task has finished")
    return {"value": round(counts.get("SUCCEEDED", 0) / finished, 4), "of": finished}


def metrics(connection: sqlite3.Connection) -> Row:
    """Counts and timers only. Every ratio carries its denominator as ``of``."""
    counts = task_counts(connection)
    waiting = ("QUEUED", "INTERRUPTED", "WAITING_APPROVAL", "WAITING_USER", "RETRY_WAIT")
    return {
        "queue": {
            "by_state": counts,
            "waiting": sum(counts.get(state, 0) for state in waiting),
            "total": sum(counts.values()),
        },
        # Cancelled tasks are left out: stopping a task is the owner's choice, not a failure.
        "task_success_ratio": _task_outcomes(counts),
        "tools": _tool_reliability(connection),
        "approvals": _approval_waits(connection),
        "inference": _inference(connection),
        "budgets": _budget_use(connection),
    }


# -- trace -------------------------------------------------------------------------------------


def resolve_task(connection: sqlite3.Connection, identifier: str) -> tuple[str, str]:
    """Map a task, action or approval id to (kind of id, task id)."""
    lookups = (
        ("task", "SELECT id AS task_id FROM tasks WHERE id=?"),
        ("action", "SELECT task_id FROM action_details WHERE action_id=?"),
        ("approval", "SELECT task_id FROM approvals WHERE id=?"),
    )
    for kind, sql in lookups:
        row = connection.execute(sql, (identifier,)).fetchone()
        if row is not None:
            return kind, str(row["task_id"])
    raise NotFound("no task, action or approval has that id")


def _trace_actions(connection: sqlite3.Connection, task_id: str) -> list[Row]:
    rows = connection.execute(
        "SELECT a.id,a.attempt_id,a.tool_name,a.tool_version,a.effect,a.state,a.approval_id,"
        "a.intent_utc,a.completed_utc,a.args_hash,d.step,d.action_hash,d.manifest_hash,"
        "json_extract(a.receipt_json,'$.error_class') AS error_class,"
        "json_extract(a.receipt_json,'$.duration_ms') AS duration_ms,"
        "json_extract(a.receipt_json,'$.owner_resolution') AS owner_resolution"
        " FROM actions a JOIN action_details d ON d.action_id=a.id WHERE d.task_id=?"
        " ORDER BY d.step",
        (task_id,),
    ).fetchall()
    return [
        {
            "action_id": row["id"],
            "step": row["step"],
            "attempt_id": row["attempt_id"],
            "tool": row["tool_name"],
            "tool_version": row["tool_version"],
            "effect": row["effect"],
            "state": row["state"],
            "intent_utc": row["intent_utc"],
            "completed_utc": row["completed_utc"],
            "duration_ms": row["duration_ms"],
            "error_class": row["error_class"],
            "owner_resolution": row["owner_resolution"],
            "approval_id": row["approval_id"],
            "args_hash": row["args_hash"],
            "action_hash": row["action_hash"],
            "manifest_hash": row["manifest_hash"],
        }
        for row in rows
    ]


def _trace_approvals(
    connection: sqlite3.Connection, task_id: str, requested: dict[str, object]
) -> list[Row]:
    # The nonce authorises a decision; it is never selected here.
    rows = connection.execute(
        "SELECT a.id,a.action_hash,a.scope_hash,a.expires_utc,a.decision,a.decided_utc,"
        "a.consumed_utc,d.action_id FROM approvals a LEFT JOIN approval_details d"
        " ON d.approval_id=a.id WHERE a.task_id=? ORDER BY a.rowid",
        (task_id,),
    ).fetchall()
    return [
        {
            "approval_id": row["id"],
            "action_id": row["action_id"],
            "decision": row["decision"],
            "requested_utc": requested.get(str(row["id"])),
            "decided_utc": row["decided_utc"],
            "consumed_utc": row["consumed_utc"],
            "expires_utc": row["expires_utc"],
            "action_hash": row["action_hash"],
            "scope_hash": row["scope_hash"],
        }
        for row in rows
    ]


def _trace_reservations(connection: sqlite3.Connection, task_id: str) -> list[Row]:
    rows = connection.execute(
        "SELECT r.id,r.kind,r.units,r.state,r.actual_units,l.action_id FROM budget_reservations r"
        " LEFT JOIN reservation_actions l ON l.reservation_id=r.id WHERE r.task_id=?"
        " ORDER BY r.rowid",
        (task_id,),
    ).fetchall()
    return [
        {
            "reservation_id": row["id"],
            "kind": row["kind"],
            "units": row["units"],
            "state": row["state"],
            "actual_units": row["actual_units"],
            "action_id": row["action_id"],
        }
        for row in rows
    ]


def trace(connection: sqlite3.Connection, identifier: str, clean: Clean = _identity) -> Row:
    """One task followed by id through events, attempts, actions, approvals and budgets."""
    kind, task_id = resolve_task(connection, identifier)
    task = connection.execute(
        f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id=?",  # noqa: S608 - constant column list
        (task_id,),
    ).fetchone()
    if task is None:
        raise NotFound("no task, action or approval has that id")
    rows = connection.execute(
        "SELECT * FROM events WHERE task_id=? ORDER BY seq LIMIT ?", (task_id, MAX_TRACE_EVENTS)
    ).fetchall()
    events, dropped = _events(rows, clean)
    total = connection.execute(
        "SELECT count(*) AS n FROM events WHERE task_id=?", (task_id,)
    ).fetchone()
    actions = _trace_actions(connection, task_id)
    by_action = {str(action["action_id"]): action for action in actions}
    requested = {
        str(event["payload"]["approval_id"]): event["created_utc"]
        for event in events
        if event["kind"] == "approval.requested"
        and isinstance(event["payload"], dict)
        and "approval_id" in event["payload"]
    }
    timeline: list[Row] = []
    for event in events:
        action = by_action.get(str(event["action_id"]))
        timeline.append(
            {
                "seq": event["seq"],
                "at": event["created_utc"],
                "kind": event["kind"],
                "action_id": event["action_id"],
                "step": action["step"] if action else None,
                "tool": action["tool"] if action else None,
                "detail": event["payload"],
            }
        )
    attempts = connection.execute(
        "SELECT id,seq,worker_id,started_utc,ended_utc,outcome,lease_until_utc FROM attempts"
        " WHERE task_id=? ORDER BY seq",
        (task_id,),
    ).fetchall()
    summary = _task_row(connection, task)
    return {
        "requested": {"id": identifier, "kind": kind},
        "task": {key: value for key, value in summary.items() if key != "budgets"},
        "attempts": [
            {
                "attempt_id": row["id"],
                "seq": row["seq"],
                "worker": row["worker_id"],
                "started_utc": row["started_utc"],
                "ended_utc": row["ended_utc"],
                "outcome": row["outcome"],
                "lease_until_utc": row["lease_until_utc"],
            }
            for row in attempts
        ],
        "timeline": timeline,
        "events_total": int(total["n"]),
        "events_shown": len(timeline),
        "payload_keys_dropped": dropped,
        "actions": actions,
        "approvals": _trace_approvals(connection, task_id, requested),
        "budgets": summary["budgets"],
        "reservations": _trace_reservations(connection, task_id),
        "not_shown": "objective, arguments, observations, previews, questions and reports",
    }
