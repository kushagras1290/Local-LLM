# Coding delegation and review (P7)

SUAR can hand a coding job to Claude Code or Codex, then run your checks itself. It does not
take the agent's word for success. It can also review a repository without changing it.

## Turn it on

Delegation is off by default. In `~/Library/Application Support/SUAR/config.toml`:

    [delegation]
    enabled = true

The CLI must be installed, signed in, and support the flags SUAR needs (`suar coding agents`).

## How to use it

    suar coding agents
    suar coding scope app --root ~/code/app --provider claude_code     # or codex
    suar coding delegate --scope app --provider claude_code --repo ~/code/app \
      --check unit='pytest -q' "fix the failing date parser"
    suar approvals          # every delegation asks first: files, hosts, billing
    suar coding runs
    suar coding show RUN
    suar coding apply --scope app RUN     # asks again, then changes your working tree
    suar coding review --scope app ~/code/app

`--check NAME='CMD ARGS'` can be repeated. Other options: `--acceptance`, `--base`,
`--repairs N` (default 3), `--protect GLOB`, `--mode`, `--detach`.

## What happens in a run

1. Tracked files of the base commit are copied to SUAR's own worktree. No history, untracked or
   uncommitted files; files that look like credentials are held back.
2. Checks run once as a baseline, then the agent works.
3. Changes to protected files are undone: tests, fixtures, test config, manifests, lock files,
   files your checks name, and `--protect` patterns. So are new modules named like the test
   runner or part of Python's standard library, and links that lead out of the repository.
4. SUAR runs the checks itself **without network**, so they cannot install packages. Failures go
   back to the agent, up to the repair limit.

`pytest` checks are judged test by test; other commands by exit status only.

## What it will not do

- Write to your repository before you apply. `apply` does not stage or commit.
- Give the CLI an API key. It uses the CLI's own login, so usage counts against your plan;
  SUAR cannot see extra charges.
- Call the agent again after an interrupted run.
- Run any code during `review`.
- Run your repository's git filters (including Git LFS). A patch touching a filtered file may
  report `PATCH_CONFLICT`.
- Delegate a repository whose git data lies outside the scope's roots (for example a linked
  worktree of a repository elsewhere).
- Let the agent change its CLI's settings, hooks, plugins or instruction files.

The code being tested runs inside the test process, so a determined change could still fake a
result. Read the patch before applying it.

To undo an apply: `suar artifact DIFF | git -C REPO apply -R`.

## Settings (`[features.coding]`)

| Key | Default |
|---|---|
| `agent_timeout_seconds` / `test_timeout_seconds` | 1800 / 900 |
| `max_repair_cycles` / `flaky_reruns` / `retain_days` | 3 / 1 / 14 |
| `max_files` / `max_repository_bytes` | 20000 / 512 MiB |
| `claude_code_path` / `codex_path` | unset (standard tool folders are searched) |
| `claude_code_max_turns` | 60 |
| `claude_code_keychain` | false |

About `claude_code_keychain`: Claude Code keeps its login in the Keychain. With `false` the CLI
needs `~/.claude/.credentials.json`. With `true` the agent process can read your login
keychain, and could ask it for other items.

## When something looks wrong

| You see | Meaning / do |
|---|---|
| `DELEGATION_DISABLED` | Turn it on (above) |
| `AGENT_NOT_AUTHORIZED` / `AGENT_USAGE_LIMIT` | Sign in to the CLI, or wait for your plan limit |
| `AGENT_HUNG`, `AGENT_CRASHED`, `AGENT_PROVIDER_ERROR` | Start a new run |
| `CHECK_NOT_RUNNABLE` | The check failed to start; nothing was sent |
| `REPAIR_BUDGET_EXHAUSTED` / `TIME_BUDGET_EXHAUSTED` | See `show RUN` |
| `PATCH_CONFLICT` | Your files moved on; nothing was applied |
| Run is `INTERRUPTED` | `suar coding resume RUN` tests the existing patch |
| Old worktrees | `suar coding discard RUN` (the patch is kept) |

`suar doctor` has rows for git, the delegation switch and each agent.

## Verified, and not

- Automated tests with a stand-in agent: `tests/integration/test_coding.py`.
- **Not verified live:** real Claude Code or Codex, their logins, the Keychain setting, billing.
- The code comment in `src/suar/coding/agents.py` says vendor sources for the CLI flags are on
  this page. None are recorded yet.
