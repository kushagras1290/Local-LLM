-- Desktop: short-lived element handles from Accessibility snapshots, and one row per screen capture.
CREATE TABLE desktop_snapshots (
id TEXT PRIMARY KEY,
task_id TEXT NOT NULL REFERENCES tasks(id),
action_id TEXT REFERENCES actions(id),
number INTEGER NOT NULL CHECK(number>0),
bundle_id TEXT NOT NULL, app_name TEXT NOT NULL,
pid INTEGER NOT NULL, started_ms INTEGER NOT NULL,
window_json TEXT NOT NULL CHECK(json_valid(window_json)),
revision TEXT NOT NULL,
unstable INTEGER NOT NULL CHECK(unstable IN (0,1)),
created_utc TEXT NOT NULL, expires_utc TEXT NOT NULL,
UNIQUE(task_id,number)
);
CREATE TABLE desktop_elements (
snapshot_id TEXT NOT NULL REFERENCES desktop_snapshots(id) ON DELETE CASCADE,
number INTEGER NOT NULL CHECK(number>0),
path TEXT NOT NULL, fingerprint TEXT NOT NULL, chain TEXT NOT NULL,
descriptor_json TEXT NOT NULL CHECK(json_valid(descriptor_json)),
PRIMARY KEY(snapshot_id,number)
);
-- artifact_id is not a foreign key: the artifact store removes expired artifacts on its own.
CREATE TABLE desktop_captures (
id TEXT PRIMARY KEY,
task_id TEXT NOT NULL REFERENCES tasks(id),
action_id TEXT REFERENCES actions(id),
artifact_id TEXT NOT NULL, sha256 TEXT NOT NULL CHECK(length(sha256)=64),
target_json TEXT NOT NULL CHECK(json_valid(target_json)),
width INTEGER NOT NULL, height INTEGER NOT NULL, scale REAL NOT NULL,
captured_utc TEXT NOT NULL, expires_utc TEXT NOT NULL,
removed_utc TEXT
);
CREATE INDEX desktop_captures_by_expiry ON desktop_captures(expires_utc) WHERE removed_utc IS NULL;
