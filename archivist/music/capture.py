"""Small files worth keeping a copy of in the catalog, read while the drive is scanned.

Playlists, cue sheets and old music players' library files only matter for what they
say. Copying their bytes into the catalog while the drive is being hashed anyway means
playlists can be rebuilt later, and an old iTunes library's tags, ratings and play counts
read, without plugging the drive in again. They're stored once per distinct content,
compressed.
"""

from __future__ import annotations

import re
import zlib

MAX_BYTES = 256 << 20          # an iTunes library of 100,000 songs is about 150 MB of XML

PLAYLIST_EXTS = {"m3u", "m3u8", "pls", "wpl", "zpl", "xspf", "asx", "wax", "wvx"}
KINDS_BY_EXT = {**{e: "playlist" for e in PLAYLIST_EXTS}, "cue": "cue", "itl": "itunes_db"}
_ITUNES_XML = re.compile(r"^itunes (music )?library\.xml$", re.I)
_ITUNES_DB = re.compile(r"^itunes( \d+)?( music)? library$", re.I)     # Mac libraries have no extension
_WINAMP = re.compile(r"^playlists\.xml$", re.I)                         # Winamp's list of its playlists


def kind_for(name: str, ext: str, size: int | None = None) -> str | None:
    """What a file is, if it's one to keep a copy of; None otherwise."""
    if size is not None and (size <= 0 or size > MAX_BYTES):
        return None
    ext = (ext or "").lower()
    if ext in KINDS_BY_EXT:
        if KINDS_BY_EXT[ext] != "itunes_db" and size is not None and size > 16 << 20:
            return None                 # a 16 MB "playlist" isn't one
        return KINDS_BY_EXT[ext]
    if _ITUNES_XML.match(name or ""):
        return "itunes_xml"
    if not ext and _ITUNES_DB.match(name or ""):
        return "itunes_db"
    if _WINAMP.match(name or "") and size is not None and size <= 4 << 20:
        return "winamp_list"
    return None


def sql_candidates(alias: str = "f") -> tuple[str, list]:
    """A WHERE fragment (and its parameters) for files that might be kept, by name alone."""
    exts = sorted(KINDS_BY_EXT)
    names = ["itunes library.xml", "itunes music library.xml", "itunes library", "itunes music library",
             "playlists.xml"]
    return (f"({alias}.ext IN ({','.join('?' * len(exts))}) OR lower({alias}.name) IN ({','.join('?' * len(names))}) "
            f"OR lower({alias}.name) GLOB 'itunes [0-9]* library')", [*exts, *names])


def pack(data: bytes) -> bytes:
    return zlib.compress(data, 6)


def unpack(blob: bytes) -> bytes:
    return zlib.decompress(blob)


def store(conn, content_id: int, kind: str, data: bytes) -> None:
    from archivist.util import now_iso
    conn.execute("INSERT OR IGNORE INTO captured (content_id, kind, size, data, captured_at) VALUES (?, ?, ?, ?, ?)",
                 (content_id, kind, len(data), pack(data), now_iso()))


def load(conn, content_id: int) -> bytes | None:
    row = conn.execute("SELECT data FROM captured WHERE content_id=?", (content_id,)).fetchone()
    return unpack(row[0]) if row else None
