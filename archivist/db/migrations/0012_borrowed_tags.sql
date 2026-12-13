-- Tags a kept song lacks, filled in from elsewhere: from another version of the same
-- recording (say, a well-tagged MP3 left out for a better-sounding FLAC that has none), from
-- an old iTunes library, or from iTunes' own folder names. The archive files and names the
-- song by them.

ALTER TABLE music_place ADD COLUMN borrowed TEXT;       -- JSON {field: [where from, value]}: version | itunes | itunes_folder
ALTER TABLE music_place ADD COLUMN tags_donor INTEGER;  -- the version (content) whose tags or file name were taken

-- Your choice of the version a song takes its tags from, overriding the automatic one:
-- donor_id is that version's content, or 0 for none (the song's own tags only).
CREATE TABLE tag_source (
  content_id INTEGER PRIMARY KEY REFERENCES content(id),
  donor_id   INTEGER NOT NULL,
  ts         TEXT NOT NULL
);
