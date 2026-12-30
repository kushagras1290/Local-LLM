"""Persistence for owner scopes."""

from __future__ import annotations

import json
import sqlite3

from pydantic import ValidationError

from suar.clock import from_iso
from suar.errors import Conflict, Forbidden, InvalidRequest, NotFound
from suar.policy.scope import ExternalAgentScope, NetworkScope, Scope
from suar.storage.db import Database


class ScopeStore:
    def __init__(self, database: Database) -> None:
        self._db = database

    def create(self, raw: object) -> Scope:
        try:
            scope = Scope.model_validate(raw)
        except ValidationError as error:
            first = error.errors(include_input=False, include_url=False)[0]
            where = ".".join(str(part) for part in first["loc"])
            raise InvalidRequest(f"invalid scope {where}: {first['msg']}") from error
        if scope.expires_utc and from_iso(scope.expires_utc) <= self._db.clock():
            raise InvalidRequest("scope expiry is already in the past")
        try:
            with self._db.tx() as connection:
                connection.execute(
                    "INSERT INTO scopes(id,policy_hash,scope_json,created_utc,expires_utc)"
                    " VALUES(?,?,?,?,?)",
                    (
                        scope.scope_id,
                        scope.hash(),
                        json.dumps(scope.model_dump(mode="json"), sort_keys=True),
                        self._db.now(),
                        scope.expires_utc,
                    ),
                )
        except sqlite3.IntegrityError as error:
            raise Conflict(
                f"scope {scope.scope_id!r} already exists; scopes are immutable, use a new id"
            ) from error
        return scope

    def get(self, scope_id: str) -> Scope:
        row = self._db.one("SELECT * FROM scopes WHERE id=?", scope_id)
        if row is None:
            raise NotFound(f"no scope {scope_id!r}")
        # Roots were canonicalized when granted. Re-validating would follow a root that has since
        # been replaced by a symlink, so rebuild the stored value and compare its hash instead.
        stored = json.loads(row["scope_json"])
        fields = {
            **stored,
            "roots": tuple(stored["roots"]),
            "effects": tuple(stored["effects"]),
            "capabilities": tuple(stored["capabilities"]),
            "network": NetworkScope.model_validate(stored["network"]),
            "external_agent": ExternalAgentScope.model_validate(stored["external_agent"]),
        }
        scope = Scope.model_construct(**fields)
        if scope.hash() != row["policy_hash"]:
            raise Forbidden(f"stored scope {scope_id!r} does not match its hash")
        return scope

    def require_active(self, scope_id: str) -> Scope:
        scope = self.get(scope_id)
        row = self._db.one("SELECT revoked_utc, expires_utc FROM scopes WHERE id=?", scope_id)
        if row is None or row["revoked_utc"] is not None:
            raise Forbidden(f"scope {scope_id!r} is revoked", reason="SCOPE_REVOKED")
        if row["expires_utc"] and from_iso(row["expires_utc"]) <= self._db.clock():
            raise Forbidden(f"scope {scope_id!r} has expired", reason="SCOPE_EXPIRED")
        return scope

    def revoke(self, scope_id: str) -> None:
        with self._db.tx() as connection:
            changed = connection.execute(
                "UPDATE scopes SET revoked_utc=coalesce(revoked_utc,?) WHERE id=?",
                (self._db.now(), scope_id),
            ).rowcount
        if changed != 1:
            raise NotFound(f"no scope {scope_id!r}")

    def list(self) -> list[dict[str, object]]:
        return [
            {
                **json.loads(row["scope_json"]),
                "revoked_utc": row["revoked_utc"],
                "created_utc": row["created_utc"],
            }
            for row in self._db.all("SELECT * FROM scopes ORDER BY created_utc,id")
        ]
