"""Phase 5, first part: what's measured from music while a drive is scanned, and copies of
playlists and library files. Both are read in the hashing pass, so drives never need
plugging in again for them; drives scanned before this get a music-only read."""

import collections
import json
import os

import pytest

from archivist import db
from archivist.integrity.av import check_audio
from archivist.integrity.grades import CHECKER_VERSION, HEALTHY
from archivist.jobs.queue import queue_job
from archivist.music import capture
from archivist.music import fingerprint as fpm
from archivist.safety.io import SourceReader
from archivist.testdata import media as M
from archivist.web import views
from tests.conftest import jobs_idle, run_until
from tests.test_integrity import scan

pytestmark = pytest.mark.skipif(not M.available(), reason="needs ffmpeg")


def measure(tmp_path, data: bytes, ext: str, name: str = "x") -> dict:
    p = tmp_path / f"{name}.{ext}"
    p.write_bytes(data)
    r = check_audio(str(p), ext, want_clip=False)
    assert r.grade == HEALTHY, r.reasons
    return r.meta


@pytest.fixture(scope="module")
def songs(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("songs")
    tag = (("artist", "Marta Reyes"), ("title", "Signal Box"))
    files = {
        "flac": (M.song(1, "a", "flac", tags=tag), "flac"),
        "wav": (M.song(1, "a", "wav"), "wav"),
        "alac": (M.song(1, "a", "alac", tags=tag), "m4a"),
        "mp3": (M.song(1, "a", "mp3", tags=tag), "mp3"),
        "mp3_retagged": (M.song(1, "a", "mp3", tags=(("artist", "M. Reyes"), ("album", "Night Trains"))), "mp3"),
        "mp3_320": (M.song(1, "a", "mp3_320"), "mp3"),
        "m4a": (M.song(1, "a", "m4a"), "m4a"),
        "fake_flac": (M.song(1, "a", "flac", via="mp3"), "flac"),
        "louder": (M.song(1, "a", "flac", gain_db=4.0), "flac"),
        "other": (M.song(1, "b", "mp3"), "mp3"),
    }
    return {k: measure(tmp, data, ext, k) | {"bytes": data} for k, (data, ext) in files.items()}


def test_lossless_copies_share_a_sample_checksum(songs):
    sums = {k: songs[k]["music"]["pcm_md5"] for k in ("flac", "wav", "alac")}
    assert len(set(sums.values())) == 1 and None not in sums.values(), sums
    assert songs["fake_flac"]["music"]["pcm_md5"] not in sums.values()
    assert songs["mp3"]["music"]["pcm_md5"] is None           # lossy files get the packet checksum instead


def test_retagged_copies_share_an_audio_checksum(songs):
    a, b = songs["mp3"], songs["mp3_retagged"]
    assert a["bytes"] != b["bytes"]
    assert a["music"]["audio_md5"] and a["music"]["audio_md5"] == b["music"]["audio_md5"]
    assert a["music"]["audio_md5"] != songs["mp3_320"]["music"]["audio_md5"]
    assert b["tags_all"]["album"] == "Night Trains"


def test_fingerprints_match_across_encodings_only(songs):
    ref = fpm.unpack(songs["flac"]["music"]["fp"])
    assert len(ref) == songs["flac"]["music"]["fp_items"] > 100
    for k in ("wav", "alac", "mp3", "mp3_320", "m4a", "fake_flac", "louder"):
        ber, shift, overlap = fpm.distance(ref, fpm.unpack(songs[k]["music"]["fp"]))
        assert ber < 0.05 and abs(shift) < 0.5 and overlap > 15, (k, ber, shift)
    ber, _, _ = fpm.distance(ref, fpm.unpack(songs["other"]["music"]["fp"]))
    assert ber > 0.3


def test_cutoff_reveals_lossy_sources(songs):
    cut = {k: songs[k]["music"]["cutoff_hz"] for k in songs}
    assert cut["flac"] is None and cut["wav"] is None and cut["alac"] is None
    assert 15000 <= cut["mp3"] <= 18000 and 15000 <= cut["fake_flac"] <= 18000
    assert cut["mp3_320"] >= 19000 and cut["m4a"] >= 18000


def test_level_ignores_the_encoding_but_not_a_remaster(songs):
    ref = songs["flac"]["music"]["level_db"]
    for k in ("wav", "alac", "mp3", "mp3_320", "m4a", "fake_flac"):
        assert abs(songs[k]["music"]["level_db"] - ref) < 1.0, k
    assert 3.0 < songs["louder"]["music"]["level_db"] - ref < 5.0


def test_fingerprint_packing_round_trips():
    import numpy as np
    a = np.random.default_rng(3).integers(0, 2 ** 32, 500, dtype=np.uint64).astype(np.uint32)
    assert (fpm.unpack(fpm.pack(a)) == a).all()
    assert len(fpm.unpack(None)) == 0
    b = np.concatenate([np.zeros(40, dtype=np.uint32), a])         # the same, starting 5 s later
    ber, shift, overlap = fpm.distance(a, b)
    assert ber == 0 and abs(shift + 40 / fpm.ITEMS_PER_SECOND) < 1e-9


@pytest.mark.parametrize("name,ext,size,kind", [
    ("Road trip.m3u", "m3u", 900, "playlist"), ("mix.M3U8", "m3u8", 900, "playlist"), ("x.wpl", "wpl", 10, "playlist"),
    ("x.pls", "pls", 10, "playlist"), ("Album.cue", "cue", 2000, "cue"), ("iTunes Library.itl", "itl", 10 << 20, "itunes_db"),
    ("iTunes Music Library.xml", "xml", 40 << 20, "itunes_xml"), ("iTunes Library.xml", "xml", 1000, "itunes_xml"),
    ("iTunes Library", "", 5000, "itunes_db"), ("iTunes 4 Music Library", "", 5000, "itunes_db"),
    ("playlists.xml", "xml", 2000, "winamp_list"),
    ("notes.xml", "xml", 2000, None), ("huge.m3u", "m3u", 40 << 20, None), ("empty.m3u", "m3u", 0, None),
    ("iTunes Music Library.xml", "xml", 300 << 20, None), ("Library", "", 100, None),
])
def test_which_files_are_kept(name, ext, size, kind):
    assert capture.kind_for(name, ext, size) == kind


def test_scanning_keeps_music_measurements_and_library_copies(worker, dataset):
    scan(worker, dataset, ("oldlaptop",))
    conn = worker.conn
    rows = db.fetch_all(conn, "SELECT a.*, m.album FROM audio_analysis a JOIN audio_meta m USING (content_id)")
    assert len(rows) == 4 and all(r["fp_items"] and r["fp"] and r["audio_md5"] and r["version"] for r in rows)
    assert all(json.loads(r["tags_json"])["album"] == "Night Trains" for r in rows)
    kept = {r["kind"]: r for r in db.fetch_all(conn, "SELECT * FROM captured")}
    assert set(kept) == {"itunes_db", "itunes_xml"}
    xml = capture.load(conn, kept["itunes_xml"]["content_id"])
    assert xml.startswith(b"<?xml") and kept["itunes_xml"]["size"] == len(xml)
    card = next(c for c in views.drives(conn) if c["label"] == "oldlaptop")
    assert not [a for a in card["attention"] if a["kind"] == "music"]


def test_a_drive_scanned_before_gets_a_music_only_read(worker, dataset, monkeypatch):
    ids = scan(worker, dataset, ("oldlaptop",))
    conn = worker.conn
    # As a catalog from before this update: music checked by version 1, nothing measured or kept.
    with db.tx(conn):
        conn.execute("UPDATE content SET checker_version=1 WHERE family='audio'")
        conn.execute("DELETE FROM audio_analysis")
        conn.execute("DELETE FROM captured")
    card = next(c for c in views.drives(conn) if c["label"] == "oldlaptop")
    note = [a for a in card["attention"] if a["kind"] == "music"]
    assert note and "4 songs" in note[0]["text"] and "Scan again" in note[0]["text"]
    assert any(a["kind"] == "music" for a in views.status(conn, worker.cfg)["alerts"])

    opened = collections.Counter()
    real_open = SourceReader.open

    def counting_open(self, path):
        opened[os.path.basename(os.fsdecode(path))] += 1
        return real_open(self, path)

    monkeypatch.setattr(SourceReader, "open", counting_open)
    queue_job(conn, "inventory", ids["oldlaptop"], then_kind="hash")
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads, timeout=300)
    assert opened and max(opened.values()) == 1
    names = set(opened)
    assert {"iTunes Library.itl", "iTunes Music Library.xml"} <= names
    assert all(n.endswith((".m4a", ".mp3", ".flac", ".wav", ".itl", ".xml")) for n in names), names
    assert conn.execute("SELECT count(*) FROM audio_analysis").fetchone()[0] == 4
    assert conn.execute("SELECT count(*) FROM captured").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM content WHERE family='audio' AND checker_version<?",
                        (CHECKER_VERSION,)).fetchone()[0] == 0
    card = next(c for c in views.drives(conn) if c["label"] == "oldlaptop")
    assert not [a for a in card["attention"] if a["kind"] == "music"]


def test_the_upgrade_re_checks_only_music(tmp_path, monkeypatch):
    real = db._migrations()
    monkeypatch.setattr(db, "_migrations", lambda: [m for m in real if m[0] <= 4])
    conn = db.connect(tmp_path / "c.db")
    db.migrate(conn)
    for i, fam in enumerate(["audio", "jpeg", "video", "pdf", "generic", None]):
        conn.execute("INSERT INTO content (blake3, size, family, checker_version) VALUES (?, 1, ?, ?)",
                     (bytes([i]) * 32, fam, 1 if fam else None))
    monkeypatch.setattr(db, "_migrations", lambda: real)
    assert db.migrate(conn) >= 5
    got = dict(conn.execute("SELECT coalesce(family, '-'), checker_version FROM content").fetchall())
    assert got == {"audio": 1, "jpeg": 2, "video": 2, "pdf": 2, "generic": 2, "-": None}
