-- Media and documents (P4): what was read from a file, how far, and where each stored line of
-- a citable source came from (a time range, a page, a slide, a frame).
CREATE TABLE media_items (
id TEXT PRIMARY KEY,
content_sha256 TEXT NOT NULL UNIQUE CHECK(length(content_sha256)=64),
path TEXT NOT NULL,
size_bytes INTEGER NOT NULL CHECK(size_bytes>=0),
family TEXT NOT NULL CHECK(family IN ('media','pdf','office','image','text')),
descriptor_json TEXT NOT NULL CHECK(json_valid(descriptor_json)),
created_utc TEXT NOT NULL,
used_utc TEXT NOT NULL
);
-- A file already hashed, so a follow-up question does not read gigabytes again.
CREATE TABLE media_files (
device INTEGER NOT NULL, inode INTEGER NOT NULL,
size_bytes INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
PRIMARY KEY(device,inode,size_bytes,mtime_ns)
);
CREATE TABLE media_layers (
id TEXT PRIMARY KEY,
media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
kind TEXT NOT NULL CHECK(kind IN ('CAPTION','SPEECH','SCREEN','TEXT')),
variant TEXT NOT NULL,
method TEXT NOT NULL,
-- How far the work got and how much there is: milliseconds for media, pages for a PDF.
covered INTEGER NOT NULL DEFAULT 0 CHECK(covered>=0),
total INTEGER NOT NULL DEFAULT 0 CHECK(total>=0),
complete INTEGER NOT NULL DEFAULT 0 CHECK(complete IN (0,1)),
notes_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(notes_json)),
source_id TEXT REFERENCES sources(id),
source_segments INTEGER NOT NULL DEFAULT 0,
updated_utc TEXT NOT NULL,
UNIQUE(media_id,kind,variant)
);
CREATE TABLE media_segments (
id INTEGER PRIMARY KEY,
layer_id TEXT NOT NULL REFERENCES media_layers(id) ON DELETE CASCADE,
start_ms INTEGER, end_ms INTEGER,
text TEXT NOT NULL,
confidence REAL,
locator_json TEXT NOT NULL CHECK(json_valid(locator_json)),
detail_json TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(detail_json)),
CHECK(start_ms IS NULL OR (start_ms>=0 AND end_ms>=start_ms))
);
CREATE INDEX media_segments_by_layer ON media_segments(layer_id,id);
CREATE TABLE media_spans (
source_id TEXT NOT NULL REFERENCES sources(id),
start_char INTEGER NOT NULL CHECK(start_char>=0),
end_char INTEGER NOT NULL,
start_ms INTEGER, end_ms INTEGER,
locator_json TEXT NOT NULL CHECK(json_valid(locator_json)),
PRIMARY KEY(source_id,start_char),
CHECK(end_char>start_char),
CHECK(start_ms IS NULL OR (start_ms>=0 AND end_ms>=start_ms))
);
CREATE TABLE media_sources (
source_id TEXT PRIMARY KEY REFERENCES sources(id),
media_id TEXT NOT NULL REFERENCES media_items(id) ON DELETE CASCADE,
kind TEXT NOT NULL
);
