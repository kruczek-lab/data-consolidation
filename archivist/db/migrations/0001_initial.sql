-- Phase 1 catalog: settings, auth, devices and volumes, the file catalog, jobs and events.
-- Later phases add tables in their own migrations.

CREATE TABLE setting (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL                        -- JSON
);

CREATE TABLE meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
INSERT INTO meta (key, value) VALUES ('catalog_rev', '0');

CREATE TABLE web_session (
  token_hash BLOB PRIMARY KEY,               -- sha256 of the cookie value
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  last_seen  TEXT,
  user_agent TEXT
);

-- ───────────── Devices and volumes ─────────────
CREATE TABLE disk (
  id             INTEGER PRIMARY KEY,
  serial         TEXT,
  serial_trusted INTEGER NOT NULL DEFAULT 0, -- many USB bridges report fake or shared serials
  wwn            TEXT,
  ptuuid         TEXT,                       -- partition-table id (GPT disk GUID or MBR id)
  model          TEXT,
  vendor         TEXT,
  size_bytes     INTEGER,
  rotational     INTEGER,
  first_seen     TEXT NOT NULL,
  last_seen      TEXT
);

CREATE TABLE volume (
  id              INTEGER PRIMARY KEY,
  label           TEXT NOT NULL,             -- your friendly name
  role            TEXT NOT NULL DEFAULT 'source' CHECK (role IN ('source', 'destination')),
  disk_id         INTEGER REFERENCES disk(id),
  fs_type         TEXT,
  fs_uuid         TEXT,
  fs_label        TEXT,
  part_uuid       TEXT,
  part_number     INTEGER,
  part_offset     INTEGER,
  size_bytes      INTEGER,
  fingerprint     TEXT NOT NULL DEFAULT '{}', -- JSON identity evidence
  identity_state  TEXT NOT NULL DEFAULT 'confirmed', -- confirmed | auto | needs_confirmation
  encryption      TEXT,                      -- NULL | bitlocker | luks | filevault | apfs_encrypted | unknown
  profile         TEXT,                      -- NULL | windows_system | macos_system
  codepage        TEXT,                      -- FAT short-name codepage, e.g. 437
  image_of        INTEGER REFERENCES volume(id),
  image_path      TEXT,
  include_system  INTEGER NOT NULL DEFAULT 0, -- also hash OS and program folders
  scan_state      TEXT NOT NULL DEFAULT 'never', -- never | inventory | inventoried | hashing | scanned
  scan_rev        INTEGER NOT NULL DEFAULT 0,    -- increments with each full inventory pass
  last_inventory_at TEXT,
  last_deep_at    TEXT,
  file_count      INTEGER,
  total_bytes     INTEGER,
  skipped_bytes   INTEGER,                   -- junk, trash and system folders
  unique_bytes    INTEGER,                   -- exists on no other volume
  unique_estimate INTEGER NOT NULL DEFAULT 1, -- 1 until every file is fully hashed
  pending_bytes   INTEGER NOT NULL DEFAULT 0, -- smart mode: bytes to read to confirm matches
  notes           TEXT,
  created_at      TEXT NOT NULL
);

CREATE TABLE connection (                    -- one row per attach
  id                 INTEGER PRIMARY KEY,
  volume_id          INTEGER REFERENCES volume(id),
  kname              TEXT NOT NULL,
  dev_path           TEXT NOT NULL,
  mount_path         TEXT,
  attached_at        TEXT NOT NULL,
  detached_at        TEXT,
  bus                TEXT,                   -- usb | sata | nvme | loop | other
  link_mbps          INTEGER,
  usb_driver         TEXT,                   -- uas | usb-storage
  device_usb_version TEXT,
  slow_port          INTEGER NOT NULL DEFAULT 0,
  slow_reason        TEXT,
  measured_read_mbps REAL
);
CREATE INDEX connection_volume ON connection(volume_id, attached_at);

CREATE TABLE smart_snapshot (
  id             INTEGER PRIMARY KEY,
  disk_id        INTEGER REFERENCES disk(id),
  volume_id      INTEGER REFERENCES volume(id),
  taken_at       TEXT NOT NULL,
  available      INTEGER NOT NULL,           -- 0 when the adapter does not pass SMART through
  verdict        TEXT NOT NULL,              -- good | caution | at_risk | unknown
  summary        TEXT NOT NULL,              -- plain-language one-liner
  passed         INTEGER,
  reallocated    INTEGER,
  pending        INTEGER,
  uncorrectable  INTEGER,
  crc_errors     INTEGER,
  power_on_hours INTEGER,
  temp_c         INTEGER,
  raw_json       TEXT
);
CREATE INDEX smart_volume ON smart_snapshot(volume_id, taken_at);

-- What is plugged in right now, as the worker sees it.
CREATE TABLE attached_device (
  kname            TEXT PRIMARY KEY,         -- e.g. sdb1
  dev_path         TEXT NOT NULL,
  disk_kname       TEXT,
  info             TEXT NOT NULL,            -- JSON probe result
  encryption       TEXT,
  match_state      TEXT NOT NULL,            -- new | matched | ambiguous | encrypted | unsupported | destination | error
  match_candidates TEXT,                     -- JSON [{volume_id, label, score, reasons}]
  volume_id        INTEGER REFERENCES volume(id),
  connection_id    INTEGER REFERENCES connection(id),
  mount_path       TEXT,
  mount_error      TEXT,
  first_seen       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);

-- ───────────── The catalog ─────────────
CREATE TABLE dir (
  id         INTEGER PRIMARY KEY,
  volume_id  INTEGER NOT NULL REFERENCES volume(id),
  parent_id  INTEGER REFERENCES dir(id),
  name_raw   BLOB NOT NULL,                  -- exact bytes from the filesystem
  name       TEXT NOT NULL,                  -- NFC, for display and comparison
  path       TEXT NOT NULL,                  -- NFC, relative to the volume root ('' for the root)
  path_raw   BLOB NOT NULL,                  -- exact bytes of the relative path
  depth      INTEGER NOT NULL,
  scan_state TEXT NOT NULL DEFAULT 'pending', -- pending | done | error | junk | trash
  flags      INTEGER NOT NULL DEFAULT 0,
  seen_rev   INTEGER NOT NULL DEFAULT 0,
  n_files    INTEGER,                        -- subtree totals, filled after inventory
  n_bytes    INTEGER,
  error      TEXT
);
CREATE UNIQUE INDEX dir_unique ON dir(volume_id, coalesce(parent_id, 0), name_raw);
CREATE INDEX dir_parent ON dir(parent_id);
CREATE INDEX dir_vol_state ON dir(volume_id, scan_state);

CREATE TABLE content (                       -- one row per distinct byte sequence
  id              INTEGER PRIMARY KEY,
  blake3          BLOB NOT NULL UNIQUE,      -- 32 bytes
  size            INTEGER NOT NULL,
  health          TEXT NOT NULL DEFAULT 'unchecked',
  health_reasons  TEXT,
  checker_version INTEGER,
  checked_at      TEXT
);

CREATE TABLE file (                          -- one row per file instance on a volume
  id             INTEGER PRIMARY KEY,
  volume_id      INTEGER NOT NULL REFERENCES volume(id),
  dir_id         INTEGER NOT NULL REFERENCES dir(id),
  name_raw       BLOB NOT NULL,
  name           TEXT NOT NULL,
  ext            TEXT NOT NULL DEFAULT '',
  size           INTEGER NOT NULL,
  mtime_ns       INTEGER,
  ctime_ns       INTEGER,
  btime_ns       INTEGER,
  inode          INTEGER,
  nlink          INTEGER,
  kind           TEXT NOT NULL DEFAULT 'other', -- photo | raw | image | video | audio | document | archive | other
  flags          INTEGER NOT NULL DEFAULT 0,    -- see archivist.catalog.Flags
  partial_hash   BLOB,                          -- 16 bytes: size + first and last 64 KiB
  content_id     INTEGER REFERENCES content(id),
  hash_state     TEXT NOT NULL DEFAULT 'none',  -- none | partial | full | pending_reconnect | error | skipped
  read_error     TEXT,
  symlink_target TEXT,
  seen_rev       INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX file_unique ON file(dir_id, name_raw);
CREATE INDEX file_vol_state ON file(volume_id, hash_state);
CREATE INDEX file_size_partial ON file(size, partial_hash);
CREATE INDEX file_content ON file(content_id);
CREATE INDEX file_inode ON file(volume_id, inode);

CREATE VIRTUAL TABLE file_fts USING fts5(name, content='file', content_rowid='id', tokenize='trigram');
CREATE TRIGGER file_fts_ai AFTER INSERT ON file BEGIN
  INSERT INTO file_fts(rowid, name) VALUES (new.id, new.name);
END;
CREATE TRIGGER file_fts_ad AFTER DELETE ON file BEGIN
  INSERT INTO file_fts(file_fts, rowid, name) VALUES ('delete', old.id, old.name);
END;
CREATE TRIGGER file_fts_au AFTER UPDATE OF name ON file BEGIN
  INSERT INTO file_fts(file_fts, rowid, name) VALUES ('delete', old.id, old.name);
  INSERT INTO file_fts(rowid, name) VALUES (new.id, new.name);
END;

CREATE VIRTUAL TABLE dir_fts USING fts5(name, content='dir', content_rowid='id', tokenize='trigram');
CREATE TRIGGER dir_fts_ai AFTER INSERT ON dir BEGIN
  INSERT INTO dir_fts(rowid, name) VALUES (new.id, new.name);
END;
CREATE TRIGGER dir_fts_ad AFTER DELETE ON dir BEGIN
  INSERT INTO dir_fts(dir_fts, rowid, name) VALUES ('delete', old.id, old.name);
END;
CREATE TRIGGER dir_fts_au AFTER UPDATE OF name ON dir BEGIN
  INSERT INTO dir_fts(dir_fts, rowid, name) VALUES ('delete', old.id, old.name);
  INSERT INTO dir_fts(rowid, name) VALUES (new.id, new.name);
END;

CREATE TABLE io_error (
  id        INTEGER PRIMARY KEY,
  volume_id INTEGER NOT NULL REFERENCES volume(id),
  file_id   INTEGER REFERENCES file(id),
  dir_id    INTEGER REFERENCES dir(id),
  job_id    INTEGER,
  ts        TEXT NOT NULL,
  op        TEXT NOT NULL,                   -- list | stat | read
  errno     INTEGER,
  message   TEXT
);
CREATE INDEX io_error_volume ON io_error(volume_id, ts);

-- ───────────── Jobs and events ─────────────
CREATE TABLE job (
  id           INTEGER PRIMARY KEY,
  kind         TEXT NOT NULL,                -- inventory | hash | backup
  volume_id    INTEGER REFERENCES volume(id),
  state        TEXT NOT NULL,                -- queued | running | paused | waiting_for_drive | done | failed | cancelled
  pause_reason TEXT,                         -- user | drive_disconnected | io_errors | restart
  requested    TEXT,                         -- pause | cancel (set by the UI, honoured by the worker)
  params       TEXT NOT NULL DEFAULT '{}',
  checkpoint   TEXT NOT NULL DEFAULT '{}',
  progress     TEXT NOT NULL DEFAULT '{}',
  summary      TEXT,
  error        TEXT,
  then_kind    TEXT,                         -- job to queue when this one finishes (inventory → hash)
  created_at   TEXT NOT NULL,
  started_at   TEXT,
  heartbeat_at TEXT,
  finished_at  TEXT
);
CREATE INDEX job_state ON job(state);
CREATE INDEX job_volume ON job(volume_id, created_at);

CREATE TABLE event (                         -- repeats bump count instead of adding rows
  id        INTEGER PRIMARY KEY,
  first_ts  TEXT NOT NULL,
  last_ts   TEXT NOT NULL,
  level     TEXT NOT NULL,                   -- info | warn | error
  code      TEXT NOT NULL,
  message   TEXT NOT NULL,
  job_id    INTEGER,
  volume_id INTEGER,
  dedup_key TEXT,
  count     INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX event_last ON event(last_ts);
CREATE INDEX event_dedup ON event(dedup_key, last_ts);

CREATE TABLE catalog_backup (
  id           INTEGER PRIMARY KEY,
  ts           TEXT NOT NULL,
  path         TEXT NOT NULL,
  location     TEXT NOT NULL,                -- local | destination
  size         INTEGER,
  integrity_ok INTEGER NOT NULL
);
