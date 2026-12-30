"""Privacy plug: export what SUAR holds, purge by task, scope, age or everything (RB13).

Purge is an owner command. It is an IPC method and a CLI command, never a tool: the model has
no way to ask for it, and ``suar`` itself is a forbidden program for every task.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, ValidationError

from suar.clock import system_clock
from suar.errors import (
    Busy,
    Conflict,
    InvalidRequest,
    NotFound,
    ServiceUnavailable,
    StorageError,
    SuarError,
)
from suar.features import Add, Feature, Nested, Services
from suar.paths import AppPaths
from suar.privacy import copies
from suar.privacy import export as exporting
from suar.privacy import purge as purging
from suar.privacy.purge import Selector
from suar.supervisor.ipc import Method, Params

Result = dict[str, Any]
UNKNOWN_METHOD = "unknown method"
EVERYTHING_PHRASE = "erase everything"


class PlanParams(Params):
    selector: Selector


class PurgeParams(PlanParams):
    # The digest returned by privacy.plan: proof the caller saw what will be removed.
    token: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


def build(services: Services) -> Feature:
    database, paths = services.database, services.paths

    async def plan(params: object) -> Result:
        assert isinstance(params, PlanParams)  # noqa: S101 - guaranteed by Method
        return purging.plan(database.connection, paths, params.selector, database.clock())

    async def purge(params: object) -> Result:
        assert isinstance(params, PurgeParams)  # noqa: S101 - guaranteed by Method
        return purging.purge(
            database.connection,
            paths,
            params.selector,
            params.token,
            database.clock(),
            offline=False,
        )

    return Feature(
        name="privacy",
        methods={
            "privacy.plan": Method(PlanParams, plan),
            "privacy.purge": Method(PurgeParams, purge),
        },
    )


# -- command line ----------------------------------------------------------------------------


def _say(text: object) -> None:
    from suar.cli import printable

    sys.stdout.write(printable(text) + "\n")


def _size(count: object) -> str:
    size = float(str(count))
    for unit in ("bytes", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "bytes" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _cmd_holdings(options: Any, paths: AppPaths) -> int:
    found = exporting.inventory(paths)
    if options.json:
        _say(json.dumps(found, indent=2, ensure_ascii=False))
        return 0
    _say("Records (rows, removed with):")
    for table in found["tables"]:
        if table["rows"]:
            _say(f"  {table['table']:<22}{table['rows']:>8}  {table['kind']:<7} {table['what']}")
    _say("Folders:")
    for folder in found["folders"]:
        _say(
            f"  {folder['folder']:<12}{folder['files']:>7} files"
            f" {_size(folder['bytes']):>10}  {folder['what']}"
        )
        _say(f"      on purge: {folder['on_purge']}")
    for copy in found["older_copies"]:
        _say(f"  older copy: {copy['kind']} {copy['name']} ({_size(copy['bytes'])})")
    if found["undeclared_tables"]:
        _say(
            f"Not described by any feature (exported, kept by purges): {found['undeclared_tables']}"
        )
    return 0


def _cmd_export(options: Any, paths: AppPaths) -> int:
    done = exporting.export(
        paths, Path(options.directory), system_clock(), logs=not options.no_logs
    )
    problems = exporting.verify(Path(done["path"]))
    if problems:
        raise StorageError(f"the export does not match its manifest: {problems[0]}")
    rows = sum(done["tables"].values())
    _say(f"Exported to {done['path']}")
    _say(f"{rows} records in {len(done['tables'])} tables, {len(done['files'])} files, verified.")
    if done.get("damaged_or_missing_artifacts"):
        _say(f"{len(done['damaged_or_missing_artifacts'])} stored file(s) were missing or damaged.")
    _say(
        "Secrets were filtered out; the folder is readable only by you. Nothing was sent anywhere."
    )
    return 0


def _selector(options: Any) -> Selector:
    try:
        return Selector(
            tasks=list(options.task),
            scope=options.scope,
            older_than_days=options.older_than,
            copies=options.copies,
        )
    except ValidationError as error:
        first = error.errors(include_input=False, include_url=False)[0]
        raise InvalidRequest(
            "choose what to purge: --task ID (repeatable), --scope ID, --older-than DAYS or"
            f" --everything ({first['msg']})"
        ) from error


def _show_plan(shown: Result) -> None:
    _say(
        f"Tasks: {shown['tasks']}"
        + (f"  (finished before {shown['cutoff_utc']})" if shown["cutoff_utc"] else "")
    )
    for task_id in shown["task_ids"]:
        _say(f"  {task_id}")
    if shown["tasks"] > len(shown["task_ids"]):
        _say(f"  ... and {shown['tasks'] - len(shown['task_ids'])} more")
    if shown["scopes"]:
        _say(f"Scopes, with their memories and schedules: {', '.join(shown['scopes'])}")
    _say("Records removed:")
    for table, count in shown["rows"].items():
        _say(f"  {table:<22}{count:>8}")
    for table, count in shown["detached"].items():
        _say(f"  {table:<22}{count:>8}  kept, task link cleared")
    files = shown["artifact_files"]
    _say(f"Stored files removed: {files['count']} ({_size(files['bytes'])})")
    for table, count in shown["retained_shared"].items():
        _say(f"Kept because another task still uses them: {count} {table}")
    wanted = shown["selector"]["copies"]
    for copy in shown["older_copies"]:
        if copies.holds_something(copy):
            what = (
                f"{copy['tasks_held']} of these tasks"
                if copy["readable"]
                else "unreadable, assumed to"
            )
            fate = "WILL BE DELETED WHOLE" if wanted else "stays (delete it with --copies)"
            _say(f"Older copy {copy['kind']} {copy['name']} still holds {what}: {fate}")
    lines = shown["log_lines"]
    if lines.get("lines"):
        _say(
            f"Logs: {lines['lines']} line(s) in {lines['files']} file(s) name these tasks. They are"
            " removed if the supervisor is stopped during the purge; otherwise they stay until"
            " the logs expire."
        )


def _show_done(done: Result) -> None:
    _say(
        f"Purged {done['tasks']} task(s), {sum(done['rows'].values())} records,"
        f" {done['artifact_files_removed']} stored file(s)."
    )
    for name in done["copies_removed"]:
        _say(f"Deleted older copy {name}")
    for copy in done["copies_still_holding"]:
        _say(
            f"STILL HOLDS purged records: {copy['kind']} {copy['name']}"
            f" ({copy['tasks_held']} task(s))"
        )
    if done["log_lines_removed"]:
        _say(f"Removed {done['log_lines_removed']} log line(s).")
    if done["log_lines_remaining"].get("lines"):
        _say(
            f"{done['log_lines_remaining']['lines']} log line(s) still name these tasks"
            " until the logs expire."
        )
    for problem in done["problems"]:
        _say(f"Problem: {problem}")
    _say("Restoring an older backup would bring purged records back.")


def _confirmed(options: Any, phrase: str) -> bool:
    if options.yes:
        return True
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise InvalidRequest("this deletes data: run it in a terminal to confirm, or pass --yes")
    return input(f'This cannot be undone. Type "{phrase}" to go on: ').strip() == phrase


def _phrase(shown: Result) -> str:
    if shown["scopes"]:
        return f"purge scope {shown['scopes'][0]}"
    return f"purge {shown['tasks']} tasks"


@contextmanager
def _offline(paths: AppPaths) -> Iterator[sqlite3.Connection]:
    from suar.storage.db import connect
    from suar.supervisor.main import supervisor_lock

    if not paths.database.exists():
        raise NotFound("there is no task database yet")
    paths.run.mkdir(mode=0o700, parents=True, exist_ok=True)
    with supervisor_lock(paths):
        try:
            with closing(connect(paths.database)) as connection:
                yield connection
        except sqlite3.Error as error:
            raise StorageError(f"the database cannot be changed: {type(error).__name__}") from error


def _finish(options: Any, shown: Result, run: Any) -> int:
    """Show the plan, ask, and run. ``run`` performs the purge for a confirmed token."""
    if options.json and options.dry_run:
        _say(json.dumps(shown, indent=2, ensure_ascii=False))
        return 0
    if not options.json:
        _show_plan(shown)
    if options.dry_run:
        _say("Dry run: nothing was removed.")
        return 0
    nothing = not shown["tasks"] and not shown["scopes"] and not shown["rows"]
    if nothing:
        _say("Nothing matches; nothing was removed.")
        return 0
    if not _confirmed(options, _phrase(shown)):
        _say("Not confirmed; nothing was removed.")
        return 1
    done = run(shown["token"])
    if options.json:
        _say(json.dumps(done, indent=2, ensure_ascii=False))
    else:
        _show_done(done)
    return 1 if done["problems"] else 0


def _purge_everything(options: Any, paths: AppPaths) -> int:
    from suar.storage.db import connect
    from suar.supervisor.main import supervisor_lock

    paths.run.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with supervisor_lock(paths):
            if paths.database.exists():
                try:
                    with closing(connect(paths.database, read_only=True)) as connection:
                        since = purging.held_back(connection)
                except sqlite3.Error:
                    # A database that cannot be read cannot hold an erasure back.
                    since = None
                if since is not None:
                    raise Conflict(
                        f"an incident hold has been on since {since}; lift it first"
                        " ('suar diagnose hold off')",
                        reason="INCIDENT_HOLD",
                    )
            shown = purging.everything_plan(paths)
            if options.json and options.dry_run:
                _say(json.dumps(shown, indent=2, ensure_ascii=False))
                return 0
            _say("Everything SUAR stores will be deleted:")
            for name, entry in shown["folders"].items():
                _say(f"  {name:<16}{entry['files']:>7} files {_size(entry['bytes']):>10}")
            _say(
                f"Kept: {', '.join(shown['kept'])} (settings and the run folder hold no task data)."
            )
            if options.dry_run:
                _say("Dry run: nothing was removed.")
                return 0
            if not _confirmed(options, EVERYTHING_PHRASE):
                _say("Not confirmed; nothing was removed.")
                return 1
            done = purging.erase_everything(paths, shown["token"])
    except Busy as error:
        raise Conflict(
            "stop SUAR first (suar system stop); everything cannot be erased while it runs"
        ) from error
    if options.json:
        _say(json.dumps(done, indent=2, ensure_ascii=False))
    else:
        _say("Erased." if not done["left_behind"] else f"Left behind: {done['left_behind']}")
    return 1 if done["left_behind"] else 0


def _cmd_purge(options: Any, paths: AppPaths) -> int:
    from suar.client import Client

    if options.everything:
        if options.task or options.scope or options.older_than is not None:
            raise InvalidRequest("--everything stands alone")
        return _purge_everything(options, paths)
    selector = _selector(options)
    wire = selector.model_dump(mode="json")
    try:
        with Client(paths) as client:
            shown = client.call("privacy.plan", selector=wire)
            return _finish(
                options,
                shown,
                lambda token: client.call("privacy.purge", selector=wire, token=token),
            )
    except ServiceUnavailable:
        # No supervisor: take its lock and work on the files directly.
        with _offline(paths) as connection:
            shown = purging.plan(connection, paths, selector, system_clock())
            return _finish(
                options,
                shown,
                lambda token: purging.purge(
                    connection, paths, selector, token, system_clock(), offline=True
                ),
            )
    except SuarError as error:
        if error.message != UNKNOWN_METHOD:
            raise
        raise Conflict("the supervisor is in diagnostic mode; stop it, then try again") from error


def cli(commands: Any, add: Add, nested: Nested) -> None:
    group = nested("privacy", "See, export and purge what SUAR holds")
    child = add(
        group, "holdings", _cmd_holdings, "List what SUAR stores and how each part is removed"
    )
    child.add_argument("--json", action="store_true")
    child = add(
        group, "export", _cmd_export, "Copy everything SUAR holds into a new private folder"
    )
    child.add_argument("directory", help="a new or empty folder outside SUAR's own")
    child.add_argument("--no-logs", action="store_true", help="leave the logs out")
    child = add(group, "purge", _cmd_purge, "Delete finished tasks and what was stored for them")
    child.add_argument("--task", action="append", default=[], metavar="ID")
    child.add_argument("--scope", metavar="ID", help="all tasks, memories and schedules of a scope")
    child.add_argument("--older-than", type=int, metavar="DAYS", help="tasks finished before then")
    child.add_argument(
        "--everything", action="store_true", help="all stored data; SUAR must be stopped"
    )
    child.add_argument(
        "--copies",
        action="store_true",
        help="also delete backups, set-aside data and bundles that hold these records",
    )
    child.add_argument("--dry-run", action="store_true", help="show what would go; remove nothing")
    child.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    child.add_argument("--json", action="store_true")
