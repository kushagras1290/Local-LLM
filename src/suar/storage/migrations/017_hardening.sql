-- MCP: the owner's pin for each configured local server (B41). One row per server name.
CREATE TABLE mcp_servers (
name TEXT PRIMARY KEY,
state TEXT NOT NULL CHECK(state IN ('APPROVED','DISABLED')),
pin_sha256 TEXT NOT NULL CHECK(length(pin_sha256)=64),
launch_sha256 TEXT NOT NULL CHECK(length(launch_sha256)=64),
protocol_version TEXT NOT NULL,
server_info_json TEXT NOT NULL CHECK(json_valid(server_info_json)),
tools_json TEXT NOT NULL CHECK(json_valid(tools_json)),
effects_json TEXT NOT NULL CHECK(json_valid(effects_json)),
approved_utc TEXT NOT NULL,
disabled_utc TEXT,
disabled_reason TEXT
);
