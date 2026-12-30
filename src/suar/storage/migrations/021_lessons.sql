-- What the owner told SUAR to remember about how they like things, in their own words.
CREATE TABLE lessons (
id TEXT PRIMARY KEY,
content TEXT NOT NULL UNIQUE,
created_utc TEXT NOT NULL
);
