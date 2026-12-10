-- Phase 3: what's duplicated, and how. Everything here is recomputed by the
-- 'analyze' job from the catalog and the preview cache; no drive is needed.
-- Nothing in these tables is a decision: deciding what to keep is Phase 4.

-- Directory summaries, computed bottom-up over the files that count (no junk, system
-- or trash files). NULL when part of the subtree isn't fingerprinted yet.
ALTER TABLE dir ADD COLUMN tree_hash BLOB;       -- names and contents: exact copies
ALTER TABLE dir ADD COLUMN content_hash BLOB;    -- contents only: renamed or reorganized copies
ALTER TABLE dir ADD COLUMN minhash BLOB;         -- 64 x uint32: near-identical candidates
ALTER TABLE dir ADD COLUMN sum_files INTEGER;    -- files and bytes that count, whole subtree
ALTER TABLE dir ADD COLUMN sum_bytes INTEGER;
ALTER TABLE dir ADD COLUMN atomic_item_id INTEGER;
CREATE INDEX dir_tree_hash ON dir(tree_hash);
CREATE INDEX dir_content_hash ON dir(content_hash);

-- What a file is, for the archive's layout (Phase 6): photo | camera_video | music | files
ALTER TABLE file ADD COLUMN category TEXT;
ALTER TABLE file ADD COLUMN unit_id INTEGER;
ALTER TABLE file ADD COLUMN atomic_item_id INTEGER;
CREATE INDEX file_unit ON file(unit_id);
CREATE INDEX file_atomic ON file(atomic_item_id);

-- Folders that are kept whole: photo libraries, app bundles, git repositories, VMs, ...
CREATE TABLE atomic_item (
  id           INTEGER PRIMARY KEY,
  volume_id    INTEGER NOT NULL REFERENCES volume(id),
  root_dir_id  INTEGER NOT NULL UNIQUE REFERENCES dir(id),
  kind         TEXT NOT NULL,      -- photos_library | lightroom | app | git | vm | bundle | time_machine
  name         TEXT NOT NULL,
  n_files      INTEGER,
  n_bytes      INTEGER,
  tree_hash    BLOB                -- the root dir's tree_hash: identity as a whole
);

-- A photo and its companions in the same folder: RAW+JPEG, sidecars, Live Photo video.
CREATE TABLE unit (
  id         INTEGER PRIMARY KEY,
  volume_id  INTEGER NOT NULL REFERENCES volume(id),
  dir_id     INTEGER NOT NULL REFERENCES dir(id),
  kind       TEXT NOT NULL,        -- raw_jpeg | live_photo | sidecar | edited
  stem       TEXT NOT NULL
);
CREATE TABLE unit_member (
  unit_id  INTEGER NOT NULL REFERENCES unit(id),
  file_id  INTEGER NOT NULL REFERENCES file(id),
  role     TEXT NOT NULL,          -- primary | raw | jpeg | sidecar | live_video | edited
  PRIMARY KEY (unit_id, file_id)
);
CREATE INDEX unit_member_file ON unit_member(file_id);

-- Perceptual hashes of pictures (and video poster frames), from the cached thumbnails.
ALTER TABLE image_meta ADD COLUMN phash INTEGER;
ALTER TABLE image_meta ADD COLUMN dhash INTEGER;
ALTER TABLE video_meta ADD COLUMN phash INTEGER;

-- Evidence between two contents (a < b).
CREATE TABLE relation (
  a           INTEGER NOT NULL REFERENCES content(id),
  b           INTEGER NOT NULL REFERENCES content(id),
  kind        TEXT NOT NULL,       -- resave | downscaled | damaged_copy | edit | burst | similar | reencode
  better      INTEGER,             -- the better copy, when one is strictly better
  confidence  TEXT NOT NULL,       -- high | medium | low
  score       REAL,                -- picture similarity, 0..1
  details     TEXT,                -- JSON: plain-language signals
  PRIMARY KEY (a, b, kind)
);
CREATE INDEX relation_b ON relation(b);

-- What was found, grouped for the screens.
CREATE TABLE dgroup (
  id            INTEGER PRIMARY KEY,
  kind          TEXT NOT NULL,     -- folder | near_photo | burst | edit | near_video | atomic
  key           TEXT NOT NULL,     -- stable identity: sorted member keys
  label         TEXT,              -- identical | renamed | near (folders); the relation summary otherwise
  n_members     INTEGER NOT NULL,
  size_bytes    INTEGER,           -- the largest member
  savings_bytes INTEGER,           -- what keeping one would save (not a decision)
  confidence    TEXT,
  explanation   TEXT,
  details       TEXT,              -- JSON
  updated_at    TEXT
);
CREATE INDEX dgroup_kind ON dgroup(kind, savings_bytes);
CREATE TABLE dgroup_member (
  group_id  INTEGER NOT NULL REFERENCES dgroup(id),
  ref_type  TEXT NOT NULL,         -- dir | content | atomic
  ref_id    INTEGER NOT NULL,
  role      TEXT,                  -- best | copy | smaller | lower_quality | damaged | edited | burst | ...
  details   TEXT,                  -- JSON
  PRIMARY KEY (group_id, ref_type, ref_id)
);
CREATE INDEX dgroup_member_ref ON dgroup_member(ref_type, ref_id);
