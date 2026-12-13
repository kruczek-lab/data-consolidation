"""Writing the tags a song lacked into its copy on the archive (Settings → Music; off unless
you switch it on).

The layout (``archivist.music.layout``) works out the tags a kept song lacks: from another
version of the same recording left out for it, an old iTunes library, or iTunes' own folder
names, and keeps them in ``music_place.borrowed``. With **Write missing tags into the
archived songs** on, the plan gives each such song's item those tags, and the copy job writes
them into the archive's copy:

- only the archive's copy changes; the original on the source drive is never touched;
- only the tag block changes: mutagen rewrites the tags and leaves the sound as it was. Every
  tagged copy is then read back (as every copy is), and its sound is checked against the
  original's: the encoded audio's MD5 for lossy files, the decoded samples' MD5 for lossless
  ones, both measured from the original when the drive was scanned. A copy whose sound isn't
  bit-for-bit the original's is thrown away and the original copied unchanged instead;
- only formats whose tags every player reads are tagged (MP3, FLAC, AAC/ALAC in .m4a, Ogg
  Vorbis, Opus). WAV and AIFF files are copied unchanged: their place and name in the archive
  already say what they are;
- writing the same tags into the same bytes always gives the same bytes, so a lost or damaged
  copy can be made again from the original and checked against what was archived.
"""

from __future__ import annotations

import io
import json

SUPPORTED = {"mp3", "flac", "m4a", "ogg", "oga", "opus"}
MAX_BYTES = 400 << 20           # larger files are copied unchanged (tagging works in memory)
FIELDS = ("title", "artist", "album_artist", "album", "date", "genre", "track", "disc", "compilation")


class RetagError(Exception):
    pass


def available() -> bool:
    import importlib.util
    return importlib.util.find_spec("mutagen") is not None


def tags_to_write(borrowed: str | None) -> dict[str, str] | None:
    """{field: value} for the tags the layout took from elsewhere (a file name isn't a tag)."""
    if not borrowed:
        return None
    try:
        raw = json.loads(borrowed)
    except ValueError:
        return None
    out = {f: str(v[1]).strip() for f, v in raw.items()
           if f in FIELDS and isinstance(v, (list, tuple)) and len(v) == 2 and str(v[1]).strip()}
    return out or None


def can_tag(ext: str | None, size: int | None) -> bool:
    return (ext or "").lower() in SUPPORTED and size is not None and 0 < size <= MAX_BYTES


def _num(v: str) -> tuple[int, int]:
    """'3/12' -> (3, 12); '3' -> (3, 0)."""
    a, _, b = str(v).partition("/")
    try:
        n = int(a.strip() or 0)
    except ValueError:
        n = 0
    try:
        t = int(b.strip() or 0)
    except ValueError:
        t = 0
    return n, t


def _true(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "y")


# ── each kind of file ──────────────────────────────────────────────────────────
_ID3 = {"title": "TIT2", "artist": "TPE1", "album_artist": "TPE2", "album": "TALB", "date": "TDRC",
        "genre": "TCON", "track": "TRCK", "disc": "TPOS", "compilation": "TCMP"}
_VORBIS = {"title": "TITLE", "artist": "ARTIST", "album_artist": "ALBUMARTIST", "album": "ALBUM", "date": "DATE",
           "genre": "GENRE", "track": "TRACKNUMBER", "disc": "DISCNUMBER", "compilation": "COMPILATION"}
_MP4 = {"title": "\xa9nam", "artist": "\xa9ART", "album_artist": "aART", "album": "\xa9alb", "date": "\xa9day",
        "genre": "\xa9gen", "track": "trkn", "disc": "disk", "compilation": "cpil"}


def _mp3(buf: io.BytesIO, tags: dict) -> None:
    from mutagen import id3
    try:
        t = id3.ID3(buf)
        version = 3 if t.version[1] == 3 else 4
    except id3.ID3NoHeaderError:
        t = id3.ID3()
        version = 3                 # what Windows and old players read best
    for f, v in tags.items():
        frame = _ID3[f]
        t.delall(frame)
        if f == "compilation":
            if _true(v):
                t.add(id3.TCMP(encoding=3, text=["1"]))
            continue
        t.add(getattr(id3, frame)(encoding=1 if version == 3 else 3, text=[v]))
    if version == 3:
        t.update_to_v23()           # saved in the version it had (mutagen reads every tag as 2.4)
    buf.seek(0)
    t.save(buf, v1=id3.ID3v1SaveOptions.UPDATE, v2_version=version)


def _vorbis(f, tags: dict) -> None:
    if f.tags is None:
        f.add_tags()
    for k, v in tags.items():
        key = _VORBIS[k]
        if k == "compilation":
            if _true(v):
                f.tags[key] = ["1"]
            continue
        f.tags[key] = [v]


def _flac(buf: io.BytesIO, tags: dict) -> None:
    from mutagen.flac import FLAC
    f = FLAC(buf)
    _vorbis(f, tags)
    buf.seek(0)
    f.save(buf, deleteid3=False)


def _ogg(buf: io.BytesIO, tags: dict) -> None:
    from mutagen.oggopus import OggOpus
    from mutagen.oggvorbis import OggVorbis
    for kind in (OggVorbis, OggOpus):
        buf.seek(0)
        try:
            f = kind(buf)
        except Exception:
            continue
        _vorbis(f, tags)
        buf.seek(0)
        f.save(buf)
        return
    raise RetagError("not an Ogg Vorbis or Opus file")


def _mp4(buf: io.BytesIO, tags: dict) -> None:
    from mutagen.mp4 import MP4
    f = MP4(buf)
    if f.tags is None:
        f.add_tags()
    for k, v in tags.items():
        key = _MP4[k]
        if k in ("track", "disc"):
            n, total = _num(v)
            if n:
                f.tags[key] = [(n, total)]
        elif k == "compilation":
            if _true(v):
                f.tags[key] = True
        else:
            f.tags[key] = [v]
    buf.seek(0)
    f.save(buf)


_BY_EXT = {"mp3": _mp3, "flac": _flac, "m4a": _mp4, "ogg": _ogg, "oga": _ogg, "opus": _ogg}


def apply(data: bytes, ext: str, tags: dict) -> bytes:
    """The same file with these tags written in. Raises RetagError if it can't be done."""
    fn = _BY_EXT.get((ext or "").lower())
    if fn is None:
        raise RetagError(f"tags aren't written into .{ext} files")
    if not tags:
        raise RetagError("no tags to write")
    if not available():
        raise RetagError("mutagen isn't installed")
    buf = io.BytesIO(data)
    try:
        fn(buf, {k: v for k, v in tags.items() if k in FIELDS})
    except RetagError:
        raise
    except Exception as e:          # mutagen's own errors are many: any of them means "copy it unchanged"
        raise RetagError(f"{type(e).__name__}: {e}") from None
    out = buf.getvalue()
    if not out or out == data:
        raise RetagError("nothing changed")
    return out


def describe(tags: dict | None) -> str:
    """'title, artist, album' for the copy's list of what was written."""
    words = {"album_artist": "album artist", "date": "year", "track": "track number", "disc": "disc number"}
    return ", ".join(words.get(f, f) for f in FIELDS if tags and f in tags)
