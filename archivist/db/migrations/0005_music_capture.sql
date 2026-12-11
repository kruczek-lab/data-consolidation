-- Phase 5, first part: what's measured from music while a drive is scanned, and copies
-- of playlists and old player libraries. Both are read in the same pass as the hashing,
-- so a drive never has to be plugged in again for them.

-- One row per distinct audio content (alongside audio_meta from 0002).
CREATE TABLE audio_analysis (
  content_id   INTEGER PRIMARY KEY REFERENCES content(id),
  version      INTEGER NOT NULL,
  audio_md5    TEXT,          -- MD5 of the encoded audio packets: the same with any tags
  pcm_md5      TEXT,          -- lossless only: MD5 of the decoded samples, the same in FLAC, ALAC or WAV
  decoded_s    REAL,          -- how much decoded, in seconds
  level_db     REAL,          -- average level below 15 kHz (sampled), for telling remasters apart
  cutoff_hz    INTEGER,       -- where the sound stops abruptly (lossy encoding), or NULL
  sample_rate  INTEGER,
  fp_items     INTEGER,
  fp           BLOB,          -- Chromaprint fingerprint, archivist.music.fingerprint.pack
  profile      BLOB,          -- average level per 250 Hz, one signed byte each
  tags_json    TEXT           -- every tag the file carries (values cut to 300 characters)
);
CREATE INDEX audio_analysis_md5 ON audio_analysis(audio_md5) WHERE audio_md5 IS NOT NULL;
CREATE INDEX audio_analysis_pcm ON audio_analysis(pcm_md5) WHERE pcm_md5 IS NOT NULL;

-- Playlists, cue sheets and iTunes / Winamp library files, compressed, once per content.
CREATE TABLE captured (
  content_id   INTEGER PRIMARY KEY REFERENCES content(id),
  kind         TEXT NOT NULL,  -- playlist | cue | itunes_xml | itunes_db | winamp_list
  size         INTEGER NOT NULL,
  data         BLOB NOT NULL,  -- zlib
  captured_at  TEXT NOT NULL
);

-- The checker moves to version 2 for audio only. Everything else checked by version 1 is
-- unchanged, so it's marked current: a drive scanned again re-reads just its music.
UPDATE content SET checker_version = 2
 WHERE checker_version = 1 AND (family IS NULL OR family <> 'audio');
CREATE INDEX content_checker ON content(checker_version);   -- finds what's left to re-check, quickly
