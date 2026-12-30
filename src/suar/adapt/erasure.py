"""Taking deleted text out of the training data.

An example is a rendered prompt and reply, so it can hold what the owner later deletes. The
features that delete (memory, media) call this inside their own transaction. It works on a plain
connection, so the same code erases from the live database and from a backup.

What this cannot reach: an adapter already trained on an example, a model's reply in an
evaluation report, and export directories.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Iterable, Iterator
from typing import Final

# Left where deleted text was. A task that carries one can no longer become an example: its
# final answer, or a later step, may still repeat what was removed.
MEMORY_MARK: Final = "[deleted from memory]"
MEDIA_MARK: Final = "[forgotten from media]"
ERASED_MARKS: Final = (MEMORY_MARK, MEDIA_MARK)
# A shorter text occurs by chance, so it is not searched for.
MIN_PROBE_CHARS: Final = 8
# Search results and passages are clipped: the opening of a long text is what to look for.
PROBE_CHARS: Final = 200


def carries_mark(text: str) -> bool:
    return any(mark in text for mark in ERASED_MARKS)


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _forms(text: str) -> set[str]:
    """``text`` as it is, and as it reads inside a tool result that was encoded as JSON."""
    probe = text[:PROBE_CHARS]
    return {probe, json.dumps(probe)[1:-1], json.dumps(probe, ensure_ascii=False)[1:-1]}


def remove_examples(
    connection: sqlite3.Connection,
    *,
    texts: Iterable[str] = (),
    task_ids: Collection[str] = (),
) -> int:
    """Delete the examples that hold deleted text. Inside the caller's transaction.

    Goes: every example built with tool results from a task in ``task_ids`` (a task that saw the
    text), and any example at all that contains one of ``texts``.
    """
    present = connection.execute(
        "SELECT 1 FROM sqlite_schema WHERE name='adapt_examples'"
    ).fetchone()
    if present is None:
        return 0
    probes = {form for text in texts if len(text) >= MIN_PROBE_CHARS for form in _forms(text)}
    doomed: list[tuple[str]] = []
    for row in connection.execute(
        "SELECT id,task_id,with_content,example_json FROM adapt_examples"
    ).fetchall():
        saw_it = bool(row[2]) and str(row[1]) in task_ids
        holds_it = bool(probes) and any(
            probe in string for string in _strings(json.loads(row[3])) for probe in probes
        )
        if saw_it or holds_it:
            doomed.append((str(row[0]),))
    connection.executemany("DELETE FROM adapt_examples WHERE id=?", doomed)
    return len(doomed)
