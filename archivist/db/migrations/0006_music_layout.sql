-- Phase 5, third part: where each song will be in the archive, the playlists rebuilt to
-- point at it, and what old music players' libraries knew. Nothing here copies anything:
-- Phase 6 builds the copy plan from it, and that plan needs your approval.

-- Playlists read from the captured playlist files and iTunes libraries. Rebuilt by the
-- analyze job; the songs they name are found in the catalog then.
CREATE TABLE playlist (
  id          INTEGER PRIMARY KEY,
  content_id  INTEGER NOT NULL REFERENCES content(id),   -- the playlist or library file it was read from
  file_id     INTEGER REFERENCES file(id),               -- one copy of that file: its name and place
  list_key    TEXT NOT NULL DEFAULT '',                   -- iTunes: the playlist's ID in the library
  format      TEXT NOT NULL,     -- m3u | pls | wpl | xspf | asx | itunes
  name        TEXT NOT NULL,
  smart       INTEGER NOT NULL DEFAULT 0,                 -- an iTunes smart playlist, as it was when saved
  n_entries   INTEGER NOT NULL DEFAULT 0,
  error       TEXT,              -- why it couldn't be read
  out_name    TEXT,              -- its name in Music/_Playlists/ (set with the music layout)
  same_as     INTEGER            -- the same songs in the same order as this playlist: written once
);
CREATE UNIQUE INDEX playlist_source ON playlist(content_id, list_key);

CREATE TABLE playlist_entry (
  playlist_id INTEGER NOT NULL REFERENCES playlist(id),
  pos         INTEGER NOT NULL,
  raw         TEXT,              -- the path or address as the playlist gives it
  hint        TEXT,              -- the title it gives, if any
  content_id  INTEGER,           -- the song it names, as found in the catalog
  how         TEXT,              -- path (exactly) | suffix (by the end of its path) | tags (by artist and title)
  status      TEXT NOT NULL,     -- found | ambiguous | missing | stream
  PRIMARY KEY (playlist_id, pos)
);
CREATE INDEX playlist_entry_content ON playlist_entry(content_id);

-- Songs listed in old iTunes libraries: the tags iTunes kept for them (WAV files had none
-- of their own), and their ratings and play counts.
CREATE TABLE library_track (
  library_id   INTEGER NOT NULL REFERENCES content(id),   -- the library file
  track_id     INTEGER NOT NULL,
  location     TEXT,
  content_id   INTEGER,          -- the song in the catalog, when found
  how          TEXT,
  name TEXT, artist TEXT, album_artist TEXT, album TEXT, year INTEGER, genre TEXT,
  disc INTEGER, discs INTEGER, track INTEGER, tracks INTEGER, compilation INTEGER,
  rating       INTEGER,          -- 0-100 (20 per star)
  play_count   INTEGER,
  skip_count   INTEGER,
  date_added   TEXT,
  last_played  TEXT,
  PRIMARY KEY (library_id, track_id)
);
CREATE INDEX library_track_content ON library_track(content_id);

-- Where each archived song goes, under Music/ in the archive. Rebuilt whenever the
-- decisions change; a song that's left out or quarantined has no row.
CREATE TABLE music_place (
  content_id   INTEGER PRIMARY KEY REFERENCES content(id),
  file_id      INTEGER NOT NULL REFERENCES file(id),     -- the copy that's archived
  folder       TEXT NOT NULL,    -- relative to Music/, '/'-separated
  name         TEXT NOT NULL,
  album_key    TEXT,             -- songs filed together; NULL when unsorted
  status       TEXT NOT NULL,    -- album | compilation | loose (no album) | unsorted
  tags_from    TEXT,             -- file | itunes (its library) | itunes_folder (iTunes' own folder names)
  artist TEXT, album_artist TEXT, album TEXT, year TEXT, disc INTEGER, discs INTEGER, track INTEGER, title TEXT,
  note         TEXT              -- why it's unsorted, or anything else worth knowing
);
CREATE INDEX music_place_folder ON music_place(folder);
CREATE INDEX music_place_album ON music_place(album_key);

-- Other files the music layout decides about: loose cover pictures and cue sheets travel
-- with their album; old player databases and their artwork caches aren't archived unless
-- you ask for them in Settings.
CREATE TABLE music_extra (
  content_id  INTEGER NOT NULL REFERENCES content(id),
  file_id     INTEGER NOT NULL REFERENCES file(id),
  role        TEXT NOT NULL,     -- cover | cue | player_db | player_art
  folder      TEXT,              -- cover and cue: the album's folder under Music/
  name        TEXT,
  note        TEXT,
  PRIMARY KEY (content_id, file_id)
);
CREATE INDEX music_extra_file ON music_extra(file_id);

-- Look for duplicates once more after this update, so the playlists and iTunes libraries
-- on drives scanned before it are read and the music filed. The worker does that by
-- itself when the catalog has no analyzed_rev (and the automatic search is on).
DELETE FROM meta WHERE key = 'analyzed_rev';
