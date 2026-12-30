-- Dependency acquisition (B30, C07): the plans that were shown and what each install proved.
CREATE TABLE dep_plans (
plan_id TEXT PRIMARY KEY,
plan_sha256 TEXT NOT NULL CHECK(length(plan_sha256)=64),
need_json TEXT NOT NULL CHECK(json_valid(need_json)),
plan_json TEXT NOT NULL CHECK(json_valid(plan_json)),
task_id TEXT REFERENCES tasks(id),
created_utc TEXT NOT NULL
);
CREATE TABLE dep_capabilities (
id TEXT PRIMARY KEY,
need_key TEXT NOT NULL CHECK(length(need_key)=64),
plan_id TEXT NOT NULL,
project TEXT NOT NULL,
ecosystem TEXT NOT NULL,
target TEXT NOT NULL CHECK(target IN ('project','user','system')),
state TEXT NOT NULL CHECK(state IN (
'RUNNING','VERIFIED','FAILED','UNKNOWN','REVOKED')),
-- Hashes of the manifests and lockfile as verified; a later mismatch means "install again".
state_key TEXT CHECK(state_key IS NULL OR length(state_key)=64),
lockfile TEXT,
lock_before TEXT, lock_after TEXT,
provenance_json TEXT NOT NULL CHECK(json_valid(provenance_json)),
task_id TEXT REFERENCES tasks(id),
action_id TEXT REFERENCES actions(id),
started_utc TEXT NOT NULL, finished_utc TEXT
);
CREATE INDEX dep_capability_need ON dep_capabilities(need_key,state);
CREATE INDEX dep_capability_project ON dep_capabilities(project);
