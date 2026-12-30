CREATE TABLE artifacts (
id TEXT PRIMARY KEY,
sha256 TEXT NOT NULL CHECK(length(sha256)=64),
storage_path TEXT NOT NULL UNIQUE,
size_bytes INTEGER NOT NULL CHECK(size_bytes>=0),
mime TEXT NOT NULL, created_utc TEXT NOT NULL,
retention_class TEXT NOT NULL
);
CREATE TABLE artifact_refs (
id TEXT PRIMARY KEY,
artifact_id TEXT NOT NULL REFERENCES artifacts(id),
task_id TEXT NOT NULL REFERENCES tasks(id),
action_id TEXT REFERENCES actions(id),
purpose TEXT NOT NULL, expires_utc TEXT,
UNIQUE(artifact_id,task_id,purpose)
);
CREATE TABLE sources (
id TEXT PRIMARY KEY,
artifact_id TEXT REFERENCES artifacts(id),
canonical_url TEXT,
title TEXT NOT NULL,
publisher TEXT,
published_utc TEXT, retrieved_utc TEXT NOT NULL,
content_sha256 TEXT NOT NULL CHECK(length(content_sha256)=64),
access_kind TEXT NOT NULL CHECK(access_kind IN (
'FETCHED','SNIPPET','LOCAL','TRANSCRIPT','OCR'))
);
CREATE TABLE evidence (
id TEXT PRIMARY KEY,
source_id TEXT NOT NULL REFERENCES sources(id),
locator_json TEXT NOT NULL CHECK(json_valid(locator_json)),
passage TEXT NOT NULL, passage_hash TEXT NOT NULL
);
CREATE TABLE claims (
id TEXT PRIMARY KEY,
task_id TEXT NOT NULL REFERENCES tasks(id),
claim_text TEXT NOT NULL,
assessment TEXT NOT NULL CHECK(assessment IN (
'SUPPORTED','CONFLICTED','UNSUPPORTED','ESTIMATE'))
);
CREATE TABLE claim_evidence (
claim_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
evidence_id TEXT NOT NULL REFERENCES evidence(id),
relation TEXT NOT NULL CHECK(relation IN ('SUPPORTS','CONTRADICTS','CONTEXT')),
PRIMARY KEY(claim_id,evidence_id)
);
