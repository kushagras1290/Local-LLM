-- Memory trust and lifecycle (B27). The record and FTS tables are in 005.
-- Who wrote a record decides how it may reach the model. The default is the untrusted value, so
-- a row written by any path that forgets to say is never treated as the owner's words.
-- It lives beside the record, not in it, so the record table from 005 keeps its shape.
CREATE TABLE memory_trust (
memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE DEFERRABLE INITIALLY DEFERRED,
origin TEXT NOT NULL CHECK(origin IN ('OWNER','DERIVED')),
updated_utc TEXT
);
INSERT INTO memory_trust(memory_id,origin) SELECT id,'DERIVED' FROM memories;
-- Every record gets its trust row in the statement that creates it. The owner's path writes the
-- OWNER row first, in the same transaction; anything else falls through to DERIVED here.
CREATE TRIGGER memory_trust_default AFTER INSERT ON memories
BEGIN INSERT INTO memory_trust(memory_id,origin) SELECT NEW.id,'DERIVED'
WHERE NOT EXISTS(SELECT 1 FROM memory_trust WHERE memory_id=NEW.id); END;
-- No later statement can promote a record: not an insert, an update, a replace or a delete.
CREATE TRIGGER memory_trust_first BEFORE INSERT ON memory_trust
WHEN NEW.origin<>'DERIVED' AND EXISTS(SELECT 1 FROM memories WHERE id=NEW.memory_id)
BEGIN SELECT RAISE(ABORT,'memory origin is immutable'); END;
CREATE TRIGGER memory_origin_fixed BEFORE UPDATE OF origin,memory_id ON memory_trust
WHEN NEW.origin IS NOT OLD.origin OR NEW.memory_id IS NOT OLD.memory_id
BEGIN SELECT RAISE(ABORT,'memory origin is immutable'); END;
CREATE TRIGGER memory_trust_kept BEFORE DELETE ON memory_trust
WHEN EXISTS(SELECT 1 FROM memories WHERE id=OLD.memory_id)
BEGIN SELECT RAISE(ABORT,'memory origin is immutable'); END;
CREATE INDEX memory_retention ON memory_trust(updated_utc);
CREATE VIEW memory_records AS
SELECT m.rowid AS position,m.id,m.scope_id,m.kind,m.content,m.provenance_json,m.confidence,
m.supersedes,m.state,m.created_utc,m.expires_utc,
coalesce(t.origin,'DERIVED') AS origin,t.updated_utc
FROM memories m LEFT JOIN memory_trust t ON t.memory_id=m.id;
-- A correction is a new row. One record has at most one successor, so history is a line.
CREATE UNIQUE INDEX memory_one_successor ON memories(supersedes) WHERE supersedes IS NOT NULL;
-- Nor can an update reword a record or move it to another scope.
CREATE TRIGGER memory_content_fixed BEFORE UPDATE OF content ON memories
WHEN NEW.content IS NOT OLD.content
BEGIN SELECT RAISE(ABORT,'memory content is immutable'); END;
CREATE TRIGGER memory_scope_fixed BEFORE UPDATE OF scope_id ON memories
WHEN NEW.scope_id IS NOT OLD.scope_id
BEGIN SELECT RAISE(ABORT,'memory scope is immutable'); END;
-- Optional sentence vectors (B28), filled only while features.memory.embeddings is on. They are
-- derived from a record's text, so they go when the record goes or stops being active.
CREATE TABLE memory_vectors (
memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
model TEXT NOT NULL,
dimension INTEGER NOT NULL CHECK(dimension>0),
vector BLOB NOT NULL
);
CREATE TRIGGER memory_vector_stale AFTER UPDATE OF state ON memories
WHEN NEW.state<>'ACTIVE'
BEGIN DELETE FROM memory_vectors WHERE memory_id=NEW.id; END;
