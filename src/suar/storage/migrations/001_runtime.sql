CREATE TABLE scopes (
id TEXT PRIMARY KEY,
policy_hash TEXT NOT NULL CHECK(length(policy_hash)=64),
scope_json TEXT NOT NULL CHECK(json_valid(scope_json)),
created_utc TEXT NOT NULL,
expires_utc TEXT,
revoked_utc TEXT
);
CREATE TABLE tasks (
id TEXT PRIMARY KEY,
client_key TEXT NOT NULL UNIQUE,
objective_hash TEXT NOT NULL CHECK(length(objective_hash)=64),
objective_json TEXT NOT NULL CHECK(json_valid(objective_json)),
config_hash TEXT NOT NULL CHECK(length(config_hash)=64),
scope_id TEXT NOT NULL REFERENCES scopes(id),
mode TEXT NOT NULL CHECK(mode IN ('instant','thinking','deep_research')),
state TEXT NOT NULL CHECK(state IN (
'QUEUED','PLANNING','RUNNING','WAITING_APPROVAL','WAITING_USER',
'VERIFYING','RETRY_WAIT','SUCCEEDED','PARTIAL','FAILED',
'CANCELLED','INTERRUPTED')),
version INTEGER NOT NULL DEFAULT 0 CHECK(version>=0),
created_utc TEXT NOT NULL,
updated_utc TEXT NOT NULL,
deadline_utc TEXT NOT NULL,
cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1))
);
CREATE INDEX task_queue ON tasks(state,created_utc);
CREATE TRIGGER terminal_immutable BEFORE UPDATE ON tasks
WHEN OLD.state IN ('SUCCEEDED','PARTIAL','FAILED','CANCELLED')
BEGIN SELECT RAISE(ABORT,'terminal task immutable'); END;
