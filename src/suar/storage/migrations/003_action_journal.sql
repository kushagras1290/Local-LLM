CREATE TABLE approvals (
id TEXT PRIMARY KEY,
task_id TEXT NOT NULL REFERENCES tasks(id),
action_hash TEXT NOT NULL CHECK(length(action_hash)=64),
scope_hash TEXT NOT NULL CHECK(length(scope_hash)=64),
nonce TEXT NOT NULL UNIQUE,
expires_utc TEXT NOT NULL,
decision TEXT NOT NULL CHECK(decision IN ('PENDING','ALLOW','DENY')),
decided_utc TEXT,
consumed_utc TEXT
);
CREATE TABLE actions (
id TEXT PRIMARY KEY,
attempt_id TEXT NOT NULL REFERENCES attempts(id),
scope_id TEXT NOT NULL REFERENCES scopes(id),
tool_name TEXT NOT NULL, tool_version TEXT NOT NULL,
args_hash TEXT NOT NULL CHECK(length(args_hash)=64),
args_redacted_json TEXT NOT NULL CHECK(json_valid(args_redacted_json)),
idempotency_key TEXT NOT NULL,
effect TEXT NOT NULL CHECK(effect IN (
'READ','REVERSIBLE','IRREVERSIBLE','EXTERNAL','UNKNOWN')),
state TEXT NOT NULL CHECK(state IN (
'PROPOSED','INTENT','DISPATCHED','SUCCEEDED','FAILED','UNKNOWN','CANCELLED')),
approval_id TEXT UNIQUE REFERENCES approvals(id),
intent_utc TEXT, completed_utc TEXT,
receipt_json TEXT CHECK(receipt_json IS NULL OR json_valid(receipt_json)),
UNIQUE(scope_id,idempotency_key)
);
CREATE INDEX actions_pending ON actions(state,intent_utc);
CREATE TABLE events (
seq INTEGER PRIMARY KEY AUTOINCREMENT,
task_id TEXT REFERENCES tasks(id),
action_id TEXT REFERENCES actions(id),
kind TEXT NOT NULL,
created_utc TEXT NOT NULL,
payload_json TEXT NOT NULL CHECK(json_valid(payload_json))
);
CREATE INDEX event_replay ON events(task_id,seq);
