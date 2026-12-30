-- Additions the reference schema needs for a running supervisor; see docs/adr/0002.
CREATE TABLE task_links (
task_id TEXT PRIMARY KEY REFERENCES tasks(id),
retry_of TEXT NOT NULL REFERENCES tasks(id)
);
CREATE TABLE task_questions (
id TEXT PRIMARY KEY,
task_id TEXT NOT NULL REFERENCES tasks(id),
question TEXT NOT NULL,
answer TEXT,
asked_utc TEXT NOT NULL,
answered_utc TEXT
);
CREATE UNIQUE INDEX one_open_question ON task_questions(task_id) WHERE answer IS NULL;
CREATE TABLE action_details (
action_id TEXT PRIMARY KEY REFERENCES actions(id),
task_id TEXT NOT NULL REFERENCES tasks(id),
step INTEGER NOT NULL CHECK(step>0),
manifest_hash TEXT NOT NULL CHECK(length(manifest_hash)=64),
action_hash TEXT NOT NULL CHECK(length(action_hash)=64),
reconcile_json TEXT CHECK(reconcile_json IS NULL OR json_valid(reconcile_json)),
UNIQUE(task_id,step)
);
CREATE TABLE approval_details (
approval_id TEXT PRIMARY KEY REFERENCES approvals(id),
action_id TEXT NOT NULL REFERENCES actions(id),
preview_json TEXT NOT NULL CHECK(json_valid(preview_json)),
preview_hash TEXT NOT NULL CHECK(length(preview_hash)=64),
canonical_version INTEGER NOT NULL
);
CREATE INDEX approvals_by_action ON approval_details(action_id);
CREATE TABLE reservation_actions (
reservation_id TEXT PRIMARY KEY REFERENCES budget_reservations(id),
action_id TEXT NOT NULL REFERENCES actions(id)
);
CREATE TABLE budget_grants (
grant_id TEXT PRIMARY KEY,
task_id TEXT NOT NULL REFERENCES tasks(id),
units_json TEXT NOT NULL CHECK(json_valid(units_json)),
granted_utc TEXT NOT NULL
);
CREATE TABLE notes (
id INTEGER PRIMARY KEY AUTOINCREMENT,
task_id TEXT NOT NULL REFERENCES tasks(id),
kind TEXT NOT NULL CHECK(kind IN ('REJECTED','FINISH','ERROR')),
content TEXT NOT NULL,
created_utc TEXT NOT NULL
);
CREATE INDEX notes_by_task ON notes(task_id,id);
CREATE TABLE reports (
task_id TEXT PRIMARY KEY REFERENCES tasks(id),
report_json TEXT NOT NULL CHECK(json_valid(report_json)),
report_sha256 TEXT NOT NULL CHECK(length(report_sha256)=64),
created_utc TEXT NOT NULL
);
CREATE TABLE meta (
key TEXT PRIMARY KEY,
value TEXT NOT NULL
);
