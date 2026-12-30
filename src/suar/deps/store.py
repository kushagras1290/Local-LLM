"""Durable record of plans and of what each install proved (the F09 reuse path)."""

from __future__ import annotations

import json
import sqlite3
from typing import Final

from suar.canonical import canonical_hash
from suar.deps.model import Need, Plan
from suar.errors import NotFound
from suar.storage.db import Database
from suar.storage.tasks import new_id

IN_FLIGHT: Final = "RUNNING"
MAX_PLANS: Final = 2000


def need_key(need: Need) -> str:
    """Same project, ecosystem, packages and checks mean the same capability."""
    return canonical_hash(need.model_dump(mode="json"))


class DepStore:
    def __init__(self, database: Database) -> None:
        self._db = database

    # -- plans -------------------------------------------------------------------------------

    def save_plan(self, need: Need, plan: Plan, task_id: str | None) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO dep_plans(plan_id,plan_sha256,need_json,plan_json,task_id,created_utc)"
                " VALUES(?,?,?,?,?,?) ON CONFLICT(plan_id) DO NOTHING",
                (
                    plan.plan_id,
                    plan.sha256,
                    need.model_dump_json(),
                    json.dumps(plan.as_dict(), ensure_ascii=False),
                    task_id,
                    self._db.now(),
                ),
            )
            connection.execute(
                "DELETE FROM dep_plans WHERE rowid NOT IN"
                " (SELECT rowid FROM dep_plans ORDER BY rowid DESC LIMIT ?)",
                (MAX_PLANS,),
            )

    def need_of(self, plan_id: str) -> Need | None:
        row = self._db.one("SELECT need_json FROM dep_plans WHERE plan_id=?", plan_id)
        return None if row is None else Need.model_validate_json(row["need_json"])

    # -- capabilities ------------------------------------------------------------------------

    def begin(
        self, need: Need, plan: Plan, task_id: str, action_id: str, lock_before: str | None
    ) -> str:
        capability_id = new_id("cap")
        with self._db.tx() as connection:
            connection.execute(
                "INSERT INTO dep_capabilities(id,need_key,plan_id,project,ecosystem,target,state,"
                "lockfile,lock_before,provenance_json,task_id,action_id,started_utc)"
                " VALUES(?,?,?,?,?,?,?,?,?,'{}',?,?,?)",
                (
                    capability_id,
                    need_key(need),
                    plan.plan_id,
                    plan.project,
                    plan.ecosystem,
                    plan.target,
                    IN_FLIGHT,
                    plan.lockfile,
                    lock_before,
                    task_id,
                    action_id,
                    self._db.now(),
                ),
            )
        return capability_id

    def finish(
        self,
        capability_id: str,
        state: str,
        *,
        state_key: str | None = None,
        lock_after: str | None = None,
        provenance: dict[str, object] | None = None,
    ) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE dep_capabilities SET state=?,state_key=?,lock_after=?,provenance_json=?,"
                "finished_utc=? WHERE id=?",
                (
                    state,
                    state_key,
                    lock_after,
                    json.dumps(provenance or {}, ensure_ascii=False),
                    self._db.now(),
                    capability_id,
                ),
            )

    def verified(self, need: Need) -> sqlite3.Row | None:
        """The latest attempt at exactly this need, if it was verified.

        A later failure or a revocation ends reuse, so only the newest record counts.
        """
        row = self._db.one(
            "SELECT * FROM dep_capabilities WHERE need_key=? ORDER BY rowid DESC LIMIT 1",
            need_key(need),
        )
        return row if row is not None and row["state"] == "VERIFIED" else None

    def mark(self, capability_id: str, state: str) -> None:
        with self._db.tx() as connection:
            changed = connection.execute(
                "UPDATE dep_capabilities SET state=?,finished_utc=coalesce(finished_utc,?)"
                " WHERE id=?",
                (state, self._db.now(), capability_id),
            ).rowcount
        if changed != 1:
            raise NotFound(f"no capability {capability_id!r}")

    def interrupted(self) -> int:
        """Installs a dead supervisor left running: their outcome is not known."""
        with self._db.tx() as connection:
            return connection.execute(
                "UPDATE dep_capabilities SET state='UNKNOWN',finished_utc=? WHERE state=?",
                (self._db.now(), IN_FLIGHT),
            ).rowcount

    def owns_rust(self, project: str) -> bool:
        """True when the newest Rust install SUAR made inside this project was verified."""
        row = self._db.one(
            "SELECT state FROM dep_capabilities WHERE project=? AND ecosystem='rustup'"
            " ORDER BY rowid DESC LIMIT 1",
            project,
        )
        return row is not None and row["state"] == "VERIFIED"

    def unsettled(self, project: str) -> list[str]:
        """Earlier installs in this project whose outcome nobody confirmed."""
        rows = self._db.all(
            "SELECT id FROM dep_capabilities WHERE project=? AND state='UNKNOWN' ORDER BY rowid",
            project,
        )
        return [str(row["id"]) for row in rows]

    def list(self, limit: int = 200) -> list[dict[str, object]]:
        rows = self._db.all("SELECT * FROM dep_capabilities ORDER BY rowid DESC LIMIT ?", limit)
        return [
            {
                "capability_id": row["id"],
                "plan_id": row["plan_id"],
                "project": row["project"],
                "ecosystem": row["ecosystem"],
                "target": row["target"],
                "state": row["state"],
                "lockfile": row["lockfile"],
                "lock_sha256": row["lock_after"],
                "task_id": row["task_id"],
                "action_id": row["action_id"],
                "finished_utc": row["finished_utc"],
                "provenance": json.loads(row["provenance_json"]),
            }
            for row in rows
        ]
