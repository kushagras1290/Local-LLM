"""The diagnostics bundle (B42): one private directory the owner can inspect and hand over.

Built by the command line itself, so it works when the supervisor is down or the database is
damaged, which is when it is needed. It is written to disk and nowhere else.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tarfile
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from suar import __version__
from suar.clock import to_iso
from suar.config import Config
from suar.diagnostics import inspect
from suar.diagnostics.files import is_plain_directory, read_tail, write_new
from suar.diagnostics.retention import HOLD_KEY, RESOURCE_LOG
from suar.diagnostics.scrub import Scrubber, visible
from suar.errors import Conflict, InvalidRequest, StorageError, SuarError
from suar.logs import LOG_BACKUPS
from suar.paths import AppPaths
from suar.storage.backup import HOLD_KEY as RECOVERY_HOLD_KEY
from suar.storage.db import connect, load_migrations
from suar.supervisor.doctor import run_doctor

FORMAT = 1
DIRECTORY = "diagnostics"
EXTERNAL_PREFIX = "suar-diagnostics-"
MANIFEST = "manifest.json"
DEFAULT_TASKS = 50
DEFAULT_EVENTS = 2000
DEFAULT_LOG_BYTES = 2 * 1024 * 1024
MAX_LOG_BYTES = 64 * 1024 * 1024
MAX_ROWS = 100_000
RESOURCE_BYTES = 256 * 1024
JSON_LOG = "supervisor.jsonl"
PLAIN_LOGS = ("supervisor.out", "supervisor.err")
EXCLUDED = (
    "objective text, tool arguments, observations, approval previews, questions, answers, notes"
    " and report bodies: tasks appear only by id, state, hash, size and counts",
    "artifact bytes, fetched pages and evidence passages: file contents are never copied",
    "event payload fields outside the allow-list: dropped, and counted under redactions",
    "the control token, approval nonces and lease tokens",
    "log lines older than the newest bytes kept of each file (see logs in this manifest)",
)
TRANSMISSION = (
    "Written to this directory only. SUAR has no telemetry: nothing in this bundle was sent"
    " anywhere, and nothing will be unless the owner copies it."
)


@dataclass(frozen=True, slots=True)
class Options:
    output: Path | None = None
    tasks: int = DEFAULT_TASKS
    events: int = DEFAULT_EVENTS
    log_bytes: int = DEFAULT_LOG_BYTES
    archive: bool = False


@dataclass(frozen=True, slots=True)
class Live:
    """What a running supervisor answered, or why none did."""

    status: dict[str, object] | None = None
    doctor: dict[str, object] | None = None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Bundle:
    path: Path
    archive: Path | None
    manifest: dict[str, object]


def stamp(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")


def _encode(value: object) -> bytes:
    # ASCII output: no raw control or direction-changing characters reach a terminal or editor.
    return (json.dumps(value, indent=2, sort_keys=True, ensure_ascii=True) + "\n").encode()


def _lines(rows: list[object]) -> bytes:
    return "".join(
        json.dumps(row, sort_keys=True, ensure_ascii=True) + "\n" for row in rows
    ).encode()


def _destination(paths: AppPaths, output: Path | None, name: str) -> Path:
    if output is None:
        paths.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent = paths.root / DIRECTORY
        parent.mkdir(mode=0o700, exist_ok=True)
        if not is_plain_directory(parent):
            raise StorageError("the diagnostics directory is not a private directory of yours")
        parent.chmod(0o700)
        target = parent / name
    else:
        parent = output.expanduser().absolute()
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        except OSError as error:
            raise InvalidRequest(f"cannot use the output directory: {error.strerror}") from error
        target = parent / f"{EXTERNAL_PREFIX}{name}"
    try:
        # Exclusive: an existing name, even a dangling link, is never written through.
        target.mkdir(mode=0o700)
    except FileExistsError as error:
        raise Conflict("a bundle with this name already exists; try again") from error
    except OSError as error:
        raise InvalidRequest(f"cannot create the bundle: {error.strerror}") from error
    return target


class _Writer:
    """Collects files, their digests, and the reasons for anything that is missing."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.files: list[dict[str, object]] = []
        self.problems: list[str] = []

    def add(self, name: str, data: bytes) -> None:
        path = self.directory / name
        path.parent.mkdir(mode=0o700, exist_ok=True)
        write_new(path, data)
        self.files.append(
            {"name": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        )


def _guarded[T](
    writer: _Writer, scrub: Scrubber, label: str, read: Callable[[], T], fallback: T
) -> T:
    """One unreadable part must not cost the owner the rest of the bundle."""
    try:
        return read()
    except (sqlite3.Error, SuarError, OSError, ValueError) as error:
        writer.problems.append(scrub.clipped(f"{label}: {type(error).__name__}: {error}", 300))
        return fallback


def _database(
    paths: AppPaths, writer: _Writer, scrub: Scrubber, options: Options
) -> dict[str, object]:
    """Write the database-derived files. Returns the offline status facts."""
    facts: dict[str, object] = {"expected_schema_version": len(load_migrations())}
    if not paths.database.exists():
        writer.problems.append("database: not created yet")
        return facts
    try:
        connection = connect(paths.database, read_only=True)
    except (sqlite3.Error, SuarError) as error:
        writer.problems.append(scrub.clipped(f"database: cannot open: {type(error).__name__}", 300))
        return facts
    dropped = 0
    with closing(connection):
        facts["schema_version"] = _guarded(
            writer, scrub, "schema version", lambda: inspect.schema_version(connection), None
        )
        facts["tasks"] = _guarded(
            writer, scrub, "task counts", lambda: inspect.task_counts(connection), None
        )
        facts["holds"] = _guarded(writer, scrub, "holds", lambda: _holds(connection), None)
        tasks = _guarded(
            writer, scrub, "tasks", lambda: inspect.recent_tasks(connection, options.tasks), None
        )
        if tasks is not None:
            writer.add("tasks.json", _encode(scrub.value(tasks)))
        events = _guarded(
            writer,
            scrub,
            "events",
            lambda: inspect.recent_events(connection, options.events, scrub.text),
            None,
        )
        if events is not None:
            dropped = events[1]
            writer.add("events.jsonl", _lines(list(events[0])))
        measured = _guarded(writer, scrub, "metrics", lambda: inspect.metrics(connection), None)
        if measured is not None:
            writer.add("metrics.json", _encode(scrub.value(measured)))
    facts["payload_keys_dropped"] = dropped
    return facts


def _holds(connection: sqlite3.Connection) -> dict[str, object]:
    rows = connection.execute(
        "SELECT key,value FROM meta WHERE key IN (?,?)", (HOLD_KEY, RECOVERY_HOLD_KEY)
    ).fetchall()
    found = {str(row["key"]): str(row["value"]) for row in rows}
    return {"incident_hold": found.get(HOLD_KEY), "recovery_hold": found.get(RECOVERY_HOLD_KEY)}


def _json_log(data: bytes, scrub: Scrubber) -> bytes:
    rows: list[object] = []
    for raw in data.decode("utf-8", "replace").splitlines():
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            entry = None
        # A line that is not a JSON object is kept, as a scrubbed string.
        rows.append(
            scrub.value(entry) if isinstance(entry, dict) else {"unparsed": scrub.text(raw)}
        )
    return _lines(rows)


def _plain_log(data: bytes, scrub: Scrubber) -> bytes:
    text = data.decode("utf-8", "replace")
    return "".join(f"{visible(scrub.text(line))}\n" for line in text.splitlines()).encode()


def _logs(paths: AppPaths, writer: _Writer, scrub: Scrubber, limit: int) -> list[dict[str, object]]:
    names = [JSON_LOG, *(f"{JSON_LOG}.{number}" for number in range(1, LOG_BACKUPS + 1))]
    report: list[dict[str, object]] = []
    for name in (*names, *PLAIN_LOGS):
        path = paths.logs / name
        if not os.path.lexists(path):
            continue
        tail = read_tail(path, limit)
        if tail is None:
            report.append({"name": name, "included": False, "reason": "not a regular file"})
            continue
        data, size = tail
        render = _plain_log if name in PLAIN_LOGS else _json_log
        writer.add(f"logs/{name}", render(data, scrub))
        report.append(
            {"name": name, "included": True, "original_bytes": size, "bytes_read": len(data)}
        )
    return report


def _resources(paths: AppPaths, writer: _Writer, scrub: Scrubber) -> None:
    tail = read_tail(paths.logs / RESOURCE_LOG, RESOURCE_BYTES)
    if tail is None:
        writer.problems.append("resources: no samples recorded (the supervisor has not run)")
        return
    writer.add("resources.jsonl", _json_log(tail[0], scrub))


def _status(
    config: Config | None, live: Live, facts: dict[str, object], scrub: Scrubber
) -> dict[str, object]:
    return {
        "version": __version__,
        "supervisor": "running" if live.status is not None else "not running",
        "supervisor_error": scrub.clipped(live.error, 300) if live.error else None,
        "config_sha256": config.digest() if config is not None else None,
        "reported_by_supervisor": scrub.value(live.status) if live.status is not None else None,
        "read_from_database": {
            key: value for key, value in facts.items() if key != "payload_keys_dropped"
        },
    }


def _doctor(config: Config | None, paths: AppPaths, live: Live) -> dict[str, object]:
    if live.doctor is not None:
        return {"source": "supervisor", **live.doctor}
    return {"source": "local", **run_doctor(config or Config(schema_version=1), paths)}


def _archive(directory: Path) -> Path:
    """A gzip tar of the bundle. Owner and group names are blanked: they name the account."""

    def anonymous(member: tarfile.TarInfo) -> tarfile.TarInfo:
        member.uid = member.gid = 0
        member.uname = member.gname = ""
        return member

    target = directory.with_name(f"{directory.name}.tar.gz")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
    with (
        os.fdopen(os.open(target, flags, 0o600), "wb") as stream,
        tarfile.open(fileobj=stream, mode="w:gz") as archive,
    ):
        archive.add(directory, arcname=directory.name, filter=anonymous)
    return target


def create(
    config: Config | None,
    config_error: str | None,
    paths: AppPaths,
    live: Live,
    options: Options,
) -> Bundle:
    if not 1 <= options.tasks <= MAX_ROWS or not 1 <= options.events <= MAX_ROWS:
        raise InvalidRequest(f"--tasks and --events must be between 1 and {MAX_ROWS}")
    if not 1024 <= options.log_bytes <= MAX_LOG_BYTES:
        raise InvalidRequest(f"--log-bytes must be between 1024 and {MAX_LOG_BYTES}")
    created = datetime.now(UTC)
    scrub = Scrubber(paths)
    directory = _destination(paths, options.output, stamp(created))
    writer = _Writer(directory)
    facts = _database(paths, writer, scrub, options)
    writer.add("status.json", _encode(_status(config, live, facts, scrub)))
    doctor = _guarded(writer, scrub, "doctor", lambda: _doctor(config, paths, live), None)
    if doctor is not None:
        writer.add("doctor.json", _encode(scrub.value(doctor)))
    if config is not None:
        writer.add("config.json", _encode(scrub.value(config.model_dump(mode="json"))))
    else:
        reason = scrub.clipped(config_error or "configuration could not be read", 500)
        writer.add("config.json", _encode({"error": reason}))
    _resources(paths, writer, scrub)
    logs = _logs(paths, writer, scrub, options.log_bytes)
    manifest: dict[str, object] = {
        "format": FORMAT,
        "created_utc": to_iso(created),
        "version": __version__,
        "transmission": TRANSMISSION,
        "files": sorted(writer.files, key=lambda item: str(item["name"])),
        "logs": logs,
        "limits": {
            "tasks": options.tasks,
            "events": options.events,
            "log_bytes_per_file": options.log_bytes,
        },
        "excluded": list(EXCLUDED),
        "unavailable": writer.problems,
        "redactions": {
            "strings_with_secrets_removed": scrub.secrets,
            "strings_with_private_names_generalised": scrub.private,
            "payload_keys_dropped": facts.get("payload_keys_dropped", 0),
            "note": "pattern redaction cannot recognise every secret; read before sharing",
        },
    }
    write_new(directory / MANIFEST, _encode(manifest))
    archive = _archive(directory) if options.archive else None
    return Bundle(directory, archive, manifest)
