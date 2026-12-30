CREATE TABLE attempts (
id TEXT PRIMARY KEY,
task_id TEXT NOT NULL REFERENCES tasks(id),
seq INTEGER NOT NULL CHECK(seq>0),
worker_id TEXT, lease_token TEXT, lease_until_utc TEXT,
started_utc TEXT NOT NULL, ended_utc TEXT,
outcome TEXT, UNIQUE(task_id,seq)
);
CREATE UNIQUE INDEX live_attempt
ON attempts(task_id) WHERE ended_utc IS NULL;
CREATE TABLE budgets (
task_id TEXT NOT NULL REFERENCES tasks(id),
kind TEXT NOT NULL,
limit_units INTEGER NOT NULL CHECK(limit_units>=0),
spent_units INTEGER NOT NULL DEFAULT 0 CHECK(spent_units>=0),
reserved_units INTEGER NOT NULL DEFAULT 0 CHECK(reserved_units>=0),
PRIMARY KEY(task_id,kind),
CHECK(spent_units+reserved_units<=limit_units)
);
CREATE TABLE budget_reservations (
id TEXT PRIMARY KEY,
task_id TEXT NOT NULL, kind TEXT NOT NULL,
units INTEGER NOT NULL CHECK(units>0),
state TEXT NOT NULL CHECK(state IN ('RESERVED','SETTLED','RELEASED')),
actual_units INTEGER CHECK(actual_units>=0 AND actual_units<=units),
FOREIGN KEY(task_id,kind) REFERENCES budgets(task_id,kind)
);
