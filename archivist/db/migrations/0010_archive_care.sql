-- archivist: rebuilds-tables
-- Phase 6: looking after the archive once it's copied.
--
-- * A second archive disk, the mirror: a copy of the archive kept somewhere else. A disk's
--   role can now be 'mirror' as well as 'source' or 'destination'. SQLite can't change a
--   column's CHECK in place, so the volume table is rebuilt with the same rows and ids
--   (the first line above tells the upgrade to do that with foreign keys switched off,
--   and to check them before it commits).
-- * Checking the archive (the verify job): what the last check of each archived file found.
-- * Files a later plan replaced, moved aside to _Archivist/superseded/ rather than deleted.

CREATE TABLE volume_new (
  id              INTEGER PRIMARY KEY,
  label           TEXT NOT NULL,             -- your friendly name
  role            TEXT NOT NULL DEFAULT 'source' CHECK (role IN ('source', 'destination', 'mirror')),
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
INSERT INTO volume_new SELECT * FROM volume;
DROP TABLE volume;
ALTER TABLE volume_new RENAME TO volume;

-- What the last check of each archived file found. state stays what the file is (ok: part
-- of the archive; superseded: moved aside); problem is what's wrong with it, if anything.
ALTER TABLE archive_file ADD COLUMN problem TEXT;        -- NULL | missing | mismatch | unreadable
ALTER TABLE archive_file ADD COLUMN found BLOB;          -- the BLAKE3 a check read, when it didn't match
ALTER TABLE archive_file ADD COLUMN checked_at TEXT;     -- the last check, whatever it found
-- Moved aside to _Archivist/superseded/.
ALTER TABLE archive_file ADD COLUMN moved_from TEXT;     -- where it was in the archive
ALTER TABLE archive_file ADD COLUMN superseded_at TEXT;
ALTER TABLE archive_file ADD COLUMN reason TEXT;         -- replaced | duplicate | damaged | changed
ALTER TABLE archive_file ADD COLUMN superseded_by INTEGER;  -- the archive_file (same disk) that took its place
-- On the mirror: the destination's archive_file this file is a copy of.
ALTER TABLE archive_file ADD COLUMN copy_of INTEGER;
CREATE INDEX archive_file_state ON archive_file(volume_id, state, problem);
CREATE INDEX archive_file_blake3 ON archive_file(blake3);
CREATE INDEX archive_file_copy_of ON archive_file(copy_of);

-- One row per check of an archive disk.
CREATE TABLE verify_run (
  id           INTEGER PRIMARY KEY,
  volume_id    INTEGER NOT NULL REFERENCES volume(id),
  job_id       INTEGER,
  scheduled    INTEGER NOT NULL DEFAULT 0,   -- the monthly check, not one you asked for
  started_at   TEXT NOT NULL,
  finished_at  TEXT,
  state        TEXT NOT NULL,                -- running | done | stopped
  files        INTEGER NOT NULL DEFAULT 0,   -- files read
  bytes        INTEGER NOT NULL DEFAULT 0,
  ok           INTEGER NOT NULL DEFAULT 0,
  missing      INTEGER NOT NULL DEFAULT 0,
  mismatch     INTEGER NOT NULL DEFAULT 0,
  unreadable   INTEGER NOT NULL DEFAULT 0,
  unexpected   INTEGER NOT NULL DEFAULT 0,   -- files on the disk the archive didn't put there
  unexpected_bytes INTEGER NOT NULL DEFAULT 0,
  examples     TEXT                          -- JSON {"unexpected": [{path, size}]}, a few hundred at most
);
CREATE INDEX verify_run_volume ON verify_run(volume_id, id);
