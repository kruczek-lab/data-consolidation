"""Playlists and old iTunes libraries, read from the copies kept while scanning.

Formats: M3U and M3U8 (Winamp, foobar2000, VLC, iTunes exports), PLS, WPL and ZPL
(Windows Media Player, Zune), ASX, XSPF, and the iTunes library XML: its playlists, and
each song's tags, rating and play count. Winamp's ``playlists.xml`` gives its playlist
files their names. The binary iTunes ``.itl`` can't be read; iTunes kept the XML beside it.

Each entry is then looked for in the catalog, in this order:

1. relative to the playlist's own folder on its drive, exactly as written;
2. by the longest matching end of its path, on any drive. ``C:\\Users\\Bob\\Music\\
   Radiohead\\OK Computer\\01 Airbag.mp3`` finds ``Backup/Music/Radiohead/OK Computer/
   01 Airbag.mp3``. The file name alone is enough only when it means something and just
   one song has it;
3. by the artist and title the playlist gives (``#EXTINF``, or the iTunes library), when
   exactly one song has them.

Which copy of a song is archived is decided later; the rebuilt playlist points at the
kept one (see ``archivist.music.layout``).
"""

from __future__ import annotations

import plistlib
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from urllib.parse import unquote

from archivist.catalog import NOT_CONTENT
from archivist.music import capture

NC = int(NOT_CONTENT)
FORMATS = {"m3u": "m3u", "m3u8": "m3u", "pls": "pls", "wpl": "wpl", "zpl": "wpl", "xspf": "xspf",
           "asx": "asx", "wax": "asx", "wvx": "asx"}
FORMAT_NAMES = {"m3u": "M3U playlist", "pls": "PLS playlist", "wpl": "Windows Media Player playlist",
                "xspf": "XSPF playlist", "asx": "ASX playlist", "itunes": "iTunes library"}
_SCHEME = re.compile(r"^([a-z][a-z0-9+.-]*):", re.I)
_DRIVE = re.compile(r"^/?([a-z]):(/|$)", re.I)
_PLS_LINE = re.compile(r"^\s*(file|title)(\d+)\s*=\s*(.*)$", re.I)
_MEANINGLESS = re.compile(r"^(\d+|(track|audio track|piste|titel|pista|untitled|unknown|new recording|"
                          r"recording|audio)[ _-]*\d*)$", re.I)
_TRACK_PREFIX = re.compile(r"^\s*(\d{1,2}[-.]\s?)?\d{1,3}\s*[-._)]?\s+")
# iTunes' own lists: the library, Music, Movies, Podcasts, Purchased, Genius and so on.
_ITUNES_SKIP = ("Master", "Distinguished Kind", "Folder", "Purchased Music")


@dataclass
class Entry:
    raw: str
    hint: str = ""          # "Artist - Title", as the playlist shows it
    artist: str = ""
    title: str = ""
    album: str = ""
    track_id: int | None = None     # iTunes: the song in the library


@dataclass
class Parsed:
    format: str
    title: str = ""
    entries: list[Entry] = field(default_factory=list)


class Unreadable(ValueError):
    """The file isn't a playlist this can read; the message says why, in plain words."""


# ── reading the formats ────────────────────────────────────────────────────────
def decode_text(data: bytes) -> str:
    """Playlists from Windows are often in the old Windows code page, not UTF-8."""
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", "replace")
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


def parse(data: bytes, ext: str) -> Parsed:
    fmt = FORMATS.get((ext or "").lower())
    if fmt is None:
        raise Unreadable("Not a playlist format that can be read.")
    if fmt == "m3u":
        return _m3u(decode_text(data))
    if fmt == "pls":
        return _pls(decode_text(data))
    return {"wpl": _wpl, "xspf": _xspf, "asx": _asx}[fmt](data)


def _m3u(text: str) -> Parsed:
    p = Parsed("m3u")
    hint = ""
    for line in text.splitlines():
        s = line.strip().lstrip("\ufeff")
        if not s:
            continue
        if s.startswith("#"):
            up = s.upper()
            if up.startswith("#EXTINF:"):
                hint = s[8:].partition(",")[2].strip()
            elif up.startswith("#PLAYLIST:"):
                p.title = s[10:].strip()
            continue
        p.entries.append(_with_hint(Entry(s), hint))
        hint = ""
    return p


def _pls(text: str) -> Parsed:
    files: dict[int, str] = {}
    titles: dict[int, str] = {}
    for line in text.splitlines():
        m = _PLS_LINE.match(line)
        if m:
            (files if m.group(1).lower() == "file" else titles)[int(m.group(2))] = m.group(3).strip()
    return Parsed("pls", entries=[_with_hint(Entry(files[n]), titles.get(n, "")) for n in sorted(files)])


def _with_hint(e: Entry, hint: str) -> Entry:
    e.hint = hint
    if " - " in hint:
        e.artist, _, e.title = (x.strip() for x in hint.partition(" - "))
    elif hint:
        e.title = hint
    return e


def _xml(data: bytes) -> ET.Element:
    if re.search(rb"<!ENTITY", data[:65536], re.I):
        raise Unreadable("It declares XML entities, which aren't read, for safety.")
    try:
        return ET.fromstring(data)
    except ET.ParseError as e:
        raise Unreadable(f"It isn't well-formed XML ({e}).") from None


def _local(tag) -> str:
    return str(tag).rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _wpl(data: bytes) -> Parsed:
    root = _xml(data)
    p = Parsed("wpl")
    for el in root.iter():
        t = _local(el.tag)
        if t == "title" and not p.title and el.text:
            p.title = el.text.strip()
        elif t == "media":
            src = {k.lower(): v for k, v in el.attrib.items()}.get("src")
            if src:
                p.entries.append(Entry(src.strip()))
    return p


def _asx(data: bytes) -> Parsed:
    p = Parsed("asx")
    try:
        root = _xml(data)
    except Unreadable:
        # ASX files are often not quite XML (a bare &, upper-case tags): take the addresses.
        text = decode_text(data)
        p.entries = [Entry(m.group(1).strip()) for m in re.finditer(r'<ref\s+href\s*=\s*"([^"]+)"', text, re.I)]
        if not p.entries:
            raise
        return p
    for el in root:
        t = _local(el.tag)
        if t == "title" and el.text:
            p.title = el.text.strip()
        elif t == "entry":
            title = next((c.text.strip() for c in el if _local(c.tag) == "title" and c.text), "")
            for ref in el:
                if _local(ref.tag) == "ref":
                    href = {k.lower(): v for k, v in ref.attrib.items()}.get("href")
                    if href:
                        p.entries.append(_with_hint(Entry(href.strip()), title))
                        break
    return p


def _xspf(data: bytes) -> Parsed:
    root = _xml(data)
    p = Parsed("xspf")
    for el in root:
        if _local(el.tag) == "title" and el.text:
            p.title = el.text.strip()
    for track in root.iter():
        if _local(track.tag) != "track":
            continue
        info = {_local(c.tag): (c.text or "").strip() for c in track}
        if info.get("location"):
            e = Entry(info["location"], artist=info.get("creator", ""), title=info.get("title", ""),
                      album=info.get("album", ""))
            e.hint = " - ".join(x for x in (e.artist, e.title) if x)
            p.entries.append(e)
    return p


# ── iTunes ─────────────────────────────────────────────────────────────────────
@dataclass
class ITunesTrack:
    track_id: int
    location: str
    name: str = ""
    artist: str = ""
    album_artist: str = ""
    album: str = ""
    year: int | None = None
    genre: str = ""
    disc: int | None = None
    discs: int | None = None
    track: int | None = None
    tracks: int | None = None
    compilation: bool = False
    rating: int | None = None
    play_count: int | None = None
    skip_count: int | None = None
    date_added: str | None = None
    last_played: str | None = None


@dataclass
class ITunesList:
    key: str
    name: str
    smart: bool
    track_ids: list[int]


def parse_itunes(data: bytes) -> tuple[list[ITunesTrack], list[ITunesList]]:
    if re.search(rb"<!ENTITY", data[:65536], re.I):
        raise Unreadable("It declares XML entities, which aren't read, for safety.")
    try:
        lib = plistlib.loads(data, fmt=plistlib.FMT_XML)
    except Exception as e:  # noqa: BLE001 - any parse failure means the same thing here
        raise Unreadable(f"It isn't a readable iTunes library ({str(e)[:80] or type(e).__name__}).") from None
    if not isinstance(lib, dict) or not isinstance(lib.get("Tracks"), dict):
        raise Unreadable("It isn't an iTunes library: there's no list of songs in it.")

    def num(v) -> int | None:
        return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 else None

    def when(v) -> str | None:
        return v.strftime("%Y-%m-%d %H:%M:%S") if isinstance(v, datetime) else None

    tracks = []
    for t in lib["Tracks"].values():
        if not isinstance(t, dict) or not isinstance(t.get("Track ID"), int):
            continue
        rating = num(t.get("Rating"))
        tracks.append(ITunesTrack(
            t["Track ID"], str(t.get("Location") or ""), str(t.get("Name") or ""), str(t.get("Artist") or ""),
            str(t.get("Album Artist") or ""), str(t.get("Album") or ""), num(t.get("Year")), str(t.get("Genre") or ""),
            num(t.get("Disc Number")), num(t.get("Disc Count")), num(t.get("Track Number")), num(t.get("Track Count")),
            bool(t.get("Compilation")), None if t.get("Rating Computed") else rating, num(t.get("Play Count")),
            num(t.get("Skip Count")), when(t.get("Date Added")), when(t.get("Play Date UTC"))))
    lists = []
    for pl in lib.get("Playlists") or []:
        if not isinstance(pl, dict) or any(pl.get(k) for k in _ITUNES_SKIP) or pl.get("Visible") is False:
            continue
        ids = [i.get("Track ID") for i in pl.get("Playlist Items") or [] if isinstance(i, dict)]
        ids = [i for i in ids if isinstance(i, int)]
        if ids:
            lists.append(ITunesList(str(pl.get("Playlist Persistent ID") or pl.get("Playlist ID") or len(lists)),
                                    str(pl.get("Name") or "Playlist"), "Smart Info" in pl, ids))
    return tracks, lists


def winamp_names(data: bytes) -> dict[str, str]:
    """Winamp's playlists.xml: playlist file name -> the name you gave it."""
    try:
        root = _xml(data)
    except Unreadable:
        return {}
    out = {}
    for el in root.iter():
        if _local(el.tag) == "playlist":
            a = {k.lower(): v for k, v in el.attrib.items()}
            if a.get("filename") and a.get("title"):
                out[a["filename"].replace("\\", "/").rsplit("/", 1)[-1].casefold()] = a["title"].strip()
    return out


# ── where an entry points ──────────────────────────────────────────────────────
def path_parts(raw: str, base: list[str]) -> tuple[list[str] | None, bool]:
    """The folder and file names an entry gives, and whether they are relative to the
    playlist (resolved against ``base``). (None, False) for an internet address."""
    s = raw.strip().strip('"').strip()
    m = _SCHEME.match(s)
    if m and len(m.group(1)) > 1:
        if m.group(1).lower() != "file":
            return None, False
        s = unquote(s[5:])
        if s.lower().startswith("//localhost/"):
            s = s[11:]
        elif s.startswith("///"):
            s = s[2:]
        elif s.startswith("//"):
            s = "//" + s[2:]            # file://server/share/...: a network path
    s = unicodedata.normalize("NFC", s.replace("\\", "/"))
    absolute = True
    d = _DRIVE.match(s)
    if d:
        s = s[d.end():]
    elif s.startswith("//"):
        s = "/".join(s[2:].split("/")[2:])      # \\server\share\...
    elif s.startswith("/"):
        low = s.lower()
        if low.startswith("/volumes/"):
            s = "/".join(s.split("/")[3:])      # a Mac's other drives
        elif low.startswith("/media/") or low.startswith("/mnt/"):
            s = "/".join(s.split("/")[2:])
    else:
        absolute = False
    parts: list[str] = [] if absolute else list(base)
    for p in s.split("/"):
        if p in ("", "."):
            continue
        if p == "..":
            if parts:
                parts.pop()
            continue
        parts.append(p)
    return parts, not absolute


@dataclass
class Found:
    content_id: int | None
    how: str | None
    status: str          # found | ambiguous | missing | stream


class Finder:
    """Finds the files playlists name, among every playable file in the catalog."""

    def __init__(self, conn):
        self.by_name: dict[str, list[tuple]] = defaultdict(list)
        self.by_path: dict[tuple, int] = {}
        for fid, vol, cid, name, path in conn.execute(
                "SELECT f.id, f.volume_id, f.content_id, f.name, d.path FROM file f JOIN dir d ON d.id=f.dir_id "
                "WHERE f.kind IN ('audio','video') AND f.content_id IS NOT NULL AND (f.flags & ?)=0 ORDER BY f.id",
                (NC,)):
            key = _fold(name)
            dirs = tuple(_fold(p) for p in path.split("/") if p)
            self.by_name[key].append((fid, vol, cid, dirs))
            self.by_path.setdefault((vol, "/".join((*dirs, key))), cid)
        self.group: dict[int, int] = dict(conn.execute(
            "SELECT m.ref_id, m.group_id FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
            "WHERE g.kind='music' AND m.ref_type='content'").fetchall())
        self.by_tags: dict[tuple, set[int]] = defaultdict(set)
        for cid, artist, title in conn.execute(
                "SELECT content_id, coalesce(nullif(artist,''), album_artist), title FROM audio_meta "
                "WHERE title IS NOT NULL AND title <> ''"):
            if artist:
                self.by_tags[(_norm(artist), _norm(title))].add(cid)

    def _one(self, cids) -> int | None:
        """The song, when every candidate is the same one (the same content, or recordings
        grouped together as one song)."""
        cids = set(cids)
        if len(cids) == 1:
            return next(iter(cids))
        groups = {self.group.get(c) for c in cids}
        if len(groups) == 1 and None not in groups:
            return min(cids)
        return None

    def find(self, raw: str, *, volume_id: int | None = None, base: list[str] | None = None,
             artist: str = "", title: str = "") -> Found:
        parts, relative = path_parts(raw, base or [])
        if parts is None:
            return Found(None, None, "stream")
        if parts:
            folded = [_fold(p) for p in parts]
            if volume_id is not None:
                cid = self.by_path.get((volume_id, "/".join(folded)))
                if cid is not None:
                    return Found(cid, "path", "found")
            hit = self._by_suffix(folded, volume_id)
            if hit:
                return hit
        if artist and title:
            cids = self.by_tags.get((_norm(artist), _norm(title)))
            if cids:
                one = self._one(cids)
                if one is not None:
                    return Found(one, "tags", "found")
        return Found(None, None, "missing")

    def _by_suffix(self, folded: list[str], volume_id: int | None) -> Found | None:
        cands = self.by_name.get(folded[-1])
        if not cands:
            return None
        want = folded[:-1]
        scored = []
        for fid, vol, cid, dirs in cands:
            n = 1
            for a, b in zip(reversed(want), reversed(dirs)):
                if a != b:
                    break
                n += 1
            scored.append((n, vol == volume_id, fid, cid))
        best = max(s[0] for s in scored)
        top = [s for s in scored if s[0] == best]
        if any(s[1] for s in top):
            top = [s for s in top if s[1]]
        stem = folded[-1].rsplit(".", 1)[0]
        one = self._one(s[3] for s in top)
        if best == 1 and (one is None or _MEANINGLESS.match(_TRACK_PREFIX.sub("", stem) or stem)):
            return None          # only the name matches, and it could be anything
        if one is not None:
            return Found(one, "suffix", "found")
        return Found(min(top, key=lambda s: s[2])[3], "suffix", "ambiguous")


def _fold(s: str) -> str:
    return unicodedata.normalize("NFC", s).casefold()


def _norm(s: str) -> str:
    from archivist.analysis.music import norm
    return norm(s)


# ── reading everything captured ────────────────────────────────────────────────
def read_all(conn, check=None) -> dict:
    """Read every captured playlist and iTunes library again, and look for their songs.

    Reading and matching only read the catalog; what they found is written at the end, in
    one short transaction."""
    out = _Out()
    totals = {"playlists": 0, "entries": 0, "found": 0, "libraries": 0, "unreadable": 0}
    sources = conn.execute(
        "SELECT k.content_id, k.kind, min(f.id) FROM captured k JOIN file f ON f.content_id=k.content_id "
        "AND (f.flags & ?)=0 WHERE k.kind IN ('playlist','itunes_xml','winamp_list') GROUP BY k.content_id "
        "ORDER BY k.content_id", (NC,)).fetchall()
    if not sources:
        out.write(conn)
        return {"playlists": 0, "entries": 0, "found": 0, "libraries": 0}
    finder = Finder(conn)
    names = _winamp_titles(conn, [s for s in sources if s[1] == "winamp_list"])
    for i, (cid, kind, fid) in enumerate(sources):
        if check:
            check(i, len(sources))
        if kind == "winamp_list":
            continue
        f = conn.execute("SELECT f.volume_id, f.name, f.ext, d.path, f.dir_id FROM file f JOIN dir d ON d.id=f.dir_id "
                         "WHERE f.id=?", (fid,)).fetchone()
        data = capture.load(conn, cid)
        if data is None or f is None:
            continue
        vol, name, ext, dpath, dir_id = f
        if kind == "itunes_xml":
            _read_itunes(out, cid, fid, vol, data, finder, totals)
            continue
        stem = name.rsplit(".", 1)[0] if "." in name[1:] else name
        try:
            parsed = parse(data, ext)
        except Unreadable as e:
            out.broken.append((cid, fid, FORMATS.get(ext.lower(), ext.lower()), stem, str(e)))
            totals["unreadable"] += 1
            continue
        title = names.get((dir_id, name.casefold())) or parsed.title or stem
        base = [p for p in dpath.split("/") if p]
        rows = []
        for pos, e in enumerate(parsed.entries):
            hit = finder.find(e.raw, volume_id=vol, base=base, artist=e.artist, title=e.title)
            rows.append((pos, e.raw[:1000], e.hint[:300] or None, hit.content_id, hit.how, hit.status))
        _save(out, cid, fid, "", parsed.format, title, False, rows, totals)
    out.write(conn)
    return totals


class _Out:
    """What read_all found, written in one go at the end."""

    def __init__(self):
        self.broken: list[tuple] = []          # playlists that couldn't be read
        self.lists: list[tuple] = []           # (playlist row, its entries)
        self.tracks: list[tuple] = []          # iTunes library tracks

    def write(self, conn) -> None:
        from archivist import db
        with db.tx(conn):
            conn.execute("DELETE FROM playlist_entry")
            conn.execute("DELETE FROM playlist")
            conn.execute("DELETE FROM library_track")
            conn.executemany("INSERT INTO playlist (content_id, file_id, format, name, error) VALUES (?,?,?,?,?)",
                             self.broken)
            conn.executemany(
                "INSERT OR REPLACE INTO library_track (library_id, track_id, location, content_id, how, name, artist, "
                "album_artist, album, year, genre, disc, discs, track, tracks, compilation, rating, play_count, "
                "skip_count, date_added, last_played) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", self.tracks)
            for row, entries in self.lists:
                pid = conn.execute("INSERT INTO playlist (content_id, file_id, list_key, format, name, smart, n_entries) "
                                   "VALUES (?,?,?,?,?,?,?)", row).lastrowid
                conn.executemany("INSERT INTO playlist_entry (playlist_id, pos, raw, hint, content_id, how, status) "
                                 "VALUES (?,?,?,?,?,?,?)", [(pid, *r) for r in entries])


def _winamp_titles(conn, lists) -> dict[tuple, str]:
    """(folder, playlist file name) -> the name Winamp showed, for every copy of playlists.xml."""
    out = {}
    for cid, _, _ in lists:
        data = capture.load(conn, cid)
        titles = winamp_names(data) if data else {}
        if not titles:
            continue
        for (dir_id,) in conn.execute("SELECT DISTINCT dir_id FROM file WHERE content_id=?", (cid,)):
            for fname, title in titles.items():
                out[(dir_id, fname)] = title
    return out


def _save(out: _Out, cid, fid, key, fmt, name, smart, rows, totals) -> None:
    out.lists.append(((cid, fid, key, fmt, name[:200], int(smart), len(rows)), rows))
    totals["playlists"] += 1
    totals["entries"] += len(rows)
    totals["found"] += sum(1 for r in rows if r[5] in ("found", "ambiguous"))


def _read_itunes(out: _Out, cid, fid, vol, data, finder: Finder, totals) -> None:
    try:
        tracks, lists = parse_itunes(data)
    except Unreadable as e:
        out.broken.append((cid, fid, "itunes", "iTunes library", str(e)))
        totals["unreadable"] += 1
        return
    totals["libraries"] += 1
    found: dict[int, tuple] = {}
    rows = []
    for t in tracks:
        hit = finder.find(t.location, volume_id=vol, artist=t.artist or t.album_artist, title=t.name) \
            if t.location else Found(None, None, "missing")
        found[t.track_id] = (t, hit)
        rows.append((cid, t.track_id, t.location[:1000], hit.content_id, hit.how, t.name, t.artist, t.album_artist,
                     t.album, t.year, t.genre, t.disc, t.discs, t.track, t.tracks, int(t.compilation), t.rating,
                     t.play_count, t.skip_count, t.date_added, t.last_played))
    out.tracks.extend(rows)
    for pl in lists:
        entries = []
        for pos, tid in enumerate(pl.track_ids):
            t, hit = found.get(tid, (None, Found(None, None, "missing")))
            raw = t.location if t else f"(song {tid}, not in the library)"
            hint = " - ".join(x for x in ((t.artist, t.name) if t else ()) if x)
            entries.append((pos, raw[:1000], hint[:300] or None, hit.content_id, hit.how, hit.status))
        _save(out, cid, fid, pl.key, "itunes", pl.name, pl.smart, entries, totals)
