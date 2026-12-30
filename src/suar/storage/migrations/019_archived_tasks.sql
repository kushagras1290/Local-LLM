-- Tasks the owner put away. They stay complete and can be brought back.
CREATE TABLE archived_tasks (
task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
archived_utc TEXT NOT NULL
);
