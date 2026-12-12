"""Music: the same recording on several drives, in several encodings.

Everything comes from the catalog (the measurements made while each song was checked),
so no drive is needed. Two songs are the same recording when:

* their audio is identical: the same encoded audio (the copies' tags differ), or, for
  lossless files, the same decoded samples (FLAC, ALAC and WAV of one rip); or
* their fingerprints match over the whole song, their lengths agree within a second,
  their levels within 1 dB, the channels match, and their titles and file names don't
  name different versions (live, remix, remaster, radio edit, acoustic, demo, mono, ...).

A matching fingerprint with a different level is a different mastering (a remaster):
both are kept, and the relation is only shown. A different length, or a title that names
another version, is a different version: both are kept and nothing is recorded.

Candidates come from two places: identical audio checksums, and an index of fingerprint
values. Encodings of one recording share many exact 32-bit fingerprint values at a
constant time offset; unrelated songs practically never do. Each candidate pair is then
compared over its whole length. The index is built in partitions, so memory stays
bounded however large the collection.
"""

from __future__ import annotations

import json
import re
import sqlite3
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field

import numpy as np

from archivist import db
from archivist.catalog import NOT_CONTENT
from archivist.music import fingerprint as fpm
from archivist.util import now_iso

NC = int(NOT_CONTENT)
RELATIONS = ("same_audio", "transcode", "damaged_audio", "remaster")
DROP_RELATIONS = ("same_audio", "transcode", "damaged_audio")
INDEX_SECONDS = 120            # fingerprint values indexed per song (from its start)
MIN_SECONDS = 15               # shorter clips are only matched by identical audio
MIN_VOTES = 4                  # shared fingerprint values at one offset to be a candidate
MAX_RUN = 48                   # a value shared by more songs than this is too common to mean anything
PARTITION_ITEMS = 6_000_000    # index entries held at once
CLUSTER_ALL_PAIRS = 40         # in bigger clusters only the candidate pairs are compared
SAME_BER = 0.15                # fingerprints this close are the same recording
SURE_BER = 0.06                # ... and this close, with corroboration, certainly the same version
LENGTH_SAME_S = 1.0
LENGTH_VERSION_S = 2.5         # beyond this the lengths say it's another version
PATCHED_COVERAGE = 0.8         # ... or this share of the song matches, stretch by stretch
LEVEL_SAME_DB = 1.0
LEVEL_REMASTER_DB = 1.5
HEALTH_RANK = {"healthy": 3, "unchecked": 2, "suspect": 1, "corrupt": 0}
LOSSLESS_NAMES = {"flac": "FLAC", "alac": "Apple Lossless", "ape": "Monkey's Audio", "wavpack": "WavPack", "tta": "TTA"}
LOSSY_NAMES = {"mp3": "MP3", "aac": "AAC", "vorbis": "Ogg Vorbis", "opus": "Opus", "wmav1": "WMA", "wmav2": "WMA",
               "wmapro": "WMA Pro", "mp2": "MP2", "ac3": "AC-3", "musepack7": "Musepack", "musepack8": "Musepack"}
VERSION_WORDS = re.compile(
    r"\b(live|remix(ed)?|mix|remaster(ed)?|radio edit|edit|acoustic|demo|mono|instrumental|karaoke|unplugged|"
    r"extended|reprise|session|rehearsal|alternate|alt take|take \d+|version|cover|orchestral|stripped|dub|clean|"
    r"explicit|single)\b")
_TRACK_PREFIX = re.compile(r"^\s*(\d{1,2}[-.]\s?)?\d{1,3}\s*[-._)]?\s+")
_PUNCT = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACES = re.compile(r"\s+")
_MEANINGLESS = re.compile(r"^(\d+|(track|audio track|piste|titel|pista|untitled|unknown|new recording|"
                         r"recording|audio)( \d+)?)$")
_FEAT = re.compile(r"\s*[(\[]?\b(feat|ft|featuring)\b\.?.*$", re.I)


def norm(s: str | None) -> str:
    """Lower case, no accents, punctuation or extra spaces: for comparing names and tags."""
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).lower().replace("&", " and ")
    return _SPACES.sub(" ", _PUNCT.sub(" ", s)).strip()


def title_from_name(name: str, artist: str = "") -> str:
    """'03 - Marta Reyes - Signal Box.mp3' -> 'signal box'."""
    stem = name.rsplit(".", 1)[0] if "." in name[1:] else name
    stem = _TRACK_PREFIX.sub("", stem)
    n = norm(stem)
    a = norm(artist)
    if a and n.startswith(a + " "):
        n = n[len(a) + 1:]
    return n


def version_words(*texts: str) -> frozenset[str]:
    out = set()
    for t in texts:
        for m in VERSION_WORDS.finditer(norm(t)):
            out.add(m.group(1).replace("remastered", "remaster").replace("remixed", "remix"))
    return frozenset(out)


# ── what's known about each song ───────────────────────────────────────────────
@dataclass
class Track:
    id: int
    size: int = 0
    health: str = "unchecked"
    codec: str = ""
    lossless: bool = False
    bitrate: int = 0                 # bits per second
    sample_rate: int = 0
    bit_depth: int = 0
    channels: int = 0
    duration: float = 0.0
    level: float | None = None
    cutoff: int | None = None
    audio_md5: str | None = None
    pcm_md5: str | None = None
    has_art: bool = False
    tags: dict = field(default_factory=dict)
    names: list = field(default_factory=list)
    fp_blob: bytes | None = None
    fp_items: int = 0
    in_library: bool = False         # a copy sits inside something kept whole (an app, a project, ...)
    place: tuple = (3, 0)            # its best copy's drive tier and path score (set by the resolver)
    _fp: np.ndarray | None = field(default=None, repr=False)

    # ── quality ──
    @property
    def fake_lossless(self) -> bool:
        return self.lossless and self.cutoff is not None and self.cutoff < 20500

    @property
    def kbps(self) -> int:
        return round((self.bitrate or 0) / 1000)

    def source_kbps(self) -> int:
        """What a lossy cut-off says the sound was encoded at, at most."""
        c = self.cutoff
        if c is None:
            return 10 ** 6
        return 96 if c < 15500 else 128 if c < 17000 else 160 if c < 18000 else 192 if c < 19000 else \
            256 if c < 19800 else 320

    def quality(self) -> tuple:
        """Higher is better: genuine lossless, then by bit rate (what the sound really is,
        not what the file claims: a FLAC or 320 kbit/s MP3 made from a 128 kbit/s MP3
        counts as 128 kbit/s, just below a genuine one)."""
        if self.lossless and not self.fake_lossless:
            return (3, self.bit_depth or 16, self.sample_rate or 44100)
        claimed = 2000 if self.lossless else (self.kbps or 0)
        real = min(claimed, self.source_kbps())
        return (2 if real >= 256 else 1, real, 0 if (self.fake_lossless or real < claimed) else 1)

    def quality_words(self) -> str:
        name = LOSSLESS_NAMES.get(self.codec) or ("WAV" if self.codec.startswith("pcm_") else None) \
            or LOSSY_NAMES.get(self.codec) or (self.codec or "audio").upper()
        if self.lossless and not self.fake_lossless:
            hi = (self.bit_depth or 16) > 16 or (self.sample_rate or 44100) > 48000
            return f"{name}, {'high resolution' if hi else 'CD quality'}"
        if self.fake_lossless:
            return f"{name}, made from a {self.source_kbps()} kbit/s lossy file"
        words = f"{name}, {self.kbps} kbit/s" if self.kbps else name
        if self.source_kbps() < (self.kbps or 0) * 0.8:
            words += f" (made from {self.source_kbps()} kbit/s)"
        return words

    # ── tags ──
    def tag(self, k: str) -> str:
        return str(self.tags.get(k) or "").strip()

    def tag_score(self) -> int:
        have = [self.tag("title"), self.tag("artist"), self.tag("album"),
                self.tag("album_artist") or self.tag("compilation"), self.tag("track"), self.tag("date"),
                self.tag("genre")]
        return sum(1 for v in have if v) + (1 if self.has_art else 0)

    def tag_set(self) -> dict[str, str]:
        return {k: norm(self.tag(k)) for k in ("title", "artist", "album", "album_artist", "track", "disc", "date",
                                                "genre") if self.tag(k)}

    def title(self) -> str:
        return norm(_FEAT.sub("", self.tag("title"))) if self.tag("title") else \
            (title_from_name(self.names[0], self.tag("artist")) if self.names else "")

    def stems(self) -> set[str]:
        """Titles from the file names, leaving out names that say nothing ('01', 'Track 05')."""
        return {s for s in (title_from_name(n, self.tag("artist")) for n in self.names)
                if s and not _MEANINGLESS.match(s)}

    def fingerprint(self) -> np.ndarray:
        if self._fp is None:
            self._fp = fpm.unpack(self.fp_blob)
        return self._fp

    def forget_fingerprint(self) -> None:
        self._fp = None


def load_tracks(conn: sqlite3.Connection, ids: list[int] | None = None, *, with_fp: bool = True) -> dict[int, Track]:
    """Every song with music measurements that has at least one copy that counts (or just
    the songs in ``ids``)."""
    out: dict[int, Track] = {}
    sql = ("SELECT c.id, c.size, c.health, m.codec, m.lossless, m.bitrate, m.sample_rate, m.bit_depth, m.channels, "
           "m.duration_s, m.has_art, m.title, m.artist, m.album, m.album_artist, m.track, m.disc, m.date, m.genre, "
           "m.compilation, a.level_db, a.cutoff_hz, a.audio_md5, a.pcm_md5, a.decoded_s, a.fp_items, "
           + ("a.fp, " if with_fp else "NULL AS fp, ") +
           "EXISTS (SELECT 1 FROM file f WHERE f.content_id=c.id AND (f.flags & ?)=0 "
           "        AND f.atomic_item_id IS NOT NULL) AS in_library "
           "FROM content c JOIN audio_meta m ON m.content_id=c.id JOIN audio_analysis a ON a.content_id=c.id "
           "WHERE m.drm=0 AND EXISTS (SELECT 1 FROM file f WHERE f.content_id=c.id AND (f.flags & ?)=0)")
    chunks = [None] if ids is None else [ids[i:i + 900] for i in range(0, len(ids), 900)]
    for chunk in chunks:
        q = sql if chunk is None else sql + f" AND c.id IN ({','.join('?' * len(chunk))})"
        for r in db.fetch_all(conn, q, (NC, NC, *(chunk or ()))):
            out[r["id"]] = Track(
                r["id"], r["size"] or 0, r["health"] or "unchecked", r["codec"] or "", bool(r["lossless"]),
                r["bitrate"] or 0, r["sample_rate"] or 0, r["bit_depth"] or 0, r["channels"] or 0,
                float(r["decoded_s"] or r["duration_s"] or 0), r["level_db"], r["cutoff_hz"], r["audio_md5"],
                r["pcm_md5"], bool(r["has_art"]),
                {k: r[k] for k in ("title", "artist", "album", "album_artist", "track", "disc", "date", "genre",
                                   "compilation") if r[k]},
                fp_blob=r["fp"], fp_items=r["fp_items"] or 0, in_library=bool(r["in_library"]))
    got = list(out)
    for i in range(0, len(got), 900):
        chunk = got[i:i + 900]
        for cid, name in conn.execute(
                f"SELECT DISTINCT content_id, name FROM file WHERE content_id IN ({','.join('?' * len(chunk))}) "
                f"AND (flags & ?)=0", (*chunk, NC)):
            if len(out[cid].names) < 8:
                out[cid].names.append(name)
    return out


# ── candidates ─────────────────────────────────────────────────────────────────
def fingerprint_candidates(tracks: dict[int, Track]) -> dict[tuple[int, int], int]:
    """(a, b) with a < b -> the offset (b's position minus a's, in fingerprint items) at
    which they share at least MIN_VOTES exact fingerprint values.

    Every song's opening fingerprint values go into one sorted array (in partitions by
    value, to bound memory); songs sharing a value vote for their pair at that offset."""
    limit = int(INDEX_SECONDS * fpm.ITEMS_PER_SECOND)
    ids: list[int] = []
    prints: list[np.ndarray] = []
    total = 0
    for cid in sorted(tracks):
        t = tracks[cid]
        if t.fp_blob and t.duration >= MIN_SECONDS:
            items = fpm.unpack(t.fp_blob)[:limit].astype(np.uint32)
            if len(items) >= 8:
                ids.append(cid)
                prints.append(items)
                total += len(items)
    if len(prints) < 2:
        return {}
    parts = max(1, -(-total // PARTITION_ITEMS))
    found_keys, found_counts = [], []
    for p in range(parts):
        vals, who, pos = [], [], []
        for i, items in enumerate(prints):
            sel = np.flatnonzero(items % parts == p) if parts > 1 else np.arange(len(items))
            if len(sel):
                vals.append(items[sel])
                who.append(np.full(len(sel), i, dtype=np.int64))
                pos.append(sel.astype(np.int64))
        if not vals:
            continue
        v, c, s_ = np.concatenate(vals), np.concatenate(who), np.concatenate(pos)
        order = np.lexsort((s_, c, v))
        v, c, s_ = v[order], c[order], s_[order]
        # A value repeated within one song counts once, at its first position.
        first = np.concatenate([[True], (v[1:] != v[:-1]) | (c[1:] != c[:-1])])
        v, c, s_ = v[first], c[first], s_[first]
        starts = np.flatnonzero(np.concatenate([[True], v[1:] != v[:-1]]))
        lens = np.diff(np.concatenate([starts, [len(v)]]))
        keys = []
        for k in np.unique(lens):
            if k < 2 or k > MAX_RUN:
                continue
            st = starts[lens == k]
            i0, i1 = np.triu_indices(int(k), 1)
            a = st[:, None] + i0[None, :]
            b = st[:, None] + i1[None, :]
            ca, cb = c[a].ravel(), c[b].ravel()          # sorted by song within a run: ca < cb
            off = (s_[b] - s_[a]).ravel()
            keys.append((ca << 36) | (cb << 12) | (off + 2048))
        if keys:
            u, n = np.unique(np.concatenate(keys), return_counts=True)
            found_keys.append(u)
            found_counts.append(n)
    if not found_keys:
        return {}
    u = np.concatenate(found_keys)
    n = np.concatenate(found_counts)
    order = np.argsort(u, kind="stable")
    u, n = u[order], n[order]
    st = np.flatnonzero(np.concatenate([[True], u[1:] != u[:-1]]))
    u, n = u[st], np.add.reduceat(n, st)
    keep = n >= MIN_VOTES
    u, n = u[keep], n[keep]
    pair = u >> 12
    order = np.lexsort((-n, pair))                     # per pair, the offset with most votes first
    u, pair = u[order], pair[order]
    first = np.concatenate([[True], pair[1:] != pair[:-1]])
    out = {}
    for key in u[first].tolist():
        a, b, off = key >> 36, (key >> 12) & 0xFFFFFF, (key & 0xFFF) - 2048
        out[(ids[a], ids[b])] = off
    return out


def _compare(ta: Track, tb: Track, offset: int | None) -> tuple[float, float, float]:
    """(bit error rate, shift in seconds, overlap in seconds) over the whole songs."""
    a, b = ta.fingerprint(), tb.fingerprint()
    if offset is None:
        return fpm.distance(a, b, max_shift_s=3.0)
    # Search only around the offset the index found.
    best = (1.0, 0, 0)
    for shift in range(-offset - 2, -offset + 3):
        x = a[max(0, shift):]
        y = b[max(0, -shift):]
        n = min(len(x), len(y))
        if n < 8:
            continue
        ber = fpm._bit_errors(x[:n], y[:n]) / (32.0 * n)
        if ber < best[0]:
            best = (ber, shift, n)
    return best[0], best[1] / fpm.ITEMS_PER_SECOND, best[2] / fpm.ITEMS_PER_SECOND


# ── one pair ───────────────────────────────────────────────────────────────────
def _mmss(s: float) -> str:
    s = int(round(s))
    return f"{s // 60}:{s % 60:02d}"


def _subset(small: dict, big: dict) -> bool:
    return all(big.get(k) == v for k, v in small.items())


def classify(ta: Track, tb: Track, offset: int | None = None) -> dict | None:
    """The relation between two songs, or None when they aren't the same recording."""
    signals: list[str] = []
    identical = bool((ta.audio_md5 and ta.audio_md5 == tb.audio_md5) or (ta.pcm_md5 and ta.pcm_md5 == tb.pcm_md5))
    same_title = bool(ta.title() and ta.title() == tb.title())
    same_stem = bool(ta.stems() & tb.stems())
    same_slot = bool(ta.tag("album") and norm(ta.tag("album")) == norm(tb.tag("album")) and ta.tag("track")
                     and ta.tag("track").split("/")[0].lstrip("0") == tb.tag("track").split("/")[0].lstrip("0"))
    if same_title:
        signals.append("the same title")
    if same_stem:
        signals.append("the same file name")
    if same_slot:
        signals.append("the same album and track number")
    corroborated = same_title or same_stem or same_slot
    ha, hb = HEALTH_RANK.get(ta.health, 2), HEALTH_RANK.get(tb.health, 2)

    if identical:
        signals.insert(0, "identical audio" + (" (only the tags differ)" if ta.audio_md5 else
                                               " (the same samples in another format)"))
        sa, sb = ta.tag_set(), tb.tag_set()
        if ha != hb:
            # One copy decodes cleanly, the other not: a damaged container around the same audio.
            better = ta.id if ha > hb else tb.id
            return _rel(ta, tb, "damaged_audio", better, "high", 1.0, signals)
        if ta.lossless and tb.lossless and ta.quality() != tb.quality():
            better = ta.id if ta.quality() > tb.quality() else tb.id
        elif ta.tag_score() != tb.tag_score():
            better = ta.id if ta.tag_score() > tb.tag_score() else tb.id
        else:
            better = None
        lesser = (sb if better == ta.id else sa) if better else sa
        richer = (sa if better == ta.id else sb) if better else sb
        conf = "high" if _subset(lesser, richer) else "medium"
        if conf == "medium":
            signals.append("but their tags disagree")
        return _rel(ta, tb, "same_audio", better, conf, 1.0, signals)

    if not ta.fp_blob or not tb.fp_blob or min(ta.duration, tb.duration) < MIN_SECONDS:
        return None
    ber, shift, overlap = _compare(ta, tb, offset)
    shorter = min(ta.duration, tb.duration) or 1
    patched = False
    if ber > SAME_BER:
        # One alignment doesn't fit: maybe a moment is lost or repeated (damage, a skip).
        # Then each few seconds still match on their own.
        wins = fpm.windowed(ta.fingerprint(), tb.fingerprint(), int(round(shift * fpm.ITEMS_PER_SECOND)))
        if len(wins) >= 3 and (wins <= SAME_BER).mean() >= PATCHED_COVERAGE and np.median(wins) <= SAME_BER:
            ber = float(np.median(wins))
            overlap = shorter * float((wins <= SAME_BER).mean())
            patched = True
    if ber > SAME_BER or overlap < (PATCHED_COVERAGE if patched else 0.8) * shorter:
        return None
    dlen = abs(ta.duration - tb.duration)
    dlevel = abs((ta.level or 0) - (tb.level or 0)) if ta.level is not None and tb.level is not None else 0.0
    words_a = version_words(ta.tag("title"), *ta.names)
    words_b = version_words(tb.tag("title"), *tb.names)
    if dlen > LENGTH_VERSION_S or words_a != words_b:
        return None                      # another version: both kept, nothing to say
    signals.insert(0, f"sounds the same (fingerprints match over {_mmss(overlap)})" if not patched else
                   "sounds the same except for a moment where one of them skips or is damaged")
    if dlevel >= LEVEL_REMASTER_DB:
        louder = ta if (ta.level or 0) > (tb.level or 0) else tb
        signals.append(f"{dlevel:.1f} dB louder: mastered differently")
        return _rel(ta, tb, "remaster", None, "medium", 1 - ber, signals, louder=louder.id)
    if dlen <= LENGTH_SAME_S:
        signals.append(f"the same length (within {max(dlen, 0.1):.1f} s)")
    if dlevel <= LEVEL_SAME_DB:
        signals.append("the same loudness")
    if ha != hb:
        # The healthy copy is only "better" when it sounds at least as good.
        healthy, damaged = (ta, tb) if ha > hb else (tb, ta)
        better = healthy.id if healthy.quality() >= damaged.quality() else None
        kind = "damaged_audio"
        if better is None:
            signals.append(f"but the damaged one sounds better ({damaged.quality_words()})")
    else:
        qa, qb = ta.quality(), tb.quality()
        better = (ta.id if qa > qb else tb.id) if qa != qb else None
        kind = "transcode"
        if better:
            w, l_ = (ta, tb) if better == ta.id else (tb, ta)
            signals.append(f"{w.quality_words()} against {l_.quality_words()}")
    sure = (not patched and ber <= SURE_BER and dlen <= LENGTH_SAME_S and dlevel <= LEVEL_SAME_DB and corroborated
            and (ta.channels or 2) == (tb.channels or 2))
    if (ta.channels or 2) != (tb.channels or 2):
        signals.append("but one is mono and the other stereo")
    return _rel(ta, tb, kind, better, "high" if sure else "medium", 1 - ber, signals)


def _rel(ta: Track, tb: Track, kind: str, better: int | None, conf: str, score: float, signals: list[str],
         **extra) -> dict:
    a, b = (ta.id, tb.id) if ta.id < tb.id else (tb.id, ta.id)
    return {"a": a, "b": b, "kind": kind, "better": better, "confidence": conf, "score": round(score, 4),
            "details": {"signals": signals, **extra}}


# ── the whole collection ───────────────────────────────────────────────────────
def find_relations(conn: sqlite3.Connection, check=None) -> dict[str, int]:
    tracks = load_tracks(conn)
    if len(tracks) < 2:
        _save_relations(conn, [])
        return {}
    pairs: dict[tuple[int, int], int | None] = {}
    for key in ("audio_md5", "pcm_md5"):
        by: dict[str, list[int]] = defaultdict(list)
        for t in tracks.values():
            v = getattr(t, key)
            if v:
                by[v].append(t.id)
        for ids in by.values():
            for i, x in enumerate(ids):
                for y in ids[i + 1:]:
                    pairs[(min(x, y), max(x, y))] = None
    if check:
        check(0, len(tracks))
    pairs.update({k: v for k, v in fingerprint_candidates(tracks).items() if k not in pairs})
    # Compare every pair inside each cluster, so each copy is compared with the best one.
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in pairs:
        parent[find(a)] = find(b)
    comps: dict[int, list[int]] = defaultdict(list)
    for x in list(parent):
        comps[find(x)].append(x)
    found: list[dict] = []
    done = 0
    for members in comps.values():
        members.sort()
        if len(members) > CLUSTER_ALL_PAIRS:     # only the direct candidates
            ms = set(members)
            todo = [(a, b) for (a, b) in pairs if a in ms]
        else:
            todo = [(a, b) for i, a in enumerate(members) for b in members[i + 1:]]
        for a, b in todo:
            rel = classify(tracks[a], tracks[b], pairs.get((a, b)))
            if rel:
                found.append(rel)
        for x in members:
            tracks[x].forget_fingerprint()
        done += len(members)
        if check:
            check(done, len(tracks))
    _save_relations(conn, found)
    counts: dict[str, int] = defaultdict(int)
    for r in found:
        counts[r["kind"]] += 1
    return dict(counts)


def _save_relations(conn: sqlite3.Connection, found: list[dict]) -> None:
    """The comparing above only reads; the catalog is held just for swapping in the results."""
    with db.tx(conn):
        conn.execute(f"DELETE FROM relation WHERE kind IN ({','.join('?' * len(RELATIONS))})", RELATIONS)
        conn.executemany("INSERT OR REPLACE INTO relation (a, b, kind, better, confidence, score, details) "
                         "VALUES (?,?,?,?,?,?,?)",
                         [(r["a"], r["b"], r["kind"], r["better"], r["confidence"], r["score"], json.dumps(r["details"]))
                          for r in found])


def build_groups(conn: sqlite3.Connection) -> int:
    """One group per recording found in several files that could be left out."""
    conn.execute("DELETE FROM dgroup_member WHERE group_id IN (SELECT id FROM dgroup WHERE kind='music')")
    conn.execute("DELETE FROM dgroup WHERE kind='music'")
    rels = [r for r in db.fetch_all(conn, f"SELECT * FROM relation WHERE kind IN "
                                          f"({','.join('?' * len(DROP_RELATIONS))})", DROP_RELATIONS)]
    if not rels:
        return 0
    tracks = load_tracks(conn, with_fp=False)
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for r in rels:
        parent[find(r["a"])] = find(r["b"])
    comps: dict[int, list[int]] = defaultdict(list)
    for x in list(parent):
        comps[find(x)].append(x)
    now = now_iso()
    n = 0
    for members in comps.values():
        members = [m for m in members if m in tracks]
        if len(members) < 2:
            continue
        ms = set(members)
        edges = [r for r in rels if r["a"] in ms and r["b"] in ms]
        ranked = sorted(members, key=lambda c: rank_key(tracks[c]), reverse=True)
        best = tracks[ranked[0]]
        roles = {ranked[0]: "best"}
        for c in ranked[1:]:
            t = tracks[c]
            roles[c] = ("damaged" if HEALTH_RANK.get(t.health, 2) < HEALTH_RANK.get(best.health, 2) else
                        "fake_lossless" if t.fake_lossless else
                        "lower_quality" if t.quality() < best.quality() else "same_sound")
        conf = "high" if all(e["confidence"] == "high" for e in edges) else "medium"
        details = {"relations": [{"a": e["a"], "b": e["b"], "kind": e["kind"], "better": e["better"],
                                  "confidence": e["confidence"], "score": e["score"],
                                  "signals": json.loads(e["details"] or "{}").get("signals", [])} for e in edges]}
        gid = conn.execute(
            "INSERT INTO dgroup (kind, key, label, n_members, size_bytes, savings_bytes, confidence, explanation, "
            "details, updated_at) VALUES ('music',?,?,?,?,?,?,?,?,?)",
            ("|".join(map(str, sorted(members))), ",".join(sorted({e["kind"] for e in edges})), len(members),
             max(tracks[c].size for c in members), sum(tracks[c].size for c in members if c != ranked[0]), conf,
             explain(ranked, tracks), json.dumps(details), now)).lastrowid
        conn.executemany("INSERT INTO dgroup_member (group_id, ref_type, ref_id, role) VALUES (?, 'content', ?, ?)",
                         [(gid, c, roles[c]) for c in ranked])
        n += 1
    return n


def rank_key(t: Track) -> tuple:
    return (HEALTH_RANK.get(t.health, 2), t.quality(), t.tag_score(), -t.id)


def explain(ranked: list[int], tracks: dict[int, Track]) -> str:
    best = tracks[ranked[0]]
    name = best.tag("title") or (best.names[0] if best.names else "this song")
    others = sorted({tracks[c].quality_words() for c in ranked[1:]})
    return (f"“{name}” in {len(ranked)} files. The best is {best.quality_words()}; "
            + (f"the other is {others[0]}." if len(ranked) == 2 else f"the others are: {'; '.join(others)}."))


