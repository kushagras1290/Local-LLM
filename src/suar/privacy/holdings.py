"""The one list of what SUAR stores, and how each part is exported and purged.

A feature that adds a table adds one ``Holding`` line to ``HOLDINGS`` (and a folder adds one
``Folder`` line to ``FOLDERS``). Nothing else has to change: the export, every purge and the
"what do you hold" listing are driven by these two tuples. ``tests/integration/test_privacy.py``
fails while a table in the database is missing here, so a merge cannot forget one.

``task`` and ``scope`` are SQL conditions over two temporary tables the purge fills first:
``temp.purge_tasks(id)``, ``temp.purge_actions(id)`` and ``temp.purge_scopes(id)``. Rows are
removed in the order of this tuple, children before parents.
"""

# ruff: noqa: S608 - the SQL fragments below are constants of this file; no input reaches them
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Kind = Literal["task", "scope", "shared", "system", "derived"]

TASKS = "IN (SELECT id FROM temp.purge_tasks)"
ACTIONS = "IN (SELECT id FROM temp.purge_actions)"
SCOPES = "IN (SELECT id FROM temp.purge_scopes)"
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,62}$")


@dataclass(frozen=True, slots=True)
class Holding:
    table: str
    what: str
    # task: removed with its task. scope: removed with its scope. shared: removed once nothing
    # else refers to it (see purge._collect). system: kept until "everything". derived: an index
    # rebuilt from other rows; never exported.
    kind: Kind
    task: str = ""
    scope: str = ""
    # Set this column to NULL instead of deleting the row (the row belongs to something kept).
    detach: str = ""
    # Timestamp column: rows that belong to no task and are older than the cutoff go in a
    # purge by age.
    age: str = ""
    # Columns left out of an export: single-use credentials, not data about the owner.
    withheld: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in (self.table, *self.withheld, *filter(None, (self.detach, self.age))):
            if not _NAME.match(name):
                raise ValueError(f"not a plain SQL name: {name!r}")


@dataclass(frozen=True, slots=True)
class Folder:
    name: str
    what: str
    # How it is found: a path under the SUAR home, "logs" for the log folder, or a glob.
    where: str
    exported: bool
    # Whether a purge of single tasks can clean it (otherwise only "everything" removes it).
    note: str


HOLDINGS: tuple[Holding, ...] = (
    Holding(
        "skill_uses",
        "which skill a task used",
        "task",
        task=f"task_id {TASKS} OR action_id {ACTIONS}",
    ),
    Holding(
        "desktop_elements",
        "the controls seen in another app's window",
        "task",
        task=f"snapshot_id IN (SELECT id FROM desktop_snapshots WHERE task_id {TASKS})",
    ),
    Holding(
        "desktop_snapshots",
        "what another app's window showed",
        "task",
        task=f"task_id {TASKS} OR action_id {ACTIONS}",
    ),
    Holding(
        "desktop_captures",
        "the record of screen captures",
        "task",
        task=f"task_id {TASKS} OR action_id {ACTIONS}",
    ),
    Holding(
        "adapt_examples", "training examples taken from tasks", "task", task=f"task_id {TASKS}"
    ),
    Holding(
        "coding_cycles",
        "each attempt of a delegated coding run",
        "task",
        task=f"run_id IN (SELECT id FROM coding_runs WHERE task_id {TASKS})",
    ),
    Holding("coding_runs", "delegated coding runs", "task", task=f"task_id {TASKS}"),
    Holding(
        "dep_capabilities",
        "dependencies installed and verified",
        "task",
        task=f"task_id {TASKS} OR action_id {ACTIONS}",
    ),
    Holding("dep_plans", "dependency install plans", "task", task=f"task_id {TASKS}"),
    Holding(
        "events",
        "the journal of what happened in each task",
        "task",
        task=f"task_id {TASKS} OR action_id {ACTIONS}",
        age="created_utc",
    ),
    Holding(
        "reservation_actions",
        "which action a budget reservation was for",
        "task",
        task=f"action_id {ACTIONS} OR reservation_id IN"
        f" (SELECT id FROM budget_reservations WHERE task_id {TASKS})",
    ),
    Holding("budget_reservations", "budget held for an action", "task", task=f"task_id {TASKS}"),
    Holding("budgets", "limits and spending per task", "task", task=f"task_id {TASKS}"),
    Holding("task_follows", "which message followed which", "task", task=f"task_id {TASKS}"),
    Holding(
        "step_thoughts", "the model's reasoning for each step", "task", task=f"task_id {TASKS}"
    ),
    Holding("lessons", "what you told SUAR about how you like things", "system"),
    Holding("archived_tasks", "which tasks you archived", "task", task=f"task_id {TASKS}"),
    Holding("budget_grants", "extra budget the owner granted", "task", task=f"task_id {TASKS}"),
    Holding(
        "approval_details",
        "the preview the owner was shown for an approval",
        "task",
        task=f"action_id {ACTIONS} OR approval_id IN"
        f" (SELECT id FROM approvals WHERE task_id {TASKS})",
    ),
    Holding(
        "artifact_refs",
        "which stored files belong to which task",
        "task",
        task=f"task_id {TASKS} OR action_id {ACTIONS}",
    ),
    Holding("task_evidence", "the passages a task may cite", "task", task=f"task_id {TASKS}"),
    Holding(
        "action_details",
        "hashes that bind an action to its tool and arguments",
        "task",
        task=f"task_id {TASKS} OR action_id {ACTIONS}",
    ),
    Holding(
        "actions",
        "every tool call: arguments (secrets already removed) and receipt",
        "task",
        task=f"id {ACTIONS}",
    ),
    Holding(
        "standing_allows",
        "tools you chose to always allow in a folder",
        "scope",
        scope=f"scope_id {SCOPES}",
    ),
    Holding(
        "approvals",
        "approval requests and the owner's decisions",
        "task",
        task=f"task_id {TASKS}",
        withheld=("nonce",),
    ),
    Holding(
        "attempts",
        "each run of a task by a worker",
        "task",
        task=f"task_id {TASKS}",
        withheld=("lease_token",),
    ),
    Holding(
        "claim_evidence",
        "which passage supports which claim",
        "task",
        task=f"claim_id IN (SELECT id FROM claims WHERE task_id {TASKS})",
    ),
    Holding("claims", "claims made in a report", "task", task=f"task_id {TASKS}"),
    Holding("research_questions", "research questions of a task", "task", task=f"task_id {TASKS}"),
    Holding(
        "task_questions",
        "questions asked of the owner, and answers",
        "task",
        task=f"task_id {TASKS}",
    ),
    Holding("notes", "the model's working notes for a task", "task", task=f"task_id {TASKS}"),
    Holding("reports", "the final report of a task", "task", task=f"task_id {TASKS}"),
    Holding(
        "task_links",
        "which task is a retry of which",
        "task",
        task=f"task_id {TASKS} OR retry_of {TASKS}",
    ),
    Holding("model_runs", "local model run records", "task", task=f"task_id {TASKS}"),
    Holding(
        "schedule_run_details",
        "why each scheduled run happened",
        "scope",
        scope=f"schedule_id IN (SELECT id FROM schedules WHERE scope_id {SCOPES})",
    ),
    Holding(
        "schedule_runs",
        "which occurrence of a schedule started which task",
        "scope",
        task=f"task_id {TASKS}",
        detach="task_id",
        scope=f"schedule_id IN (SELECT id FROM schedules WHERE scope_id {SCOPES})",
    ),
    Holding("tasks", "each task: objective, state and deadlines", "task", task=f"id {TASKS}"),
    # No condition: the database forbids deleting this while its memory exists, and removes it
    # along with the memory.
    Holding("memory_trust", "who vouched for each memory", "scope"),
    Holding(
        "memory_vectors",
        "search vectors made from memory text",
        "scope",
        scope=f"memory_id IN (SELECT id FROM memories WHERE scope_id {SCOPES})",
    ),
    Holding("memories", "remembered facts and preferences", "scope", scope=f"scope_id {SCOPES}"),
    Holding(
        "schedule_details",
        "what each schedule does",
        "scope",
        scope=f"schedule_id IN (SELECT id FROM schedules WHERE scope_id {SCOPES})",
    ),
    Holding(
        "schedule_watches",
        "files and pages being watched",
        "scope",
        scope=f"schedule_id IN (SELECT id FROM schedules WHERE scope_id {SCOPES})",
    ),
    Holding("schedules", "recurring tasks", "scope", scope=f"scope_id {SCOPES}"),
    Holding("scopes", "authorizations the owner granted", "scope", scope=f"id {SCOPES}"),
    Holding("media_segments", "text read out of media and documents", "shared"),
    Holding("media_layers", "which parts of a file were read, and how", "shared"),
    Holding("media_spans", "where a quoted passage sits in a file", "shared"),
    Holding("media_sources", "which source came from which file", "shared"),
    Holding("media_files", "files already recognised", "shared"),
    Holding("media_items", "media and documents that were read", "shared"),
    Holding("evidence", "quoted passages from sources", "shared"),
    Holding("web_cache", "cached search results and pages", "shared", age="stored_utc"),
    Holding("sources", "pages and files that were read", "shared"),
    Holding("artifacts", "the index of stored files", "shared"),
    Holding("skill_packages", "installed skill packages", "system"),
    Holding("skill_files", "files of installed skills", "system"),
    Holding("skill_versions", "installed skill versions", "system"),
    Holding("adapt_jobs", "local training runs", "system"),
    Holding("adapt_adapters", "trained adapters", "system"),
    Holding("adapt_evaluations", "adapter evaluations", "system"),
    Holding("adapt_activations", "which adapter was active when", "system"),
    Holding("mcp_servers", "approved MCP servers and their pinned tools", "system"),
    Holding("provider_health", "whether each search provider answered", "system"),
    Holding("meta", "holds and settings of the database itself", "system"),
    Holding("schema_migrations", "which schema changes were applied", "system"),
    Holding("memory_fts", "search index over memories", "derived"),
)

# Internal tables of SQLite and of the search index: no rows of their own to declare.
INTERNAL = re.compile(r"^(sqlite_.*|memory_fts_(data|idx|content|docsize|config))$")

FOLDERS: tuple[Folder, ...] = (
    Folder(
        "artifacts",
        "stored files: snapshots for undo, fetched pages, tool logs",
        "data/artifacts",
        exported=True,
        note="files no task refers to any more are deleted in the same purge",
    ),
    Folder(
        "staging",
        "scratch folders of running actions",
        "staging",
        exported=False,
        note="the scratch folder of a purged action is deleted",
    ),
    Folder(
        "adapters",
        "weights trained from the owner's examples",
        "adapters",
        exported=False,
        note="a purge does not untrain them; only 'everything' removes them",
    ),
    Folder(
        "worktrees",
        "working copies made for delegated coding",
        "worktrees",
        exported=False,
        note="the working copy of a purged run is deleted",
    ),
    Folder(
        "logs",
        "supervisor logs (secrets removed when written)",
        "logs",
        exported=True,
        note="lines naming a purged task are removed when the supervisor is stopped;"
        " otherwise they stay until the log expires",
    ),
    Folder(
        "diagnostics",
        "diagnostics bundles made with 'suar diagnose'",
        "diagnostics",
        exported=False,
        note="a bundle naming a purged task is deleted only with --copies",
    ),
    Folder(
        "backups",
        "snapshots made with 'suar backup create'",
        "backups",
        exported=False,
        note="a snapshot cannot be edited; one that holds purged records is deleted whole"
        " with --copies, or stays and is listed",
    ),
    Folder(
        "replaced",
        "the data folder kept aside by 'suar backup restore'",
        "data.replaced-*",
        exported=False,
        note="as for backups",
    ),
)


def declared() -> dict[str, Holding]:
    return {holding.table: holding for holding in HOLDINGS}
