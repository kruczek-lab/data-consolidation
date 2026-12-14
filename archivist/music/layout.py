"""Where each archived song goes, under ``Music/`` in the archive.

Built from the catalog and the decisions; nothing is copied here (Phase 6 does that, from
an approved plan). It's rebuilt whenever the decisions or the folder templates change.

* **Albums**: ``{albumartist}/{album}[ ({year})]/[{disc}-][{track:02} - ]{title}``. A part
  in square brackets is left out when a field in it is empty. The disc number shows only
  when the album has more than one disc. Featured artists stay in the title; the folder
  uses the album artist, or else the artist most of the album's songs have, without
  "feat. ...".
* **Compilations** (the compilation flag with no single album artist, a "Various Artists"
  album artist, or a folder where one album's songs have three or more different artists)
  go under ``Compilations/{album}``, with the artist in each file name.
* **Songs with an artist and title but no album** go to ``{artist}/Unknown Album/``.
* **Songs without enough tags** go to ``_Unsorted/{drive}/{original folder}/``, under
  their own names. They are never guessed. Before that, two other sources are tried: an old
  iTunes library that lists the song (iTunes kept WAV files' tags only in its library),
  and iTunes' own ``iTunes Music/Artist/Album/01 Title`` folders.
* **The same album found in two places** is one folder: songs are grouped by album artist
  and album, ignoring case, accents and punctuation. The year is the one most of its songs
  give; two editions with different years whose track numbers overlap get a folder each.
* **Names** are safe on NTFS and in Windows: ``<>:"/\\|?*`` become ``_`` (as iTunes does),
  no trailing dots or spaces, no reserved names (CON, NUL, ...), and no name over 100
  characters. Two songs that would get the same name are numbered, the better-sounding
  one first.
* **Loose cover pictures** (``cover``, ``folder`` or ``front`` .jpg/.png) travel with
  their album when their folder holds that album only. **Cue sheets** travel with the
  file they describe, which then keeps its own name, since the cue sheet refers to it.
* **Old player files** (iTunes, Windows Media Player and Winamp databases and artwork
  caches) are listed so the plan can skip them, unless you keep them in Settings.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import combinations

from archivist import db, settings
from archivist.analysis.music import _FEAT, Track, norm
from archivist.catalog import NOT_CONTENT

NC = int(NOT_CONTENT)
DEFAULT_TEMPLATES = {
    "album": "{albumartist}/{album}[ ({year})]/[{disc}-][{track:02} - ]{title}",
    "compilation": "Compilations/{album}[ ({year})]/[{disc}-][{track:02} - ][{artist} - ]{title}",
}
FIELDS = ("albumartist", "artist", "album", "year", "disc", "track", "title", "genre")
UNKNOWN_ALBUM = "Unknown Album"
UNSORTED = "_Unsorted"
PLAYLISTS = "_Playlists"
MAX_NAME = 100
COVER_NAMES = {f"{s}.{e}" for s in ("cover", "folder", "front") for e in ("jpg", "jpeg", "png")}

_TOKEN = re.compile(r"\{([A-Za-z_]+)(?::(0?[1-9]))?\}")
_FORBIDDEN = re.compile(r'[<>:"/\\|?*]')
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SPACES = re.compile(r"\s+")
_RESERVED = re.compile(r"^(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?$", re.I)
_NUM_OF = re.compile(r"^\s*(\d{1,4})\s*(?:(?:/|of)\s*(\d{1,4}))?")
_YEAR = re.compile(r"(?<!\d)(1[89]\d\d|20\d\d)(?!\d)")
_TRACK_PREFIX = re.compile(r"^\s*(?:(\d{1,2})-)?(\d{1,3})\s*[-._)]?\s+")
_PLACEHOLDER_ARTIST = re.compile(r"^(unknown( artist)?s?|artist|<unknown>|\[unknown\]|none|n/?a|-+|\?+|no artist)$", re.I)
_PLACEHOLDER_ALBUM = re.compile(r"^(unknown( album)?( \(.*\))?|album|<unknown>|\[unknown\]|none|n/?a|-+|\?+|"
                                r"untitled( album)?|no album)$", re.I)
_PLACEHOLDER_TITLE = re.compile(r"^(untitled|unknown|<unknown>|none|-+|\?+)$", re.I)
_VARIOUS = re.compile(r"^(various( artists?)?|va|v\.\s?a\.?|v/a|compilation|diverse( interpreten)?|"
                      r"artistes divers|varios( artistas)?)$", re.I)
_TRUE = {"1", "true", "yes", "y"}


# ── folder templates ───────────────────────────────────────────────────────────
def check_template(t: str, kind: str = "album") -> str:
    """The template, cleaned, or ValueError saying in plain words what's wrong with it."""
    t = str(t or "").strip().replace("\\", "/").strip("/")
    if not t:
        raise ValueError("The folder template can't be empty.")
    depth = 0
    for ch in t:
        depth += (ch == "[") - (ch == "]")
        if depth < 0 or depth > 1:
            raise ValueError("Square brackets must come in pairs, one pair at a time: [ ({year})].")
    if depth:
        raise ValueError("A square bracket isn't closed.")
    names = [m.group(1) for m in _TOKEN.finditer(t)]
    unknown = sorted({n for n in names if n not in FIELDS})
    if unknown:
        raise ValueError(f"{{{unknown[0]}}} isn't a field you can use. The fields are: "
                         + ", ".join("{" + f + "}" for f in FIELDS) + ".")
    bare = _TOKEN.sub("", t).replace("[", "").replace("]", "")
    if "{" in bare or "}" in bare:
        raise ValueError("A field is written wrongly: use {title}, or {track:02} for a number with two digits.")
    if _FORBIDDEN.sub("", bare.replace("/", "")) != bare.replace("/", ""):
        raise ValueError('Folder and file names can\'t contain < > : " \\ | ? or *.')
    parts = t.split("/")
    if any(not p.strip() or p.strip() in (".", "..") for p in parts):
        raise ValueError("Each folder in the template needs a name.")
    if parts[0].startswith("_"):
        raise ValueError("Folders starting with _ are kept for the archive's own use (_Unsorted, _Playlists).")
    if "{title}" not in parts[-1] and "{title" not in parts[-1]:
        raise ValueError("The file name (after the last /) needs {title}, or songs would share a name.")
    if kind == "album" and not any(n in ("albumartist", "artist") for n in names):
        raise ValueError("The album template needs {albumartist} or {artist}, or every artist's albums would mix.")
    return t


def templates(conn) -> dict:
    t = settings.get(conn, "music_templates") or {}
    return {k: t.get(k) or v for k, v in DEFAULT_TEMPLATES.items()}


def clean_name(s: str, limit: int = MAX_NAME) -> str:
    """One folder or file name, safe on NTFS and in Windows."""
    s = unicodedata.normalize("NFC", str(s))
    s = _CONTROL.sub("", _FORBIDDEN.sub("_", s))
    s = _SPACES.sub(" ", s).strip()
    if len(s) > limit:
        s = s[:limit]
    s = s.rstrip(" .")
    if not s:
        return "_"
    if _RESERVED.match(s):
        stem, dot, rest = s.partition(".")
        s = f"{stem}_{dot}{rest}"           # CON.mp3 -> CON_.mp3: the extension stays
    return s


def render(template: str, values: dict) -> list[str]:
    """The template filled in, as a list of folder names and the file name (no extension)."""
    def fill(m: re.Match, *, optional: bool) -> str:
        v = values.get(m.group(1))
        if v is None or v == "":
            if optional:
                raise _Empty
            return ""
        if m.group(2) and isinstance(v, int):
            return f"{v:0{int(m.group(2))}d}"
        return str(v).replace("/", "_").replace("\\", "_")

    def opt(m: re.Match) -> str:
        try:
            return _TOKEN.sub(lambda t: fill(t, optional=True), m.group(1))
        except _Empty:
            return ""

    text = re.sub(r"\[([^\[\]]*)\]", opt, template)
    text = _TOKEN.sub(lambda t: fill(t, optional=False), text)
    parts = text.split("/")
    out = [clean_name(p) for p in parts[:-1]]
    return out + [clean_name(parts[-1], MAX_NAME + 20)]


class _Empty(Exception):
    pass


# ── tags ───────────────────────────────────────────────────────────────────────
def num_of(s) -> tuple[int | None, int | None]:
    """'5/12' -> (5, 12); '05' -> (5, None)."""
    if s is None:
        return None, None
    if isinstance(s, int):
        return (s or None), None
    m = _NUM_OF.match(str(s))
    if not m:
        return None, None
    n = int(m.group(1)) or None
    of = int(m.group(2)) if m.group(2) else None
    return n, (of or None)


def year_of(s) -> str | None:
    m = _YEAR.search(str(s or ""))
    return m.group(1) if m else None


def clean_artist(s) -> str:
    s = _SPACES.sub(" ", str(s or "")).strip()
    return "" if not s or _PLACEHOLDER_ARTIST.match(s) else s


def clean_album(s) -> str:
    s = _SPACES.sub(" ", str(s or "")).strip()
    return "" if not s or _PLACEHOLDER_ALBUM.match(s) else s


def clean_title(s) -> str:
    s = _SPACES.sub(" ", str(s or "")).strip()
    return "" if not s or _PLACEHOLDER_TITLE.match(s) else s


def main_artist(s: str) -> str:
    """'Artist feat. Someone' -> 'Artist'."""
    return _FEAT.sub("", s).strip() or s


def is_various(s: str) -> bool:
    return bool(_VARIOUS.match((s or "").strip()))


@dataclass
class Song:
    cid: int
    fid: int
    vol: int
    dir_id: int
    label: str
    dpath: str
    name: str
    ext: str
    size: int
    lossless: int = 0
    bitrate: int = 0
    quality: tuple = ()          # analysis.music.Track.quality(): what the sound really is
    title: str = ""
    artist: str = ""
    album_artist: str = ""
    album: str = ""
    year: str | None = None
    genre: str = ""
    disc: int | None = None
    discs: int | None = None
    track: int | None = None
    compilation: bool = False
    tags_from: str | None = None
    status: str = ""
    key: str | None = None
    folder_artist: str = ""
    folder: str = ""
    out: str = ""
    keep_name: bool = False
    notes: list[str] = field(default_factory=list)
    borrowed: dict = field(default_factory=dict)   # field -> (where from, value as it was there)
    donor: int | None = None                        # the version whose tags or file name were taken
    differ: set = field(default_factory=set)        # versions whose tags disagree with the song's own

    @property
    def stem(self) -> str:
        return self.name.rsplit(".", 1)[0] if "." in self.name[1:] else self.name


def _extra_tags(tags_json: str | None) -> dict:
    if not tags_json:
        return {}
    try:
        t = json.loads(tags_json)
    except ValueError:
        return {}
    return t if isinstance(t, dict) else {}


def _load_songs(conn) -> list[Song]:
    rows = conn.execute(
        "SELECT f.content_id, f.id, f.volume_id, f.dir_id, v.label, d.path, f.name, f.ext, c.size, "
        "am.lossless, am.bitrate, am.title, am.artist, am.album_artist, am.album, am.date, am.genre, am.track, "
        "am.disc, am.compilation, aa.tags_json, am.codec, am.bit_depth, am.sample_rate, aa.cutoff_hz "
        "FROM file f JOIN content c ON c.id=f.content_id JOIN volume v ON v.id=f.volume_id "
        "JOIN dir d ON d.id=f.dir_id "
        "LEFT JOIN keeper k ON k.content_id=f.content_id AND k.main=1 "
        "LEFT JOIN outcome o ON o.content_id=f.content_id "
        "LEFT JOIN audio_meta am ON am.content_id=f.content_id "
        "LEFT JOIN audio_analysis aa ON aa.content_id=f.content_id "
        "WHERE f.category='music' AND (f.flags & ?)=0 AND f.atomic_item_id IS NULL AND c.size > 0 "
        "AND (o.action IS NULL OR o.action='keep_flagged') "
        "AND (k.file_id=f.id OR (k.file_id IS NULL AND f.id=(SELECT min(g.id) FROM file g WHERE "
        "g.content_id=f.content_id AND (g.flags & ?)=0 AND g.atomic_item_id IS NULL))) "
        "ORDER BY f.content_id", (NC, NC)).fetchall()
    songs = []
    seen = set()
    for (cid, fid, vol, did, label, dpath, name, ext, size, lossless, bitrate, title, artist, aa, album, date,
         genre, track, disc, comp, tags_json, codec, depth, rate, cutoff) in rows:
        if cid in seen:
            continue
        seen.add(cid)
        s = Song(cid, fid, vol, did, label, dpath or "", name, (ext or "").lower(), size, int(lossless or 0),
                 int(bitrate or 0))
        s.quality = Track(cid, codec=codec or "", lossless=bool(lossless), bitrate=s.bitrate, bit_depth=depth or 0,
                          sample_rate=rate or 0, cutoff=cutoff).quality()
        extra = None
        if not aa or not disc or comp is None:
            extra = _extra_tags(tags_json)
        aa = aa or (extra or {}).get("albumartist") or (extra or {}).get("album artist") or ""
        s.title, s.artist, s.album_artist = clean_title(title), clean_artist(artist), clean_artist(aa)
        s.album = clean_album(album)
        s.year = year_of(date)
        s.genre = (genre or "").strip()
        s.track, _ = num_of(track)
        s.disc, s.discs = num_of(disc)
        if extra:
            s.discs = s.discs or num_of(extra.get("totaldiscs") or extra.get("disctotal"))[0]
            comp = comp if comp is not None else (extra.get("itunescompilation") or extra.get("tcmp"))
        s.compilation = str(comp or "").strip().lower() in _TRUE
        if s.artist or s.album_artist or s.album or s.title:
            s.tags_from = "file"
        songs.append(s)
    return songs


def _itunes_tags(conn) -> dict[int, tuple]:
    """For each song an old iTunes library lists, the most complete tags it gives."""
    best: dict[int, tuple] = {}
    for row in conn.execute(
            "SELECT content_id, name, artist, album_artist, album, year, genre, disc, discs, track, compilation "
            "FROM library_track WHERE content_id IS NOT NULL AND how IN ('path','suffix')"):
        score = sum(1 for v in row[1:] if v)
        if row[0] not in best or score > best[row[0]][0]:
            best[row[0]] = (score, row[1:])
    return {cid: v[1] for cid, v in best.items()}


def _from_itunes(s: Song, t: tuple) -> None:
    name, artist, aa, album, year, genre, disc, discs, track, comp = t
    s.title, s.artist, s.album_artist = clean_title(name), clean_artist(artist), clean_artist(aa)
    s.album, s.year, s.genre = clean_album(album), year_of(year), genre or s.genre
    s.disc, s.discs, s.track, s.compilation = disc or None, discs or None, track or None, bool(comp)
    s.tags_from = "itunes"
    _note_borrowed(s, "itunes", _itunes_raw(t))


def _itunes_raw(t: tuple) -> dict:
    """An iTunes library's tags for a song, as the fields a file's tags have."""
    name, artist, aa, album, year, genre, disc, discs, track, comp = t
    raw = {"title": name, "artist": artist, "album_artist": aa, "album": album, "date": year, "genre": genre,
           "track": track, "disc": f"{disc}/{discs}" if disc and discs else disc, "compilation": "1" if comp else None}
    return {k: str(v).strip() for k, v in raw.items() if v not in (None, "", 0)}


def _note_borrowed(s: Song, where: str, raw: dict) -> None:
    """Record the fields the song now has from ``where``, for the Music page and for writing
    them into the archived copy."""
    for f, v in raw.items():
        if f in BORROW_FIELDS and _value(s, f):
            s.borrowed[f] = (where, v)


def _from_itunes_folder(s: Song) -> bool:
    """iTunes filed songs as iTunes Music/Artist/Album/1-02 Title.mp3 (iTunes Media/Music/... later)."""
    parts = [p for p in s.dpath.split("/") if p]
    low = [p.casefold() for p in parts]
    start = None
    for i, p in enumerate(low):
        if p == "itunes music":
            start = i + 1
        elif p == "music" and i and low[i - 1] == "itunes media":
            start = i + 1
    if start is None or len(parts) - start != 2:
        return False
    artist, album = parts[start], parts[start + 1]
    m = _TRACK_PREFIX.match(s.stem)
    title = clean_title(s.stem[m.end():] if m else s.stem)
    comp = artist.casefold() == "compilations"
    artist = "" if comp else clean_artist(artist)
    album = clean_album(album)
    if not title or not (artist or (comp and album)):
        return False
    s.title, s.artist, s.album, s.compilation = title, artist, album, comp
    if m:
        s.disc = int(m.group(1)) if m.group(1) else None
        s.track = int(m.group(2)) or None
    s.tags_from = "itunes_folder"
    _note_borrowed(s, "itunes_folder", {"title": title, "artist": artist, "album": album,
                                        "compilation": "1" if comp else None,
                                        "disc": str(s.disc) if s.disc else None,
                                        "track": str(s.track) if s.track else None})
    return True


# ── tags from another version of the same recording ───────────────────────────
# A song is often kept in its best-sounding file (a FLAC rip) while a worse one (an MP3)
# had the tags. The kept file takes the tags it lacks from one other version, so it's filed
# and named properly. Only versions certainly of the same recording count: identical sound,
# a lower-quality copy, or a damaged one, found with high confidence (never a remaster,
# live version or remix). Only empty fields are filled, all from one version (the one with
# the most tags), so an album and a track number never come from two different releases;
# a version whose tags disagree with the song's own gives nothing. Your choice of version in
# Review (tag_source) overrides this, and its tags then replace the song's own.
BORROW_FIELDS = ("title", "artist", "album_artist", "album", "date", "genre", "track", "disc", "compilation")
SAME_RECORDING = ("same_audio", "transcode", "damaged_audio")
_MEANINGLESS_TITLE = re.compile(r"^(\d+|(track|audio track|piste|titel|pista|untitled|unknown|new recording|"
                                r"recording|audio)( \d+)?)$")


def _value(s: Song, f: str):
    """The song's value for a tag field, as the layout uses it (empty if missing or a placeholder)."""
    if f == "title":
        return "" if _MEANINGLESS_TITLE.match(norm(s.title)) else s.title
    if f == "date":
        return s.year
    if f == "compilation":
        return s.compilation or None
    return getattr(s, f)


def _set(s: Song, f: str, v: str) -> bool:
    """Give the song a field's value from a version's tags; False if it doesn't make one."""
    if f == "title":
        s.title = clean_title(v)
    elif f in ("artist", "album_artist"):
        setattr(s, f, clean_artist(v))
    elif f == "album":
        s.album = clean_album(v)
    elif f == "date":
        s.year = year_of(v)
    elif f == "genre":
        s.genre = v.strip()
    elif f == "track":
        s.track = num_of(v)[0]
    elif f == "disc":
        s.disc, discs = num_of(v)
        s.discs = discs or s.discs
    elif f == "compilation":
        s.compilation = str(v).strip().lower() in _TRUE
    return bool(_value(s, f))


def _same(f: str, a, b) -> bool:
    if f == "title":
        return norm(_FEAT.sub("", str(a))) == norm(_FEAT.sub("", str(b)))
    if f in ("artist", "album_artist"):
        return norm(main_artist(str(a))) == norm(main_artist(str(b)))
    if f in ("track", "disc"):
        return num_of(a)[0] == num_of(b)[0]
    return norm(str(a)) == norm(str(b))


def _version_tags(conn, cids: set[int], itunes: dict[int, tuple]) -> dict[int, dict]:
    """The tags of each version, as found in its file (or else in an old iTunes library)."""
    out: dict[int, dict] = {}
    ids = sorted(cids)
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        for r in db.fetch_all(conn, "SELECT am.content_id, am.title, am.artist, am.album_artist, am.album, am.date, am.genre, "
                               "am.track, am.disc, am.compilation, aa.tags_json FROM audio_meta am LEFT JOIN "
                               "audio_analysis aa ON aa.content_id=am.content_id WHERE am.content_id IN "
                               f"({','.join('?' * len(chunk))})", chunk):
            raw = {k: str(r[k]).strip() for k in BORROW_FIELDS if r.get(k) not in (None, "")}
            extra = _extra_tags(r["tags_json"])
            aa = extra.get("albumartist") or extra.get("album artist")
            if aa and "album_artist" not in raw:
                raw["album_artist"] = str(aa).strip()
            comp = extra.get("itunescompilation") or extra.get("tcmp")
            if comp and "compilation" not in raw:
                raw["compilation"] = str(comp).strip()
            if raw.get("disc") and "/" not in raw["disc"]:
                total = extra.get("totaldiscs") or extra.get("disctotal")
                if total:
                    raw["disc"] = f"{raw['disc']}/{total}"
            out[r["content_id"]] = {k: v for k, v in raw.items() if v}
    for cid in ids:
        if not any(out.get(cid, {}).get(k) for k in ("title", "artist", "album")) and cid in itunes:
            out[cid] = _itunes_raw(itunes[cid])
    return out


def _versions(conn, kept: set[int]) -> tuple[dict[int, list[int]], dict[int, int]]:
    """For each kept song, the versions left out that it may take tags from automatically, and
    your choices of version (0: none). A version counts when it's certainly the same recording, or
    when you left it out for this song yourself (a rip called 'Track01.flac' and a tagged MP3
    of it share no name, so they're only probably the same until you say so)."""
    yours = {(c, b) for c, b in conn.execute("SELECT content_id, better_id FROM outcome WHERE action='drop' "
                                             "AND rule='user'")}
    auto: dict[int, set[int]] = defaultdict(set)
    for a, b, conf in conn.execute(f"SELECT a, b, confidence FROM relation WHERE kind IN "
                                   f"({','.join('?' * len(SAME_RECORDING))})", SAME_RECORDING):
        for mine, other in ((a, b), (b, a)):
            if mine in kept and other not in kept and (conf == "high" or (other, mine) in yours):
                auto[mine].add(other)
    picks = {cid: donor for cid, donor in conn.execute("SELECT content_id, donor_id FROM tag_source") if cid in kept}
    return {cid: sorted(v) for cid, v in auto.items()}, picks


def _borrow(s: Song, cands: list[int], pick: int | None, tags: dict[int, dict]) -> None:
    """Fill the song's missing tags from one version (see above)."""
    had = bool(s.artist or s.album_artist or s.album)
    _borrow_from(s, cands, pick, tags)
    if s.donor is not None and (not had or pick) and any(f in s.borrowed and s.borrowed[f][0] == "version"
                                                         for f in ("artist", "album_artist", "album")):
        s.tags_from = "version"


def _borrow_from(s: Song, cands: list[int], pick: int | None, tags: dict[int, dict]) -> None:
    if pick == 0:
        return
    if pick is not None:
        raw = tags.get(pick, {})
        took = {f: v for f, v in raw.items() if f in BORROW_FIELDS and _set(s, f, v)}
        if took:
            s.donor = pick
            for f, v in took.items():
                s.borrowed[f] = ("version", v)
        return
    best = None
    disagree = False
    for cid in cands:
        raw = tags.get(cid, {})
        if any(raw.get(f) and _value(s, f) and not _same(f, raw[f], _value(s, f))
               for f in ("title", "artist", "album_artist", "album", "track", "disc")):
            s.differ.add(cid)
            disagree = True
            continue
        fills = [f for f in BORROW_FIELDS if raw.get(f) and not _value(s, f)]
        if not fills:
            continue
        rank = (sum(1 for f in BORROW_FIELDS if raw.get(f)), len(fills), -cid)
        if best is None or rank > best[0]:
            best = (rank, cid, raw, fills)
    if best is None:
        if disagree:
            s.notes.append("its other versions' tags disagree with its own, so none were taken")
        return
    _, cid, raw, fills = best
    took = {f: raw[f] for f in fills if _set(s, f, raw[f])}
    if took:
        s.donor = cid
        for f, v in took.items():
            s.borrowed[f] = ("version", v)


def _version_names(conn, cids: set[int]) -> dict[int, list[str]]:
    """The file names each version has, for songs with no tags in any version."""
    out: dict[int, list[str]] = defaultdict(list)
    ids = sorted(cids)
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        for cid, name in conn.execute(f"SELECT content_id, name FROM file WHERE content_id IN "
                                      f"({','.join('?' * len(chunk))}) AND (flags & ?)=0 ORDER BY id", (*chunk, NC)):
            if name not in out[cid]:
                out[cid].append(name)
    return out


def _says_nothing(name: str) -> bool:
    """'Track01.flac', '05.wav', 'Audio Track 3.mp3': a name that doesn't say what the song is."""
    stem = name.rsplit(".", 1)[0] if "." in name[1:] else name
    words = norm(re.sub(r"(?<=[^\W\d_])(?=\d)", " ", stem.replace("_", " ")))
    m = _TRACK_PREFIX.match(words + " ")
    rest = words[m.end():].strip() if m else words
    return not rest or bool(_MEANINGLESS_TITLE.match(rest)) or bool(_MEANINGLESS_TITLE.match(words))


def _compilation_folders(conn) -> set[tuple]:
    """(folder, album) where one album's songs have three or more different artists, at
    least half as many as there are songs, and none has an album artist."""
    seen: dict[tuple, list] = defaultdict(list)
    for dir_id, album, artist, aa in conn.execute(
            "SELECT f.dir_id, am.album, am.artist, am.album_artist FROM file f "
            "JOIN audio_meta am ON am.content_id=f.content_id WHERE f.category='music' AND (f.flags & ?)=0 "
            "AND am.album IS NOT NULL AND am.album <> ''", (NC,)):
        seen[(dir_id, norm(album))].append((norm(main_artist(clean_artist(artist))), clean_artist(aa)))
    out = set()
    for key, songs in seen.items():
        artists = {a for a, _ in songs if a}
        if len(artists) >= 3 and len(artists) * 2 >= len(songs) and not any(aa and not is_various(aa) for _, aa in songs):
            out.add(key)
    return out


def _cue_names(conn, dir_ids: set[int]) -> dict[int, list[tuple]]:
    """Cue sheets in these folders: folder -> [(cue content, cue file, cue name, [file names it names])]."""
    from archivist.music import capture
    out: dict[int, list] = defaultdict(list)
    for cid, fid, did, name in conn.execute(
            "SELECT f.content_id, f.id, f.dir_id, f.name FROM file f JOIN captured k ON k.content_id=f.content_id "
            "WHERE k.kind='cue' AND (f.flags & ?)=0 AND f.atomic_item_id IS NULL", (NC,)):
        if did not in dir_ids:
            continue
        data = capture.load(conn, cid) or b""
        from archivist.music.playlists import decode_text
        names = [m.group(1) or m.group(2) for m in
                 re.finditer(r'^\s*FILE\s+(?:"([^"]+)"|(\S+))', decode_text(data), re.I | re.M)]
        names = [n.replace("\\", "/").rsplit("/", 1)[-1] for n in names if n]
        if names:
            out[did].append((cid, fid, name, names))
    return out


# ── the layout ─────────────────────────────────────────────────────────────────
def build(conn, *, meta_key: str | None = None) -> dict:
    """Work out where every archived song goes and write it to the catalog. Returns a summary.

    The working out only reads; the catalog is held just for writing the result (with
    ``meta_key``, the saved layout's key is written in the same transaction)."""
    from archivist import db
    tpl = templates(conn)
    songs = _load_songs(conn)
    itunes = _itunes_tags(conn)
    auto, picks = _versions(conn, {s.cid for s in songs})
    tags = _version_tags(conn, {d for ds in auto.values() for d in ds} | {d for d in picks.values() if d}, itunes)
    for s in songs:
        # A file with no artist or album of its own: an old iTunes library may know it.
        # Then the tags it still lacks may come from another version of the same recording,
        # and failing all that, iTunes' own folders may say what it is.
        if not (s.artist or s.album_artist or s.album) and s.cid in itunes:
            _from_itunes(s, itunes[s.cid])
        _borrow(s, auto.get(s.cid, []), picks.get(s.cid), tags)
        if not (s.artist or s.album_artist or s.album):
            _from_itunes_folder(s)
    comp_dirs = _compilation_folders(conn)

    # The artist an album is filed under, when its songs have no album artist.
    majority: dict[tuple, Counter] = defaultdict(Counter)
    for s in songs:
        if s.album and not s.album_artist and s.artist:
            majority[(s.dir_id, norm(s.album))][main_artist(s.artist)] += 1

    placed: list[Song] = []
    for s in songs:
        comp = (s.compilation and (not s.album_artist or is_various(s.album_artist))) or is_various(s.album_artist) \
            or ((s.dir_id, norm(s.album)) in comp_dirs and not s.album_artist)
        if comp and s.album:
            s.status, s.folder_artist = "compilation", ""
            s.key = "c\0" + norm(s.album)
        else:
            if s.album_artist and not is_various(s.album_artist):
                s.folder_artist = s.album_artist
            elif s.album and (s.dir_id, norm(s.album)) in majority:
                c = majority[(s.dir_id, norm(s.album))]
                s.folder_artist = sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
            else:
                s.folder_artist = main_artist(s.artist) if s.artist else ""
            if not s.folder_artist:
                s.status = "unsorted"
                s.notes.append("no artist in its tags" if s.tags_from else "no tags")
            elif not s.title and not s.album:
                s.status = "unsorted"
                s.notes.append("no title or album in its tags")
            else:
                s.status = "album" if s.album else "loose"
                s.key = "a\0" + norm(s.folder_artist) + "\0" + norm(s.album or UNKNOWN_ALBUM)
        if s.status != "unsorted" and not s.title:
            m = _TRACK_PREFIX.match(s.stem)
            s.title = clean_title(s.stem[m.end():] if m else s.stem) or s.stem
            s.notes.append("title from its file name")
        if not s.artist and s.status == "compilation":
            s.artist = s.album_artist if not is_various(s.album_artist) else ""
        placed.append(s)

    # One spelling per artist folder, whatever spelling each song uses.
    spellings: dict[str, Counter] = defaultdict(Counter)
    for s in placed:
        if s.folder_artist:
            spellings[norm(s.folder_artist)][s.folder_artist] += 1
    artist_name = {k: sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))[0][0] for k, c in spellings.items()}

    buckets = _buckets([s for s in placed if s.key])
    albums = set()
    for bkey, ss in buckets.items():
        album_name = _most_common([s.album for s in ss if s.album]) or UNKNOWN_ALBUM
        year = None if ss[0].status == "loose" else _most_common([s.year for s in ss if s.year], prefer_low=True)
        discs = max([s.disc or 0 for s in ss] + [s.discs or 0 for s in ss])
        albums.add(bkey)
        for s in ss:
            s.key = bkey
            values = {"albumartist": artist_name.get(norm(s.folder_artist), s.folder_artist),
                      "artist": s.artist or s.album_artist or s.folder_artist,
                      "album": album_name, "year": year or "", "disc": s.disc if discs > 1 and s.disc else None,
                      "track": s.track, "title": s.title, "genre": s.genre}
            parts = render(tpl["compilation" if s.status == "compilation" else "album"], values)
            s.folder, s.out = "/".join(parts[:-1]), parts[-1] + (f".{s.ext}" if s.ext else "")
            s.year = year
            s.album = album_name if s.status != "loose" else ""
    unsorted = [s for s in placed if s.status == "unsorted"]
    blank = [s for s in unsorted if _says_nothing(s.name) and picks.get(s.cid) != 0]
    names = _version_names(conn, {d for s in blank for d in ([picks[s.cid]] if picks.get(s.cid) else
                                                             auto.get(s.cid, []))})
    for s in unsorted:
        s.folder = "/".join([UNSORTED, clean_name(s.label)] + [clean_name(p) for p in s.dpath.split("/") if p])
        s.out = clean_name(s.name, MAX_NAME + 20)
    for s in blank:
        # No tags in any version, and a file name that says nothing ('Track01.flac'): another
        # version's file name may say what it is.
        for d in ([picks[s.cid]] if picks.get(s.cid) else auto.get(s.cid, [])):
            if d in s.differ:
                continue
            better = next((n for n in names.get(d, []) if not _says_nothing(n)), None)
            if better:
                stem = better.rsplit(".", 1)[0] if "." in better[1:] else better
                s.out = clean_name(stem + (f".{s.ext}" if s.ext else ""), MAX_NAME + 20)
                s.donor = d
                s.borrowed["name"] = ("version", better)
                s.notes.append(f"named after another version: {better}")
                break

    # Cue sheets travel with the file they describe, which keeps its own name.
    extras: list[tuple] = []
    by_dir: dict[int, list[Song]] = defaultdict(list)
    for s in placed:
        by_dir[s.dir_id].append(s)
    for did, cues in _cue_names(conn, set(by_dir)).items():
        for cue_cid, cue_fid, cue_name, names in cues:
            target = None
            for n in names:
                hit = [s for s in by_dir[did] if s.name.casefold() == n.casefold()]
                if not hit:
                    stem = n.rsplit(".", 1)[0].casefold()
                    hit = [s for s in by_dir[did] if s.stem.casefold() == stem]
                if len(hit) == 1:
                    target = hit[0]
                    break
            if target is None:
                continue
            if target.status != "unsorted" or "name" in target.borrowed:
                target.out = clean_name(target.name, MAX_NAME + 20)
                target.keep_name = True
                target.notes = [n for n in target.notes if not n.startswith("named after another version")]
                target.notes.append("keeps its name: its cue sheet refers to it")
                if target.borrowed.pop("name", None) and not target.borrowed:
                    target.donor = None
            extras.append((cue_cid, cue_fid, "cue", target.folder, clean_name(cue_name, MAX_NAME + 20),
                           f"describes {target.name}"))

    _one_spelling(placed)
    numbered = _number_clashes(placed)
    extras += _covers(conn, placed, buckets)
    extras += _player_files(conn)
    taken = {(s.folder + "/" + s.out).casefold() for s in placed}
    extras = _number_extras(extras, taken)

    list_names, lists = _playlist_names(conn)
    summary = {
        "songs": len(placed),
        "albums": sum(1 for k in albums if buckets[k][0].status == "album"),
        "compilations": sum(1 for k in albums if buckets[k][0].status == "compilation"),
        "artists": len({s.folder.split("/", 1)[0].casefold() for s in placed if s.status in ("album", "loose")}),
        "loose": sum(1 for s in placed if s.status == "loose"),
        "unsorted": sum(1 for s in placed if s.status == "unsorted"),
        "unsorted_folders": len({s.folder for s in placed if s.status == "unsorted"}),
        "tags_from_itunes": sum(1 for s in placed if s.tags_from == "itunes"),
        "tags_from_folders": sum(1 for s in placed if s.tags_from == "itunes_folder"),
        "tags_from_versions": sum(1 for s in placed if any(w == "version" and f != "name"
                                                           for f, (w, _v) in s.borrowed.items())),
        "names_from_versions": sum(1 for s in placed if "name" in s.borrowed),
        "numbered": numbered,
        "covers": sum(1 for e in extras if e[2] == "cover"),
        "cues": sum(1 for e in extras if e[2] == "cue"),
        "bytes": sum(s.size for s in placed),
        **lists,
    }
    with db.tx(conn):
        conn.execute("DELETE FROM music_place")
        conn.executemany(
            "INSERT INTO music_place (content_id, file_id, folder, name, album_key, status, tags_from, artist, "
            "album_artist, album, year, disc, discs, track, title, note, borrowed, tags_donor) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(s.cid, s.fid, s.folder, s.out, s.key, s.status, s.tags_from, s.artist or None, s.folder_artist or None,
              s.album or None, s.year, s.disc, s.discs, s.track, s.title or None, "; ".join(s.notes) or None,
              json.dumps({f: list(v) for f, v in s.borrowed.items()}) if s.borrowed else None, s.donor)
             for s in placed])
        conn.execute("DELETE FROM music_extra")
        conn.executemany("INSERT OR IGNORE INTO music_extra (content_id, file_id, role, folder, name, note) "
                         "VALUES (?,?,?,?,?,?)", extras)
        conn.execute("UPDATE playlist SET out_name=NULL, same_as=NULL WHERE out_name IS NOT NULL OR same_as IS NOT NULL")
        conn.executemany("UPDATE playlist SET out_name=?, same_as=? WHERE id=?", list_names)
        if meta_key is not None:
            conn.execute("INSERT INTO meta (key, value) VALUES ('music_layout', ?) ON CONFLICT(key) "
                         "DO UPDATE SET value=excluded.value", (json.dumps({"key": meta_key, "summary": summary}),))
    return summary


def _most_common(values: list, prefer_low: bool = False):
    if not values:
        return None
    c = Counter(values)
    return sorted(c.items(), key=lambda kv: (-kv[1], kv[0] if prefer_low else str(kv[0])))[0][0]


def _buckets(songs: list[Song]) -> dict[str, list[Song]]:
    """Songs filed together. An album key with two years whose track numbers overlap
    (an original and a reissue) becomes one folder per year."""
    by_key: dict[str, list[Song]] = defaultdict(list)
    for s in songs:
        by_key[s.key].append(s)
    out: dict[str, list[Song]] = {}
    for key, ss in sorted(by_key.items()):
        years = Counter(s.year for s in ss if s.year)
        big = sorted(y for y, n in years.items() if n >= 2)
        split = False
        if len(big) >= 2 and ss[0].status != "loose":
            nums = {y: {(s.disc or 1, s.track) for s in ss if s.year == y and s.track} for y in big}
            split = any(nums[a] & nums[b] for a, b in combinations(big, 2))
        if not split:
            out[key] = ss
            continue
        main = _most_common([s.year for s in ss if s.year in big], prefer_low=True)
        for s in ss:
            y = s.year if s.year in big else main
            out.setdefault(f"{key}\0{y}", []).append(s)
    return out


def _one_spelling(songs: list[Song]) -> None:
    """Folders that differ only in upper and lower case are the same folder on Windows:
    each gets the spelling it's first given."""
    canon: dict[str, str] = {}
    for s in sorted(songs, key=lambda s: (s.status == "unsorted", s.key or "", s.cid)):
        parts = s.folder.split("/") if s.folder else []
        for i in range(len(parts)):
            prefix = "/".join(parts[:i + 1]).casefold()
            parts[i] = canon.setdefault(prefix, parts[i])
        s.folder = "/".join(parts)


def _number_clashes(songs: list[Song]) -> int:
    """Two songs that would get the same name: the better-sounding one keeps it, the others
    are numbered (2), (3), ... "Better" is what the sound really is: a FLAC made from an MP3
    has a higher bit rate than the CD rip, but sounds like the MP3."""
    taken: set[str] = set()
    n = 0
    for s in sorted(songs, key=lambda s: ((s.folder + "/" + s.out).casefold(), tuple(-x for x in s.quality),
                                          -s.bitrate, s.cid)):
        path = (s.folder + "/" + s.out).casefold()
        if path in taken:
            stem, dot, ext = s.out.rpartition(".") if "." in s.out[1:] else (s.out, "", "")
            i = 2
            while (s.folder + "/" + f"{stem} ({i}){dot}{ext}").casefold() in taken:
                i += 1
            s.out = f"{stem} ({i}){dot}{ext}"
            s.notes.append("numbered: another song would have the same name")
            n += 1
            path = (s.folder + "/" + s.out).casefold()
        taken.add(path)
    return n


def _number_extras(extras: list[tuple], taken: set[str]) -> list[tuple]:
    out = []
    seen_files = set()
    for cid, fid, role, folder, name, note in extras:
        if folder is None:
            out.append((cid, fid, role, folder, name, note))
            continue
        if (cid, folder) in seen_files:
            continue
        seen_files.add((cid, folder))
        stem, dot, ext = name.rpartition(".") if "." in name[1:] else (name, "", "")
        i, final = 2, name
        while (folder + "/" + final).casefold() in taken:
            final = f"{stem} ({i}){dot}{ext}"
            i += 1
        taken.add((folder + "/" + final).casefold())
        out.append((cid, fid, role, folder, final, note))
    return out


def _covers(conn, songs: list[Song], buckets: dict[str, list[Song]]) -> list[tuple]:
    """Loose cover pictures travel with their album, when their folder holds that album only."""
    owner: dict[int, set] = defaultdict(set)
    for s in songs:
        owner[s.dir_id].add(s.key if s.status in ("album", "compilation") else None)
    folder_of = {k: ss[0].folder for k, ss in buckets.items()}
    out = []
    for cid, fid, did, name, size, w, h in conn.execute(
            f"SELECT f.content_id, f.id, f.dir_id, f.name, f.size, im.width, im.height FROM file f "
            f"LEFT JOIN image_meta im ON im.content_id=f.content_id LEFT JOIN outcome o ON o.content_id=f.content_id "
            f"WHERE lower(f.name) IN ({','.join('?' * len(COVER_NAMES))}) AND (f.flags & ?)=0 "
            f"AND f.atomic_item_id IS NULL AND f.content_id IS NOT NULL "
            f"AND (o.action IS NULL OR o.action='keep_flagged') ORDER BY f.id", (*sorted(COVER_NAMES), NC)):
        keys = owner.get(did)
        if not keys or len(keys) != 1 or None in keys:
            continue
        key = next(iter(keys))
        out.append(((w or 0) * (h or 0), size, cid, fid, key, name, f"{w}×{h}" if w and h else None))
    # Largest first, so it takes the plain name if two pictures share one.
    out.sort(key=lambda x: (x[4], -x[0], -x[1], x[3]))
    seen = set()
    rows = []
    for _, _, cid, fid, key, name, dims in out:
        if (key, cid) in seen:
            continue
        seen.add((key, cid))
        rows.append((cid, fid, "cover", folder_of[key], clean_name(name.lower()), dims))
    return rows


# Windows Media Player's copies of an album's art, next to the songs (a file ``f``).
PLAYER_ART_SQL = "(lower(f.name) = 'albumartsmall.jpg' OR lower(f.name) GLOB 'albumart_{*}_*.jpg')"


def player_art_only(conn, ids) -> set[int]:
    """Of these contents, those found only as an old player's album-art cache: every copy on a
    source drive is one (loose, not inside something kept whole). Unless you keep old players'
    files they're left out of the archive, so they never decide what happens to another file."""
    ids = sorted(set(ids))
    if not ids:
        return set()
    return {r[0] for r in conn.execute(
        f"SELECT f.content_id FROM file f JOIN volume v ON v.id=f.volume_id WHERE v.role='source' "
        f"AND (f.flags & ?)=0 AND f.content_id IN (SELECT value FROM json_each(?)) GROUP BY f.content_id "
        f"HAVING sum(f.atomic_item_id IS NULL AND {PLAYER_ART_SQL}) = count(*)", (NC, json.dumps(ids)))}


def _player_files(conn) -> list[tuple]:
    """iTunes, Windows Media Player and Winamp databases and artwork caches."""
    rows = []
    for cid, fid, name, ext, dpath in conn.execute(
            "SELECT f.content_id, f.id, f.name, f.ext, d.path FROM file f JOIN dir d ON d.id=f.dir_id "
            "WHERE (f.flags & ?)=0 AND f.atomic_item_id IS NULL AND f.content_id IS NOT NULL AND ("
            "f.ext IN ('itl','itc','itc2','itdb','wmdb') OR lower(f.name) IN ('itunes library.xml', "
            f"'itunes music library.xml', 'itunes library', 'itunes music library') OR {PLAYER_ART_SQL} "
            "OR (f.ext IN ('dat','idx') AND lower(d.path) GLOB '*plugins/ml'))",
            (NC,)):
        low = name.lower()
        if low in ("itunes library", "itunes music library") and not dpath.lower().endswith("itunes"):
            continue
        art = ext.lower() in ("itc", "itc2") or low.startswith("albumart")
        what = ("Windows Media Player album art" if low.startswith("albumart") else "iTunes artwork cache" if art
                else "Windows Media Player library" if ext.lower() == "wmdb"
                else "Winamp library" if ext.lower() in ("dat", "idx") else "iTunes library")
        rows.append((cid, fid, "player_art" if art else "player_db", None, None, what))
    return rows


# ── playlists ──────────────────────────────────────────────────────────────────
def kept_content(conn) -> dict[int, int]:
    """Left-out song -> the song kept in its place (following a chain, if there is one)."""
    better = dict(conn.execute("SELECT content_id, better_id FROM outcome WHERE action='drop' "
                               "AND better_id IS NOT NULL").fetchall())
    out = {}
    for cid in better:
        b, hops = better[cid], 0
        while b in better and hops < 20:
            b, hops = better[b], hops + 1
        out[cid] = b
    return out


def _playlist_names(conn) -> tuple[list[tuple], dict]:
    """Each readable playlist's file name in Music/_Playlists/. A playlist with the same name
    and the same songs as another (from a second drive, or an older copy of the library)
    is written once."""
    redirect = kept_content(conn)
    entries: dict[int, list] = defaultdict(list)
    for pid, cid in conn.execute("SELECT playlist_id, content_id FROM playlist_entry ORDER BY playlist_id, pos"):
        entries[pid].append(redirect.get(cid, cid) if cid is not None else None)
    sig_of: dict[tuple, int] = {}
    names: set[str] = set()
    updates = []
    written = 0
    # Which copy of a playlist is written (and named as its source) doesn't depend on which drive
    # was scanned first: the one with the most songs found, then by drive and folder.
    for pid, name in conn.execute(
            "SELECT p.id, p.name FROM playlist p LEFT JOIN file f ON f.id=p.file_id LEFT JOIN dir d ON d.id=f.dir_id "
            "LEFT JOIN volume v ON v.id=f.volume_id WHERE p.error IS NULL AND p.n_entries > 0 "
            "ORDER BY (SELECT count(*) FROM playlist_entry e WHERE e.playlist_id=p.id AND e.content_id IS NOT NULL) "
            "DESC, v.label, d.path, f.name, p.list_key, p.id"):
        sig = (name.casefold(), tuple(entries[pid]))
        if sig in sig_of:
            updates.append((None, sig_of[sig], pid))
            continue
        sig_of[sig] = pid
        base = clean_name(name, 80)
        out, i = base + ".m3u8", 2
        while out.casefold() in names:
            out, i = f"{base} ({i}).m3u8", i + 1
        names.add(out.casefold())
        updates.append((out, None, pid))
        written += 1
    return updates, {"playlists": written}


# ── keeping it current ─────────────────────────────────────────────────────────
# Raise this when the naming rules change, so a layout saved by older code is worked out again.
RULES = 3


def state_key(conn) -> str:
    """Changes whenever something the layout depends on does, including these rules."""
    meta = dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('decisions_rev', 'analyzed_rev', 'tags_rev')"
                             ).fetchall())
    return (f"r{RULES}|{meta.get('decisions_rev', '')}|{meta.get('analyzed_rev', '')}|{meta.get('tags_rev', '')}|"
            + json.dumps(templates(conn), sort_keys=True))


def saved_key(conn) -> str | None:
    """The state the saved layout was worked out from; None if it never was."""
    row = conn.execute("SELECT value FROM meta WHERE key='music_layout'").fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0]).get("key")
    except (ValueError, AttributeError):
        return None


def is_current(conn) -> bool:
    """The saved layout is up to date (your latest choices are in it). Review reads the saved one
    as it is, never waiting for it: the worker works it out again in the background."""
    return saved_key(conn) == state_key(conn)


def ensure(conn, *, force: bool = False) -> dict:
    """The layout's summary, rebuilt first if anything changed since it was worked out."""
    key = state_key(conn)
    row = conn.execute("SELECT value FROM meta WHERE key='music_layout'").fetchone()
    if row and not force:
        try:
            saved = json.loads(row[0])
            if saved.get("key") == key:
                return saved["summary"]
        except (ValueError, KeyError, TypeError):
            pass
    return build(conn, meta_key=key)


def _n(n: int, one: str, many: str | None = None) -> str:
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def summary_line(s: dict, lists: dict | None = None) -> str:
    """' Music: 1,204 songs in 96 albums, 3 unsorted; 4 playlists.' (with a leading space), or ''."""
    if not s or not s.get("songs"):
        return ""
    parts = [f"{_n(s['songs'], 'song')} in {_n(s['albums'] + s['compilations'], 'album')}"]
    if s.get("unsorted"):
        parts.append(f"{s['unsorted']:,} unsorted")
    text = " Music: " + ", ".join(parts)
    if s.get("playlists"):
        text += f"; {_n(s['playlists'], 'playlist')}"
        if lists and lists.get("entries"):
            missing = lists["entries"] - lists["found"]
            if missing:
                text += f" ({missing:,} of their songs not found)"
    return text + "."
