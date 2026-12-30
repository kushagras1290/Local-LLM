# Uninstall and disaster stop (RB14, RB15)

One script does both: `scripts/uninstall.sh`. It stops everything first, then removes the login
item, then keeps or deletes your data as you choose. Run it as yourself, never with `sudo`.

## Disaster stop

When something is going wrong and you want it to end now:

```
suar system stop
```

This cancels every open task, kills running child processes, and the supervisor exits. It
prints two lists:

- `cancelled_tasks`: tasks that were open and are now CANCELLED.
- `unknown_effects`: actions that were in flight. SUAR cannot say whether they took effect.
  Look at each yourself, then record what you found with
  `suar resolve ACTION performed` or `not-performed`. SUAR never retries or undoes them.

Completed effects are not undone. The login item stays; because it restarts the supervisor only
after an unclean exit, a clean stop keeps it stopped until you log in again or run
`suar service start`.

If the command does not answer (hung supervisor, broken environment), run the script without
options. It tries `suar system stop` for 40 seconds, then finds the process that holds
`run/supervisor.lock`, confirms it is a `suar-supervisor` of your account, and sends SIGTERM. It
never uses SIGKILL and never kills by name. If the process survives 25 seconds the script says
so, leaves the socket and data alone, and exits with status 1; then use Activity Monitor or
`kill -9 PID` on the pid it printed, and run the script again.

To stop SUAR from starting at login without removing data: `suar service uninstall`.

## Uninstall

```
scripts/uninstall.sh --dry-run                 # print every step, change nothing
scripts/uninstall.sh                           # stop, remove login item, keep data
scripts/uninstall.sh --export ~/suar-export    # export first, then the same
scripts/uninstall.sh --purge-data              # also delete data and logs (asks)
scripts/uninstall.sh --purge-data --yes        # the same without the question
```

| Option | Effect |
| --- | --- |
| `--dry-run` | Shows what would run and what would be removed. |
| `--keep-data` | Default. Tasks, reports, backups, logs and configuration stay. |
| `--purge-data` | Deletes the SUAR home and log folder. You must type the home path, or pass `--yes`. Without a terminal and without `--yes` it refuses. |
| `--export DIR` | Runs `suar privacy export DIR` before anything else. If the command is missing or fails, nothing is stopped or deleted. |
| `--suar PATH` | The `suar` command to use. Default: `.venv/bin/suar` in the folder that holds `scripts/`. |

What the script does, in order:

1. Checks everything that could refuse (purge target, confirmation, export command) before the
   first change.
2. Export, when asked.
3. Emergency stop, as above.
4. Login item: `launchctl bootout gui/<uid>/com.suar.agent`, then removes
   `~/Library/LaunchAgents/com.suar.agent.plist`. A login item that starts a different SUAR
   home is left alone and reported.
5. Removes the control socket, the token, the lock and the start record in `run/`.
6. Keeps or deletes data.
7. Verifies and prints `ok` or `PROBLEM` for: no supervisor holds the lock, socket absent, login
   item absent, data kept or deleted. Any `PROBLEM` gives exit status 1.

It is safe to run twice.

### What it refuses

- Running as root.
- `--purge-data` when the SUAR home is `/`, your home folder, a folder that contains your home
  folder, a symbolic link, or a folder without `data/`, `run/` or `config.toml` in it.
- `--purge-data` while a supervisor is still running.
- Signalling a process that holds the lock but is not a `suar-supervisor` of your account.

### What is where

| Thing | Location | Keep data | Purge data |
| --- | --- | --- | --- |
| Login item | `~/Library/LaunchAgents/com.suar.agent.plist` | removed | removed |
| Socket, token, lock | `<SUAR home>/run/` | removed | removed |
| Database, artifacts, backups, configuration, diagnostics bundles | `~/Library/Application Support/SUAR` (or `$SUAR_HOME`) | kept | deleted |
| Logs | `~/Library/Logs/SUAR` (or `$SUAR_HOME/logs`) | kept | deleted |
| Source tree, `.venv`, `.models`, `.tools`, `dist` | where you cloned SUAR | kept | kept |
| Files that tasks created or moved to the Trash | your folders, `~/.Trash` | kept | kept |
| Packages and caches that tasks installed (cargo, npm, pip, uv) | their own folders | kept | kept |
| macOS privacy permissions for SUAR's apps | System Settings > Privacy & Security | kept | kept |
| Exports and bundles written with `--output` | where you put them | kept | kept |

To finish by hand after a purge: delete the source folder, and remove SUAR's entries under
Privacy & Security (Accessibility, Screen Recording, Microphone, Automation) if you granted any.

### Verify afterwards

```
launchctl print gui/$(id -u)/com.suar.agent     # expect: Could not find service
ls ~/Library/LaunchAgents/com.suar.agent.plist  # expect: No such file
pgrep -fl suar-supervisor                       # expect: nothing
```

### Come back later

With data kept: `suar service start` (this login session) or `suar service install` (every
login). Tasks that were cancelled by the stop stay CANCELLED; `suar retry TASK` runs one again.

## Login item notes (RB15)

- Label `com.suar.agent`, a per-user LaunchAgent in the `gui/<uid>` domain. Never load it as
  root or into the `system` domain.
- `KeepAlive` is `{SuccessfulExit: false}`: launchd restarts the supervisor after a crash, not
  after `suar system stop`. `ThrottleInterval` is 30 seconds. The doctor row `unclean_exits`
  reports repeated unclean starts.
- launchd writes the process's own output to `supervisor.out` and `supervisor.err` in the log
  folder. SUAR bounds both (see `docs/phases/diagnostics.md`).
- The plist carries `EnvironmentVariables.SUAR_HOME` only for a non-default home. The script
  reads it to decide whether a login item belongs to the home being removed.
- Check a plist by hand: `plutil -lint FILE`. Load: `launchctl bootstrap gui/$(id -u) FILE`.
  Inspect: `launchctl print gui/$(id -u)/com.suar.agent`. Unload:
  `launchctl bootout gui/$(id -u)/com.suar.agent`. `bootout` of a job that is not loaded
  fails harmlessly.
- Do not register the same supervisor a second way (for example an app's login-item helper)
  under another label. Two managers would both restart it and only one can hold the lock.

## For testing and packaging

- Tests set `SUAR_HOME`, `HOME`, `SUAR_LAUNCH_AGENTS_DIR` (a substitute LaunchAgents folder) and
  `SUAR_LAUNCHCTL` (a stand-in that records its arguments). When
  `SUAR_LAUNCH_AGENTS_DIR` is set and `SUAR_LAUNCHCTL` is not, launchctl is not called at all.
- The script assumes: the supervisor's command line contains `suar-supervisor`; the lock is
  `run/supervisor.lock` and is held open for the supervisor's lifetime; the plist name is
  `com.suar.agent.plist`. A packaged build that renames the executable or the label must
  change `LABEL` and the match in `is_supervisor`.
- It needs `/usr/sbin/lsof`, `/bin/ps` and `/usr/bin/plutil`, all part of macOS.
