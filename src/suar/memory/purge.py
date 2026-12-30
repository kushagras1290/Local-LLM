"""Real deletion (B27, RB13): rows, the search index, journal copies, and older snapshots.

Everything here works on a plain connection, so the same code erases from the live database and
from a backup. Deletions the owner asked for are also written to a ledger outside the data
directory: restoring an older snapshot replaces the database, and the ledger is how SUAR knows
that records in it were deleted and removes them again.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from suar.adapt import erasure
from suar.canonical import sha256_text
from suar.errors import StorageError
from suar.memory.records import TOOL_FORGET, TOOL_REMEMBER, TOOL_SEARCH, proposal_id
from suar.paths import AppPaths, write_private
from suar.storage import backup
from suar.storage.artifacts import fsync_directory, hash_file
from suar.storage.db import connect, integrity_problems

LEDGER_NAME: Final = "memory-purges.jsonl"
LEDGER_VERSION: Final = 1
MARK: Final = erasure.MEMORY_MARK
REPLACED_GLOB: Final = "data.replaced-*"
MAX_SNAPSHOTS_CHECKED: Final = 50
SCRUBBED_KEY: Final = "memory_scrubbed_utc"
_CHUNK: Final = 500


@dataclass(frozen=True, slots=True)
class Purge:
    """One deletion the owner asked for: named records, or everything up to a moment."""

    at_utc: str
    reason: str
    ids: tuple[str, ...] = ()
    # Set for a purge of everything: records created up to ``before_utc`` in ``scope_id``,
    # or in every scope when that is None.
    before_utc: str | None = None
    scope_id: str | None = None

    def encode(self) -> str:
        body: dict[str, object] = {"v": LEDGER_VERSION, "at": self.at_utc, "reason": self.reason}
        if self.before_utc is None:
            body["ids"] = list(self.ids)
        else:
            body |= {"before": self.before_utc, "scope": self.scope_id}
        return json.dumps(body, separators=(",", ":"))


def _decode(line: str) -> Purge | None:
    try:
        body = json.loads(line)
        if body["v"] != LEDGER_VERSION:
            return None
        at, reason = str(body["at"]), str(body["reason"])
        if "before" in body:
            scope = body["scope"]
            return Purge(at, reason, before_utc=str(body["before"]), scope_id=scope and str(scope))
        return Purge(at, reason, ids=tuple(str(item) for item in body["ids"]))
    except ValueError, KeyError, TypeError:
        return None


class Ledger:
    """Append-only list of deletions. It holds ids and times, never content."""

    def __init__(self, paths: AppPaths) -> None:
        self.path = paths.root / LEDGER_NAME

    def append(self, purge: Purge) -> None:
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
        try:
            descriptor = os.open(self.path, flags, 0o600)
            try:
                os.write(descriptor, f"{purge.encode()}\n".encode())
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        except OSError as error:
            raise StorageError(f"cannot write the memory deletion ledger {self.path}") from error

    def read(self) -> tuple[list[Purge], int]:
        """Entries, and how many lines could not be read (a torn final write, or tampering)."""
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return [], 0
        except (OSError, UnicodeDecodeError) as error:
            raise StorageError(f"cannot read the memory deletion ledger {self.path}") from error
        entries = [_decode(line) for line in text.splitlines() if line.strip()]
        return [entry for entry in entries if entry is not None], entries.count(None)


def has_table(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute("SELECT 1 FROM sqlite_schema WHERE name=?", (name,)).fetchone()
    return row is not None


def _chunks(ids: Iterable[str]) -> Iterator[list[str]]:
    items = list(ids)
    for start in range(0, len(items), _CHUNK):
        yield items[start : start + _CHUNK]


def _marks(count: int) -> str:
    return ",".join("?" * count)


def matching(connection: sqlite3.Connection, purges: Iterable[Purge]) -> set[str]:
    """Ids of records that a ledger entry says were deleted but that are present here."""
    found: set[str] = set()
    if not has_table(connection, "memories"):
        return found
    for purge in purges:
        if purge.before_utc is not None:
            rows = connection.execute(
                "SELECT id FROM memories WHERE created_utc<=? AND (? IS NULL OR scope_id=?)",
                (purge.before_utc, purge.scope_id, purge.scope_id),
            ).fetchall()
            found.update(str(row[0]) for row in rows)
            continue
        for chunk in _chunks(purge.ids):
            rows = connection.execute(
                f"SELECT id FROM memories WHERE id IN ({_marks(len(chunk))})",  # noqa: S608
                chunk,
            ).fetchall()
            found.update(str(row[0]) for row in rows)
    return found


def with_earlier_revisions(connection: sqlite3.Connection, ids: Iterable[str]) -> set[str]:
    """A record and everything it replaced: deleting the latest wording deletes the old ones."""
    found: set[str] = set()
    for memory_id in ids:
        rows = connection.execute(
            "WITH RECURSIVE chain(id) AS (SELECT ? UNION SELECT m.supersedes FROM memories m"
            " JOIN chain c ON m.id=c.id WHERE m.supersedes IS NOT NULL)"
            " SELECT c.id FROM chain c JOIN memories m ON m.id=c.id",
            (memory_id,),
        ).fetchall()
        found.update(str(row[0]) for row in rows)
    return found


def delete_rows(connection: sqlite3.Connection, ids: Iterable[str]) -> int:
    """Remove records. The 005 trigger removes their search-index rows in the same transaction."""
    removed = 0
    for chunk in _chunks(ids):
        removed += connection.execute(
            f"DELETE FROM memories WHERE id IN ({_marks(len(chunk))})",  # noqa: S608
            chunk,
        ).rowcount
    return removed


def _blank_action(
    tool: str,
    action_id: str,
    args: dict[str, object],
    receipt: dict[str, object],
    ids: set[str] | None,
) -> bool:
    """Blank what one memory action copied. ``ids`` None means every record."""
    observation = receipt.get("observation")
    observation = observation if isinstance(observation, dict) else {}
    changed = False
    if tool == TOOL_REMEMBER:
        written = {proposal_id(action_id), str(observation.get("memory_id", ""))}
        if (ids is None or written & ids) and args.get("content") not in (None, MARK):
            args["content"] = MARK
            changed = True
    elif tool == TOOL_SEARCH:
        results = observation.get("results")
        for item in results if isinstance(results, list) else []:
            if not isinstance(item, dict) or item.get("text") == MARK:
                continue
            if ids is None or item.get("id") in ids:
                item["text"] = MARK
                changed = True
    return changed


def _blank_preview(
    tool: str, action_id: str, preview: dict[str, object], ids: set[str] | None
) -> bool:
    if tool == TOOL_REMEMBER:
        targets, key = {proposal_id(action_id)}, "content"
    else:
        targets, key = {str(preview.get("memory_id", ""))}, "excerpt"
    if (ids is not None and not targets & ids) or preview.get(key) in (None, MARK):
        return False
    preview[key] = MARK
    return True


def _referenced(
    tool: str, action_id: str, args: dict[str, object], observation: dict[str, object]
) -> set[str]:
    """Ids of the records one memory action showed, proposed or forgot."""
    named = {str(observation.get("memory_id", "")), str(args.get("memory_id", ""))}
    if tool == TOOL_REMEMBER:
        named.add(proposal_id(action_id))
    results = observation.get("results")
    if tool == TOOL_SEARCH and isinstance(results, list):
        named.update(str(item.get("id", "")) for item in results if isinstance(item, dict))
    return named - {""}


def exposed(
    connection: sqlite3.Connection,
    ids: set[str] | None,
    scope_id: str | None = None,
    before_utc: str | None = None,
) -> tuple[set[str], set[str]]:
    """Tasks that saw these records, and text proposed for them. Read before anything is blanked.

    ``ids`` None means every record, narrowed by ``scope_id`` and ``before_utc``.
    """
    tasks: set[str] = set()
    proposed: set[str] = set()
    if not all(has_table(connection, name) for name in ("actions", "action_details")):
        return tasks, proposed
    rows = connection.execute(
        "SELECT a.id,a.tool_name,a.args_redacted_json,a.receipt_json,d.task_id"
        " FROM actions a JOIN action_details d ON d.action_id=a.id"
        " WHERE a.tool_name IN (?,?,?) AND (? IS NULL OR a.scope_id=?)"
        " AND (? IS NULL OR coalesce(a.completed_utc,a.intent_utc,'')<=?)",
        (TOOL_SEARCH, TOOL_REMEMBER, TOOL_FORGET, scope_id, scope_id, before_utc, before_utc),
    ).fetchall()
    for row in rows:
        args = json.loads(row["args_redacted_json"])
        receipt = json.loads(row["receipt_json"] or "{}")
        observation = receipt.get("observation")
        observation = observation if isinstance(observation, dict) else {}
        named = _referenced(str(row["tool_name"]), str(row["id"]), args, observation)
        if ids is not None and not named & ids:
            continue
        tasks.add(str(row["task_id"]))
        content = args.get("content")
        if isinstance(content, str) and content != MARK:
            proposed.add(content)
    return tasks, proposed


def contents(connection: sqlite3.Connection, ids: Iterable[str]) -> set[str]:
    found: set[str] = set()
    for chunk in _chunks(ids):
        rows = connection.execute(
            f"SELECT content FROM memories WHERE id IN ({_marks(len(chunk))})",  # noqa: S608
            chunk,
        ).fetchall()
        found.update(str(row[0]) for row in rows)
    return found


def scrub_journal(
    connection: sqlite3.Connection,
    ids: set[str] | None,
    scope_id: str | None = None,
    before_utc: str | None = None,
) -> int:
    """Blank memory text that the memory tools left in actions, approval previews and reports.

    ``ids`` None blanks every copy, in ``scope_id`` and up to ``before_utc`` when given. A
    proposal that has not run yet is left alone: its text is not a memory, and it must still
    match what was approved.
    """
    if not all(has_table(connection, name) for name in ("actions", "action_details")):
        return 0
    rows = connection.execute(
        "SELECT a.id,a.tool_name,a.state,a.args_redacted_json,a.receipt_json,d.task_id"
        " FROM actions a JOIN action_details d ON d.action_id=a.id"
        " WHERE a.tool_name IN (?,?,?) AND (? IS NULL OR a.scope_id=?)"
        " AND (? IS NULL OR coalesce(a.completed_utc,a.intent_utc,'')<=?)",
        (TOOL_SEARCH, TOOL_REMEMBER, TOOL_FORGET, scope_id, scope_id, before_utc, before_utc),
    ).fetchall()
    changed: dict[str, tuple[str, dict[str, object], dict[str, object]]] = {}
    tools = {str(row["id"]): str(row["tool_name"]) for row in rows}
    pending = {str(row["id"]) for row in rows if row["state"] == "PROPOSED"}
    for row in rows:
        if row["id"] in pending:
            continue
        action_id, args = str(row["id"]), json.loads(row["args_redacted_json"])
        receipt = json.loads(row["receipt_json"] or "{}")
        if not _blank_action(tools[action_id], action_id, args, receipt, ids):
            continue
        connection.execute(
            "UPDATE actions SET args_redacted_json=?,receipt_json=? WHERE id=?",
            (
                json.dumps(args, ensure_ascii=False, sort_keys=True),
                json.dumps(receipt, ensure_ascii=False) if row["receipt_json"] else None,
                action_id,
            ),
        )
        changed[action_id] = (str(row["task_id"]), args, receipt)
    # The preview of a pending proposal is what the owner is about to approve: keep it true.
    shown = {
        action: tool
        for action, tool in tools.items()
        if not (tool == TOOL_REMEMBER and action in pending)
    }
    count = len(changed) + _scrub_previews(connection, shown, ids)
    _scrub_reports(connection, changed)
    return count


def _scrub_previews(
    connection: sqlite3.Connection, tools: dict[str, str], ids: set[str] | None
) -> int:
    if not has_table(connection, "approval_details"):
        return 0
    count = 0
    for chunk in _chunks(tools):
        rows = connection.execute(
            "SELECT approval_id,action_id,preview_json FROM approval_details"  # noqa: S608
            f" WHERE action_id IN ({_marks(len(chunk))})",
            chunk,
        ).fetchall()
        for row in rows:
            preview, action_id = json.loads(row["preview_json"]), str(row["action_id"])
            if _blank_preview(tools[action_id], action_id, preview, ids):
                connection.execute(
                    "UPDATE approval_details SET preview_json=? WHERE approval_id=?",
                    (json.dumps(preview, ensure_ascii=False), row["approval_id"]),
                )
                count += 1
    return count


def _scrub_reports(
    connection: sqlite3.Connection,
    changed: dict[str, tuple[str, dict[str, object], dict[str, object]]],
) -> None:
    """A finished task's report repeats each action's arguments and result."""
    if not changed or not has_table(connection, "reports"):
        return
    for task_id in {task for task, _, _ in changed.values()}:
        row = connection.execute(
            "SELECT report_json FROM reports WHERE task_id=?", (task_id,)
        ).fetchone()
        if row is None:
            continue
        report = json.loads(row["report_json"])
        for entry in report.get("actions", []):
            if entry.get("id") in changed:
                _, args, receipt = changed[entry["id"]]
                entry["args"], entry["result"] = args, receipt.get("observation") or {}
        encoded = json.dumps(report, ensure_ascii=False)
        connection.execute(
            "UPDATE reports SET report_json=?,report_sha256=? WHERE task_id=?",
            (encoded, sha256_text(encoded), task_id),
        )


def apply(connection: sqlite3.Connection, purges: Iterable[Purge]) -> dict[str, int]:
    """Remove from this database everything the given deletions cover. Inside a transaction."""
    entries = list(purges)
    ids = with_earlier_revisions(connection, matching(connection, entries))
    # What the training data must lose, gathered while the records and copies are still there.
    texts = contents(connection, ids)
    tasks: set[str] = set()
    if ids:
        tasks, _ = exposed(connection, ids)
    for entry in entries:
        if entry.before_utc is not None:
            seen, proposed = exposed(connection, None, entry.scope_id, entry.before_utc)
            tasks |= seen
            texts |= proposed
    blanked = scrub_journal(connection, ids) if ids else 0
    for entry in entries:
        if entry.before_utc is not None:
            # A purge of everything also covers text that was proposed and never stored.
            blanked += scrub_journal(connection, None, entry.scope_id, entry.before_utc)
    examples = erasure.remove_examples(connection, texts=texts, task_ids=tasks)
    return {
        "deleted": delete_rows(connection, ids),
        "journal_copies_blanked": blanked,
        "training_examples_removed": examples,
    }


def optimize_index(connection: sqlite3.Connection) -> None:
    """Merge the index into one segment. Until then, deleted words stay in older segments."""
    if has_table(connection, "memory_fts"):
        connection.execute("INSERT INTO memory_fts(memory_fts) VALUES('optimize')")


# -- older snapshots -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Snapshot:
    name: str
    database: Path
    # A backup has a manifest that records the database digest. A data directory set aside by a
    # restore has none.
    manifest: Path | None


def snapshots(paths: AppPaths) -> list[Snapshot]:
    """Every older copy of the database SUAR itself made, newest first."""
    found: list[Snapshot] = []
    if paths.backups.is_dir():
        for folder in paths.backups.iterdir():
            database = folder / "suar.db"
            if not folder.name.startswith(".") and database.is_file():
                found.append(Snapshot(f"backups/{folder.name}", database, folder / backup.MANIFEST))
    for folder in paths.root.glob(REPLACED_GLOB):
        if (folder / "suar.db").is_file():
            found.append(Snapshot(folder.name, folder / "suar.db", None))
    return sorted(found, key=lambda item: item.database.stat().st_mtime, reverse=True)


def held(snapshot: Snapshot, purges: list[Purge]) -> int | None:
    """How many deleted records this snapshot still holds. None when it cannot be read."""
    try:
        with closing(connect(snapshot.database, read_only=True)) as connection:
            return len(matching(connection, purges))
    except sqlite3.Error, StorageError:
        return None


def survey(paths: AppPaths, purges: list[Purge]) -> dict[str, object]:
    """Which older copies still hold records the owner deleted. Counts only."""
    holding: list[dict[str, object]] = []
    unreadable: list[str] = []
    every = snapshots(paths)
    for snapshot in every[:MAX_SNAPSHOTS_CHECKED] if purges else []:
        count = held(snapshot, purges)
        if count is None:
            unreadable.append(snapshot.name)
        elif count:
            holding.append({"snapshot": snapshot.name, "deleted_records_still_held": count})
    return {
        "holding": holding,
        "unreadable": unreadable,
        "unchecked": max(0, len(every) - MAX_SNAPSHOTS_CHECKED),
        "snapshots": len(every),
    }


def scrub_snapshot(snapshot: Snapshot, purges: list[Purge], now_utc: str) -> int:
    """Remove deleted records from one older copy, then make its manifest match again.

    The work happens on a private copy that replaces the original only after it passes SQLite's
    integrity checks. VACUUM rebuilds the file, so freed pages do not keep the text.
    """
    source = snapshot.database
    working = source.with_name(f".{source.name}.scrub")
    working.unlink(missing_ok=True)
    try:
        with (
            closing(connect(source, read_only=True)) as origin,
            closing(sqlite3.connect(working, isolation_level=None)) as target,
        ):
            origin.backup(target)
            target.execute("PRAGMA journal_mode = DELETE")
            # Without this a later revision would keep pointing at a row that is gone.
            target.execute("PRAGMA foreign_keys = ON")
            target.row_factory = sqlite3.Row
            target.execute("BEGIN IMMEDIATE")
            counts = apply(target, purges)
            target.execute("COMMIT")
            if not any(counts.values()):
                return 0
            optimize_index(target)
            target.execute("VACUUM")
            if problems := integrity_problems(target):
                raise StorageError(f"scrubbed copy failed integrity checks: {problems[0]}")
        working.chmod(0o600)
        digest = hash_file(working)
        os.replace(working, source)
        for suffix in ("-wal", "-shm"):
            source.with_name(source.name + suffix).unlink(missing_ok=True)
        if snapshot.manifest is not None:
            manifest = json.loads(snapshot.manifest.read_text(encoding="utf-8"))
            manifest |= {"database_sha256": digest, SCRUBBED_KEY: now_utc}
            write_private(snapshot.manifest, json.dumps(manifest, indent=2).encode())
        fsync_directory(source.parent)
        return counts["deleted"]
    except sqlite3.Error as error:
        raise StorageError(f"cannot scrub {snapshot.name}: {error}") from error
    except (OSError, ValueError) as error:
        raise StorageError(f"cannot scrub {snapshot.name}") from error
    finally:
        working.unlink(missing_ok=True)
