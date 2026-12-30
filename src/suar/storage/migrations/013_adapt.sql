-- Local adaptation (B36): consented examples, training jobs, adapters, evaluations, activation.
CREATE TABLE adapt_examples (
id TEXT PRIMARY KEY,
task_id TEXT NOT NULL REFERENCES tasks(id),
step INTEGER NOT NULL CHECK(step>0),
kind TEXT NOT NULL CHECK(kind IN ('GOOD','CORRECTED')),
family TEXT NOT NULL CHECK(length(family)=64),
split TEXT NOT NULL CHECK(split IN ('TRAIN','HELDOUT')),
with_content INTEGER NOT NULL CHECK(with_content IN (0,1)),
prompt_sha256 TEXT NOT NULL UNIQUE CHECK(length(prompt_sha256)=64),
content_sha256 TEXT NOT NULL CHECK(length(content_sha256)=64),
example_json TEXT NOT NULL CHECK(json_valid(example_json)),
provenance_json TEXT NOT NULL CHECK(json_valid(provenance_json)),
note TEXT,
created_utc TEXT NOT NULL
);
CREATE INDEX adapt_examples_by_task ON adapt_examples(task_id,step);
CREATE INDEX adapt_examples_by_family ON adapt_examples(family);
CREATE TABLE adapt_jobs (
id TEXT PRIMARY KEY,
state TEXT NOT NULL CHECK(state IN ('RUNNING','SUCCEEDED','FAILED','CANCELLED','INTERRUPTED')),
model_run_id TEXT NOT NULL REFERENCES model_runs(id),
dataset_sha256 TEXT NOT NULL CHECK(length(dataset_sha256)=64),
spec_json TEXT NOT NULL CHECK(json_valid(spec_json)),
progress_json TEXT NOT NULL CHECK(json_valid(progress_json)),
iterations_done INTEGER NOT NULL DEFAULT 0 CHECK(iterations_done>=0),
attempts INTEGER NOT NULL DEFAULT 1 CHECK(attempts>0),
pid INTEGER,
adapter_id TEXT,
reason TEXT,
created_utc TEXT NOT NULL,
updated_utc TEXT NOT NULL
);
-- One training job at a time, enforced by the database as well as the service.
CREATE UNIQUE INDEX adapt_one_running_job ON adapt_jobs(state) WHERE state='RUNNING';
CREATE TABLE adapt_adapters (
id TEXT PRIMARY KEY,
job_id TEXT NOT NULL UNIQUE REFERENCES adapt_jobs(id),
weights_sha256 TEXT NOT NULL CHECK(length(weights_sha256)=64),
manifest_sha256 TEXT NOT NULL CHECK(length(manifest_sha256)=64),
created_utc TEXT NOT NULL,
archived_utc TEXT
);
CREATE TABLE adapt_evaluations (
id TEXT PRIMARY KEY,
adapter_id TEXT REFERENCES adapt_adapters(id),
model_run_id TEXT NOT NULL REFERENCES model_runs(id),
state TEXT NOT NULL CHECK(state IN ('RUNNING','DONE','FAILED','CANCELLED','INTERRUPTED')),
baseline TEXT NOT NULL,
candidate_sha256 TEXT,
suite_sha256 TEXT NOT NULL CHECK(length(suite_sha256)=64),
heldout_sha256 TEXT NOT NULL CHECK(length(heldout_sha256)=64),
passed INTEGER CHECK(passed IS NULL OR passed IN (0,1)),
result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
reason TEXT,
created_utc TEXT NOT NULL,
ended_utc TEXT
);
CREATE UNIQUE INDEX adapt_one_running_evaluation ON adapt_evaluations(state) WHERE state='RUNNING';
-- A stack: the newest row that is not rolled back is active; none means the base model.
CREATE TABLE adapt_activations (
seq INTEGER PRIMARY KEY AUTOINCREMENT,
adapter_id TEXT NOT NULL REFERENCES adapt_adapters(id),
weights_sha256 TEXT NOT NULL CHECK(length(weights_sha256)=64),
evaluation_id TEXT NOT NULL REFERENCES adapt_evaluations(id),
activated_utc TEXT NOT NULL,
rolled_back_utc TEXT
);
