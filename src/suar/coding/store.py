"""Durable record of delegation runs and of every call to an external agent."""

from __future__ import annotations

import json
import sqlite3
from typing import Final

from suar.errors import Conflict, NotFound
from suar.storage.db import Database

ACTIVE: Final = ("PREPARING", "BASELINE", "AGENT", "QA")
FINISHED: Final = ("PASSED", "FAILED", "CANCELLED")


class RunStore:
    def __init__(self, database: Database) -> None:
        self._db = database

    def create(
        self,
        run_id: str,
        *,
        task_id: str,
        action_id: str,
        scope_id: str,
        provider: str,
        repo_root: str,
        base_commit: str,
        workspace: str,
        branch: str,
        spec: dict[str, object],
    ) -> None:
        now = self._db.now()
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO coding_runs(id,task_id,action_id,scope_id,provider,repo_root,"
                "base_commit,workspace,branch,spec_json,state,created_utc,updated_utc)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,'PREPARING',?,?)",
                (
                    run_id,
                    task_id,
                    action_id,
                    scope_id,
                    provider,
                    repo_root,
                    base_commit,
                    workspace,
                    branch,
                    json.dumps(spec, ensure_ascii=False),
                    now,
                    now,
                ),
            )

    def get(self, run_id: str) -> sqlite3.Row:
        row = self._db.one("SELECT * FROM coding_runs WHERE id=?", run_id)
        if row is None:
            raise NotFound(f"no delegation run {run_id!r}")
        return row

    def recent(self, limit: int) -> list[sqlite3.Row]:
        return self._db.all("SELECT * FROM coding_runs ORDER BY created_utc DESC LIMIT ?", limit)

    def active(self) -> list[sqlite3.Row]:
        marks = ",".join("?" for _ in ACTIVE)
        return self._db.all(f"SELECT * FROM coding_runs WHERE state IN ({marks})", *ACTIVE)  # noqa: S608

    def counts(self) -> dict[str, int]:
        rows = self._db.all("SELECT state,count(*) AS n FROM coding_runs GROUP BY state")
        return {str(row["state"]): int(row["n"]) for row in rows}

    def set_state(self, run_id: str, state: str, *, expect: tuple[str, ...] | None = None) -> None:
        with self._db.tx() as connection:
            if expect is not None and self.get(run_id)["state"] not in expect:
                raise Conflict(f"run {run_id} is {self.get(run_id)['state']}")
            connection.execute(
                "UPDATE coding_runs SET state=?,updated_utc=? WHERE id=?",
                (state, self._db.now(), run_id),
            )

    def set_spec(self, run_id: str, spec: dict[str, object]) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE coding_runs SET spec_json=?,updated_utc=? WHERE id=?",
                (json.dumps(spec, ensure_ascii=False), self._db.now(), run_id),
            )

    def set_baseline(self, run_id: str, baseline: list[dict[str, object]]) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE coding_runs SET baseline_json=?,updated_utc=? WHERE id=?",
                (json.dumps(baseline, ensure_ascii=False), self._db.now(), run_id),
            )

    def finish(
        self,
        run_id: str,
        state: str,
        result: dict[str, object],
        diff_artifact: str | None,
        diff_sha256: str | None,
    ) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE coding_runs SET state=?,result_json=?,diff_artifact=?,diff_sha256=?,"
                "updated_utc=? WHERE id=?",
                (
                    state,
                    json.dumps(result, ensure_ascii=False),
                    diff_artifact,
                    diff_sha256,
                    self._db.now(),
                    run_id,
                ),
            )

    def stamp(self, run_id: str, column: str) -> None:
        if column not in ("applied_utc", "discarded_utc"):
            raise Conflict("unknown run stamp")
        with self._db.tx() as connection:
            connection.execute(
                f"UPDATE coding_runs SET {column}=?,updated_utc=? WHERE id=?",  # noqa: S608
                (self._db.now(), self._db.now(), run_id),
            )

    # -- agent calls ---------------------------------------------------------------------------

    def start_cycle(self, run_id: str, cycle: int) -> None:
        """Committed before the agent is spawned: from here on the call may have happened."""
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO coding_cycles(run_id,cycle,state,started_utc)"
                " VALUES(?,?,'AGENT_STARTED',?)",
                (run_id, cycle, self._db.now()),
            )
            connection.execute(
                "UPDATE coding_runs SET state='AGENT',updated_utc=? WHERE id=?",
                (self._db.now(), run_id),
            )

    def agent_finished(self, run_id: str, cycle: int, agent: dict[str, object]) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE coding_cycles SET state='AGENT_FINISHED',ended_utc=?,agent_json=?"
                " WHERE run_id=? AND cycle=?",
                (self._db.now(), json.dumps(agent, ensure_ascii=False), run_id, cycle),
            )
            connection.execute(
                "UPDATE coding_runs SET state='QA',updated_utc=? WHERE id=?",
                (self._db.now(), run_id),
            )

    def evaluated(self, run_id: str, cycle: int, evaluation: dict[str, object]) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE coding_cycles SET state='EVALUATED',evaluation_json=?"
                " WHERE run_id=? AND cycle=?",
                (json.dumps(evaluation, ensure_ascii=False), run_id, cycle),
            )

    def cycles(self, run_id: str) -> list[sqlite3.Row]:
        return self._db.all("SELECT * FROM coding_cycles WHERE run_id=? ORDER BY cycle", run_id)
