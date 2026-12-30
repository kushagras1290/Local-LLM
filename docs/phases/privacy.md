# Privacy export and purge (RB13)

Three owner commands. None is a tool: the model cannot export or purge, and `suar` is a
forbidden program for every task (`tests/security/test_privacy.py`).

```sh
suar privacy holdings [--json]          # what is stored, and how each part is removed
suar privacy export DIR [--no-logs]     # everything, into a new private folder
suar privacy purge --task ID [--task ID ...]   [--copies] [--dry-run] [--yes] [--json]
suar privacy purge --scope ID                  # its tasks, memories, schedules and the grant
suar privacy purge --older-than DAYS           # tasks finished before then
suar privacy purge --everything                # all stored data; SUAR must be stopped
```

## Export

Read-only; works with the supervisor running or stopped. `DIR` must be new or empty, outside
SUAR's folders, and not a link. Folders are created 0700, files 0600.

| Path | Content |
|---|---|
| `database/<table>.jsonl` | every row of every table, one JSON object per line, read in one snapshot; columns ending in `_json` are expanded |
| `artifacts/<aa>/<sha256>` | every stored file, verified against its hash while copying |
| `reports/<task>.md` | each task report as Markdown |
| `config/config.toml`, `logs/*` | settings and logs |
| `manifest.json` | counts per table, size and SHA-256 of every file, what is left out |

No secrets: stored text passes `suar.redaction` again, `approvals.nonce` and
`attempts.lease_token` are withheld, and `run/token` is never copied. Not included: backups,
set-aside data folders and diagnostics bundles (older copies of the same records; listed in the
manifest), staging, model files. The command verifies the folder against its manifest before
it reports success. Artifact files are copied byte for byte and are not scanned.

## Purge

A purge is shown before it runs. `privacy.plan` performs the whole deletion inside a
transaction, records what went, and rolls back; its digest is the confirmation token.
`privacy.purge` must reproduce that digest before it commits, so what is removed is exactly what
was shown. If a task finishes in between, the purge is refused (`PLAN_CHANGED`). The command
line asks the owner to type a phrase (`purge 3 tasks`, `purge scope work`, `erase everything`);
`--yes` skips the question; with no terminal and no `--yes` nothing is removed.

Rules:

- Only finished tasks. A task that is queued, running or waiting is refused (`TASK_ACTIVE`);
  cancel it first. A purge by age skips such tasks.
- While an incident hold is on (`suar diagnose hold on`) every purge is refused.
- Rows that belong to the task go: journal, actions and receipts, approvals, budgets, notes,
  questions, report, claims, artifact references, model run records. A schedule's run record
  stays with its task link cleared.
- Shared rows go only after the reference check. A passage, source or stored file that another
  kept task still uses stays, and the plan says how many. Cached pages and searches made while
  the task ran are dropped.
- A scope purge also removes the scope's memories (and rewrites the memory search index), its
  schedules, and the grant itself.
- Stored files are deleted in the same command, not after the usual grace period. Then the
  database is rebuilt (`VACUUM`) and the write-ahead log emptied, so the text is gone from the
  database files, not only from the tables. Tests search the files for it.
- One journal event `privacy.purged` records the kind and the counts, never the ids.

With the supervisor running, the purge goes through it (IPC `privacy.plan`, `privacy.purge`)
and blocks it for the length of the rebuild. Stopped, the command takes the supervisor lock and
works on the files directly.

### What older copies still contain

A purge cannot edit a backup: snapshots are verified by hash. So the plan and the result state,
for each one, how many of the purged tasks it still holds.

| Copy | Without `--copies` | With `--copies` |
|---|---|---|
| Backups (`backups/*`) | kept; listed with the number of purged tasks each holds | each one holding a purged task is deleted whole |
| Data set aside by a restore (`data.replaced-*`) | same | same |
| Diagnostics bundles | kept; listed if they name a purged task | deleted if they name one |
| Logs | supervisor stopped: lines naming a purged task are removed. Running: counted and reported; they expire with the log retention (30 days by default) | same |

A copy that cannot be read is treated as holding the records. Restoring an older backup brings
purged records back; the command says so. Backups have no automatic expiry in this build:
they stay until the owner deletes them.

Not SUAR's to purge: files a task wrote into the owner's folders, files moved to the Trash,
anything a task sent to an outside service, and the freed blocks of the disk itself (APFS and
flash storage do not guarantee overwriting).

### Everything

`--everything` needs the supervisor stopped. It deletes the data folder, staging, backups,
bundles, set-aside data, the logs and the start history. It keeps `config.toml` and `run/`.
Links are removed, never followed. `scripts/uninstall.sh --purge-data` removes the whole home
instead.

## Adding a feature's table (the merge hook)

All of the above is driven by two tuples in `src/suar/privacy/holdings.py`:

```python
Holding("voice_clips", "recorded voice commands", "task", task=f"task_id {TASKS}"),
Folder("voice", "audio files", "data/voice", exported=False, note="..."),
```

`kind` is `task` (removed with its task), `scope` (with its scope), `shared` (after reference
checks; needs code in `purge._collect`), `system` (kept until "everything") or `derived` (an
index, never exported). `task` and `scope` are SQL conditions over `temp.purge_tasks`,
`temp.purge_actions` and `temp.purge_scopes`. Order matters: children before parents.

`tests/integration/test_privacy.py::test_every_table_is_declared_with_a_way_to_purge_it` fails
while any table in the database has no line, or has a `task_id` column and no task condition.
An undeclared table is still exported (and reported as undeclared) but no purge touches it.

If a table that refers to purged records has no line, the purge fails as a whole with
`HOLDING_NOT_DECLARED` and removes nothing (the foreign key stops it).

### Tables added by phases merged after this copy was made

Read from the main tree's migrations 009-016 on 2026-12-28. These lines are **drafts: not run**,
because this copy does not contain those tables. Column names must be checked against each
migration. Put each child before the table it refers to.

| Table | Suggested rule |
|---|---|
| `skill_uses` | task: `task_id {TASKS} OR action_id {ACTIONS}`, before `actions` |
| `skill_files`, `skill_packages` | system (they belong to an installed skill version) |
| `schedule_details`, `schedule_watches`, `schedule_run_details` | scope: `schedule_id IN (SELECT id FROM schedules WHERE scope_id {SCOPES})`, before `schedule_runs` and `schedules` |
| `memory_trust`, `memory_vectors` | scope: `memory_id IN (SELECT id FROM memories WHERE scope_id {SCOPES})`, before `memories`. `memory_vectors` is an index of memory text and must not outlive the memory |
| `desktop_elements` | task: `snapshot_id IN (SELECT id FROM desktop_snapshots WHERE task_id {TASKS})`, before `desktop_snapshots` |
| `desktop_snapshots`, `desktop_captures` | task: `task_id {TASKS} OR action_id {ACTIONS}`, before `actions`. Add `desktop_captures.artifact_id` to the artifact candidates in `purge._candidates` |
| `adapt_examples` | task: `task_id {TASKS}` (training examples taken from a task) |
| `adapt_jobs`, `adapt_adapters`, `adapt_evaluations`, `adapt_activations` | system. They refer to `model_runs`; a `model_runs` row with a task id that a job still uses will stop the purge until the adapt phase decides whether the run is detached or removed |
| `coding_cycles` | task: `run_id IN (SELECT id FROM coding_runs WHERE task_id {TASKS})`, before `coding_runs` |
| `coding_runs` | task: `task_id {TASKS}`. Add `diff_artifact` to the artifact candidates |
| `dep_capabilities`, `dep_plans` | task: `task_id {TASKS} OR action_id {ACTIONS}` / `task_id {TASKS}` |
| `media_items`, `media_files`, `media_layers`, `media_segments`, `media_sources`, `media_spans` | shared. Three of them refer to `sources`: add `NOT EXISTS` clauses for them to the source deletion in `purge._collect`, or a source that media still uses will stop the purge |

## Tests

```sh
export PYTHONPATH=$PWD/src:$PWD/tests
.venv/bin/pytest -p no:cacheprovider tests/integration/test_privacy.py   # 8
.venv/bin/pytest -p no:cacheprovider tests/security/test_privacy.py      # 9
```
