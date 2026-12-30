-- Scheduling (B35): what the E06 tables `schedules` and `schedule_runs` do not hold.
-- Recurrence is computed in Python; these rows only record decisions.
CREATE TABLE schedule_details (
schedule_id TEXT PRIMARY KEY REFERENCES schedules(id),
name TEXT NOT NULL,
kind TEXT NOT NULL CHECK(kind IN ('TASK','REMINDER','FILE_WATCH','PAGE_WATCH')),
mode TEXT NOT NULL CHECK(mode IN ('instant','thinking','deep_research')),
status TEXT NOT NULL CHECK(status IN ('ACTIVE','PAUSED','STOPPED','DONE','DELETED')),
reason TEXT,
grace_seconds INTEGER NOT NULL CHECK(grace_seconds>=0),
overlap TEXT NOT NULL CHECK(overlap IN ('SKIP','ALLOW')),
spec_hash TEXT NOT NULL CHECK(length(spec_hash)=64),
created_by TEXT NOT NULL,
created_utc TEXT NOT NULL,
updated_utc TEXT NOT NULL
);
CREATE TABLE schedule_run_details (
schedule_id TEXT NOT NULL,
occurrence_utc TEXT NOT NULL,
client_key TEXT NOT NULL UNIQUE,
origin TEXT NOT NULL CHECK(origin IN ('DUE','LATE','MANUAL','CHANGE')),
reason TEXT,
missed INTEGER NOT NULL DEFAULT 0 CHECK(missed>=0),
detail_json TEXT CHECK(detail_json IS NULL OR json_valid(detail_json)),
recorded_utc TEXT NOT NULL,
PRIMARY KEY(schedule_id,occurrence_utc),
FOREIGN KEY(schedule_id,occurrence_utc) REFERENCES schedule_runs(schedule_id,occurrence_utc)
);
CREATE TABLE schedule_watches (
schedule_id TEXT PRIMARY KEY REFERENCES schedules(id),
kind TEXT NOT NULL CHECK(kind IN ('FILE','PAGE')),
target TEXT NOT NULL,
baseline_hash TEXT CHECK(baseline_hash IS NULL OR length(baseline_hash)=64),
baseline_json TEXT CHECK(baseline_json IS NULL OR json_valid(baseline_json)),
baseline_utc TEXT,
checked_utc TEXT,
changed_utc TEXT,
failures INTEGER NOT NULL DEFAULT 0 CHECK(failures>=0),
not_before_utc TEXT,
last_error TEXT
);
