# Schedules (P8-03)

SUAR can start a task at a time, on a repeating rule, or when something changes. A schedule is a
standing instruction from the owner. It has no authority of its own: each run is an ordinary task
submitted through the same intake, policy and approvals as a task typed by hand, in the scope the
schedule was bound to.

Voice (the other half of P8) is not part of this feature.

## What it does

| Kind | What a run is | Model needed |
|---|---|---|
| Task | The objective, in the bound scope and mode | Yes, unless the schedule has fixed steps |
| Reminder | A task that delivers the text as its report (`schedule.remind`) | No |
| File watch | The objective, started when files under a folder in the scope changed | As for a task |
| Page watch | A fetch of one page through the web tools, compared with the last copy | No |

When a schedule can run:

- once: `--at "2027-03-11 09:00"`, `--at "tomorrow 09:00"`, `--at 09:00`, `--in 2h`
- on a fixed interval: `--every 15m` (at least 60 seconds)
- every day or on chosen weekdays at a local time: `--daily 08:00 --days mon,tue,wed,thu,fri`
- a five-field cron rule: `--cron "0 8 * * mon-fri"`. Numbers, names, lists, ranges, steps and
  `*` are supported. When both day-of-month and day-of-week are restricted, either matches, as in
  cron. Seconds, years, `@daily`, `L`, `W`, `#` and `?` are not supported and are rejected.

Each schedule stores its own IANA time zone (this Mac's zone when none is given). Changing the
Mac's time zone later does not move an existing schedule.

## How to use it

    suar remind "call the dentist" --at "tomorrow 09:00"
    suar remind "stretch" --in 45m

    suar schedule add "system status" --every 1h --scope work --name pulse
    suar schedule list                 # next run and last result
    suar schedule show pulse           # everything about one schedule, with the next five runs
    suar schedule history pulse        # what happened at each occurrence, and why
    suar schedule pause pulse
    suar schedule resume pulse         # continues from now; what was due meanwhile is not run
    suar schedule run pulse            # one extra run now; the schedule's own times do not move
    suar schedule delete pulse         # never runs again; its history is kept

A schedule is named by its id or by a name only one live schedule has. `--key` makes `add` safe
to repeat: the same key and the same request give the same schedule back.

IPC methods, for the app: `schedule.create`, `schedule.list`, `schedule.get`, `schedule.pause`,
`schedule.resume`, `schedule.delete`, `schedule.run_now`, `schedule.history`, `schedule.preview`
(the times a rule would run, without storing anything). Events on the task event stream:
`schedule.created`, `.paused`, `.resumed`, `.deleted`, `.done`, `.stopped`, `.skipped`,
`.launched`, `.clock_changed`, `.page_changed`.

### Reminders (F13)

A reminder is delivered as a finished task whose report is the text, so it appears wherever task
results appear (CLI, the app's notification for a finished task). The first reminder creates the
scope `scope-reminders`, which grants only `schedule.remind`: no files, no network, no model.
Revoking that scope stops all reminders, and it is never created again.

Calendar integration is not available: SUAR has no calendar connector, so a reminder cannot be
read from or written to Calendar or Reminders. It exists only in SUAR.

### Daily briefing (F01)

    suar scope grant notes --root ~/Notes --capability files.list --capability files.read \
        --capability system.status
    suar schedule add "Brief me: what is new in my notes inbox, and is the system healthy?" \
        --daily 08:00 --days mon,tue,wed,thu,fri --scope notes --mode thinking --name briefing

Each weekday at 08:00 local time one task runs with that objective, limited to what the `notes`
scope allows. The briefing can only cover what SUAR can reach today: local files in the scope,
system status and, if the scope allows the network, web research. Email and calendar connectors
do not exist, so the briefing cannot include them.

### When a file changes

    suar schedule add "sort the new files in the inbox" --watch-files ~/Notes/inbox \
        --every 5m --scope notes

At each interval the scheduler compares names, sizes and modification times under the folder
with what it saw last. File contents are not read. If anything differs, one task is started with
the objective. The names that changed are kept in the schedule's history for the owner; they are
not put in the objective, because a file name is data, not an instruction. The scope must grant
`files.list` and the folder must be inside the scope's roots. A folder with more than
`watch_max_files` entries or more than 64 nested levels, or one that cannot be read, is recorded as a failed check and nothing
is started.

### When a web page changes (F15)

    suar scope grant web --network --host docs.example --capability schedule.watch_page
    suar schedule add "release notes" --watch-page https://docs.example/releases \
        --every 1h --scope web

Each check is a task with one step, `schedule.watch_page`, which fetches the page through the
same guarded fetch as `web.fetch` (scope hosts, private-address blocking, download budget,
conditional requests with ETag and Last-Modified) and compares the extracted text with the copy
from the last check. The first check records the baseline. A change is reported in the
task's report with up to a few changed lines, in the schedule's history, and as the event
`schedule.page_changed`. Clock times, timestamps and "5 minutes ago" counters are ignored in the
comparison. Checks are at least `min_page_watch_seconds` apart (15 minutes by default, never
under 10). After a failure the next check is tried once more, then checks are left out in
doubling numbers; `Retry-After` is honoured, and a site that answers "too many requests" is
left alone for at least one check. `robots.txt` is not read: the watch is one request per
interval to a page the owner named.

Limits: other moving parts of a page (rotating adverts, visitor counters) are not recognised and
count as changes. A page that needs a login cannot be watched. `suar retry` of a check task is
not a check and fails with `NOT_A_WATCH`; use `suar schedule run`.

## Rules it keeps

**One run per occurrence.** The key of a run is the schedule id plus the scheduled time. The
scheduler first records the claim and moves the schedule on, in one transaction, and then queues
the task with that key. A crash between the two steps, a restart, or two wake-ups at once end in
exactly one task: the claim is finished at the next start, and intake refuses a second task with
the same key.

**Never a burst.** After the Mac slept or SUAR was stopped, only the latest missed occurrence is
considered. `--misfire run-late` (default) runs it once if it is no later than `--grace` (one day
by default); `--misfire skip` runs only what is on time (within `on_time_seconds`). Earlier
missed occurrences are counted in the history and never run.

**One at a time.** While a schedule's previous run is still open (running, or waiting for
approval), a new occurrence is recorded as skipped (`OVERLAP`). `--allow-overlap` changes that.

**Daylight saving time.** A local time that does not exist on the day the clocks go forward runs
later by the length of the gap (02:30 runs at 03:30). A local time that occurs twice when the
clocks go back runs at the first of the two only. Intervals count elapsed time and are not
affected.

**Clock changes.** A clock set forward is the same as a sleep: one late run or a skip. A clock
set back is noticed (event `schedule.clock_changed`): calendar rules are planned again from the
new time and an occurrence that already ran is not run again; an interval that would otherwise
wait more than one step starts a new grid from now.

**Dormant between runs.** The job waits for the next due time or for a change to a schedule. No
schedule means no timer at all. While one is pending it looks at the clock at most every
`max_sleep_seconds` (30), because timers do not count time the Mac was asleep; that look reads no
file and does no work. SUAR does not wake the Mac: what was due during sleep is handled by the
misfire policy when the Mac wakes.

**Scope decides.** Creating a schedule checks that the scope grants the tools of its fixed
steps, the watched folder or the page's host. Every run is checked again by policy when it
happens. An action that needs approval waits for the owner, as in any task. When the scope is
revoked or has expired, the schedule shows as `STOPPED` with the reason, the occurrence is
recorded as skipped (`SCOPE_REVOKED`, `SCOPE_EXPIRED`), and it cannot be resumed; make a new
schedule in a scope that is in force.

**A model can only ask.** The tool `schedule.propose` lets a model request a reminder or a
repeating task. It always stops for the owner's approval of the exact schedule, whatever the
scope grants, including scopes that allow changes without asking. A proposed task gets the scope
and mode of the task that proposed it; the model cannot name another. Denying leaves nothing
behind. The schedule records which task proposed it (`created_by`). The tool is offered only in
a scope that lists `schedule.propose`; `suar scope grant` does not include it unless it is named
with `--capability`.

Read the text before approving an `action: run` proposal. The model wrote it, possibly after
reading a file or web page, and each run treats it as your objective: changes the scope allows
without asking will happen without asking.

**No credentials.** An objective, name, step or URL that contains something that looks like a
credential is refused.

## What it will not do

- Run missed occurrences one after another (`CATCH_UP` exists in the table and is never used).
- Wake the Mac, or keep it awake.
- Create a schedule on a model's say-so without the owner's approval.
- Read or write Calendar, Reminders or mail.
- Watch a page outside the scope's hosts, or a folder outside the scope's roots.
- Give a run more than its scope allows, or approve anything on the owner's behalf.

## Configuration

`[features.schedule]` in the config file. All keys are optional.

| Key | Default | Meaning |
|---|---|---|
| `max_schedules` | 200 | Active and paused schedules allowed at once |
| `min_interval_seconds` | 60 | Shortest interval |
| `min_file_watch_seconds` | 60 | Shortest interval of a file watch |
| `min_page_watch_seconds` | 900 | Shortest interval of a page watch (at least 600) |
| `default_grace_seconds` | 86400 | How late a missed run may still start (`run-late`) |
| `on_time_seconds` | 120 | Up to this late counts as on time |
| `max_sleep_seconds` | 30 | Longest wait before looking at the clock again |
| `watch_max_files` | 2000 | Most entries a file watch looks at |
| `watch_timeout_seconds` | 10 | Time limit for looking at a watched folder |
| `max_backoff_seconds` | 86400 | Longest wait after repeated page failures |

## Storage

The E06 tables `schedules` and `schedule_runs` hold the rule, the next due time and one row per
occurrence. This feature adds `schedule_details` (name, kind, mode, status and reason),
`schedule_run_details` (idempotency key, origin, reason, missed count, detail) and
`schedule_watches` (target, baseline, failures). Run history is kept and not pruned.

## When something looks wrong

- `suar schedule show ID` gives the status and its reason; `suar schedule history ID` gives the
  outcome of every occurrence: `COMPLETE`, `PARTIAL`, `FAILED`, `CANCELLED`, `UNKNOWN`,
  `LAUNCHED` (still open), `SKIPPED` with a reason, `MISSED`, or `CLAIMED` (not queued yet).
- `suar system status` shows the scheduler under `features.schedule`: active schedules, the next
  due time, claims not yet queued, and whether the job is running. `suar doctor` checks the zone
  database and the job.
- `STOPPED: scope ... is revoked` or `has expired`: grant a new scope and create the schedule
  again. A stopped schedule is not resumed, because the grant it was made under is gone.
- `STOPPED: could not be evaluated`: the stored rule or zone could not be read (for example a
  zone name removed from the system's zone database). Delete it and create it again.
- A run shows `UNKNOWN`: an action of that task may or may not have happened. Resolve it with
  `suar resolve` as for any task; the schedule does not repeat it.
- A claim stays `CLAIMED`: intake is closed (emergency stop, or a hold after a restore). It is
  queued when intake opens, or recorded as missed once its grace has passed.
- After restoring a backup, an occurrence that ran after the backup was taken can run once more,
  because the restored database does not know it ran. Dispatch is held after a restore; look at
  `suar schedule list` before `suar system release-hold`, and pause what should not run.
