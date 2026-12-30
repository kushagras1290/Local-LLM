# Skills (P5-03)

A skill is a small, tested, versioned program that the owner has approved, so that a later task
can reuse it instead of solving the same problem again. This page covers what the feature does,
how the owner drives it, what it refuses to do, and how to recover when something goes wrong.

Manual sections: B29 (lifecycle), B10 (version binding), C04/C07 (process and sandbox),
E05 (supply chain), F09 (reuse), RB08 (revocation), R06, R11, R15.

## What it does

- **A skill is a directory**: `manifest.json` plus the files the manifest lists. Its identity is
  one hash over the manifest and every file. One changed byte is a different hash, and a
  different hash is a new version that starts again in quarantine.
- **Every skill arrives in quarantine**, whoever brought it: the owner, a download, or a task.
  Nothing in it runs when it is added.
- **Its own tests run in the sandbox** against a private copy: no owner files, no writes outside
  the copy, no network unless the manifest declares it and the owner allows it for that test run.
- **Only the owner activates it**, by typing the exact hash that was tested. A task can propose a
  skill; no tool can test, approve, roll back, revoke or remove one.
- **An active skill runs through one tool, `skill.run`.** Before it runs, the owner's policy sees
  the skill's real effect class, name, version, hash, inputs and the files it would touch. The
  run gets the scope or the manifest, whichever is narrower.
- **The stored bytes are checked before every use.** A changed file, a changed state or a
  changed approval revokes the version and the run is refused.
- **Revocation is immediate** and lists every task and action that used the skill.

### States

| State | Meaning | Can run |
|---|---|---|
| `QUARANTINED` | Just added, or its tests failed | no |
| `VALIDATED` | Its tests passed for this hash; waiting for the owner | no |
| `ACTIVE` | The owner approved this exact hash; one per skill name | yes |
| `DEPRECATED` | Was active, replaced by a newer version; a rollback target | no |
| `REVOKED` | Withdrawn by the owner, or tampering was found; final | no |

States, files, approvals and uses are rows in the state database, so they survive a restart and
are in every database backup.

### Who wrote it

| Source | How it got here | Description shown to the planner |
|---|---|---|
| `owner` | `suar skill add DIR --mine` | yes |
| `external` | `suar skill add DIR` (the default) | no |
| `model` | a task called `skill.propose` | no |

The description of a skill the owner did not write is untrusted text. The planner is told only
its name, version and input names. The text is still reachable as data through `skill.find`,
marked `description_written_by_owner: false`.

## How the owner uses it

### 1. Write the skill

```
my-skill/
  manifest.json
  run.sh
  fixtures/three.txt
```

```json
{
  "schema_version": 1,
  "name": "text.count",
  "version": "1.0.0",
  "description": "Count the lines of a text file.",
  "tags": ["text", "count"],
  "inputs": {
    "type": "object",
    "properties": {"source": {"type": "string"}},
    "required": ["source"]
  },
  "output": "text",
  "run": {"interpreter": "sh", "script": "run.sh"},
  "effect": "READ",
  "capabilities": [],
  "network": {"enabled": false, "hosts": []},
  "files": {"read": ["source"], "write": []},
  "package": ["run.sh", "fixtures/three.txt"],
  "tests": [
    {
      "name": "three_lines",
      "inputs": {"source": "fixtures/three.txt"},
      "expect": {"stdout_equals": "3\n"}
    }
  ],
  "timeout_ms": 60000
}
```

```sh
# run.sh
value() { /usr/bin/plutil -extract "$1" raw -o - "$SUAR_SKILL_INPUT"; }
/usr/bin/wc -l < "$(value source)" | /usr/bin/tr -d " "
```

Rules the manifest must meet (anything else is rejected, with the reason):

| Field | Rule |
|---|---|
| `name` | lowercase dotted id, e.g. `csv.normalize` |
| `version` | `x.y.z` |
| `run.interpreter` | `sh`, `bash`, `zsh` or `python3` (the system ones); `run.script` must be in `package` |
| `effect` | `READ`, `REVERSIBLE`, `IRREVERSIBLE` or `EXTERNAL`. `READ` may not declare write files. `EXTERNAL` must declare network |
| `inputs` | an object of `string`, `integer`, `boolean` or `array` properties; no undeclared input is accepted at run time |
| `files.read`, `files.write` | names of string inputs that carry a path. These are the only owner files a run can reach. Write implies read |
| `network` | `enabled` plus the exact hosts; no bare `*` |
| `capabilities` | extra capabilities the scope must also grant |
| `package` | every file except `manifest.json`. A file on disk that is not listed, or listed but missing, rejects the skill |
| `tests` | at least one. Path inputs in a test are relative and point into the private copy |
| `output` | `text`, or `json` (the run fails unless it prints one JSON document of at most 64 KiB) |

A package is also rejected for: a path that leaves its directory, an absolute path, a symbolic
link, a hard-linked file, a special file, more than 4 directory levels, too many or too large
files (see settings), duplicate keys in the manifest, unknown manifest keys, and anything that
looks like a credential in any file.

A run receives its inputs as JSON in the file named by `SUAR_SKILL_INPUT` (path inputs already
resolved), its own private copy in `SUAR_SKILL_DIR`, and a minimal environment. The copy is
thrown away after the run.

### 2. Add, test, read, approve

```
suar skill add ~/my-skill --mine       # stored as QUARANTINED; prints the hash
suar skill test text.count             # runs its tests in the sandbox; VALIDATED when all pass
suar skill show text.count             # permissions, files, test result, diff against the previous version
suar skill approve text.count 1.0.0 <hash>
```

`approve` refuses a hash that is not the stored one, a version whose tests did not pass for that
hash, and a version that asks for more than the one it replaces (a higher effect class, network,
new hosts, new write files, new capabilities) unless `--grant-new-permissions` is given. `show`
lists those additions under "new permissions".

Tests of a skill that declares network run without it unless the owner passes
`suar skill test NAME --network`.

### 3. Let tasks use it

A task's scope must list the capability `skill.run` (and `skill.find` to search, `skill.propose`
to propose), plus anything the manifest names under `capabilities`:

```
suar scope grant demo --root ~/work --capability skill.run --capability skill.find
```

The planner is shown at most `shown` (default 3) matching active skills per objective. A step is
`skill.run {"skill": "text.count", "inputs": {"source": "/abs/path"}}`. Policy then decides as
for any other tool: a path outside the scope's roots or a sensitive path asks the owner, a
`READ`-only scope asks before a writing skill, a scope without network refuses a network skill.
The approval is bound to the exact hash; if the active version changes while the owner is
deciding, the approval is void and the owner is asked again. A task that already ran one version
of a skill never silently continues with another (`SKILL_VERSION_CHANGED`).

### 4. Keep it under control

```
suar skill list                         # every version and its state
suar skill uses text.count              # every task and action that ran it
suar skill revoke text.count --reason "wrong totals"
suar skill rollback text.count          # back to the last approved version
suar skill remove text.count 1.0.0      # delete a version that is not active
```

All commands: `add DIR [--mine]`, `list`, `show NAME [--version V] [--json]`,
`test NAME [--version V] [--network]`, `approve NAME VERSION HASH [--grant-new-permissions]`,
`revoke NAME [--version V] [--reason TEXT] [--keep-running]`, `rollback NAME [--to VERSION]`,
`remove NAME VERSION`, `uses NAME [--version V]`. The same operations exist as IPC methods
`skill.add|list|show|test|approve|revoke|rollback|remove|uses` for the app.

### Settings

`config.toml`, section `[features.skills]`. Out-of-range values stop the supervisor at startup.

| Key | Default | Meaning |
|---|---|---|
| `max_files` | 64 | files in one package |
| `max_file_bytes` | 262144 | size of one file |
| `max_package_bytes` | 1048576 | size of a whole package |
| `max_quarantined` | 20 | task proposals that may wait for review at once (the owner's own `add` is not capped) |
| `max_run_seconds` | 300 | ceiling on a run, whatever the manifest asks |
| `test_seconds` | 20 | one test |
| `test_budget_seconds` | 45 | all tests of one `skill test` |
| `shown` | 3 | active skills shown to the planner per objective (0 to 5) |

## What it will not do

- Run a skill that is not `ACTIVE`, or whose stored bytes, state or approval no longer match
  what the owner approved.
- Activate anything because a model, a web page, a file or the skill itself said so. Approval
  exists only as an owner command, and it needs the exact hash.
- Let a skill read the owner's files other than the path inputs it declared, write anywhere but
  its declared write inputs and its throwaway copy, reach the state directory, or use the
  network when the manifest, the configuration or the scope says no.
- Give a skill more than the task's scope: a skill's manifest can only narrow.
- Run a skill in place. The owner's directory is read once at `add`; later edits to it change
  nothing until it is added again as a new version.
- Install dependencies, compile, or fetch anything while adding or testing.
- Show the planner the description of a skill the owner did not write.
- Undo what a skill wrote or sent. Rollback changes which version is active, nothing else.

Known limits, stated plainly:

- **Hosts are not enforced by the kernel.** The sandbox turns network on or off for a run. The
  host list is checked against the scope before the run; a skill with network on could still
  contact another host. Treat "network: enabled" as "this skill can reach the network".
- **System services stay reachable** from a confined process as for every other confined child
  of SUAR. Observed on this Mac: Spotlight (`mdfind`) still returns file paths (names, not
  contents). The login keychain, `osascript` and the process list were not reachable.
- **Path inputs are the grant.** A read input that names a directory gives the skill that whole
  directory. Outside the scope's roots the owner is asked first and sees the exact path.
- The credential check is a pattern scan. It can reject an innocent line such as
  `api_key = ...`, and it will not find a secret that is encoded.
- An `ACTIVE` version whose tests are run again and fail stays active; the result is shown and
  the owner decides whether to revoke.
- Scheduled tasks are not paused on revocation (there is no scheduler yet). A task that tries a
  revoked skill fails at that step.
- With the Command Line Tools `python3`, a confined run prints two `xcrun_db` cache warnings on
  stderr. They are harmless and appear in the run's log.

## How to recover

**A skill misbehaves (RB08).**

1. `suar skill revoke NAME --reason "..."`. It cannot be run from this moment, and a run in
   flight is ended (pass `--keep-running` to let it finish). A send or delete that was cut short
   is reported as `UNKNOWN`, never retried.
2. Read the list `revoke` prints, or `suar skill uses NAME`: every task and action that used
   it, with the exact version and hash. Inspect each with `suar task show` / `suar report`.
3. If an earlier version was good: `suar skill rollback NAME`. Otherwise fix the directory, bump
   the version, and go through add, test, approve again. A revoked version never comes back.
4. Skills cannot undo their effects. Restore changed files from the owner's own backups.

**"TAMPERED" in `suar skill list`, or `skills.integrity` fails in the doctor.** The stored
package, its state or its approval was changed outside SUAR. The version is already revoked and
cannot run. Check `suar skill uses NAME` for runs since the last known-good time, treat the
state directory as suspect, then `suar skill remove NAME VERSION` and add the skill again from a
source you trust. The doctor row clears once the tampered version is removed.

**A new version is worse.** `suar skill rollback NAME` (or `--to VERSION`). Only a version that
was approved before, is intact, and has passing test evidence for its hash is accepted; if the
evidence is gone, `suar skill test NAME --version V` first.

**Tests fail or time out.** The version stays `QUARANTINED`. `suar skill show NAME` prints what
each test produced; the full report is the artifact named by `suar skill test`.

**Quarantine is full of proposals.** `suar skill list`, then `suar skill remove NAME VERSION`
for the ones not wanted.

**After a crash or restart.** Nothing to do: states are durable, every stored package is
re-verified at startup, and an interrupted run is settled by the normal action recovery.

**After restoring a database backup.** Skills, approvals and uses come back as they were at the
backup. Versions approved after it are gone and must be added again.

## Where the code is

| Path | Role |
|---|---|
| `src/suar/skills/manifest.py` | manifest schema and validation |
| `src/suar/skills/package.py` | reading a directory safely, hashing, limits, diff |
| `src/suar/skills/registry.py` | durable lifecycle, integrity checks, uses |
| `src/suar/skills/runner.py` | confined execution and the test runner |
| `src/suar/skills/match.py` | deterministic matching and what the planner is shown |
| `src/suar/skills/tools.py` | `skill.run`, `skill.find`, `skill.propose` |
| `src/suar/features/skills.py` | settings, IPC methods, CLI, doctor |
| `src/suar/storage/migrations/009_skills.sql` | `skill_packages`, `skill_files`, `skill_uses` |
