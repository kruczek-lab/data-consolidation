"""Phase 5 end to end: three messy music drives scanned by the real worker, compared with
the ground truth written by hand in :mod:`archivist.testdata.music`.

Every song's place in the archive's Music folder (or the better copy that replaces it),
every rebuilt playlist entry, the play history, covers, cue sheets and old player files.
"""

import csv
import io

import pytest

from archivist import db
from archivist.config import Config
from archivist.devices.fake import FakeHardware
from archivist.jobs.queue import queue_job
from archivist.music import layout, output
from archivist.testdata import media
from archivist.testdata.music import generate_music
from archivist.web import music as web_music
from tests.conftest import jobs_idle, register_attached, run_until
from tests.test_scan_e2e import catalog_index

pytestmark = pytest.mark.skipif(not media.available(), reason="needs ffmpeg")


@pytest.fixture(scope="module")
def filed(tmp_path_factory):
    from archivist.worker import Worker
    tmp = tmp_path_factory.mktemp("musicdrives")
    ds = generate_music(tmp / "ds")
    cfg = Config(data_dir=tmp / "data", etc_dir=tmp / "etc", source_root=ds.drives_dir,
                 dest_root=ds.root / "destination", fake_devices=ds.root, helper_socket=tmp / "helper.sock")
    cfg.ensure_dirs()
    hw = FakeHardware(ds.root)
    for d in ds.devices:
        hw.plug(d.kname)
    w = Worker(cfg, poll=0.05, notifier=lambda *a: None)
    w.recover()
    try:
        ids = register_attached(w)
        assert set(ids) == {"annpc", "laptop", "macbackup"}
        for vid in ids.values():
            queue_job(w.conn, "inventory", vid, then_kind="hash")
        # Scans, then the duplicate search (which reads playlists and files the music) by itself.
        run_until(w, lambda: jobs_idle(w.conn) and not w.threads and w.conn.execute(
            "SELECT 1 FROM job WHERE kind='analyze' AND state='done'").fetchone(), timeout=600)
        jobs = db.fetch_all(w.conn, "SELECT kind, state, error FROM job")
        assert all(j["state"] == "done" for j in jobs), jobs
        yield w.conn, ds, catalog_index(w.conn)
    finally:
        w.stopping.set()
        for t in list(w.threads.values()):
            t.join(10)


def _cid(idx, drive, path):
    row = idx[(drive, path)]
    assert row["content_id"], (drive, path)
    return row["content_id"]


def _place(conn, cid):
    row = conn.execute("SELECT folder, name FROM music_place WHERE content_id=?", (cid,)).fetchone()
    return f"{row[0]}/{row[1]}" if row else None


def test_every_song_is_where_it_should_be(filed):
    conn, ds, idx = filed
    wrong = []
    for s in ds.music["songs"]:
        cid = _cid(idx, s["drive"], s["path"])
        got = _place(conn, cid)
        if got != s["archive"]:
            wrong.append(f"{s['drive']}:{s['path']}\n    expected {s['archive']}\n    got      {got}")
        tags_from = conn.execute("SELECT tags_from FROM music_place WHERE content_id=?", (cid,)).fetchone()
        if tags_from and (tags_from[0] or "") != s["tags_from"]:
            wrong.append(f"{s['path']}: tags from {tags_from[0]}, expected {s['tags_from']}")
    assert not wrong, "\n".join(wrong)


def test_copies_left_out_point_at_the_better_one(filed):
    conn, ds, idx = filed
    redirect = layout.kept_content(conn)
    for d in ds.music["dropped"]:
        cid = _cid(idx, d["drive"], d["path"])
        better = _cid(idx, *d["for"])
        row = conn.execute("SELECT action FROM outcome WHERE content_id=?", (cid,)).fetchone()
        assert row and row[0] == "drop", (d, row)
        assert redirect.get(cid) == better, (d["path"], d["why"])
        assert _place(conn, cid) is None


def test_suggestions_are_kept_until_you_decide(filed):
    conn, ds, idx = filed
    for s in ds.music["suggestions"]:
        cid = _cid(idx, s["drive"], s["path"])
        assert conn.execute("SELECT 1 FROM outcome WHERE content_id=? AND action='drop'", (cid,)).fetchone() is None
        assert _place(conn, cid), s
        row = conn.execute("SELECT m.decision, m.suggested, g.suggestion, g.could_save FROM dgroup g "
                           "JOIN dgroup_member m ON m.group_id=g.id WHERE g.kind='music' AND m.ref_id=?",
                           (cid,)).fetchone()
        # Kept, with leaving it out offered (on Review once it would save 5 MB or more).
        assert row and row[0] == "keep" and row[1] == "drop", s
        assert "only left out when you say so" in row[2] and row[3] > 0


def test_nothing_is_lost(filed):
    """Every song file on the drives is either filed or replaced by a better copy that is."""
    conn, ds, idx = filed
    placed = {r[0] for r in conn.execute("SELECT content_id FROM music_place")}
    redirect = layout.kept_content(conn)
    music = {r[0] for r in conn.execute("SELECT DISTINCT content_id FROM file WHERE category='music'")}
    quarantined = {_cid(idx, q["drive"], q["path"]) for q in ds.music["quarantined"]}
    assert music, "no music found"
    for cid in music - quarantined:
        assert cid in placed or redirect.get(cid) in placed, cid
    expected = {_cid(idx, s["drive"], s["path"]) for s in ds.music["songs"]}
    assert placed == expected
    for n in ds.music["not_music"]:
        assert idx[(n["drive"], n["path"])]["category"] == "files"


def test_archive_names_are_unique_and_safe_for_windows(filed):
    conn, _, _ = filed
    seen = set()
    for folder, name in conn.execute("SELECT folder, name FROM music_place UNION ALL "
                                     "SELECT folder, name FROM music_extra WHERE folder IS NOT NULL"):
        path = f"{folder}/{name}"
        assert path.casefold() not in seen, path
        seen.add(path.casefold())
        for part in path.split("/"):
            assert part and part == layout.clean_name(part, 200), path


def test_summary(filed):
    conn, ds, _ = filed
    s = layout.ensure(conn)
    for k, v in ds.music["summary"].items():
        assert s[k] == v, (k, s[k], v)
    line = conn.execute("SELECT summary FROM job WHERE kind='analyze' ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert f"Music: {s['songs']} songs" in line


def _lists(conn, idx, want):
    if "library" in want:
        cid = _cid(idx, *want["library"])
        return db.fetch_all(conn, "SELECT * FROM playlist WHERE content_id=? AND name=?", (cid, want["name"]))
    return db.fetch_all(conn, "SELECT * FROM playlist WHERE content_id=?", (_cid(idx, want["drive"], want["path"]),))


def test_playlists_point_at_the_kept_songs(filed):
    conn, ds, idx = filed
    redirect = layout.kept_content(conn)
    wrong = []
    for want in ds.music["playlists"]:
        found = _lists(conn, idx, want)
        assert len(found) == 1, (want["name"], found)
        p = found[0]
        assert p["name"] == want["name"] and p["error"] is None
        assert bool(p["smart"]) == bool(want.get("smart"))
        if "same_as" in want:
            assert p["out_name"] is None
            other = _lists(conn, idx, {"drive": want["same_as"][0], "path": want["same_as"][1]})[0]
            assert p["same_as"] == other["id"]
        else:
            assert p["out_name"] == want["out_name"], (p["out_name"], want["out_name"])
        got = []
        for e in db.fetch_all(conn, "SELECT * FROM playlist_entry WHERE playlist_id=? ORDER BY pos", (p["id"],)):
            if e["status"] in ("stream", "missing"):
                got.append(e["status"])
            elif conn.execute("SELECT 1 FROM outcome WHERE content_id=? AND action='quarantine'",
                              (e["content_id"],)).fetchone():
                got.append("quarantine")
            else:
                got.append(_place(conn, redirect.get(e["content_id"], e["content_id"])))
        if got != want["entries"]:
            wrong.append(f"{want['name']}:\n    expected {want['entries']}\n    got      {got}")
    assert not wrong, "\n".join(wrong)


def test_a_damaged_song_with_no_other_copy_goes_to_quarantine(filed):
    conn, ds, idx = filed
    for q in ds.music["quarantined"]:
        cid = _cid(idx, q["drive"], q["path"])
        assert conn.execute("SELECT action FROM outcome WHERE content_id=?", (cid,)).fetchone()[0] == "quarantine"
        assert _place(conn, cid) is None
        assert output.archive_target(conn, cid) == (None, "quarantine")
    p = _lists(conn, idx, next(w for w in ds.music["playlists"] if w["name"] == "Evening"))[0]
    lines = output.playlist_m3u8(conn, p["id"]).split("\r\n")
    assert any(x.startswith("# Left out (damaged, in _Quarantine): ") and "Tin Roof" in x for x in lines)


def test_playlists_written_as_m3u8(filed):
    conn, ds, idx = filed
    p = _lists(conn, idx, next(w for w in ds.music["playlists"] if w.get("out_name") == "Road trip.m3u8"))[0]
    text = output.playlist_m3u8(conn, p["id"])
    lines = text.split("\r\n")
    assert lines[0] == "#EXTM3U" and lines[1] == "#PLAYLIST:Road trip"
    assert "../Marta Reyes/Night Trains (2009)/01 - Blue Platform.flac" in lines
    assert "../Marta Reyes/Unknown Album/Café Lights.mp3" in lines
    assert "http://radio.example.com:8000/stream" in lines
    assert any(x.startswith("# Not found: ") and "Gone Forever.mp3" in x for x in lines)


def test_unreadable_playlists_are_listed_not_written(filed):
    conn, ds, idx = filed
    for u in ds.music["unreadable"]:
        p = db.fetch_one(conn, "SELECT * FROM playlist WHERE content_id=?", (_cid(idx, u["drive"], u["path"]),))
        assert p and p["error"] and "entities" in p["error"] and p["out_name"] is None


def test_play_history(filed):
    conn, ds, _ = filed
    rows = list(csv.DictReader(io.StringIO(output.history_csv(conn).lstrip("﻿"))))
    assert len(rows) == len(ds.music["history"])
    for want in ds.music["history"]:
        if want["archive"]:
            row = next(r for r in rows if r["Archived as"] == "Music/" + want["archive"])
        else:
            row = next(r for r in rows if r["Title"] == want["title"])
            assert row["Archived as"] == "not found"
        assert row["Rating (stars)"] == (str(want["stars"]) if want["stars"] else ""), (want, row)
        assert row["Plays"] == str(want["plays"])
        assert "annpc · " in row["From library"]


def test_covers_cue_sheets_and_player_files(filed):
    conn, ds, idx = filed
    for c in ds.music["covers"] + ds.music["cues"]:
        cid = _cid(idx, c["drive"], c["path"])
        row = conn.execute("SELECT folder, name, role FROM music_extra WHERE content_id=?", (cid,)).fetchone()
        assert row and f"{row[0]}/{row[1]}" == c["archive"], (c, row)
    want = {(p["drive"], p["path"]): p["what"] for p in ds.music["player_files"]}
    got = {}
    for cid, note in conn.execute("SELECT content_id, note FROM music_extra WHERE role LIKE 'player%'"):
        for (drive, path), row in idx.items():
            if row["content_id"] == cid and (drive, path) in want:
                got[(drive, path)] = note
    assert got == want
    pf = web_music.player_files(conn)
    assert sum(g["count"] for g in pf["groups"]) == len(want) and not pf["kept"]


def test_the_music_screen(filed):
    conn, _, _ = filed
    s = web_music.summary(conn)
    assert s["analyzed"] and s["summary"]["songs"] == 36
    top = web_music.browse(conn, "")
    names = [f["name"] for f in top["folders"]]
    assert names[:2] == ["Compilations", "_Unsorted"] or {"Compilations", "_Unsorted"} <= set(names)
    album = web_music.browse(conn, "Marta Reyes/Night Trains (2009)")
    words = {x["name"]: x for x in album["songs"]}
    assert "made from" in words["05 - Last Stop.flac"]["quality"]
    assert words["04 - Signal Box.flac"]["quality"] == "FLAC, CD quality"
    assert album["cover"]
    hits = web_music.search(conn, "lantern")
    assert {x["name"] for x in hits["songs"]} >= {"02 - Lantern Song.wav", "Harbour Lights (Live).mp3"}


def test_the_playlist_and_history_screens(filed):
    conn, _, _ = filed
    items = web_music.playlists(conn)["items"]
    evening = next(p for p in items if p["name"] == "Evening")
    lines = web_music.playlist(conn, evening["id"])
    damaged = [e for e in lines["lines"] if e["status"] == "left_out"]
    assert lines["left_out"] == len(damaged) == 1
    assert damaged[0]["target"] is None and "Tin Roof" in damaged[0]["hint"]
    assert "_Quarantine" in damaged[0]["note"]
    # File addresses are shown as plain paths, not %20s.
    assert all("%20" not in e["shown"] for e in lines["lines"])
    assert any("Tin Roof" in e["shown"] for e in lines["lines"])
    hist = web_music.history(conn, 50)
    assert len({h["key"] for h in hist["top"]}) == len(hist["top"])
    by_name = {h["name"]: h for h in hist["top"]}
    assert by_name["Lost Song"]["found"] is False and by_name["Lost Song"]["target"] is None
    assert by_name["Night Ferry"]["stars"] is None
    assert by_name["Blue Platform"]["stars"] == 4 and by_name["Blue Platform"]["found"]
    assert web_music.summary(conn)["history"]["songs"] == hist["songs"]


# Last: it changes what's decided.
def _group(conn, cid):
    return conn.execute("SELECT m.group_id FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id WHERE "
                        "g.kind='music' AND m.ref_type='content' AND m.ref_id=?", (cid,)).fetchone()[0]


def test_keeping_a_rip_over_its_mp3_keeps_the_mp3s_tags(filed):
    """Your situation: the better file has no tags and a name that says nothing. Once you keep
    it in Review, it's filed and named by the tags (or the file name) of the one left out."""
    from archivist.resolve import choices
    from archivist.web import review
    conn, ds, idx = filed
    for c in ds.music["choose"]:
        keep, out = _cid(idx, *c["keep"]), _cid(idx, *c["leave_out"])
        gid = _group(conn, keep)
        assert conn.execute("SELECT confidence FROM relation WHERE ? IN (a, b) AND ? IN (a, b)",
                            (keep, out)).fetchone()[0] == "medium"        # no name in common
        choices.choose(conn, gid, "keep", [f"content:{keep}"])
        layout.ensure(conn)
        assert _place(conn, keep) == c["archive"], c
        assert (conn.execute("SELECT tags_from FROM music_place WHERE content_id=?", (keep,)).fetchone()[0]
                or "") == c["tags_from"]
        assert _place(conn, out) is None
        card = review.group_card(conn, gid)
        t = next(m for m in card["members"] if m["ref"] == f"content:{keep}")["tags"]
        assert t["donor"] == out and t["archive_path"] == f"Music/{c['archive']}"
    rip = next(x for x in web_music.search(conn, "Quiet Harbour")["songs"] if x["name"].endswith(".flac"))
    assert rip["from_version"].startswith("title, artist, album, year, genre, track number from another version: ")
    assert rip["from_version"].endswith("01 Quiet Harbour.mp3") and rip["before"]["path"] == "Music/Rips/CD 3/Track01.flac"
    named = next(x for x in web_music.search(conn, "Low Lamps")["songs"] if x["name"].endswith(".flac"))
    assert named["from_version"].startswith("its file name from another version: MP3")


def test_the_plan_writes_the_tags_only_when_you_switch_it_on(filed):
    """Settings → Music → Write missing tags into the archived songs: off, every song is copied
    as it is; on, a song the layout filed by tags it lacked gets those tags in its plan item,
    if its kind of file can be tagged and its sound was measured, so its copy can be checked."""
    import json
    from archivist import settings
    from archivist.plan import build
    from archivist.resolve import choices
    conn, ds, idx = filed
    for c in ds.music["choose"]:
        keep = _cid(idx, *c["keep"])
        choices.choose(conn, _group(conn, keep), "keep", [f"content:{keep}"])
    layout.ensure(conn)

    def planned():
        b = build.Builder(conn).run()
        return {c.content_id: c for c in b.cands if c.content_id}, build.summarise(b)

    got, summary = planned()
    assert not any(c.tags for c in got.values()) and not summary["tagged_songs"]
    assert "write_tags" not in build.plan_settings(conn)          # plans made before stay as they are
    settings.put(conn, "music_write_tags", True)
    try:
        got, summary = planned()
        assert build.plan_settings(conn)["write_tags"]
        quiet = _cid(idx, "laptop", "Music/Rips/CD 3/Track01.flac")
        t = json.loads(got[quiet].tags)
        assert (t["title"], t["artist"], t["album"]) == ("Quiet Harbour", "Lia Fenn", "Dusk Songs")
        assert {"date", "genre", "track"} <= set(t)
        # Named after the other version's file name: a file name isn't a tag, so nothing is written.
        assert got[_cid(idx, "laptop", "Music/Rips/CD 3/Track02.flac")].tags is None
        tagged = {cid for cid, c in got.items() if c.tags}
        for cid in tagged:
            row = db.fetch_one(conn, "SELECT m.borrowed, f.name, c.health FROM music_place m JOIN file f ON "
                                     "f.id=m.file_id JOIN content c ON c.id=m.content_id WHERE m.content_id=?", (cid,))
            assert row["borrowed"] and row["health"] not in ("corrupt", "suspect"), row
            assert row["name"].rpartition(".")[2].lower() in ("mp3", "flac", "m4a", "ogg", "oga", "opus"), row
        # WAV files are copied unchanged, even when filed by another version's tags.
        wavs = [cid for cid, in conn.execute("SELECT m.content_id FROM music_place m JOIN file f ON f.id=m.file_id "
                                             "WHERE m.borrowed IS NOT NULL AND lower(f.name) LIKE '%.wav'")]
        assert wavs and not tagged & set(wavs)
        assert summary["tagged_songs"] == len(tagged) > 0
    finally:
        settings.put(conn, "music_write_tags", False)
