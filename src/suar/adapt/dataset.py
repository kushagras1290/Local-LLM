"""Consented training examples (P9-01).

An example exists only because the owner named a task: ``mark`` (the task was good) or
``correct`` (this is what it should have done). Nothing is collected in the background.

Privacy rule: by default an example holds only what the owner typed (objective, answers) and the
decision. Tool results - file, page and command output - enter an example only when the owner
adds ``with_content`` for that task. Credentials never enter: text is scrubbed again here, and a
decision that carried one is left out, because "[REDACTED]" is not something to teach.
"""

from __future__ import annotations

import builtins
import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from suar.adapt import erasure
from suar.adapt.prompts import Prompt, Situation, Step, completion, render
from suar.adapt.prompts import stable_digest as digest_of
from suar.adapt.settings import Settings
from suar.errors import Conflict, InvalidRequest, NotFound, ToolFailure
from suar.orchestration.objective import ObjectiveSpec
from suar.redaction import MARK, contains_secret, redact_value
from suar.storage.db import Database
from suar.storage.scopes import ScopeStore
from suar.storage.tasks import TERMINAL, TaskStore
from suar.tools.registry import Registry

# Changing this moves every family to a new side of the split: never change it.
SPLIT_SALT = "suar-adapt-split-v1"
MAX_EXAMPLE_BYTES = 256 * 1024
MAX_NOTE_CHARS = 500
EXPORT_PAGE_BYTES = 384 * 1024
_PATH = re.compile(r"(?:~|/)[^\s\"'`,;:)]+")
_NUMBER = re.compile(r"\d+")
_QUOTED = re.compile(r"\"[^\"]*\"|'[^']*'|`[^`]*`")

Emit = Callable[[str, dict[str, object]], None]


@dataclass(frozen=True, slots=True)
class Example:
    id: str
    task_id: str
    step: int
    kind: str
    family: str
    split: str
    messages: list[dict[str, str]]
    tools: list[dict[str, object]]
    completion: str

    def record(self) -> dict[str, object]:
        return {
            "id": self.id,
            "split": self.split,
            "family": self.family,
            "kind": self.kind,
            "task_id": self.task_id,
            "step": self.step,
            "messages": self.messages,
            "tools": self.tools,
            "completion": self.completion,
        }


@dataclass(frozen=True, slots=True)
class _Draft:
    step: int
    prompt: Prompt
    name: str
    arguments: dict[str, object]
    derived: str | None = None


def family_of(objective: str) -> str:
    """Tasks that differ only in paths, quoted text and numbers are one family (B36)."""
    text = _QUOTED.sub("Q", objective.lower())
    text = _NUMBER.sub("0", _PATH.sub("P", text))
    return hashlib.sha256(" ".join(text.split()).encode()).hexdigest()


def split_of(family: str, holdout_percent: int) -> str:
    bucket = int(hashlib.sha256(f"{SPLIT_SALT}:{family}".encode()).hexdigest()[:8], 16) % 100
    return "HELDOUT" if bucket < holdout_percent else "TRAIN"


def dataset_digest(examples: list[Example]) -> str:
    """Identifies exactly which examples, with which content, were on which side."""
    lines = sorted(f"{item.id}:{item.split}" for item in examples)
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


class DatasetStore:
    def __init__(
        self,
        database: Database,
        tasks: TaskStore,
        scopes: ScopeStore,
        registry: Registry,
        settings: Settings,
        emit: Emit,
    ) -> None:
        self._db = database
        self._tasks = tasks
        self._scopes = scopes
        self._registry = registry
        self._settings = settings
        self._emit = emit

    # -- reading a finished task -------------------------------------------------------------

    def _task(self, task_id: str) -> tuple[sqlite3.Row, ObjectiveSpec]:
        task = self._tasks.get(task_id)
        if task["state"] not in TERMINAL:
            raise Conflict("the task has not finished yet")
        spec = ObjectiveSpec.model_validate_json(task["objective_json"])
        if spec.program:
            raise InvalidRequest(
                "this task ran a fixed program; the model made no decision to learn from"
            )
        if task["mode"] == "deep_research":
            raise InvalidRequest("deep research tasks cannot be used as training examples")
        return task, spec

    def _steps(self, task_id: str) -> list[tuple[Step, sqlite3.Row]]:
        rows = self._db.all(
            "SELECT a.*,d.step FROM actions a JOIN action_details d ON d.action_id=a.id"
            " WHERE d.task_id=? ORDER BY d.step",
            task_id,
        )
        if any(
            erasure.carries_mark(f"{row['args_redacted_json']}{row['receipt_json']}")
            for row in rows
        ):
            raise InvalidRequest(
                "this task used text that has since been deleted or forgotten; its answer may"
                " repeat it, so it cannot become an example"
            )
        return [
            (
                Step(
                    int(row["step"]),
                    str(row["tool_name"]),
                    json.loads(row["args_redacted_json"]),
                    str(row["state"]),
                    json.loads(row["receipt_json"] or "{}"),
                ),
                row,
            )
            for row in rows
        ]

    def _has_web_evidence(self, task_id: str, before_step: int) -> bool:
        """Cited passages change the prompt in ways that are not stored, so it cannot be rebuilt."""
        return (
            self._db.one(
                "SELECT 1 FROM task_evidence t JOIN action_details d ON d.action_id=t.action_id"
                " WHERE t.task_id=? AND d.step<?",
                task_id,
                before_step,
            )
            is not None
        )

    def _situation(
        self, task: sqlite3.Row, spec: ObjectiveSpec, history: list[Step], before: str | None
    ) -> Situation:
        scope = self._scopes.get(task["scope_id"])
        answers = tuple(
            (str(row["question"]), str(row["answer"]))
            for row in self._tasks.questions(task["id"])
            if row["answer"] is not None and (before is None or row["answered_utc"] <= before)
        )
        return Situation(
            objective=spec.original_text,
            roots=tuple(scope.roots),
            capabilities=tuple(scope.capabilities),
            today=str(task["created_utc"])[:10],
            mode="instant",
            history=tuple(history),
            answers=answers,
        )

    # -- owner commands ----------------------------------------------------------------------

    def mark(self, task_id: str, *, with_content: bool, note: str | None) -> dict[str, object]:
        """The owner says this task went well: its decisions become examples."""
        task, spec = self._task(task_id)
        if task["state"] != "SUCCEEDED":
            raise Conflict(
                "only a task that succeeded can be marked good; use 'correct' to say what a"
                " failed task should have done"
            )
        steps = self._steps(task_id)
        drafts: list[_Draft] = []
        skipped: list[dict[str, object]] = []
        for index, (step, row) in enumerate(steps):
            reason = self._unusable(task_id, step, index, with_content)
            if reason is None and step.state != "SUCCEEDED":
                reason = "the step did not succeed"
            if reason is not None:
                skipped.append({"step": step.number, "reason": reason})
                continue
            history = [earlier for earlier, _ in steps[:index]]
            situation = self._situation(task, spec, history, row["intent_utc"])
            prompt = render(situation, self._registry)
            drafts.append(_Draft(step.number, prompt, step.tool, step.arguments))
        final = len(steps) + 1
        if not with_content:
            skipped.append({"step": final, "reason": "the answer rests on tool results"})
        elif self._has_web_evidence(task_id, final):
            skipped.append({"step": final, "reason": "web evidence cannot be rebuilt"})
        else:
            report = self._db.one("SELECT report_json FROM reports WHERE task_id=?", task_id)
            summary = str(json.loads(report["report_json"])["summary"]) if report else ""
            cited = [step.number for step, _ in steps if step.state == "SUCCEEDED"]
            history = [step for step, _ in steps]
            prompt = render(self._situation(task, spec, history, None), self._registry)
            arguments: dict[str, object] = {"summary": summary, "evidence": cited}
            derived = "evidence lists every succeeded step; the cited list is not stored"
            drafts.append(_Draft(final, prompt, "finish", arguments, derived))
        return self._store(task, spec, "GOOD", drafts, skipped, with_content, note)

    def correct(
        self,
        task_id: str,
        *,
        step: int | None,
        tool: str | None,
        arguments: dict[str, object] | None,
        summary: str | None,
        evidence: list[int] | None,
        with_content: bool,
        note: str | None,
    ) -> dict[str, object]:
        """The owner says what the model should have decided at one point of a task."""
        task, spec = self._task(task_id)
        steps = self._steps(task_id)
        finishing = summary is not None
        if finishing == (tool is not None):
            raise InvalidRequest("give either a tool call for one step or a corrected summary")
        number = len(steps) + 1 if finishing or step is None else step
        if not 1 <= number <= len(steps) + 1:
            raise InvalidRequest(
                f"the task has {len(steps)} steps; step must be 1..{len(steps) + 1}"
            )
        index = number - 1
        if index > 0 and not with_content:
            raise InvalidRequest(
                f"what the model saw at step {number} includes tool results; add with_content"
                " to include them in this example"
            )
        if with_content and self._has_web_evidence(task_id, number):
            raise InvalidRequest("this step followed web evidence, which cannot be rebuilt")
        scope = self._scopes.get(task["scope_id"])
        if finishing:
            name = "finish"
            succeeded = {item.number for item, _ in steps if item.state == "SUCCEEDED"}
            cited = sorted(set(evidence or []))
            if not set(cited) <= succeeded:
                raise InvalidRequest("evidence may list only steps that succeeded")
            chosen: dict[str, object] = {"summary": summary, "evidence": cited}
        else:
            name, chosen = str(tool), dict(arguments or {})
            if evidence:
                raise InvalidRequest("evidence belongs to a corrected summary")
            self._validate_call(name, chosen, scope.capabilities)
        before = steps[index][1]["intent_utc"] if index < len(steps) else None
        history = [earlier for earlier, _ in steps[:index]]
        prompt = render(self._situation(task, spec, history, before), self._registry)
        draft = _Draft(number, prompt, name, chosen)
        return self._store(task, spec, "CORRECTED", [draft], [], with_content, note)

    def _validate_call(
        self, name: str, arguments: dict[str, object], capabilities: tuple[str, ...]
    ) -> None:
        if name == "ask_user":
            question = arguments.get("question")
            if set(arguments) != {"question"} or not isinstance(question, str) or not question:
                raise InvalidRequest("ask_user needs exactly 'question'")
            return
        if name == "finish":
            raise InvalidRequest("correct a finish with a summary, not a tool call")
        if name not in capabilities:
            raise InvalidRequest(f"the task's scope does not offer {name}")
        try:
            self._registry.resolve(name).parse(arguments)
        except ToolFailure as error:
            raise InvalidRequest(f"the corrected call is not valid: {error.message}") from error

    def _unusable(self, task_id: str, step: Step, index: int, with_content: bool) -> str | None:
        if step.tool not in self._registry.names():
            return f"{step.tool} is not a tool this dataset can describe"
        if "owner_resolution" in step.receipt:
            return "the owner had to resolve what this step did"
        if index > 0 and not with_content:
            return "its prompt holds tool results (not included without with_content)"
        if index > 0 and self._has_web_evidence(task_id, step.number):
            return "web evidence cannot be rebuilt"
        return None

    # -- storing ------------------------------------------------------------------------------

    def _split(self, family: str) -> str:
        """A family never straddles the split, even if the configured share changed later."""
        known = self._db.one("SELECT split FROM adapt_examples WHERE family=? LIMIT 1", family)
        return str(known["split"]) if known else split_of(family, self._settings.holdout_percent)

    def _store(
        self,
        task: sqlite3.Row,
        spec: ObjectiveSpec,
        kind: str,
        drafts: list[_Draft],
        skipped: list[dict[str, object]],
        with_content: bool,
        note: str | None,
    ) -> dict[str, object]:
        if note is not None and (len(note) > MAX_NOTE_CHARS or contains_secret(note)):
            raise InvalidRequest("the note is too long or holds a credential")
        family = family_of(spec.original_text)
        split = self._split(family)
        added: list[str] = []
        replaced: list[str] = []
        duplicates = 0
        with self._db.tx() as connection:
            for draft in drafts:
                reason, row = self._row(task, kind, draft, family, split, with_content, note)
                if row is None:
                    skipped.append({"step": draft.step, "reason": reason})
                    continue
                existing = self._db.one(
                    "SELECT id,kind,content_sha256 FROM adapt_examples WHERE prompt_sha256=?",
                    row["prompt_sha256"],
                )
                if existing is not None:
                    same = existing["content_sha256"] == row["content_sha256"]
                    if same or (existing["kind"] == "CORRECTED" and kind == "GOOD"):
                        duplicates += 1
                        continue
                    # One target per prompt: a correction replaces what was there.
                    connection.execute("DELETE FROM adapt_examples WHERE id=?", (existing["id"],))
                    replaced.append(str(existing["id"]))
                connection.execute(
                    "INSERT INTO adapt_examples(id,task_id,step,kind,family,split,with_content,"
                    "prompt_sha256,content_sha256,example_json,provenance_json,note,created_utc)"
                    " VALUES(:id,:task_id,:step,:kind,:family,:split,:with_content,"
                    ":prompt_sha256,:content_sha256,:example_json,:provenance_json,:note,"
                    ":created_utc)",
                    row,
                )
                added.append(str(row["id"]))
            if not added and not duplicates:
                reasons = "; ".join(f"step {item['step']}: {item['reason']}" for item in skipped)
                raise Conflict(
                    f"no example could be built from this task ({reasons or 'no steps'})"
                )
        result: dict[str, object] = {
            "task_id": task["id"],
            "kind": kind,
            "split": split,
            "added": added,
            "replaced": replaced,
            "duplicates": duplicates,
            "skipped": skipped,
            "with_content": with_content,
        }
        self._emit("adapt.examples_added", {**result, "skipped": len(skipped)})
        return result

    def _row(
        self,
        task: sqlite3.Row,
        kind: str,
        draft: _Draft,
        family: str,
        split: str,
        with_content: bool,
        note: str | None,
    ) -> tuple[str, dict[str, object] | None]:
        if contains_secret(draft.arguments) or MARK in json.dumps(draft.arguments):
            return "the decision holds a credential", None
        try:
            target = completion(draft.name, draft.arguments)
        except InvalidRequest as error:
            return error.message, None
        messages = redact_value(draft.prompt.messages)
        tools = draft.prompt.tools
        example = {"messages": messages, "tools": tools, "completion": target}
        encoded = json.dumps(example, ensure_ascii=False)
        if len(encoded.encode()) > MAX_EXAMPLE_BYTES:
            return f"the example is larger than {MAX_EXAMPLE_BYTES // 1024} KiB", None
        content = digest_of(example)
        provenance = {
            "task_id": task["id"],
            "task_state": task["state"],
            "task_mode": task["mode"],
            "scope_id": task["scope_id"],
            "step": draft.step,
            "decision": draft.name,
            "source": "owner correction" if kind == "CORRECTED" else "owner marked the task good",
            "with_content": with_content,
            "redacted_in_prompt": messages != draft.prompt.messages,
            "tools_not_described": list(draft.prompt.missing_tools),
            "derived": draft.derived,
        }
        return "", {
            "id": f"ex-{content[:20]}",
            "task_id": task["id"],
            "step": draft.step,
            "kind": kind,
            "family": family,
            "split": split,
            "with_content": int(with_content),
            "prompt_sha256": digest_of({"messages": messages, "tools": tools}),
            "content_sha256": content,
            "example_json": encoded,
            "provenance_json": json.dumps(provenance, ensure_ascii=False),
            "note": note,
            "created_utc": self._db.now(),
        }

    # -- listing, removal, export ------------------------------------------------------------

    @staticmethod
    def _load(row: sqlite3.Row) -> Example:
        body = json.loads(row["example_json"])
        return Example(
            str(row["id"]),
            str(row["task_id"]),
            int(row["step"]),
            str(row["kind"]),
            str(row["family"]),
            str(row["split"]),
            body["messages"],
            body["tools"],
            str(body["completion"]),
        )

    def examples(self, split: str | None = None) -> list[Example]:
        rows = self._db.all(
            "SELECT * FROM adapt_examples WHERE ?1 IS NULL OR split=?1 ORDER BY id", split
        )
        return [self._load(row) for row in rows]

    def digest(self) -> str:
        return dataset_digest(self.examples())

    @staticmethod
    def _summary(row: sqlite3.Row) -> dict[str, object]:
        provenance = json.loads(row["provenance_json"])
        return {
            "id": row["id"],
            "task_id": row["task_id"],
            "step": row["step"],
            "kind": row["kind"],
            "split": row["split"],
            "family": row["family"][:12],
            "decision": provenance["decision"],
            "with_content": bool(row["with_content"]),
            "note": row["note"],
            "created_utc": row["created_utc"],
        }

    def list(self) -> dict[str, object]:
        rows = self._db.all("SELECT * FROM adapt_examples ORDER BY created_utc,id")
        counts = {"TRAIN": 0, "HELDOUT": 0}
        for row in rows:
            counts[str(row["split"])] += 1
        return {
            "examples": [self._summary(row) for row in rows],
            "train": counts["TRAIN"],
            "heldout": counts["HELDOUT"],
            "families": len({row["family"] for row in rows}),
            "dataset_sha256": self.digest(),
        }

    def show(self, example_id: str) -> dict[str, object]:
        row = self._db.one("SELECT * FROM adapt_examples WHERE id=?", example_id)
        if row is None:
            raise NotFound(f"no example {example_id!r}")
        return {
            **self._summary(row),
            "provenance": json.loads(row["provenance_json"]),
            "content_sha256": row["content_sha256"],
            "example": json.loads(row["example_json"]),
        }

    def remove(self, *, example_id: str | None, task_id: str | None) -> builtins.list[str]:
        if (example_id is None) == (task_id is None):
            raise InvalidRequest("name one example or one task")
        rows = self._db.all(
            "SELECT id FROM adapt_examples WHERE id=?1 OR task_id=?2", example_id, task_id
        )
        if not rows:
            raise NotFound("no such example")
        removed = [str(row["id"]) for row in rows]
        with self._db.tx() as connection:
            connection.executemany("DELETE FROM adapt_examples WHERE id=?", [(i,) for i in removed])
        self._emit("adapt.examples_removed", {"removed": removed})
        return removed

    def export(self, cursor: int, limit: int) -> dict[str, object]:
        """One page of JSON lines, small enough for a control-socket frame."""
        rows = self._db.all(
            "SELECT rowid AS position,* FROM adapt_examples WHERE rowid>? ORDER BY rowid LIMIT ?",
            cursor,
            limit + 1,
        )
        lines: list[dict[str, object]] = []
        size, last = 0, cursor
        for row in rows[:limit]:
            line = json.dumps(self._load(row).record(), ensure_ascii=False)
            if lines and size + len(line) > EXPORT_PAGE_BYTES:
                break
            lines.append({"split": row["split"], "line": line})
            size += len(line)
            last = int(row["position"])
        more = bool(rows) and last != int(rows[-1]["position"])
        return {
            "lines": lines,
            "next_cursor": last if more else None,
            "dataset_sha256": self.digest(),
        }
