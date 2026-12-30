# Diagnostics (B42)

Local observability: a bundle you can hand to someone, a trace of one task, metrics, resource
samples and bounded logs. Nothing here sends data anywhere; the package holds no network code.

## What it does

| Piece | What you get |
| --- | --- |
| `suar diagnose` | A private folder with the state of this installation, scrubbed for sharing. |
| `suar trace ID` | One task followed through its events, actions, approvals and budgets. |
| `suar metrics` | Counts and ratios from the database, each with the number it was computed from. |
| Resource samples | One line a minute in `logs/resources.jsonl`: memory pressure, thermal state, swap, load, free disk. |
| Log retention | Rotated logs expire, launchd's two output files are bounded, old bundles are pruned. |
| Incident hold | A switch that stops all of that pruning while you investigate. |

## How to use it

### Make a bundle

```
suar diagnose                      # folder in <SUAR home>/diagnostics/<UTC stamp>
suar diagnose --archive            # also a .tar.gz beside it
suar diagnose --output ~/Desktop   # folder suar-diagnostics-<stamp> inside a folder you choose
suar diagnose --tasks 20 --events 500 --log-bytes 262144
```

It works with the supervisor running or stopped, and with a broken configuration or database:
what cannot be read is listed under `unavailable` in `manifest.json`, the rest is still written.
The folder is readable only by you (0700, files 0600).

| File | Contents |
| --- | --- |
| `manifest.json` | File list with sizes and SHA-256, limits used, what was left out, what could not be read, redaction counts. |
| `doctor.json` | Doctor checks and host facts (chip, macOS, Python). From the supervisor when it answers, else run locally. |
| `status.json` | Supervisor state, schema version, task counts, recovery and incident holds. |
| `config.json` | Effective settings and the configuration digest. |
| `tasks.json` | Recent tasks: ids, states, timestamps, attempts, actions by tool and state, budgets. No objective text. |
| `events.jsonl` | Recent events: kind, time, ids and an allow-listed set of payload fields. |
| `metrics.json` | The same numbers as `suar metrics --json`. |
| `resources.jsonl` | Recent resource samples. |
| `logs/` | The tail of `supervisor.jsonl` (and rotated files), `supervisor.out`, `supervisor.err`. |

Read `manifest.json` before you share a bundle. Sharing is something you do by hand; SUAR never
uploads it.

### What is scrubbed

- Secrets that match SUAR's redaction patterns (keys, tokens, bearer headers, private keys).
- Paths: the SUAR home becomes `$SUAR_HOME`, your home folder `~`, other accounts
  `/Users/<user>`. Your login name becomes `<user>` and the Mac's name `<host>`.
- Left out completely: objectives, tool arguments, observations, file contents, previews,
  questions and answers, reports, evidence, memory notes. A task shows a hash and a length of
  its objective so two bundles can be compared.
- Event payloads pass an allow-list of field names (states, verdicts, reason codes, ids,
  counts, timings). Every other field is dropped and counted in the manifest.

### Follow one task

```
suar trace t-…        # a task id
suar trace a-…        # an action id: its task, with that action's rows marked *
suar trace ap-…       # an approval id
suar trace t-… --json
```

The trace shows attempts, the event timeline, actions (tool, effect, state, times, error
class, a hash of the arguments), approvals (decision and times), budgets and reservations. It
never shows approval nonces, lease tokens, arguments or output. With the supervisor stopped it
reads the database directly and says so on the first line.

### Metrics

`suar metrics` or `suar metrics --json`. Every ratio carries its denominator as `of`. A number
that cannot be computed is `{"value": null, "reason": "…"}`, never 0.

- Task success is SUCCEEDED out of SUCCEEDED + PARTIAL + FAILED. Cancelled tasks are counted
  under their state but are not in the ratio.
- Tool success is per tool, out of every finished action including refused ones.
- Approval wait is the median time from request to decision.
- Inference timings appear only after the model has generated something.

### Logs and retention

`[features.diagnostics]` in `config.toml`:

| Key | Default | Range | Meaning |
| --- | --- | --- | --- |
| `sample_seconds` | 60 | 10–3600 | Seconds between resource samples. |
| `log_retention_days` | 30 | 1–3650 | Rotated `supervisor.jsonl.N` files older than this are deleted. |
| `keep_bundles` | 5 | 1–100 | Newest bundles kept in `<SUAR home>/diagnostics`. |
| `launchd_log_max_mb` | 5 | 1–1024 | Bound for each of `supervisor.out` and `supervisor.err`; the newest part is kept. |

A value outside its range stops the supervisor at start with the key named. Retention runs
when the supervisor starts and then once a day. `supervisor.jsonl` itself is rotated by size
(5 MiB, five backups) by the core; `resources.jsonl` is cut in half when it passes 1 MiB.
Bundles written with `--output` are yours and are never pruned.

### Incident hold

```
suar diagnose hold on        # nothing is expired, trimmed or pruned
suar diagnose hold status
suar diagnose hold off
```

The hold is stored in the database (meta key `incident_hold`), survives restarts and can be
set while the supervisor is stopped. `suar privacy purge` reads the same key and refuses every
purge, including "everything", while the hold is on.

### Doctor and status

Through the supervisor (`system.doctor`, and `doctor.json` in a bundle made while it runs):
`logs_private` (log folder and files are not readable by others), `log_size` (within the
configured bound), `incident_hold`, `unclean_exits` (supervisor starts without a clean stop in
the last ten minutes). `system.status` shows the hold, the last sample time and the number of
bundles. `suar doctor` on the command line runs the core's own checks only.

## What it will not do

- Send anything off this Mac, check for updates, or phone home. There is no network import in
  `src/suar/diagnostics`; a test fails if one appears.
- Include task content, even when you ask for more tasks or events.
- Follow links. A linked log file is skipped, a linked `diagnostics` folder is refused, and
  pruning removes only real bundle folders and archives with a bundle's name.
- Overwrite. Each bundle is a new folder; an existing name is an error.
- Guarantee that no secret is left. Redaction is by pattern. A password typed into a file name
  or an unusual token format is not recognised. Your full name is not known to SUAR, so it is
  not replaced unless it equals your login name.
- Give the model anything. The feature adds no tool and no context.

## How to recover

| Problem | Do this |
| --- | --- |
| `suar diagnose` says the diagnostics folder is not a private directory | `<SUAR home>/diagnostics` is a link or a file. Move it away, or use `--output DIR`. |
| A bundle lists entries under `unavailable` | The named source could not be read (for example a damaged database). The rest of the bundle is valid. Run `suar doctor`. |
| `status.json` says `system.doctor failed` | The supervisor is running but one doctor check raised. The bundle then holds the local checks; the supervisor's log has the traceback. |
| Logs grew past the bound | Check `suar diagnose hold status`; a hold stops pruning. Turn it off and restart, or wait for the daily pass. |
| A bundle was shared by mistake | Rotate any credential that could have been in the logs. Delete the folder and archive; they are ordinary files. |
| `resources.jsonl` is damaged | Delete it. Sampling recreates it. |
| Remove everything this feature wrote | Delete `<SUAR home>/diagnostics` and `logs/resources.jsonl`, then `suar diagnose hold off`. |
