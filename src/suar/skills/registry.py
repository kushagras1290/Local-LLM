"""Durable skill lifecycle (B29): QUARANTINED -> VALIDATED -> ACTIVE -> DEPRECATED or REVOKED.

Only the owner's control socket reaches the methods that promote a version. The tools the model
can call reach ``stage`` (which always quarantines), ``active`` and ``record_use``.
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
from pathlib import Path
from typing import Final, Literal

from suar.errors import Conflict, Forbidden, NotFound, StorageError, ToolFailure
from suar.logs import log
from suar.paths import write_private
from suar.skills.manifest import (
    MANIFEST_NAME,
    Manifest,
    SkillRejected,
    new_permissions,
    parse_manifest,
)
from suar.skills.package import Package, build, diff, sha256
from suar.storage.artifacts import ArtifactStore, fsync_directory
from suar.storage.db import Database
from suar.storage.tasks import TaskStore, new_id

_logger = logging.getLogger("suar.skills")
Source = Literal["owner", "external", "model"]
MAX_LISTED: Final = 500
MAX_HISTORY: Final = 50
MAX_ACTIVE_SHOWN: Final = 200
OBJECTIVE_CHARS: Final = 200
_ROW = (
    "SELECT v.skill_id,v.version,v.state,v.manifest_hash,v.manifest_json,v.test_artifact_id,"
    "v.created_utc,p.package_hash,p.source,p.provenance_json,p.size_bytes,p.tested_hash,"
    "p.tested_utc,p.tests_passed,p.test_sha256,p.approved_hash,p.approved_utc,p.activated_utc,"
    "p.revoked_utc,p.revoke_reason FROM skill_versions v JOIN skill_packages p"
    " ON p.skill_id=v.skill_id AND p.version=v.version"
)


class SkillTampered(ToolFailure):
    """Stored bytes no longer produce the hash that was recorded or approved."""

    def __init__(self, message: str) -> None:
        super().__init__(message, reason="SKILL_TAMPERED")


def summary(row: sqlite3.Row) -> dict[str, object]:
    manifest = json.loads(row["manifest_json"])
    network = manifest.get("network", {})
    return {
        "name": row["skill_id"],
        "version": row["version"],
        "state": row["state"],
        "hash": row["package_hash"],
        "source": row["source"],
        "effect": manifest.get("effect"),
        "network": bool(network.get("enabled")),
        "created_utc": row["created_utc"],
        "tests_passed": None if row["tests_passed"] is None else bool(row["tests_passed"]),
        "tested_utc": row["tested_utc"],
        "approved_utc": row["approved_utc"],
        "revoked_utc": row["revoked_utc"],
        "revoke_reason": row["revoke_reason"],
    }


class SkillRegistry:
    def __init__(
        self,
        database: Database,
        tasks: TaskStore,
        artifacts: ArtifactStore,
        artifact_root: Path,
        *,
        max_quarantined: int,
    ) -> None:
        self._db = database
        self._tasks = tasks
        self._artifacts = artifacts
        self._artifact_root = artifact_root
        self._max_quarantined = max_quarantined
        # What the last integrity sweep found; read by ``suar doctor`` from another thread.
        self.last_audit: dict[str, object] = {"checked": 0, "tampered": []}
        self._parsed: dict[str, Manifest | None] = {}

    # -- lookup ------------------------------------------------------------------------------

    def row(self, skill: str, version: str) -> sqlite3.Row:
        row = self._db.one(f"{_ROW} WHERE v.skill_id=? AND v.version=?", skill, version)
        if row is None:
            raise NotFound(f"no skill {skill} {version}")
        return row

    def pick(self, skill: str, version: str | None) -> sqlite3.Row:
        """The named version, else the newest: the one the owner is most likely reviewing."""
        if version is not None:
            return self.row(skill, version)
        row = self._db.one(f"{_ROW} WHERE v.skill_id=? ORDER BY v.rowid DESC LIMIT 1", skill)
        if row is None:
            raise NotFound(f"no skill named {skill}")
        return row

    def versions(self) -> list[dict[str, object]]:
        rows = self._db.all(f"{_ROW} ORDER BY v.skill_id, v.rowid LIMIT ?", MAX_LISTED)
        return [summary(row) for row in rows]

    def counts(self) -> dict[str, int]:
        rows = self._db.all("SELECT state,count(*) AS n FROM skill_versions GROUP BY state")
        return {str(row["state"]): int(row["n"]) for row in rows}

    def active_manifests(self) -> list[tuple[sqlite3.Row, Manifest]]:
        """Active skills for matching. Display only: execution re-reads the hashed bytes."""
        found: list[tuple[sqlite3.Row, Manifest]] = []
        rows = self._db.all(
            f"{_ROW} WHERE v.state='ACTIVE' ORDER BY v.skill_id LIMIT ?", MAX_ACTIVE_SHOWN
        )
        for row in rows:
            manifest = self._manifest_of(row)
            if manifest is not None:
                found.append((row, manifest))
        return found

    # -- stored bytes ------------------------------------------------------------------------

    def load(self, skill: str, version: str) -> Package:
        """Rebuild the package from storage and prove it still has its recorded hash."""
        row = self.row(skill, version)
        files: dict[str, bytes] = {}
        stored = self._db.all(
            "SELECT path,sha256,content FROM skill_files WHERE skill_id=? AND version=?",
            skill,
            version,
        )
        for item in stored:
            data = item["content"]
            if not isinstance(data, bytes) or sha256(data) != item["sha256"]:
                raise SkillTampered(f"{skill} {version}: {item['path']} does not match its digest")
            files[str(item["path"])] = data
        try:
            package = build(files, None)
        except SkillRejected as error:
            raise SkillTampered(f"{skill} {version}: stored package is invalid") from error
        identity = (package.manifest.name, package.manifest.version, package.hash)
        if identity != (skill, version, row["package_hash"]):
            raise SkillTampered(f"{skill} {version}: stored package does not match its hash")
        promoted = row["state"] in ("ACTIVE", "DEPRECATED") or row["approved_hash"] is not None
        if promoted and row["approved_hash"] != package.hash:
            # A state set by anything but ``approve`` has no approval of these bytes behind it.
            raise SkillTampered(f"{skill} {version}: promoted without an approval of its hash")
        return package

    def verified(self, skill: str, version: str) -> Package:
        """``load``, and a package that fails it is revoked on the spot."""
        try:
            return self.load(skill, version)
        except SkillTampered as error:
            self._revoke(self.row(skill, version), f"TAMPERED: {error.message}", "system")
            raise

    def active(self, skill: str) -> tuple[sqlite3.Row, Package]:
        """The approved, intact version a task may run. No side effects."""
        row = self._db.one(f"{_ROW} WHERE v.skill_id=? AND v.state='ACTIVE'", skill)
        if row is None:
            raise ToolFailure(
                f"there is no active skill named {skill!r}; only the owner can approve one",
                reason="SKILL_NOT_ACTIVE",
            )
        return row, self.load(skill, row["version"])

    def audit(self) -> list[dict[str, object]]:
        """Verify every version that could still run or be promoted (B29: tampering revokes)."""
        problems: list[dict[str, object]] = []
        rows = self._db.all(f"{_ROW} WHERE v.state!='REVOKED' ORDER BY v.skill_id, v.rowid")
        for row in rows:
            try:
                self.verified(row["skill_id"], row["version"])
            except SkillTampered as error:
                problems.append(
                    {"name": row["skill_id"], "version": row["version"], "problem": error.message}
                )
        self._note_audit(len(rows))
        return problems

    def _note_audit(self, checked: int | None = None) -> None:
        """Keep what doctor reports: it stays a failure until the owner removes the version."""
        tampered = self._db.all(
            "SELECT skill_id,version FROM skill_packages WHERE revoke_reason LIKE 'TAMPERED%'"
            " ORDER BY skill_id,version LIMIT ?",
            MAX_HISTORY,
        )
        self.last_audit = {
            "checked": self.last_audit["checked"] if checked is None else checked,
            "tampered": [f"{row['skill_id']} {row['version']}" for row in tampered],
        }

    # -- arrival -----------------------------------------------------------------------------

    def stage(
        self,
        package: Package,
        *,
        source: Source,
        provenance: dict[str, object],
        task_id: str | None = None,
        action_id: str | None = None,
    ) -> dict[str, object]:
        """Store a package as QUARANTINED, whoever sent it. Same bytes twice is not an error."""
        skill, version = package.manifest.name, package.manifest.version
        with self._db.tx() as connection:
            existing = self._db.one(f"{_ROW} WHERE v.skill_id=? AND v.version=?", skill, version)
            if existing is not None:
                if existing["package_hash"] == package.hash:
                    return {**summary(existing), "created": False}
                raise Conflict(
                    f"{skill} {version} already exists with different content;"
                    " any change needs a new version number"
                )
            waiting = self._db.one(
                "SELECT count(*) AS n FROM skill_versions v JOIN skill_packages p"
                " ON p.skill_id=v.skill_id AND p.version=v.version"
                " WHERE v.state='QUARANTINED' AND p.source='model'"
            )
            # Only proposals are capped: a task must not be able to fill the store, and its
            # proposals must not be able to keep the owner from adding a skill.
            if source == "model" and waiting is not None and waiting["n"] >= self._max_quarantined:
                raise Conflict(
                    f"{self._max_quarantined} proposed skills are already waiting in quarantine;"
                    " the owner has to review or remove some first"
                )
            manifest_text = package.files[MANIFEST_NAME].decode("utf-8")
            connection.execute(
                "INSERT INTO skill_versions(skill_id,version,manifest_hash,state,manifest_json,"
                "created_utc) VALUES(?,?,?,'QUARANTINED',?,?)",
                (
                    skill,
                    version,
                    sha256(package.files[MANIFEST_NAME]),
                    manifest_text,
                    self._db.now(),
                ),
            )
            connection.execute(
                "INSERT INTO skill_packages(skill_id,version,package_hash,source,"
                "provenance_json,size_bytes) VALUES(?,?,?,?,?,?)",
                (skill, version, package.hash, source, json.dumps(provenance), package.size),
            )
            connection.executemany(
                "INSERT INTO skill_files(skill_id,version,path,sha256,content) VALUES(?,?,?,?,?)",
                [
                    (skill, version, path, sha256(data), data)
                    for path, data in package.files.items()
                ],
            )
            self._emit("skill.staged", skill, version, package.hash, source, task_id, action_id, {})
            return {**summary(self.row(skill, version)), "created": True}

    # -- promotion (owner only) --------------------------------------------------------------

    def record_test(
        self, skill: str, version: str, package_hash: str, report: dict[str, object]
    ) -> dict[str, object]:
        """Keep the test evidence. Passing lifts quarantine; failing puts a version back in it."""
        encoded = json.dumps(report, ensure_ascii=False, sort_keys=True, indent=1).encode()
        artifact_id, digest = self._store_report(encoded)
        passed = report["passed"] is True
        with self._db.tx() as connection:
            row = self.row(skill, version)
            if row["package_hash"] != package_hash:
                raise Conflict(f"{skill} {version} changed while its tests ran")
            state = str(row["state"])
            target = {
                ("QUARANTINED", True): "VALIDATED",
                ("VALIDATED", False): "QUARANTINED",
            }.get((state, passed), state)
            connection.execute(
                "UPDATE skill_versions SET state=?,test_artifact_id=? WHERE skill_id=? AND"
                " version=? AND state=?",
                (target, artifact_id, skill, version, state),
            )
            connection.execute(
                "UPDATE skill_packages SET tested_hash=?,tested_utc=?,tests_passed=?,test_sha256=?"
                " WHERE skill_id=? AND version=?",
                (package_hash, self._db.now(), int(passed), digest, skill, version),
            )
            self._emit(
                "skill.tested",
                skill,
                version,
                package_hash,
                "owner",
                None,
                None,
                {"passed": passed, "artifact_id": artifact_id, "state": target},
            )
            return {**summary(self.row(skill, version)), "test_artifact_id": artifact_id}

    def _store_report(self, data: bytes) -> tuple[str, str]:
        """An artifact with no task: ``skill_versions.test_artifact_id`` is what keeps it."""
        self._artifacts.check_capacity(len(data))
        digest = sha256(data)
        target = self._artifact_root / digest[:2] / digest
        target.parent.mkdir(mode=0o700, exist_ok=True)
        write_private(target, data)
        fsync_directory(target.parent)
        with self._db.tx() as connection:
            row = self._db.one("SELECT id FROM artifacts WHERE sha256=?", digest)
            if row is not None:
                return str(row["id"]), digest
            artifact_id = new_id("art")
            connection.execute(
                "INSERT INTO artifacts(id,sha256,storage_path,size_bytes,mime,created_utc,"
                "retention_class) VALUES(?,?,?,?,'application/json',?,'SKILL')",
                (artifact_id, digest, f"{digest[:2]}/{digest}", len(data), self._db.now()),
            )
            return artifact_id, digest

    def test_report(self, row: sqlite3.Row) -> dict[str, object] | None:
        """The stored evidence, or None when there is none or it no longer verifies."""
        artifact_id = row["test_artifact_id"]
        if artifact_id is None:
            return None
        try:
            data = self._artifacts.read(str(artifact_id), limit=4 * 1024 * 1024)
        except NotFound, StorageError:
            return None
        if sha256(data) != row["test_sha256"]:
            return None
        report: dict[str, object] = json.loads(data)
        return report

    def _require_passing_tests(self, row: sqlite3.Row) -> None:
        report = self.test_report(row)
        if (
            report is None
            or row["tests_passed"] != 1
            or row["tested_hash"] != row["package_hash"]
            or report.get("hash") != row["package_hash"]
            or report.get("passed") is not True
        ):
            raise Conflict(
                f"{row['skill_id']} {row['version']} has no passing test evidence for this hash;"
                " run its tests first"
            )

    def _baseline(self, skill: str, version: str) -> sqlite3.Row | None:
        """What a version is compared with: the active one, else the last approved, else older."""
        return self._db.one(
            f"{_ROW} WHERE v.skill_id=? AND v.version!=? ORDER BY v.state='ACTIVE' DESC,"
            " p.activated_utc IS NOT NULL DESC, p.activated_utc DESC, v.rowid DESC LIMIT 1",
            skill,
            version,
        )

    def _manifest_of(self, row: sqlite3.Row) -> Manifest | None:
        """The manifest as stored, for display and comparison. Parsed once per version."""
        key = str(row["package_hash"])
        if key not in self._parsed:
            if len(self._parsed) >= MAX_LISTED:
                self._parsed.clear()
            try:
                self._parsed[key] = parse_manifest(str(row["manifest_json"]).encode())
            except SkillRejected:
                self._parsed[key] = None
        return self._parsed[key]

    def asks_more(self, package: Package) -> tuple[str | None, list[str]]:
        """(version compared with, what this one may do that it could not)."""
        previous = self._baseline(package.manifest.name, package.manifest.version)
        if previous is None or previous["approved_hash"] is None:
            return None, []
        old = self._manifest_of(previous)
        if old is None:
            return str(previous["version"]), ["everything: the earlier manifest is unreadable"]
        return str(previous["version"]), new_permissions(package.manifest, old)

    def approve(
        self, skill: str, version: str, package_hash: str, *, accept_new_permissions: bool
    ) -> dict[str, object]:
        """Make exactly this hash the active version. Everything is re-checked first."""
        row = self.row(skill, version)
        if not secrets.compare_digest(str(row["package_hash"]), package_hash):
            raise Forbidden(f"that is not the hash of {skill} {version}; nothing was approved")
        if row["state"] != "VALIDATED":
            raise Conflict(
                f"{skill} {version} is {row['state']}; only a version whose tests passed"
                " (VALIDATED) can be approved"
            )
        package = self.verified(skill, version)
        self._require_passing_tests(row)
        compared, extra = self.asks_more(package)
        if extra and not accept_new_permissions:
            raise Forbidden(
                f"{skill} {version} asks for more than {compared}: {'; '.join(extra)}."
                " Approve again and grant the new permissions explicitly",
                new_permissions=extra,
            )
        with self._db.tx() as connection:
            replaced = self._db.one(
                "SELECT version FROM skill_versions WHERE skill_id=? AND state='ACTIVE'", skill
            )
            connection.execute(
                "UPDATE skill_versions SET state='DEPRECATED' WHERE skill_id=? AND state='ACTIVE'",
                (skill,),
            )
            changed = connection.execute(
                "UPDATE skill_versions SET state='ACTIVE' WHERE skill_id=? AND version=?"
                " AND state='VALIDATED'",
                (skill, version),
            ).rowcount
            if changed != 1:
                raise Conflict(f"{skill} {version} changed state during approval")
            now = self._db.now()
            connection.execute(
                "UPDATE skill_packages SET approved_hash=?,approved_utc=?,activated_utc=?"
                " WHERE skill_id=? AND version=?",
                (package.hash, now, now, skill, version),
            )
            self._emit(
                "skill.activated",
                skill,
                version,
                package.hash,
                "owner",
                None,
                None,
                {"replaced": replaced["version"] if replaced else None, "granted": extra},
            )
            return summary(self.row(skill, version))

    def rollback(self, skill: str, version: str | None) -> dict[str, object]:
        """Point back at an earlier approved version. No file of either version changes."""
        if version is None:
            target = self._db.one(
                f"{_ROW} WHERE v.skill_id=? AND v.state='DEPRECATED' AND p.approved_hash IS NOT"
                " NULL ORDER BY p.activated_utc DESC, v.rowid DESC LIMIT 1",
                skill,
            )
            if target is None:
                self.pick(skill, None)
                raise Conflict(f"{skill} has no earlier approved version to roll back to")
        else:
            target = self.row(skill, version)
        if target["state"] != "DEPRECATED" or target["approved_hash"] != target["package_hash"]:
            raise Conflict(
                f"{skill} {target['version']} is {target['state']}; only a version that was"
                " approved before and not revoked can be rolled back to"
            )
        package = self.verified(skill, target["version"])
        self._require_passing_tests(target)
        with self._db.tx() as connection:
            current = self._db.one(
                "SELECT version FROM skill_versions WHERE skill_id=? AND state='ACTIVE'", skill
            )
            connection.execute(
                "UPDATE skill_versions SET state='DEPRECATED' WHERE skill_id=? AND state='ACTIVE'",
                (skill,),
            )
            connection.execute(
                "UPDATE skill_versions SET state='ACTIVE' WHERE skill_id=? AND version=?",
                (skill, target["version"]),
            )
            connection.execute(
                "UPDATE skill_packages SET activated_utc=? WHERE skill_id=? AND version=?",
                (self._db.now(), skill, target["version"]),
            )
            self._emit(
                "skill.rolled_back",
                skill,
                str(target["version"]),
                package.hash,
                "owner",
                None,
                None,
                {"from": current["version"] if current else None},
            )
            return summary(self.row(skill, target["version"]))

    def revoke(self, skill: str, version: str | None, reason: str) -> dict[str, object]:
        """Stop a version for good (RB08). Returns everything that ran it."""
        if version is None:
            row = self._db.one(f"{_ROW} WHERE v.skill_id=? AND v.state='ACTIVE'", skill)
            if row is None:
                self.pick(skill, None)
                raise Conflict(f"{skill} has no active version; name the version to revoke")
        else:
            row = self.row(skill, version)
        self._revoke(row, reason, "owner")
        chosen = str(row["version"])
        return {**summary(self.row(skill, chosen)), "uses": self.uses(skill, chosen)}

    def _revoke(self, row: sqlite3.Row, reason: str, actor: str) -> None:
        if row["state"] == "REVOKED":
            return
        skill, version = str(row["skill_id"]), str(row["version"])
        with self._db.tx() as connection:
            connection.execute(
                "UPDATE skill_versions SET state='REVOKED' WHERE skill_id=? AND version=?",
                (skill, version),
            )
            connection.execute(
                "UPDATE skill_packages SET revoked_utc=?,revoke_reason=? WHERE skill_id=?"
                " AND version=?",
                (self._db.now(), reason, skill, version),
            )
            self._emit(
                "skill.revoked",
                skill,
                version,
                str(row["package_hash"]),
                actor,
                None,
                None,
                {"reason": reason, "was": row["state"]},
            )
        log(_logger, logging.WARNING, "skill.revoked", skill=skill, version=version, actor=actor)
        self._note_audit()

    def remove(self, skill: str, version: str) -> dict[str, object]:
        """Delete a version's files. The record of who ran it stays."""
        with self._db.tx() as connection:
            row = self.row(skill, version)
            if row["state"] == "ACTIVE":
                raise Conflict(f"{skill} {version} is active; revoke it or roll back first")
            connection.execute(
                "DELETE FROM skill_versions WHERE skill_id=? AND version=?", (skill, version)
            )
            self._emit(
                "skill.removed",
                skill,
                version,
                str(row["package_hash"]),
                "owner",
                None,
                None,
                {"was": row["state"], "manifest_sha256": row["manifest_hash"]},
            )
        return {"name": skill, "version": version, "hash": row["package_hash"], "removed": True}

    # -- use (RB08) --------------------------------------------------------------------------

    def record_use(
        self, task_id: str, action_id: str, skill: str, version: str, package_hash: str
    ) -> None:
        with self._db.tx() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO skill_uses(action_id,task_id,skill_id,version,package_hash,"
                "used_utc) VALUES(?,?,?,?,?,?)",
                (action_id, task_id, skill, version, package_hash, self._db.now()),
            )

    def pinned(self, task_id: str, skill: str) -> str | None:
        """The hash this task already ran, so a skill cannot change under it (B10)."""
        row = self._db.one(
            "SELECT package_hash FROM skill_uses WHERE task_id=? AND skill_id=?"
            " ORDER BY rowid DESC LIMIT 1",
            task_id,
            skill,
        )
        return None if row is None else str(row["package_hash"])

    def uses(self, skill: str, version: str | None) -> list[dict[str, object]]:
        rows = self._db.all(
            "SELECT u.*,a.state AS action_state,a.effect,t.state AS task_state,t.scope_id,"
            "t.objective_json FROM skill_uses u JOIN actions a ON a.id=u.action_id"
            " JOIN tasks t ON t.id=u.task_id WHERE u.skill_id=? AND (? IS NULL OR u.version=?)"
            " ORDER BY u.rowid DESC LIMIT ?",
            skill,
            version,
            version,
            MAX_LISTED,
        )
        return [
            {
                "task_id": row["task_id"],
                "action_id": row["action_id"],
                "version": row["version"],
                "hash": row["package_hash"],
                "used_utc": row["used_utc"],
                "action_state": row["action_state"],
                "effect": row["effect"],
                "task_state": row["task_state"],
                "scope_id": row["scope_id"],
                "objective": str(json.loads(row["objective_json"]).get("original_text", ""))[
                    :OBJECTIVE_CHARS
                ],
            }
            for row in rows
        ]

    # -- review ------------------------------------------------------------------------------

    def describe(self, skill: str, version: str | None) -> dict[str, object]:
        """Everything the owner needs to decide, including what changed since the last version."""
        row = self.pick(skill, version)
        chosen = str(row["version"])
        try:
            package: Package | None = self.verified(skill, chosen)
        except SkillTampered:
            package, row = None, self.row(skill, chosen)
        result: dict[str, object] = {
            **summary(row),
            "intact": package is not None,
            "manifest_sha256": row["manifest_hash"],
            "size_bytes": row["size_bytes"],
            "provenance": json.loads(row["provenance_json"]),
            "tests": self.test_report(row),
            "test_artifact_id": row["test_artifact_id"],
            "history": self._history(skill, chosen),
            "uses": len(self.uses(skill, chosen)),
        }
        if package is None:
            return result
        previous = self._baseline(skill, chosen)
        old: dict[str, bytes] = {}
        if previous is not None:
            try:
                old = dict(self.load(skill, previous["version"]).files)
            except SkillTampered:
                previous = None
        compared, extra = self.asks_more(package)
        return {
            **result,
            "manifest": package.manifest.model_dump(mode="json", by_alias=True),
            "permissions": package.manifest.permissions(),
            "files": [
                {"path": path, "sha256": sha256(data), "size": len(data)}
                for path, data in sorted(package.files.items())
            ],
            "previous": previous["version"] if previous is not None else None,
            "new_permissions": extra if compared is not None else [],
            "diff": diff(old, package.files),
        }

    def _history(self, skill: str, version: str) -> list[dict[str, object]]:
        rows = self._db.all(
            "SELECT seq,kind,created_utc,payload_json FROM events WHERE kind LIKE 'skill.%'"
            " AND json_extract(payload_json,'$.skill')=?"
            " AND json_extract(payload_json,'$.version')=? ORDER BY seq DESC LIMIT ?",
            skill,
            version,
            MAX_HISTORY,
        )
        return [
            {"seq": row["seq"], "event": row["kind"], "utc": row["created_utc"]}
            | json.loads(row["payload_json"])
            for row in rows
        ]

    def _emit(
        self,
        kind: str,
        skill: str,
        version: str,
        package_hash: str,
        actor: str,
        task_id: str | None,
        action_id: str | None,
        detail: dict[str, object],
    ) -> None:
        payload = {"skill": skill, "version": version, "hash": package_hash, "actor": actor}
        self._tasks.emit(kind, payload | detail, task_id=task_id, action_id=action_id)
