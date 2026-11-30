-- Phase 2: integrity checks and media details.
-- Health belongs to the content (the exact bytes), so each distinct file is checked once
-- however many copies of it exist.

ALTER TABLE content ADD COLUMN family TEXT;            -- jpeg | image | raw | video | audio | pdf | zip | generic
ALTER TABLE content ADD COLUMN check_level TEXT;       -- decoded | structure | basic
ALTER TABLE content ADD COLUMN has_thumb INTEGER NOT NULL DEFAULT 0;
ALTER TABLE content ADD COLUMN has_preview INTEGER NOT NULL DEFAULT 0;
ALTER TABLE content ADD COLUMN has_clip INTEGER NOT NULL DEFAULT 0;
CREATE INDEX content_health ON content(health);
CREATE INDEX content_checked ON content(checker_version);

CREATE TABLE image_meta (
  content_id      INTEGER PRIMARY KEY REFERENCES content(id),
  width           INTEGER,
  height          INTEGER,
  orientation     INTEGER,
  taken_at        TEXT,       -- camera clock, local time as recorded (no zone)
  taken_at_source TEXT,       -- exif
  subsec          TEXT,
  tz_offset       TEXT,
  make            TEXT,
  model           TEXT,
  software        TEXT,
  body_serial     TEXT,
  lens            TEXT,
  gps_lat         REAL,
  gps_lon         REAL,
  jpeg_quality    INTEGER,
  has_exif        INTEGER
);
CREATE INDEX image_meta_taken ON image_meta(taken_at);
CREATE INDEX image_meta_camera ON image_meta(make, model);

CREATE TABLE video_meta (
  content_id      INTEGER PRIMARY KEY REFERENCES content(id),
  duration_s      REAL,
  width           INTEGER,
  height          INTEGER,
  codec           TEXT,
  creation_time   TEXT,
  make            TEXT,
  model           TEXT,
  live_photo_id   TEXT,       -- pairs an iPhone Live Photo's video with its still
  drm             INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX video_meta_live ON video_meta(live_photo_id);

CREATE TABLE audio_meta (
  content_id      INTEGER PRIMARY KEY REFERENCES content(id),
  codec           TEXT,
  lossless        INTEGER,
  bitrate         INTEGER,
  sample_rate     INTEGER,
  channels        INTEGER,
  bit_depth       INTEGER,
  duration_s      REAL,
  has_art         INTEGER,
  drm             INTEGER NOT NULL DEFAULT 0,
  title           TEXT,
  artist          TEXT,
  album           TEXT,
  album_artist    TEXT,
  track           TEXT,
  disc            TEXT,
  date            TEXT,
  genre           TEXT,
  compilation     TEXT
);
CREATE INDEX audio_meta_album ON audio_meta(album_artist, album);
