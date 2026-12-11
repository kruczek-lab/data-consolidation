-- Phase 6: the copy plan, and the ledger of what the archive holds.
--
-- A plan says where every file that's kept goes in the archive. It's built from the
-- decisions (Phase 4) and the music layout (Phase 5) and changes nothing by itself:
-- copying needs the plan approved and dry run switched off. A plan built from older
-- scans or decisions is stale and has to be rebuilt and approved again.

CREATE TABLE plan (
  id             INTEGER PRIMARY KEY,
  created_at     TEXT NOT NULL,
  state          TEXT NOT NULL,     -- ready | approved | replaced
  basis          TEXT NOT NULL,     -- JSON: the scans, decisions and settings it was built from
  settings       TEXT NOT NULL,     -- JSON: the layout settings used
  dest_volume_id INTEGER REFERENCES volume(id),
  summary        TEXT,              -- JSON totals
  preflight      TEXT,              -- JSON [{key, level, title, text, count, examples}]
  approved_at    TEXT,
  compared_with  INTEGER            -- the approved plan it was compared with, when there was one
);

-- One row per file the archive will hold, copied from a source drive.
CREATE TABLE plan_item (
  id          INTEGER PRIMARY KEY,
  plan_id     INTEGER NOT NULL REFERENCES plan(id),
  dest_path   TEXT NOT NULL,        -- relative to the archive's root, '/'-separated
  dest_dir    TEXT NOT NULL,        -- its folder ('' for the root)
  content_id  INTEGER REFERENCES content(id),  -- NULL: a file only partly hashed (smart mode), unique by size
  file_id     INTEGER NOT NULL REFERENCES file(id),  -- the copy that gives it its place, name and date
  size        INTEGER NOT NULL,
  mtime_ns    INTEGER,              -- the oldest modification time among identical copies
  section     TEXT NOT NULL,        -- photos | music | files | quarantine
  flagged     INTEGER NOT NULL DEFAULT 0,  -- archived, but possibly damaged
  renamed     TEXT,                 -- why the name differs from the original: windows | long | clash
  pinned      INTEGER NOT NULL DEFAULT 0,  -- already in the archive at this path
  attempts    INTEGER NOT NULL DEFAULT 0,  -- copy attempts that failed
  error       TEXT                  -- the last copy failure, in plain words
);
CREATE INDEX plan_item_plan ON plan_item(plan_id, dest_path);
CREATE INDEX plan_item_dir ON plan_item(plan_id, dest_dir);
CREATE INDEX plan_item_content ON plan_item(content_id, plan_id, dest_path);
CREATE INDEX plan_item_file ON plan_item(file_id, plan_id, content_id);

-- Every folder of a plan with what's under it, for browsing the plan.
CREATE TABLE plan_folder (
  plan_id    INTEGER NOT NULL REFERENCES plan(id),
  path       TEXT NOT NULL,         -- '' for the archive's root
  parent     TEXT,
  files      INTEGER NOT NULL,      -- in the whole folder, subfolders included
  bytes      INTEGER NOT NULL,
  new_files  INTEGER NOT NULL,      -- not in the archive yet
  new_bytes  INTEGER NOT NULL,
  PRIMARY KEY (plan_id, path)
);
CREATE INDEX plan_folder_parent ON plan_folder(plan_id, parent);

-- What's on the destination (and its mirror), each file verified by reading it back.
CREATE TABLE archive_file (
  id             INTEGER PRIMARY KEY,
  volume_id      INTEGER NOT NULL REFERENCES volume(id),  -- the destination or mirror disk
  dest_path      TEXT NOT NULL,
  content_id     INTEGER REFERENCES content(id),           -- NULL for files the archive writes itself
  blake3         BLOB NOT NULL,     -- the bytes on disk, as verified
  size           INTEGER NOT NULL,
  kind           TEXT NOT NULL,     -- copy | generated (README, playlists, reports, manifest)
  source_file_id INTEGER,           -- the file it was read from
  plan_id        INTEGER,
  copied_at      TEXT NOT NULL,
  verified_at    TEXT NOT NULL,     -- the last time its bytes were read back and matched
  state          TEXT NOT NULL DEFAULT 'ok'  -- ok | superseded | missing | mismatch
);
CREATE UNIQUE INDEX archive_file_path ON archive_file(volume_id, dest_path);
CREATE INDEX archive_file_content ON archive_file(content_id);
