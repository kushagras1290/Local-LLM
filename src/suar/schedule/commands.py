"""``suar schedule ...`` and ``suar remind``. Thin clients of the supervisor, like every command."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from suar.cli import printable, show
from suar.client import Client
from suar.clock import system_clock
from suar.features import Add, Nested
from suar.paths import AppPaths
from suar.schedule import rules
from suar.schedule.rules import RuleError

Options = argparse.Namespace
MISFIRE = {"run-late": "COALESCE", "skip": "SKIP"}


def _line(text: str) -> None:
    sys.stdout.write(f"{text}\n")


def _rule(options: Options, zone_name: str) -> dict[str, object]:
    """The one timing option given, as a rule. Relative times count from this moment."""
    where = rules.zone(zone_name)
    if options.at:
        return {"kind": "once", "at": rules.parse_when(options.at, system_clock(), where)}
    if options.after:
        return {
            "kind": "once",
            "at": rules.parse_when(f"in {options.after}", system_clock(), where),
        }
    if getattr(options, "every", None):
        return {"kind": "interval", "seconds": rules.parse_duration(options.every)}
    if getattr(options, "daily", None):
        days = [day.strip().lower() for day in (options.days or "").split(",") if day.strip()]
        if days:
            return {"kind": "weekly", "time": options.daily, "days": days}
        return {"kind": "daily", "time": options.daily}
    return {"kind": "cron", "expr": options.cron}


def _created(view: dict[str, Any]) -> int:
    again = "" if view.get("created", True) else " (it already existed)"
    _line(f"Schedule {view['schedule_id']}{again}: {printable(view['when'])}, {view['timezone']}")
    _line(f"Next run: {view['next_local'] or 'none'}")
    return 0


def cmd_add(options: Options, paths: AppPaths) -> int:
    zone_name = options.tz or rules.local_zone_name()
    if options.watch_files and options.watch_page:
        raise RuleError("watch files or a page, not both")
    if (options.watch_files or options.watch_page) and not options.every:
        raise RuleError("a watch needs --every, the interval between checks")
    if options.days and not options.daily:
        raise RuleError("--days goes with --daily")
    kind = (
        "FILE_WATCH"
        if options.watch_files
        else "PAGE_WATCH"
        if options.watch_page
        else "REMINDER"
        if options.reminder
        else "TASK"
    )
    request: dict[str, object] = {
        "objective": options.objective,
        "rule": _rule(options, zone_name),
        "kind": kind,
        "mode": options.mode,
        "timezone": zone_name,
        "misfire": MISFIRE[options.misfire],
        "overlap": "ALLOW" if options.allow_overlap else "SKIP",
    }
    optional = {
        "scope_id": options.scope,
        "name": options.name,
        "watch": options.watch_files or options.watch_page,
        "key": options.key,
        "grace_seconds": rules.parse_duration(options.grace) if options.grace else None,
    }
    request |= {key: value for key, value in optional.items() if value is not None}
    with Client(paths) as client:
        return _created(client.call("schedule.create", **request))


def cmd_remind(options: Options, paths: AppPaths) -> int:
    zone_name = options.tz or rules.local_zone_name()
    request: dict[str, object] = {
        "objective": options.text,
        "rule": _rule(options, zone_name),
        "kind": "REMINDER",
        "timezone": zone_name,
    }
    if options.scope:
        request["scope_id"] = options.scope
    with Client(paths) as client:
        return _created(client.call("schedule.create", **request))


def _last(view: dict[str, Any]) -> str:
    run = view["last_run"]
    return "never ran" if run is None else f"{run['outcome']} {run['occurrence_local'] or ''}"


def cmd_list(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        found = client.call("schedule.list", include_deleted=options.all)["schedules"]
    if options.json:
        show(found)
        return 0
    for view in found:
        line = (
            f"{view['schedule_id']}  {view['status']:<8} next {view['next_local'] or '-':<25}"
            f"  last {_last(view):<34}  {view['name']}"
        )
        _line(" ".join(printable(line).splitlines()))
        if view["status"] in ("STOPPED", "DONE") and view["reason"]:
            _line(f"    {printable(view['reason'])}")
    if not found:
        _line("No schedules.")
    return 0


def cmd_show(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        show(client.call("schedule.get", schedule=options.schedule))
    return 0


def _change(method: str, done: str) -> Any:
    def command(options: Options, paths: AppPaths) -> int:
        with Client(paths) as client:
            view = client.call(method, schedule=options.schedule)
        reason = f": {printable(view['reason'])}" if view.get("reason") else ""
        _line(f"{done} {view['schedule_id']} is {view['status']}{reason}")
        if view.get("next_local"):
            _line(f"Next run: {view['next_local']}")
        return 0

    return command


def cmd_run(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        run = client.call("schedule.run_now", schedule=options.schedule)
    _line(f"Started task {run['task_id']}. Follow it with: suar status {run['task_id']}")
    return 0


def cmd_history(options: Options, paths: AppPaths) -> int:
    with Client(paths) as client:
        runs = client.call("schedule.history", schedule=options.schedule, limit=options.limit)
    if options.json:
        show(runs)
        return 0
    for run in runs["runs"]:
        extra = [str(run["reason"] or ""), str(run["task_id"] or "")]
        if run["missed_before"]:
            extra.append(f"and {run['missed_before']} earlier missed")
        if run["detail"]:
            extra.append(str(run["detail"]))
        line = f"{run['occurrence_local']}  {run['outcome']:<9} {run['origin']:<6} " + " ".join(
            part for part in extra if part
        )
        _line(" ".join(printable(line).splitlines()))
    if not runs["runs"]:
        _line("No runs yet.")
    return 0


def _timing(child: argparse.ArgumentParser, *, repeating: bool) -> None:
    when = child.add_mutually_exclusive_group(required=True)
    when.add_argument("--at", metavar="WHEN", help="2026-12-29 09:00, tomorrow 09:00 or 09:00")
    when.add_argument("--in", dest="after", metavar="DURATION", help="15m, 2h, 1d")
    if repeating:
        when.add_argument("--every", metavar="DURATION", help="fixed interval: 15m, 2h, 1d")
        when.add_argument("--daily", metavar="HH:MM", help="every day at this local time")
        when.add_argument("--cron", metavar="RULE", help="minute hour day month weekday")
        child.add_argument("--days", metavar="LIST", help="with --daily: mon,wed,fri")
    child.add_argument("--tz", metavar="ZONE", help="IANA zone; this Mac's zone by default")


def register(commands: Any, add: Add, nested: Nested) -> None:
    group = nested("schedule", "Run tasks at set times or when something changes")
    child = add(group, "add", cmd_add, "Create a schedule")
    child.add_argument("objective", help="what to do, or the reminder text with --reminder")
    _timing(child, repeating=True)
    child.add_argument("--scope", help="scope the task runs in")
    child.add_argument(
        "--mode", choices=("instant", "thinking", "deep_research"), default="instant"
    )
    child.add_argument("--name")
    child.add_argument("--reminder", action="store_true", help="deliver the text, run nothing")
    child.add_argument("--watch-files", metavar="PATH", help="run when files here change")
    child.add_argument("--watch-page", metavar="URL", help="report when this page changes")
    child.add_argument(
        "--misfire",
        choices=tuple(MISFIRE),
        default="run-late",
        help="after sleep: run once late within the grace period, or skip",
    )
    child.add_argument("--grace", metavar="DURATION", help="how late a missed run may still start")
    child.add_argument("--allow-overlap", action="store_true", help="start while the last runs")
    child.add_argument("--key", help="idempotency key for safe resubmission")
    child = add(group, "list", cmd_list, "List schedules with next run and last result")
    child.add_argument("--all", action="store_true", help="include deleted schedules")
    child.add_argument("--json", action="store_true")
    add(group, "show", cmd_show, "Show one schedule").add_argument("schedule")
    for name, handler, text in (
        ("pause", _change("schedule.pause", "Paused:"), "Stop running until resumed"),
        ("resume", _change("schedule.resume", "Resumed:"), "Run again, from now"),
        ("delete", _change("schedule.delete", "Deleted:"), "Never run again; history is kept"),
        ("run", cmd_run, "Run once now, as well as on schedule"),
    ):
        add(group, name, handler, text).add_argument("schedule")
    child = add(group, "history", cmd_history, "Show what happened at each occurrence")
    child.add_argument("schedule")
    child.add_argument("--limit", type=int, default=20)
    child.add_argument("--json", action="store_true")
    child = add(commands, "remind", cmd_remind, "Remind me once, at a time or after a delay")
    child.add_argument("text")
    _timing(child, repeating=False)
    child.add_argument("--scope", help="a scope that grants schedule.remind")
