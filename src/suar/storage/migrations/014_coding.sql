-- Delegation to an external coding agent with independent QA (B16, B32, B33, C08).
CREATE TABLE coding_runs (
id TEXT PRIMARY KEY,
task_id TEXT NOT NULL REFERENCES tasks(id),
action_id TEXT NOT NULL,
scope_id TEXT NOT NULL,
provider TEXT NOT NULL,
repo_root TEXT NOT NULL,
base_commit TEXT NOT NULL CHECK(length(base_commit) IN (40,64)),
workspace TEXT NOT NULL,
branch TEXT NOT NULL,
spec_json TEXT NOT NULL CHECK(json_valid(spec_json)),
state TEXT NOT NULL CHECK(state IN (
'PREPARING','BASELINE','AGENT','QA','PASSED','FAILED','CANCELLED','INTERRUPTED')),
baseline_json TEXT CHECK(baseline_json IS NULL OR json_valid(baseline_json)),
result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
diff_artifact TEXT REFERENCES artifacts(id),
diff_sha256 TEXT CHECK(diff_sha256 IS NULL OR length(diff_sha256)=64),
created_utc TEXT NOT NULL,
updated_utc TEXT NOT NULL,
applied_utc TEXT,
discarded_utc TEXT
);
CREATE INDEX coding_runs_by_state ON coding_runs(state,created_utc);
CREATE INDEX coding_runs_by_task ON coding_runs(task_id);
-- One row per call to the external agent. AGENT_STARTED is committed before the process is
-- spawned, so a row left in that state means the call may or may not have completed.
CREATE TABLE coding_cycles (
run_id TEXT NOT NULL REFERENCES coding_runs(id),
cycle INTEGER NOT NULL CHECK(cycle>=0),
state TEXT NOT NULL CHECK(state IN ('AGENT_STARTED','AGENT_FINISHED','EVALUATED')),
started_utc TEXT NOT NULL,
ended_utc TEXT,
agent_json TEXT CHECK(agent_json IS NULL OR json_valid(agent_json)),
evaluation_json TEXT CHECK(evaluation_json IS NULL OR json_valid(evaluation_json)),
PRIMARY KEY(run_id,cycle)
);
