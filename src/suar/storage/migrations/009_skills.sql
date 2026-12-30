-- Skill packages (B29, C07). skill_versions (005) keeps the state and the one-active pointer;
-- these hold what the pointer refers to and who used it.
CREATE TABLE skill_packages (
skill_id TEXT NOT NULL, version TEXT NOT NULL,
package_hash TEXT NOT NULL CHECK(length(package_hash)=64),
source TEXT NOT NULL CHECK(source IN ('owner','external','model')),
provenance_json TEXT NOT NULL CHECK(json_valid(provenance_json)),
size_bytes INTEGER NOT NULL CHECK(size_bytes>=0),
tested_hash TEXT CHECK(tested_hash IS NULL OR length(tested_hash)=64),
tested_utc TEXT,
tests_passed INTEGER CHECK(tests_passed IS NULL OR tests_passed IN (0,1)),
test_sha256 TEXT CHECK(test_sha256 IS NULL OR length(test_sha256)=64),
approved_hash TEXT CHECK(approved_hash IS NULL OR length(approved_hash)=64),
approved_utc TEXT, activated_utc TEXT,
revoked_utc TEXT, revoke_reason TEXT,
PRIMARY KEY(skill_id,version),
FOREIGN KEY(skill_id,version) REFERENCES skill_versions(skill_id,version) ON DELETE CASCADE
);
CREATE TABLE skill_files (
skill_id TEXT NOT NULL, version TEXT NOT NULL,
path TEXT NOT NULL,
sha256 TEXT NOT NULL CHECK(length(sha256)=64),
content BLOB NOT NULL,
PRIMARY KEY(skill_id,version,path),
FOREIGN KEY(skill_id,version) REFERENCES skill_versions(skill_id,version) ON DELETE CASCADE
);
-- Not tied to skill_versions: the record of who ran what outlives removal (RB08).
CREATE TABLE skill_uses (
action_id TEXT PRIMARY KEY REFERENCES actions(id),
task_id TEXT NOT NULL REFERENCES tasks(id),
skill_id TEXT NOT NULL, version TEXT NOT NULL,
package_hash TEXT NOT NULL CHECK(length(package_hash)=64),
used_utc TEXT NOT NULL
);
CREATE INDEX skill_uses_by_skill ON skill_uses(skill_id,version);
CREATE INDEX skill_uses_by_task ON skill_uses(task_id,skill_id);
