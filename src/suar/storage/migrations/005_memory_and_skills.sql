CREATE TABLE memories (
id TEXT PRIMARY KEY,
scope_id TEXT NOT NULL REFERENCES scopes(id),
kind TEXT NOT NULL,
content TEXT NOT NULL,
provenance_json TEXT NOT NULL CHECK(json_valid(provenance_json)),
confidence REAL CHECK(confidence>=0 AND confidence<=1),
supersedes TEXT REFERENCES memories(id) ON DELETE SET NULL,
state TEXT NOT NULL CHECK(state IN ('SUGGESTED','ACTIVE','SUPERSEDED')),
created_utc TEXT NOT NULL, expires_utc TEXT
);
CREATE INDEX memory_scope ON memories(scope_id,state);
CREATE VIRTUAL TABLE memory_fts USING fts5(
memory_id UNINDEXED, content, tokenize='unicode61'
);
CREATE TRIGGER memory_insert AFTER INSERT ON memories
WHEN NEW.state='ACTIVE'
BEGIN INSERT INTO memory_fts(memory_id,content)
VALUES(NEW.id,NEW.content); END;
CREATE TRIGGER memory_delete AFTER DELETE ON memories
BEGIN DELETE FROM memory_fts WHERE memory_id=OLD.id; END;
CREATE TRIGGER memory_update AFTER UPDATE ON memories
BEGIN
DELETE FROM memory_fts WHERE memory_id=OLD.id;
INSERT INTO memory_fts(memory_id,content)
SELECT NEW.id,NEW.content WHERE NEW.state='ACTIVE';
END;
CREATE TABLE skill_versions (
skill_id TEXT NOT NULL, version TEXT NOT NULL,
manifest_hash TEXT NOT NULL CHECK(length(manifest_hash)=64),
state TEXT NOT NULL CHECK(state IN (
'DRAFT','QUARANTINED','VALIDATED','ACTIVE','DEPRECATED','REVOKED')),
manifest_json TEXT NOT NULL CHECK(json_valid(manifest_json)),
test_artifact_id TEXT REFERENCES artifacts(id),
created_utc TEXT NOT NULL,
PRIMARY KEY(skill_id,version)
);
CREATE UNIQUE INDEX one_active_skill
ON skill_versions(skill_id) WHERE state='ACTIVE';
