"""Diagnostics plug (B42): bundle, trace, metrics, resource samples, log retention.

    suar diagnose [--output DIR] [--archive]     write a scrubbed bundle to disk
    suar diagnose hold on|off|status             keep logs and bundles for an incident
    suar trace ID                                follow one task by task, action or approval id
    suar metrics                                 counts and timers, with denominators

The read commands also work while the supervisor is down: they then open the database read-only.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from suar.clock import to_iso
from suar.diagnostics import bundle, inspect, retention
from suar.errors import (
    ConfigError,
    Conflict,
    NotFound,
    ServiceUnavailable,
    StorageError,
    SuarError,
)
from suar.features import Add, Feature, Nested, Services
from suar.logs import LOG_BACKUPS, LOG_MAX_BYTES, log
from suar.paths import AppPaths
from suar.redaction import redact
from suar.supervisor.ipc import Method, Params

_logger = logging.getLogger("suar.diagnostics")
NAME = "diagnostics"
UNKNOWN_METHOD = "unknown method"
Result = dict[str, object]


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    sample_seconds: Annotated[int, Field(ge=10, le=3600)] = 60
    log_retention_days: Annotated[int, Field(ge=1, le=3650)] = 30
    keep_bundles: Annotated[int, Field(ge=1, le=100)] = 5
    launchd_log_max_mb: Annotated[int, Field(ge=1, le=1024)] = 5


class Empty(Params):
    pass


class TraceParams(Params):
    id: Annotated[str, Field(min_length=1, max_length=128)]


class HoldParams(Params):
    # Omitted: report the current state without changing it.
    hold: bool | None = None


def _log_bound(settings: Settings) -> int:
    launchd = 2 * settings.launchd_log_max_mb * retention.MEBIBYTE
    return (LOG_BACKUPS + 1) * LOG_MAX_BYTES + launchd + 2 * retention.RESOURCE_LOG_MAX_BYTES


def _row(check: str, status: str, detail: str) -> Result:
    return {"check": check, "status": status, "detail": detail}


def _unclean_exits(paths: AppPaths) -> Result:
    try:
        starts = json.loads(paths.crash_log.read_text("utf-8"))
    except OSError, ValueError:
        return _row("unclean_exits", "SKIP", "no start record (not running under suar-supervisor)")
    # The record holds this start too; every earlier entry was not followed by a clean stop.
    earlier = max(0, len(starts) - 1) if isinstance(starts, list) else 0
    if earlier:
        return _row("unclean_exits", "FAIL", f"{earlier} unclean exits in the last 10 minutes")
    return _row("unclean_exits", "PASS", "none in the last 10 minutes")


def build(services: Services) -> Feature:
    settings = services.settings(NAME, Settings)
    paths, database = services.paths, services.database
    sampler = retention.Sampler(paths)
    policy = retention.Policy(
        settings.log_retention_days, settings.keep_bundles, settings.launchd_log_max_mb
    )
    # Cached because doctor runs on another thread, where the database handle is unusable.
    held: dict[str, str | None] = {"since": database.get_meta(retention.HOLD_KEY)}

    async def sampling() -> None:
        while True:
            try:
                sampler.record()
            except OSError as error:
                log(_logger, logging.WARNING, "diagnostics.sample_failed", error=error.strerror)
            await asyncio.sleep(settings.sample_seconds)

    def daily() -> None:
        try:
            outcome = retention.apply(paths, policy, hold=held["since"] is not None)
        except OSError as error:
            log(_logger, logging.WARNING, "diagnostics.retention_failed", error=error.strerror)
            return
        log(_logger, logging.INFO, "diagnostics.retention", **outcome)

    def status() -> Result:
        return {
            "incident_hold": held["since"] is not None,
            "last_sample_utc": sampler.last_utc,
            "bundles": len(retention.bundles(paths)),
        }

    def doctor() -> list[Result]:
        try:
            mode = stat.S_IMODE(paths.logs.lstat().st_mode)
            private = not mode & 0o077 and os.access(paths.logs, os.W_OK)
            detail = f"mode {mode:o}"
        except OSError as error:
            private, detail = False, f"not readable: {error.strerror}"
        used, bound = retention.log_bytes(paths), _log_bound(settings)
        since = held["since"]
        return [
            _row("logs_private", "PASS" if private else "FAIL", detail),
            _row("log_size", "PASS" if used <= bound else "FAIL", f"{used} of {bound} bytes"),
            _row(
                "incident_hold",
                "PASS",
                f"on since {since}: nothing is pruned" if since else "off",
            ),
            _unclean_exits(paths),
        ]

    async def trace(params: object) -> Result:
        assert isinstance(params, TraceParams)  # noqa: S101 - guaranteed by Method
        return inspect.trace(database.connection, params.id, redact)

    async def metrics(_: object) -> Result:
        return inspect.metrics(database.connection)

    async def hold(params: object) -> Result:
        assert isinstance(params, HoldParams)  # noqa: S101 - guaranteed by Method
        if params.hold is not None:
            since = (held["since"] or database.now()) if params.hold else None
            database.set_meta(retention.HOLD_KEY, since)
            held["since"] = since
            log(_logger, logging.INFO, "diagnostics.hold", hold=params.hold)
        return {"incident_hold": held["since"] is not None, "since": held["since"]}

    return Feature(
        NAME,
        methods={
            "diagnostics.trace": Method(TraceParams, trace),
            "diagnostics.metrics": Method(Empty, metrics),
            "diagnostics.hold": Method(HoldParams, hold),
        },
        jobs=(sampling,),
        daily=daily,
        status=status,
        doctor=doctor,
    )


# -- command line ------------------------------------------------------------------------------


def _write(text: str) -> None:
    """Terminal output with control characters made visible (stored text is untrusted)."""
    from suar.cli import printable

    sys.stdout.write(printable(text) + "\n")


def _show(value: object) -> None:
    _write(json.dumps(value, indent=2, ensure_ascii=False))


@contextmanager
def _read_only(paths: AppPaths) -> Iterator[sqlite3.Connection]:
    from suar.storage.db import connect

    if not paths.database.exists():
        raise NotFound("there is no task database yet")
    try:
        with closing(connect(paths.database, read_only=True)) as connection:
            yield connection
    except sqlite3.Error as error:
        raise StorageError(f"the database cannot be read: {type(error).__name__}") from error


def _ask[T](
    paths: AppPaths, method: str, offline: Callable[[sqlite3.Connection], T], **params: object
) -> tuple[Any, bool]:
    """Ask the supervisor; read the database directly when none can answer."""
    from suar.client import Client

    try:
        with Client(paths) as client:
            return client.call(method, **params), True
    except ServiceUnavailable:
        pass
    except SuarError as error:
        # A supervisor in diagnostic mode serves only system methods.
        if error.message != UNKNOWN_METHOD:
            raise
    with _read_only(paths) as connection:
        return offline(connection), False


def _live(paths: AppPaths) -> bundle.Live:
    """Ask a running supervisor; a failing doctor must not make it look stopped."""
    from suar.client import Client

    try:
        with Client(paths) as client:
            status = client.call("system.status")
            try:
                return bundle.Live(status, client.call("system.doctor"))
            except SuarError as error:
                return bundle.Live(status, None, f"system.doctor failed: {error.message}")
    except SuarError as error:
        return bundle.Live(error=error.message)


def _cmd_diagnose(options: Any, paths: AppPaths) -> int:
    from suar.config import Config, load_config

    config: Config | None = None
    config_error: str | None = None
    try:
        config = load_config(paths.config_file)
    except ConfigError as error:
        config_error = error.message
    made = bundle.create(
        config,
        config_error,
        paths,
        _live(paths),
        bundle.Options(
            output=Path(options.output) if options.output else None,
            tasks=options.tasks,
            events=options.events,
            log_bytes=options.log_bytes,
            archive=options.archive,
        ),
    )
    files = made.manifest["files"]
    assert isinstance(files, list)  # noqa: S101 - built by bundle.create
    _write(f"Bundle: {made.path}")
    if made.archive is not None:
        _write(f"Archive: {made.archive}")
    _write(f"{len(files)} files. Secrets and home paths were scrubbed; task content is left out.")
    _write("Nothing was sent anywhere. Read manifest.json before you share it.")
    return 0


def _set_hold_offline(paths: AppPaths, wanted: bool | None) -> Result:
    from suar.storage.db import connect
    from suar.supervisor.main import supervisor_lock

    if not paths.database.exists():
        raise NotFound("there is no task database yet")
    try:
        with supervisor_lock(paths), closing(connect(paths.database)) as connection:
            if wanted is True:
                connection.execute(
                    "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO NOTHING",
                    (retention.HOLD_KEY, to_iso(datetime.now(UTC))),
                )
            elif wanted is False:
                connection.execute("DELETE FROM meta WHERE key=?", (retention.HOLD_KEY,))
            row = connection.execute(
                "SELECT value FROM meta WHERE key=?", (retention.HOLD_KEY,)
            ).fetchone()
    except sqlite3.Error as error:
        raise StorageError(f"the database cannot be changed: {type(error).__name__}") from error
    return {"incident_hold": row is not None, "since": row["value"] if row else None}


def _cmd_hold(options: Any, paths: AppPaths) -> int:
    from suar.client import Client

    wanted = {"on": True, "off": False, "status": None}[options.state]
    try:
        with Client(paths) as client:
            result = client.call("diagnostics.hold", hold=wanted)
    except ServiceUnavailable:
        result = _set_hold_offline(paths, wanted)
    except SuarError as error:
        if error.message != UNKNOWN_METHOD:
            raise
        raise Conflict("the supervisor is in diagnostic mode; stop it, then try again") from error
    if result["incident_hold"]:
        _write(f"Incident hold is on since {result['since']}: logs and bundles are not pruned.")
    else:
        _write("Incident hold is off: logs and bundles expire as configured.")
    return 0


def _cmd_metrics(options: Any, paths: AppPaths) -> int:
    result, live = _ask(paths, "diagnostics.metrics", inspect.metrics)
    if options.json:
        _show(result)
        return 0
    _write(f"Source: {'supervisor' if live else 'database (supervisor not running)'}")
    for line in _metric_lines(result):
        _write(line)
    return 0


def _measure(value: object) -> str:
    if not isinstance(value, dict):
        return str(value)
    if value.get("value") is None and "reason" in value:
        return f"unavailable ({value['reason']})"
    if "of" in value:
        return f"{value['value']} of {value['of']}"
    if "median" in value:
        return f"median {value['median']} {value['unit']} (n={value['samples']})"
    return json.dumps(value, ensure_ascii=False)


def _metric_lines(result: dict[str, Any]) -> list[str]:
    queue = result["queue"]
    lines = [
        f"Tasks: {queue['total']} total, {queue['waiting']} waiting  {queue['by_state']}",
        f"Task success: {_measure(result['task_success_ratio'])}",
    ]
    tools = result["tools"]
    if "reason" in tools:
        lines.append(f"Tools: {_measure(tools)}")
    else:
        lines += [
            f"  {name:<16} success {_measure(tool['success_ratio'])}  {tool['states']}"
            for name, tool in tools.items()
        ]
    approvals = result["approvals"]
    if "reason" in approvals:
        lines.append(f"Approvals: {_measure(approvals)}")
    else:
        lines.append(
            f"Approvals: {approvals['approvals']} {approvals['by_decision']},"
            f" wait {_measure(approvals['wait'])}"
        )
    inference = result["inference"]
    if "reason" in inference:
        lines.append(f"Inference: {_measure(inference)}")
    else:
        lines.append(
            f"Inference: {inference['generations']} generations,"
            f" total {_measure(inference['total_ms'])},"
            f" first token {_measure(inference['first_token_ms'])},"
            f" decode {_measure(inference['decode_tps'])}"
        )
    budgets = result["budgets"]
    if "reason" in budgets:
        lines.append(f"Budgets: {_measure(budgets)}")
    else:
        lines += [
            f"  {kind:<16} spent {use['spent']} of {use['limit']} over {use['tasks']} tasks"
            for kind, use in budgets.items()
        ]
    return lines


def _cmd_trace(options: Any, paths: AppPaths) -> int:
    def offline(connection: sqlite3.Connection) -> Result:
        return inspect.trace(connection, options.id, redact)

    result, live = _ask(paths, "diagnostics.trace", offline, id=options.id)
    if options.json:
        _show(result)
        return 0
    _write(f"Source: {'supervisor' if live else 'database (supervisor not running)'}")
    for line in _trace_lines(result):
        _write(line)
    return 0


def _detail(payload: object) -> str:
    if not isinstance(payload, dict) or not payload:
        return ""
    return " ".join(
        f"{key}={json.dumps(value, ensure_ascii=False)}" for key, value in payload.items()
    )


def _trace_lines(result: dict[str, Any]) -> list[str]:
    task, asked = result["task"], result["requested"]
    lines = [
        f"Trace of {asked['kind']} {asked['id']}",
        f"Task {task['task_id']}  {task['state']}  mode={task['mode']} scope={task['scope_id']}"
        f"  created {task['created_utc']}  updated {task['updated_utc']}",
        f"  objective: not shown ({task['objective_chars']} characters,"
        f" request hash {str(task['objective_hash'])[:12]})",
        "Attempts",
    ]
    lines += [
        f"  {item['seq']:>3}  {item['attempt_id']}  started {item['started_utc']}"
        f"  ended {item['ended_utc'] or '-'}  outcome {item['outcome'] or '-'}"
        for item in result["attempts"]
    ]
    lines.append(f"Timeline ({result['events_shown']} of {result['events_total']} events)")
    for item in result["timeline"]:
        where = f"step {item['step']} {item['tool']}" if item["step"] is not None else ""
        marker = (
            "*" if asked["id"] in (item["action_id"], item["detail"].get("approval_id")) else " "
        )
        lines.append(
            f" {marker}{item['seq']:>6}  {item['at']}  {item['kind']:<22} {where:<24}"
            f" {_detail(item['detail'])}".rstrip()
        )
    lines.append("Actions")
    lines += [
        f"  step {item['step']}  {item['action_id']}  {item['tool']}  effect={item['effect']}"
        f"  state={item['state']}  intent={item['intent_utc'] or '-'}"
        f"  completed={item['completed_utc'] or '-'}  error={item['error_class'] or '-'}"
        f"  approval={item['approval_id'] or '-'}  args={str(item['args_hash'])[:12]}"
        for item in result["actions"]
    ]
    lines.append("Approvals")
    lines += [
        f"  {item['approval_id']}  action={item['action_id']}  {item['decision']}"
        f"  requested={item['requested_utc'] or '-'}  decided={item['decided_utc'] or '-'}"
        f"  consumed={item['consumed_utc'] or '-'}  expires={item['expires_utc']}"
        for item in result["approvals"]
    ]
    lines.append("Budgets")
    lines += [
        f"  {kind:<16} limit {use['limit']}  spent {use['spent']}  reserved {use['reserved']}"
        for kind, use in result["budgets"].items()
    ]
    lines.append("Reservations")
    lines += [
        f"  {item['reservation_id']}  {item['kind']:<16} {item['units']} {item['state']}"
        f"  actual={item['actual_units']}  action={item['action_id'] or '-'}"
        for item in result["reservations"]
    ]
    lines.append(f"Not shown: {result['not_shown']}.")
    return lines


def cli(commands: Any, add: Add, nested: Nested) -> None:
    child = add(commands, "diagnose", _cmd_diagnose, "Write a scrubbed diagnostics bundle to disk")
    child.add_argument("--output", metavar="DIR", help="create the bundle inside this directory")
    child.add_argument("--tasks", type=int, default=bundle.DEFAULT_TASKS, metavar="N")
    child.add_argument("--events", type=int, default=bundle.DEFAULT_EVENTS, metavar="N")
    child.add_argument("--log-bytes", type=int, default=bundle.DEFAULT_LOG_BYTES, metavar="N")
    child.add_argument("--archive", action="store_true", help="also write a .tar.gz of it")
    actions = child.add_subparsers(metavar="ACTION")
    hold = add(actions, "hold", _cmd_hold, "Keep logs and bundles from being pruned")
    hold.add_argument("state", choices=("on", "off", "status"))
    child = add(commands, "metrics", _cmd_metrics, "Show counts and timers with their denominators")
    child.add_argument("--json", action="store_true")
    child = add(commands, "trace", _cmd_trace, "Follow one task by task, action or approval id")
    child.add_argument("id")
    child.add_argument("--json", action="store_true")
