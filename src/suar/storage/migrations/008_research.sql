-- Research: per-task evidence labels, response cache, provider health, sub-questions.
CREATE TABLE task_evidence (
task_id TEXT NOT NULL REFERENCES tasks(id),
number INTEGER NOT NULL CHECK(number>0),
evidence_id TEXT NOT NULL REFERENCES evidence(id),
action_id TEXT REFERENCES actions(id),
PRIMARY KEY(task_id,number), UNIQUE(task_id,evidence_id)
);
CREATE UNIQUE INDEX one_passage_per_source ON evidence(source_id,passage_hash,locator_json);
CREATE TABLE web_cache (
key TEXT PRIMARY KEY,
kind TEXT NOT NULL CHECK(kind IN ('SEARCH','PAGE')),
stored_utc TEXT NOT NULL,
etag TEXT, last_modified TEXT,
source_id TEXT REFERENCES sources(id),
value_json TEXT NOT NULL CHECK(json_valid(value_json))
);
CREATE TABLE provider_health (
provider TEXT PRIMARY KEY,
status TEXT NOT NULL,
retry_after_utc TEXT,
checked_utc TEXT NOT NULL
);
CREATE TABLE research_questions (
task_id TEXT NOT NULL REFERENCES tasks(id),
number INTEGER NOT NULL CHECK(number>0),
text TEXT NOT NULL,
PRIMARY KEY(task_id,number)
);
