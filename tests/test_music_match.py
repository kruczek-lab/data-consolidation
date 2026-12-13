"""Phase 5, second part: the same recording in several files, and which one is kept.

* matching: identical sound with other tags or in another lossless format; the same
  recording in another encoding; remasters, live versions and other songs kept apart;
* the decisions' safety rules, on random cases (Hypothesis): something is always kept, a
  lossless file is never left out for a lossy one by the rules, nor a song inside
  something kept whole;
* a small catalog of real encodings, matched and decided end to end, with the no-loss
  check, the review card and your choices.
"""

import json
import tempfile
from pathlib import Path

import numpy as np
import pytest
from blake3 import blake3
from hypothesis import HealthCheck, given, settings as hsettings, strategies as st

from archivist import db
from archivist.analysis import music as AM
from archivist.integrity.av import check_audio
from archivist.integrity.store import store_result
from archivist.music import fingerprint as fpm
from archivist.resolve import choices, engine, rules as R
from archivist.resolve.engine import Edge
from archivist.resolve.music import decide_music
from archivist.testdata import media as M
from archivist.web import duplicates as dup, review

HEALTHS = ("healthy", "unchecked", "suspect", "corrupt")
RANK = engine.HEALTH_RANK


# ── names and words ────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name,artist,title", [
    ("03 - Marta Reyes - Signal Box.mp3", "Marta Reyes", "signal box"),
    ("1-04 Night Trains.m4a", "", "night trains"),
    ("07. Café del Mar.flac", "", "cafe del mar"),
    ("Signal Box.mp3", "", "signal box"),
])
def test_titles_from_file_names(name, artist, title):
    assert AM.title_from_name(name, artist) == title


def test_meaningless_file_names_are_not_evidence():
    t = AM.Track(1, names=["01.mp3", "Track 02.wav", "Audio Track 3.m4a", "untitled.mp3", "05 Signal Box.mp3"])
    assert t.stems() == {"signal box"}


@pytest.mark.parametrize("text,words", [
    ("Signal Box (Live at the Roundhouse)", {"live"}), ("Signal Box - 2011 Remaster", {"remaster"}),
    ("Signal Box [Radio Edit]", {"radio edit"}), ("Signal Box", set()), ("Delivery", set()),
    ("Mixtape", set()), ("Signal Box (Acoustic Version)", {"acoustic", "version"}),
])
def test_version_words(text, words):
    assert AM.version_words(text) == words


# ── quality ────────────────────────────────────────────────────────────────────
def test_quality_order():
    flac = AM.Track(1, codec="flac", lossless=True, bit_depth=16, sample_rate=44100)
    hires = AM.Track(2, codec="flac", lossless=True, bit_depth=24, sample_rate=96000)
    fake = AM.Track(3, codec="flac", lossless=True, bit_depth=16, sample_rate=44100, cutoff=16000)
    mp3 = AM.Track(4, codec="mp3", bitrate=128_000, cutoff=16000)
    mp3_320 = AM.Track(5, codec="mp3", bitrate=320_000, cutoff=20000)
    upsampled = AM.Track(6, codec="mp3", bitrate=320_000, cutoff=16000)     # a 320 made from a 128
    aac = AM.Track(7, codec="aac", bitrate=256_000, cutoff=19500)
    order = sorted([flac, hires, fake, mp3, mp3_320, upsampled, aac], key=lambda t: t.quality(), reverse=True)
    assert [t.id for t in order] == [2, 1, 5, 7, 4, 6, 3] or [t.id for t in order] == [2, 1, 5, 7, 4, 3, 6]
    assert fake.fake_lossless and not flac.fake_lossless
    assert "made from a 128 kbit/s" in fake.quality_words()
    assert "made from 128 kbit/s" in upsampled.quality_words()
    assert hires.quality_words() == "FLAC, high resolution" and flac.quality_words() == "FLAC, CD quality"
    assert mp3.quality() > fake.quality() and mp3.quality() > upsampled.quality()


# ── finding candidates ─────────────────────────────────────────────────────────
def test_fingerprint_index_finds_shifted_noisy_copies_only():
    rng = np.random.default_rng(7)
    tracks, prints = {}, {}
    for i in range(1, 61):
        if i % 3 == 0:
            src = prints[i - 1]
            noise = (rng.random((len(src), 32)) < 0.03) * (1 << np.arange(32, dtype=np.uint64))
            arr = np.concatenate([rng.integers(0, 2 ** 32, 5, dtype=np.uint32), src ^ noise.sum(1).astype(np.uint32)])
        else:
            arr = rng.integers(0, 2 ** 32, 1200, dtype=np.uint32)
            arr[:30] = 777                         # silence: shared by every song, so it means nothing
        prints[i] = arr
        tracks[i] = AM.Track(i, duration=150.0, fp_blob=fpm.pack(arr), fp_items=len(arr))
    tracks[61] = AM.Track(61, duration=10.0, fp_blob=fpm.pack(prints[1][:80]), fp_items=80)     # too short
    found = AM.fingerprint_candidates(tracks)
    assert found == {(i - 1, i): 5 for i in range(3, 61, 3)}


# ── the decisions' safety rules, on random cases ───────────────────────────────
CODECS = [("flac", True, 0, None), ("flac", True, 0, 16000), ("mp3", False, 128_000, 16000),
          ("mp3", False, 320_000, 20000), ("aac", False, 256_000, 19500), ("pcm_s16le", True, 0, None)]


@st.composite
def music_case(draw):
    n = draw(st.integers(2, 5))
    tracks = []
    for i in range(n):
        codec, lossless, rate, cutoff = draw(st.sampled_from(CODECS))
        tracks.append(AM.Track(i + 1, size=draw(st.integers(1, 60_000_000)), health=draw(st.sampled_from(HEALTHS)),
                               codec=codec, lossless=lossless, bitrate=rate, bit_depth=16 if lossless else 0,
                               sample_rate=44100, channels=2, cutoff=cutoff,
                               tags={"title": "x"} if draw(st.booleans()) else {}, has_art=draw(st.booleans()),
                               in_library=draw(st.booleans()) and draw(st.booleans()),
                               place=(draw(st.integers(1, 3)), draw(st.integers(-3, 3)))))
    edges = []
    for a in range(1, n + 1):
        for b in range(a + 1, n + 1):
            if draw(st.booleans()):
                edges.append(Edge(a=a, b=b, kind=draw(st.sampled_from(AM.RELATIONS)),
                                  better=draw(st.sampled_from([a, b, None])),
                                  confidence=draw(st.sampled_from(["high", "medium"]))))
    rules = json.loads(json.dumps(R.DEFAULT_RULES))
    chain = rules["chains"]["music"]
    draw(st.randoms()).shuffle(chain)
    for r in chain:
        r["on"] = draw(st.booleans())
    for k in rules["auto_drop"]:
        rules["auto_drop"][k] = draw(st.booleans())
    rules["review_min_bytes"] = draw(st.sampled_from([0, 5_000_000, 10 ** 12]))
    choice = None
    if draw(st.booleans()):
        choice = {f"content:{i}": draw(st.sampled_from(["keep", "drop"]))
                  for i in draw(st.sets(st.integers(1, n), min_size=1, max_size=n))}
    return tracks, edges, rules, choice, draw(st.booleans())


@hsettings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(music_case())
def test_songs_never_lose_anything(case):
    tracks, edges, rules, choice, partial = case
    d = decide_music(tracks, edges, rules, choice=choice, partial=partial and bool(choice))
    by = {t.id: t for t in tracks}
    members = {m.ref[1]: m for m in d.members.values()}
    assert set(members) == set(by)
    kept = [i for i, m in members.items() if m.decision in engine.KEPT]
    dropped = [i for i, m in members.items() if m.decision == "drop"]
    assert kept
    best_kept = max(RANK[by[i].health] for i in kept)
    assert all(RANK[by[i].health] <= best_kept for i in dropped)
    for i, m in members.items():
        if m.decision != "drop":
            assert m.decision == {"corrupt": "quarantine", "suspect": "keep_flagged"}.get(by[i].health, "keep")
    best = min(d.members.values(), key=lambda m: m.rank).ref[1]
    for i in dropped:
        m = members[i]
        if m.reason_code == "user":
            continue
        # Left out by the rules: only for a direct, certain, allowed finding against the best file.
        e = next(e for e in edges if {e.a, e.b} == {i, best} and e.kind in AM.DROP_RELATIONS)
        assert e.confidence == "high" and rules["auto_drop"][e.kind] and e.better in (best, None)
        assert not (by[i].lossless and not by[best].lossless), "a lossless file left out for a lossy one"
        assert not by[i].in_library
        assert e.kind != "remaster"
        if e.kind == "damaged_audio":
            assert e.better == best
    assert d.saves == sum(by[i].size for i in dropped)
    if d.status == "review":
        assert d.review_reason in ("savings", "conflict", "changed")


def test_a_lossless_file_made_from_an_mp3_is_offered_not_dropped():
    mp3 = AM.Track(1, size=4_000_000, health="healthy", codec="mp3", bitrate=128_000, cutoff=16000, channels=2,
                   tags={"title": "Harbour Lights"})
    fake = AM.Track(2, size=25_000_000, health="healthy", codec="flac", lossless=True, bit_depth=16,
                    sample_rate=44100, cutoff=16000, channels=2, tags={"title": "Harbour Lights"})
    e = Edge(1, 2, "transcode", 1, "high", ["sounds the same", "the same title"])
    d = decide_music([mp3, fake], [e], R.DEFAULT_RULES)
    m = d.members[("content", 2)]
    assert m.decision == "keep" and m.suggested == "drop" and d.status == "review"
    assert "Lossless files are only left out when you say so" in d.suggestion and "saves 25.0 MB" in d.suggestion
    assert d.doubt == "lossless"
    low = AM.Track(2, size=3_000_000, health="healthy", codec="mp3", bitrate=96_000, cutoff=15000, channels=2,
                   tags={"title": "Harbour Lights"})
    tags = decide_music([mp3, low], [Edge(1, 2, "same_audio", 1, "medium", ["the same title"])], R.DEFAULT_RULES)
    rules = json.loads(json.dumps(R.DEFAULT_RULES))
    rules["auto_drop"]["transcode"] = False
    mine = decide_music([mp3, low], [Edge(1, 2, "transcode", 1, "high", ["the same title"])], rules)
    assert (tags.doubt, mine.doubt) == ("tags_differ", "your_rule"), (tags.suggestion, mine.suggestion)


def test_a_damaged_better_sounding_file_is_a_conflict():
    flac = AM.Track(1, size=30_000_000, health="corrupt", codec="flac", lossless=True, bit_depth=16,
                    sample_rate=44100, channels=2)
    mp3 = AM.Track(2, size=5_000_000, health="healthy", codec="mp3", bitrate=192_000, cutoff=19000, channels=2)
    e = Edge(1, 2, "damaged_audio", None, "high", [])
    d = decide_music([flac, mp3], [e], R.DEFAULT_RULES)
    assert d.status == "review" and d.review_reason == "conflict"
    assert d.members[("content", 1)].decision == "quarantine" and d.members[("content", 2)].decision == "keep"
    assert d.members[("content", 1)].suggested == "keep"         # the suggestion is to keep both
    assert "damaged" in d.text and d.suggestion.startswith("Keep both")


def test_a_song_inside_an_app_is_never_left_out():
    flac = AM.Track(1, size=30_000_000, health="healthy", codec="flac", lossless=True, bit_depth=16, channels=2)
    mp3 = AM.Track(2, size=5_000_000, health="healthy", codec="mp3", bitrate=128_000, cutoff=16000, channels=2,
                   in_library=True)
    d = decide_music([flac, mp3], [Edge(1, 2, "transcode", 1, "high", ["the same title"])], R.DEFAULT_RULES)
    assert d.members[("content", 2)].decision == "keep" and d.members[("content", 2)].reason_code == "never_drop"


# ── a small catalog of real encodings ──────────────────────────────────────────
TAGS = (("artist", "Marta Reyes"), ("title", "Signal Box"), ("album", "Night Trains"), ("track", "3"))
HARBOUR = (("artist", "Marta Reyes"), ("title", "Harbour Lights"))


def _songs():
    """(path on the drive, bytes, expected group or None)."""
    return [
        ("Music/Marta Reyes/Night Trains/03 Signal Box.flac", M.song(1, "a", "flac", tags=TAGS), "A"),
        ("CD rips/Track 03.wav", M.song(1, "a", "wav"), "A"),
        ("iPod_Control/Music/F12/ABCD.mp3", M.song(1, "a", "mp3", tags=TAGS), "A"),
        ("Old PC/My Music/Signal Box.mp3", M.song(1, "a", "mp3", tags=(("artist", "M. Reyes"),)), "A"),
        ("Downloads/Signal Box.flac", M.song(1, "a", "flac", via="mp3", tags=TAGS), "A"),
        ("Music/Marta Reyes/Night Trains (2011 Remaster)/03 Signal Box.flac",
         M.song(1, "a", "flac", gain_db=4.0, tags=TAGS), None),
        ("Misc/untitled.mp3", M.song(1, "b", "mp3"), "B"),
        ("Misc/Track 01.m4a", M.song(1, "b", "m4a"), "B"),
        ("Music/Marta Reyes/Harbour Lights.mp3", M.song(2, "c", "mp3", tags=HARBOUR), "C"),
        ("Music/Marta Reyes/Harbour Lights.flac", M.song(2, "c", "flac", via="mp3", tags=HARBOUR), "C"),
        ("Music/Marta Reyes/Harbour Lights (Live).flac", M.song(2, "c", "flac"), None),
        ("Music/Damaged/Lanterns.flac",
         M.zeroed(M.song(3, "d", "flac", seconds=40.0, tags=(("title", "Lanterns"),)), 0.5, 16384), "D"),
        ("Music/Damaged/Lanterns.mp3", M.song(3, "d", "mp3_320", seconds=40.0, tags=(("title", "Lanterns"),)), "D"),
        ("Apps/Game.app/Contents/Resources/theme.mp3", M.song(4, "e", "mp3", tags=(("title", "Theme"),)), "E"),
        ("Music/Soundtracks/Theme.flac", M.song(4, "e", "flac", tags=(("title", "Theme"),)), "E"),
        ("Music/Other/Something else.mp3", M.song(5, "f", "mp3", tags=(("title", "Signal Box"),)), None),
    ]


def build_catalog(path: Path, songs) -> tuple:
    conn = db.connect(path)
    db.migrate(conn)
    vid = conn.execute("INSERT INTO volume (label, created_at) VALUES ('music drive', 'now')").lastrowid
    root = conn.execute("INSERT INTO dir (volume_id, parent_id, name_raw, name, path, path_raw, depth, scan_state) "
                        "VALUES (?, NULL, x'', '', '', x'', 0, 'done')", (vid,)).lastrowid
    dirs = {"": root}

    def dir_for(p: str) -> int:
        if p in dirs:
            return dirs[p]
        parent, _, name = p.rpartition("/")
        did = conn.execute("INSERT INTO dir (volume_id, parent_id, name_raw, name, path, path_raw, depth, scan_state) "
                           "VALUES (?,?,?,?,?,?,?, 'done')",
                           (vid, dir_for(parent), name.encode(), name, p, p.encode(), p.count("/") + 1)).lastrowid
        dirs[p] = did
        return did

    app = None
    where = {}
    with tempfile.TemporaryDirectory() as tmp:
        for rel, data, _ in songs:
            folder, _, name = rel.rpartition("/")
            ext = name.rsplit(".", 1)[-1].lower()
            digest = blake3(data).digest()
            conn.execute("INSERT OR IGNORE INTO content (blake3, size) VALUES (?, ?)", (digest, len(data)))
            cid = conn.execute("SELECT id FROM content WHERE blake3=?", (digest,)).fetchone()[0]
            atomic = None
            if ".app/" in rel:
                if app is None:
                    app_dir = dir_for("Apps/Game.app")
                    app = conn.execute("INSERT INTO atomic_item (volume_id, root_dir_id, kind, name) "
                                       "VALUES (?, ?, 'app', 'Game.app')", (vid, app_dir)).lastrowid
                atomic = app
            conn.execute("INSERT INTO file (volume_id, dir_id, name_raw, name, ext, size, kind, content_id, hash_state, "
                         "atomic_item_id) VALUES (?,?,?,?,?,?, 'audio', ?, 'full', ?)",
                         (vid, dir_for(folder), name.encode(), name, ext, len(data), cid, atomic))
            p = Path(tmp) / name
            p.write_bytes(data)
            store_result(conn, digest, check_audio(str(p), ext, want_clip=False))
            where[rel] = cid
    conn.commit()
    return conn, where


@pytest.fixture(scope="module")
def matched(tmp_path_factory):
    if not M.available():
        pytest.skip("needs ffmpeg")
    songs = _songs()
    conn, where = build_catalog(tmp_path_factory.mktemp("music") / "catalog.db", songs)
    with db.tx(conn):
        counts = AM.find_relations(conn)
        groups = AM.build_groups(conn)
    totals = engine.resolve_all(conn)
    return conn, where, songs, counts, groups, totals


def _group_of(conn, cid):
    row = conn.execute("SELECT g.id FROM dgroup g JOIN dgroup_member m ON m.group_id=g.id WHERE g.kind='music' "
                       "AND m.ref_id=?", (cid,)).fetchone()
    return row[0] if row else None


def _outcome(conn, cid):
    row = conn.execute("SELECT action FROM outcome WHERE content_id=?", (cid,)).fetchone()
    return row[0] if row else "keep"


def _rel(conn, a, b):
    lo, hi = min(a, b), max(a, b)
    return db.fetch_one(conn, "SELECT * FROM relation WHERE a=? AND b=?", (lo, hi))


def test_groups_hold_exactly_the_same_recordings(matched):
    conn, where, songs, counts, groups, _ = matched
    expected: dict[str, set] = {}
    for rel, _, g in songs:
        if g:
            expected.setdefault(g, set()).add(where[rel])
    got = {}
    for rel, _, g in songs:
        gid = _group_of(conn, where[rel])
        if g is None:
            assert gid is None, f"{rel} shouldn't be grouped"
        else:
            got.setdefault(g, set()).add(gid)
    assert all(len(v) == 1 for v in got.values()), got
    for g, cids in expected.items():
        gid = next(iter(got[g]))
        members = {r[0] for r in conn.execute("SELECT ref_id FROM dgroup_member WHERE group_id=?", (gid,))}
        assert members == cids, g
    assert groups == len(expected)


def test_relations_say_what_they_are(matched):
    conn, w, *_ = matched
    flac = w["Music/Marta Reyes/Night Trains/03 Signal Box.flac"]
    assert _rel(conn, flac, w["CD rips/Track 03.wav"])["kind"] == "same_audio"
    mp3 = w["iPod_Control/Music/F12/ABCD.mp3"]
    retagged = w["Old PC/My Music/Signal Box.mp3"]
    r = _rel(conn, mp3, retagged)
    assert r["kind"] == "same_audio" and r["better"] == mp3 and r["confidence"] == "medium"   # the tags disagree
    r = _rel(conn, flac, mp3)
    assert r["kind"] == "transcode" and r["better"] == flac and r["confidence"] == "high"
    remaster = w["Music/Marta Reyes/Night Trains (2011 Remaster)/03 Signal Box.flac"]
    r = _rel(conn, flac, remaster)
    assert r["kind"] == "remaster" and json.loads(r["details"])["louder"] == remaster
    assert _rel(conn, w["Music/Marta Reyes/Harbour Lights.flac"], w["Music/Marta Reyes/Harbour Lights (Live).flac"]) is None
    assert _rel(conn, flac, w["Music/Other/Something else.mp3"]) is None     # the same title isn't the same song
    dmg = _rel(conn, w["Music/Damaged/Lanterns.flac"], w["Music/Damaged/Lanterns.mp3"])
    assert dmg["kind"] == "damaged_audio" and dmg["better"] is None            # the damaged one sounds better


def test_what_is_kept_and_left_out(matched):
    conn, w, *_ = matched
    assert engine.check_no_loss(conn) == []
    flac = w["Music/Marta Reyes/Night Trains/03 Signal Box.flac"]
    assert _outcome(conn, flac) == "keep"
    for rel in ("CD rips/Track 03.wav", "iPod_Control/Music/F12/ABCD.mp3", "Old PC/My Music/Signal Box.mp3",
                "Downloads/Signal Box.flac"):
        o = db.fetch_one(conn, "SELECT * FROM outcome WHERE content_id=?", (w[rel],))
        assert o and o["action"] == "drop" and o["better_id"] == flac, rel
    # Remasters, live versions and other songs are never touched.
    for rel in ("Music/Marta Reyes/Night Trains (2011 Remaster)/03 Signal Box.flac",
                "Music/Marta Reyes/Harbour Lights (Live).flac", "Music/Other/Something else.mp3"):
        assert _outcome(conn, w[rel]) == "keep", rel
    # Nothing but the sound says these two match: both kept, and too small to ask about.
    for rel in ("Misc/untitled.mp3", "Misc/Track 01.m4a"):
        assert _outcome(conn, w[rel]) == "keep", rel
    g = db.fetch_one(conn, "SELECT * FROM dgroup WHERE id=?", (_group_of(conn, w["Misc/untitled.mp3"]),))
    assert g["status"] == "auto" and g["decided_by"] == "keep_all" and g["could_save"] > 0
    # A FLAC made from the MP3 next to it: the MP3 is better, and you're asked about the FLAC.
    fake = w["Music/Marta Reyes/Harbour Lights.flac"]
    g = db.fetch_one(conn, "SELECT * FROM dgroup WHERE id=?", (_group_of(conn, fake),))
    assert _outcome(conn, fake) == "keep" and _outcome(conn, w["Music/Marta Reyes/Harbour Lights.mp3"]) == "keep"
    assert "Lossless files are only left out when you say so" in g["suggestion"]
    # A damaged FLAC with a healthy 320 kbit/s MP3: both kept, the FLAC in quarantine, and it's your call.
    g = db.fetch_one(conn, "SELECT * FROM dgroup WHERE id=?", (_group_of(conn, w["Music/Damaged/Lanterns.flac"]),))
    assert g["status"] == "review" and g["review_reason"] == "conflict"
    assert _outcome(conn, w["Music/Damaged/Lanterns.flac"]) in ("quarantine", "keep_flagged")
    assert _outcome(conn, w["Music/Damaged/Lanterns.mp3"]) == "keep"
    # The song inside the app stays with the app.
    assert _outcome(conn, w["Apps/Game.app/Contents/Resources/theme.mp3"]) == "keep"


def test_the_decision_explains_itself(matched):
    conn, w, *_ = matched
    gid = _group_of(conn, w["Music/Marta Reyes/Night Trains/03 Signal Box.flac"])
    card = review.group_card(conn, gid)
    assert card["kind_text"] == "Versions of the same song" and card["title"] == "Marta Reyes – Signal Box"
    assert card["decision"].startswith("Keeping 1 (FLAC, CD quality). Leaving out")
    best = card["members"][0]
    assert best["audio"]["quality"] == "FLAC, CD quality" and best["audio"]["album"] == "Night Trains"
    assert best["reason"].startswith("The best version: FLAC, CD quality")
    fake = next(m for m in card["members"] if m["content_id"] == w["Downloads/Signal Box.flac"])
    assert fake["audio"]["fake_lossless"] and "made from a 128 kbit/s" in fake["audio"]["quality"]
    assert fake["decision"] == "drop" and "a lossless file made from a lossy one" in fake["reason"]
    assert card["trace"] and card["trace"][0]["label"] in ("Undamaged", "Best sound")
    s = dup.summary(conn)
    assert s["music"]["groups"] == 5
    listed = dup.photo_groups(conn, "music", 0, 10)
    assert listed["total"] == 5 and all(m.get("audio") for g in listed["items"] for m in g["members"])


def test_choices_for_songs_and_undo(matched):
    conn, w, *_ = matched
    fake = w["Music/Marta Reyes/Harbour Lights.flac"]
    gid = _group_of(conn, fake)
    before = db.fetch_one(conn, "SELECT status, decision FROM dgroup WHERE id=?", (gid,))
    ch = choices.choose(conn, gid, "accept", requeue=False)
    assert _outcome(conn, fake) == "drop" and engine.check_no_loss(conn) == []
    g = db.fetch_one(conn, "SELECT status, decision FROM dgroup WHERE id=?", (gid,))
    assert g["status"] == "user" and "saves" in g["decision"]
    choices.undo(conn, ch["id"], requeue=False)
    assert _outcome(conn, fake) == "keep"
    assert db.fetch_one(conn, "SELECT status, decision FROM dgroup WHERE id=?", (gid,)) == before


def test_matching_again_gives_the_same_groups(matched):
    conn, *_ = matched
    before = sorted((r[0], r[1]) for r in conn.execute("SELECT key, decision FROM dgroup WHERE kind='music'"))
    with db.tx(conn):
        AM.find_relations(conn)
        AM.build_groups(conn)
    engine.resolve_all(conn)
    after = sorted((r[0], r[1]) for r in conn.execute("SELECT key, decision FROM dgroup WHERE kind='music'"))
    assert before == after


def test_switching_off_a_kind_turns_it_into_suggestions(matched):
    conn, w, *_ = matched
    rules = json.loads(json.dumps(R.DEFAULT_RULES))
    rules["auto_drop"]["transcode"] = False
    out = engine.preview(conn, rules)
    assert out["changed_groups"] >= 1 and out["saves_delta"] < 0
