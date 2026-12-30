-- A chat message is a task that follows the one before it.
-- previous_task_id has no foreign key: a deleted earlier turn must still count as read content.
CREATE TABLE task_follows (
task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE,
previous_task_id TEXT NOT NULL
);
-- The model's reasoning before each step, so the owner can see why it did something.
CREATE TABLE step_thoughts (
task_id TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
step INTEGER NOT NULL,
thought TEXT NOT NULL,
PRIMARY KEY (task_id, step)
);
