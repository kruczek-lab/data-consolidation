"""Saving check results to the catalog."""

from __future__ import annotations

import json

from archivist.integrity.grades import CHECKER_VERSION, Result
from archivist.util import now_iso

IMAGE_COLS = ("width", "height", "orientation", "taken_at", "taken_at_source", "subsec", "tz_offset", "make", "model",
              "software", "body_serial", "lens", "gps_lat", "gps_lon", "jpeg_quality", "has_exif")
VIDEO_COLS = ("duration_s", "width", "height", "codec", "creation_time", "make", "model", "live_photo_id", "drm")
AUDIO_COLS = ("codec", "lossless", "bitrate", "sample_rate", "channels", "bit_depth", "duration_s", "has_art", "drm")
AUDIO_TAGS = ("title", "artist", "album", "album_artist", "track", "disc", "date", "genre", "compilation")
MUSIC_COLS = ("version", "audio_md5", "pcm_md5", "decoded_s", "level_db", "cutoff_hz", "sample_rate", "fp_items", "fp",
              "profile")


def _clip(v, n=500):
    if isinstance(v, str):
        return v.replace("\x00", "").strip()[:n] or None
    if isinstance(v, bool):
        return int(v)
    return v


def store_result(conn, digest: bytes, result: Result, flags: dict | None = None) -> int | None:
    """Write ``result`` for the content with this digest. Returns the content id."""
    row = conn.execute("SELECT id FROM content WHERE blake3=?", (digest,)).fetchone()
    if not row:
        return None
    cid = row[0]
    flags = flags or {}
    conn.execute(
        "UPDATE content SET health=?, health_reasons=?, checker_version=?, checked_at=?, family=?, check_level=?, "
        "has_thumb=max(has_thumb, ?), has_preview=max(has_preview, ?), has_clip=max(has_clip, ?) WHERE id=?",
        (result.grade, json.dumps(result.reasons_json()), CHECKER_VERSION, now_iso(), result.family, result.level,
         flags.get("has_thumb", 0), flags.get("has_preview", 0), flags.get("has_clip", 0), cid))
    m = result.meta or {}
    if result.family in ("jpeg", "image", "raw") and m:
        vals = [_clip(m.get(c)) for c in IMAGE_COLS]
        conn.execute(f"INSERT OR REPLACE INTO image_meta (content_id, {', '.join(IMAGE_COLS)}) "
                     f"VALUES (?{', ?' * len(IMAGE_COLS)})", (cid, *vals))
    elif result.family == "video" and m:
        vals = [_clip(m.get(c)) for c in VIDEO_COLS]
        vals[VIDEO_COLS.index("drm")] = int(bool(m.get("drm")))
        conn.execute(f"INSERT OR REPLACE INTO video_meta (content_id, {', '.join(VIDEO_COLS)}) "
                     f"VALUES (?{', ?' * len(VIDEO_COLS)})", (cid, *vals))
    elif result.family == "audio" and m:
        vals = [_clip(m.get(c)) for c in AUDIO_COLS]
        vals[AUDIO_COLS.index("drm")] = int(bool(m.get("drm")))
        tags = m.get("tags") or {}
        vals += [_clip(tags.get(t)) for t in AUDIO_TAGS]
        cols = AUDIO_COLS + AUDIO_TAGS
        conn.execute(f"INSERT OR REPLACE INTO audio_meta (content_id, {', '.join(cols)}) "
                     f"VALUES (?{', ?' * len(cols)})", (cid, *vals))
        mu = m.get("music")
        if mu:
            vals = [mu.get(c) for c in MUSIC_COLS]
            conn.execute(f"INSERT OR REPLACE INTO audio_analysis (content_id, {', '.join(MUSIC_COLS)}, tags_json) "
                         f"VALUES (?{', ?' * len(MUSIC_COLS)}, ?)",
                         (cid, *vals, json.dumps(m.get("tags_all") or {}, ensure_ascii=False)))
    return cid
