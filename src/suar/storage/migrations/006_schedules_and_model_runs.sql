CREATE TABLE schedules (
id TEXT PRIMARY KEY,
scope_id TEXT NOT NULL REFERENCES scopes(id),
objective_json TEXT NOT NULL CHECK(json_valid(objective_json)),
timezone TEXT NOT NULL,
recurrence_json TEXT NOT NULL CHECK(json_valid(recurrence_json)),
next_utc TEXT,
enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
misfire TEXT NOT NULL CHECK(misfire IN ('SKIP','COALESCE','CATCH_UP')),
version INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE schedule_runs (
schedule_id TEXT NOT NULL REFERENCES schedules(id),
occurrence_utc TEXT NOT NULL,
task_id TEXT UNIQUE REFERENCES tasks(id),
state TEXT NOT NULL CHECK(state IN ('CLAIMED','ENQUEUED','SKIPPED')),
PRIMARY KEY(schedule_id,occurrence_utc)
);
CREATE TABLE model_runs (
id TEXT PRIMARY KEY,
task_id TEXT REFERENCES tasks(id),
base_revision TEXT NOT NULL,
tokenizer_hash TEXT NOT NULL,
adapter_hash TEXT,
runtime_version TEXT NOT NULL,
parameters_json TEXT NOT NULL CHECK(json_valid(parameters_json)),
metrics_json TEXT NOT NULL CHECK(json_valid(metrics_json)),
evaluation_artifact_id TEXT REFERENCES artifacts(id),
started_utc TEXT NOT NULL, ended_utc TEXT
);
