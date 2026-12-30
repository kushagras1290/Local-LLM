-- Tools the owner chose to always allow in one scope. Only the approval questions named in the
-- broker are skipped; scopes are immutable, so a rule cannot widen.
CREATE TABLE standing_allows (
scope_id TEXT NOT NULL,
tool_name TEXT NOT NULL,
created_utc TEXT NOT NULL,
PRIMARY KEY (scope_id, tool_name)
);
