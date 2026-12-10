"""Phase 2: integrity checks, on the simulated drives' damaged set and traps.

The generator knows what every file should be graded (``Entry.health``); a scan has to
agree on every one: no damaged file missed, and no healthy file flagged.
"""

import collections
import io
import json
import os
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool

import numpy as np
import pytest

from archivist import db, settings
from archivist.devices.fake import FakeHardware
from archivist.integrity import jpeg as J
from archivist.integrity.cache import PreviewCache
from archivist.integrity.generic import check_basic, family_for
from archivist.integrity.grades import CHECKER_VERSION, CORRUPT, HEALTHY, SUSPECT, UNCHECKED, Result
from archivist.integrity.images import check_image
from archivist.integrity.runner import CheckRunner, Item
from archivist.jobs.queue import queue_job
from archivist.safety.io import SourceReader
from archivist.testdata import media
from tests.conftest import jobs_idle, register_attached, run_until
from tests.test_scan_e2e import catalog_index

pytestmark = pytest.mark.skipif(not media.available(), reason="needs ffmpeg and piexif")

DRIVES = ("ext4usb", "wd2014", "oldlaptop")


def scan(worker, dataset, drives=DRIVES):
    hw = FakeHardware(dataset.root)
    for d in dataset.devices:
        if d.drive in drives:
            hw.plug(d.kname)
        else:
            hw.unplug(d.kname)
    ids = register_attached(worker)
    for vid in ids.values():
        queue_job(worker.conn, "inventory", vid, then_kind="hash")
    run_until(worker, lambda: jobs_idle(worker.conn) and not worker.threads, timeout=300)
    states = db.fetch_all(worker.conn, "SELECT kind, state, summary, error FROM job")
    assert all(s["state"] == "done" for s in states), states
    return ids


def health_index(conn):
    idx = catalog_index(conn)
    rows = {r["id"]: r for r in db.fetch_all(conn, "SELECT f.id, c.health, c.health_reasons, c.family, c.check_level, "
                                                   "c.has_thumb, c.checker_version FROM file f "
                                                   "LEFT JOIN content c ON c.id=f.content_id")}
    return {k: rows[v["id"]] for k, v in idx.items()}


def test_every_file_gets_the_expected_grade(worker, dataset):
    scan(worker, dataset)
    got = health_index(worker.conn)
    wrong, tally = [], collections.Counter()
    for e in dataset.entries:
        if e.type != "file" or not e.health or e.drive not in DRIVES or e.expect not in ("catalog", "hardlink_dup"):
            continue
        row = got[(e.drive, e.path)]
        tally[(e.health, row["health"])] += 1
        if row["health"] != e.health:
            wrong.append(f"{e.drive}:{e.path}: expected {e.health}, got {row['health']} {row['health_reasons']}")
    assert not wrong, "\n".join(wrong)
    # The damaged set is all there, and found.
    assert tally[("corrupt", "corrupt")] >= 13
    assert tally[("suspect", "suspect")] >= 3
    assert tally[("healthy", "healthy")] >= 100


def test_reasons_are_plain_and_specific(worker, dataset):
    scan(worker, dataset, ("ext4usb",))
    got = health_index(worker.conn)
    row = got[("ext4usb", "recovered/Christmas 2009/IMG_0405.JPG")]
    reasons = json.loads(row["health_reasons"])
    assert reasons[0]["code"] == "TRUNCATED" and "%" in reasons[0]["text"]
    assert row["family"] == "jpeg" and row["check_level"] == "decoded" and row["checker_version"] == CHECKER_VERSION
    trap = got[("ext4usb", "recovered/traps/stray bytes.jpg")]
    assert trap["health"] == HEALTHY
    assert "EXTRA_BYTES" in {r["code"] for r in json.loads(trap["health_reasons"])}
    song = got[("ext4usb", "recovered/damaged/cut off song.m4a")]
    assert json.loads(song["health_reasons"])[0]["code"] == "NO_INDEX"


def test_each_file_is_read_once_and_each_content_checked_once(worker, dataset, monkeypatch):
    hw = FakeHardware(dataset.root)
    for d in dataset.devices:
        (hw.plug if d.drive in ("wd2014", "ext4usb") else hw.unplug)(d.kname)
    ids = register_attached(worker)
    for vid in ids.values():
        queue_job(worker.conn, "inventory", vid)
    run_until(worker, lambda: jobs_idle(worker.conn) and not worker.threads)

    opens = collections.Counter()
    real_open = SourceReader.open

    def counting_open(self, path):
        opens[os.fsencode(path)] += 1
        return real_open(self, path)

    submitted = collections.Counter()
    real_submit = CheckRunner.submit

    def counting_submit(self, item):
        submitted[item.digest] += 1
        return real_submit(self, item)

    monkeypatch.setattr(SourceReader, "open", counting_open)
    monkeypatch.setattr(CheckRunner, "submit", counting_submit)
    for vid in ids.values():
        queue_job(worker.conn, "hash", vid)
    run_until(worker, lambda: jobs_idle(worker.conn) and not worker.threads, timeout=300)
    assert opens and max(opens.values()) == 1, [p for p, n in opens.items() if n > 1][:5]
    assert submitted and max(submitted.values()) == 1
    conn = worker.conn
    # Every content was checked, by the current checker.
    left = conn.execute("SELECT count(*) FROM content c WHERE checked_at IS NULL OR checker_version<>?",
                        (CHECKER_VERSION,)).fetchone()[0]
    assert left == 0
    # Staging is cleaned up.
    from archivist.integrity.runner import staging_roots
    for root in staging_roots(worker.cfg):
        if root is not None and root.exists():
            assert not [p for p in root.rglob("*") if p.is_file()]


def test_previews_are_cached_by_content(worker, dataset):
    scan(worker, dataset, ("wd2014",))
    conn = worker.conn
    cache = PreviewCache(worker.cfg)
    rows = db.fetch_all(conn, "SELECT blake3, family, has_thumb, has_preview FROM content WHERE family='jpeg'")
    assert rows and all(r["has_thumb"] and r["has_preview"] for r in rows)
    from PIL import Image
    for r in rows[:5]:
        th = Image.open(cache.path(r["blake3"].hex(), "thumb"))
        assert max(th.size) == 256
    video = db.fetch_one(conn, "SELECT c.*, v.duration_s, v.width FROM content c JOIN video_meta v ON v.content_id=c.id")
    assert video["has_thumb"] and abs(video["duration_s"] - 8) < 0.5 and video["width"] == 320
    meta = db.fetch_one(conn, "SELECT * FROM image_meta WHERE model='Canon PowerShot A520' AND taken_at LIKE '2009-12-25%'")
    assert meta["model"] == "Canon PowerShot A520" and meta["taken_at"].startswith("2009-12-25")


def test_music_metadata_is_read(worker, dataset):
    scan(worker, dataset, ("oldlaptop",))
    rows = db.fetch_all(worker.conn, "SELECT a.*, c.health, c.has_clip FROM audio_meta a JOIN content c ON c.id=a.content_id")
    assert len(rows) == 4
    assert {r["album"] for r in rows} == {"Night Trains"} and {r["artist"] for r in rows} == {"Marta Reyes"}
    assert all(r["health"] == HEALTHY and r["has_clip"] and r["codec"] == "aac" for r in rows)


def test_phase1_catalog_is_checked_on_the_next_scan(worker, dataset, monkeypatch):
    conn = worker.conn
    settings.put(conn, "health_checks", False)
    ids = scan(worker, dataset, ("ext4usb",))
    assert conn.execute("SELECT count(*) FROM content WHERE checked_at IS NOT NULL").fetchone()[0] == 0
    settings.put(conn, "health_checks", True)
    queue_job(conn, "hash", ids["ext4usb"])
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads, timeout=300)
    assert conn.execute("SELECT count(*) FROM content WHERE checked_at IS NULL").fetchone()[0] == 0
    got = health_index(conn)
    assert got[("ext4usb", "recovered/Christmas 2009/IMG_0407.JPG")]["health"] == CORRUPT
    assert got[("ext4usb", "recovered/damaged/cut off.pdf")]["health"] == SUSPECT


def test_a_file_that_reads_differently_is_reported(worker, dataset):
    conn = worker.conn
    settings.put(conn, "health_checks", False)
    ids = scan(worker, dataset, ("ext4usb",))
    settings.put(conn, "health_checks", True)
    # Simulate a flaky drive: the bytes on disk no longer match the recorded hash.
    victim = dataset.drive_path("ext4usb") / "recovered/traps/progressive.jpg"
    data = bytearray(victim.read_bytes())
    data[len(data) // 2] ^= 0x01
    victim.write_bytes(bytes(data))
    queue_job(conn, "hash", ids["ext4usb"])
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads, timeout=300)
    ev = conn.execute("SELECT message FROM event WHERE code='read_mismatch'").fetchall()
    assert ev and "progressive.jpg" in ev[0][0]
    assert health_index(conn)[("ext4usb", "recovered/traps/progressive.jpg")]["health"] == UNCHECKED


def test_a_crashed_decoder_is_retried_alone(cfg):
    runner = CheckRunner(cfg, 999, {"previews": False})
    good = media.photo(1, "crash-test")
    item = Item(b"\x01" * 32, "jpeg", "jpg", len(good), data=bytearray(good))
    fut = Future()
    fut.set_exception(BrokenProcessPool("a worker died"))
    assert runner.claim(item.digest)
    runner.pending[fut] = item
    [(digest, result, _)] = runner.collect()
    assert digest == item.digest and result.grade == HEALTHY
    runner.close()


# ── the checkers on their own ──────────────────────────────────────────────────
def test_jpeg_structure_and_blank_runs():
    photo = media.photo(1, "unit")
    st = J.structure(photo)
    assert st["eoi"] and not st["progressive"] and st["scans"] and not st["zero_code_is_empty"]
    assert J.blank_stretch(photo, st) is None
    z = media.zeroed(photo, 0.5)
    assert 0.2 < J.blank_stretch(z, J.structure(z)) < 0.8
    dark = media.flat_dark_optimised(1, "unit")
    assert J.structure(dark)["zero_code_is_empty"]
    assert J.blank_stretch(dark, J.structure(dark)) is None
    st = J.structure(media.with_trailer(photo, b"MPF" * 100))
    assert st["eoi"] and st["trailing"] == 300
    assert not J.structure(photo[:-1000])["eoi"]


def test_extraneous_bytes_only_benign_when_few():
    assert J.is_benign_warning("Corrupt JPEG data: 2 extraneous bytes before marker 0xd9")
    assert not J.is_benign_warning("Corrupt JPEG data: 364 extraneous bytes before marker 0xd9")
    assert not J.is_benign_warning("Corrupt JPEG data: premature end of data segment")


def test_thumbnail_comparison():
    pix = media.scene(1, "cmp")
    thumb = media.thumbnail(pix)
    assert J.compare_thumb(pix, thumb) is None
    broken = pix.copy()
    broken[300:] = 128
    start, end = J.compare_thumb(broken, thumb)
    assert 0.55 < start < 0.7 and end > 0.95
    # A thumbnail of a different picture can't be compared at all.
    assert J.compare_thumb(pix, media.thumbnail(media.scene(1, "other"))) is None


def test_grades_and_basic_checks():
    r = Result("raw").add("UNSUPPORTED", "x", UNCHECKED)
    assert r.grade == UNCHECKED
    r.add("TRUNCATED", "y", CORRUPT)
    assert r.grade == CORRUPT and r.summary == "y"
    assert check_basic("generic", 0, b"", b"", True).grade == UNCHECKED
    assert check_basic("jpeg", 10, bytes(10), bytes(10), True).grade == CORRUPT
    assert check_basic("generic", 10, bytes(10), bytes(10), True).grade == SUSPECT
    assert check_basic("zip", 100, b"PK\x03\x04" + bytes(96), bytes(100), False).grade == CORRUPT
    assert check_basic("pdf", 100, b"%PDF-1.4", b"x\n%%EOF\n", False).grade == HEALTHY
    assert family_for("photo", "jpg") == "jpeg" and family_for("photo", "heic") == "image"
    assert family_for("audio", "mid") == "generic" and family_for("document", "docx") == "zip"


def test_image_metadata_and_previews():
    r = check_image(media.photo(1, "lake:DSCN0870.JPG"), "jpg", "jpeg")
    assert r.grade == HEALTHY
    assert r.meta["make"] == "NIKON" and r.meta["taken_at"].startswith("2011-08-14") and r.meta["width"] == 640
    assert 80 <= r.meta["jpeg_quality"] <= 90
    from PIL import Image
    assert Image.open(io.BytesIO(r.thumb)).size == (256, 192)
    assert Image.open(io.BytesIO(r.preview)).size == (640, 480)


def test_preview_cache_cap_keeps_damaged_files(cfg):
    from archivist.db import open_catalog
    conn = open_catalog(cfg.db_path)
    cache = PreviewCache(cfg)
    blob = bytes(np.random.default_rng(0).integers(0, 255, 50_000, dtype=np.uint8))
    for i, health in enumerate(["healthy"] * 8 + ["corrupt"] * 2):
        digest = bytes([i]) * 32
        conn.execute("INSERT INTO content (blake3, size, health, has_preview) VALUES (?, 1, ?, 1)", (digest, health))
        cache.put(digest.hex(), "preview", blob)
        os.utime(cache.path(digest.hex(), "preview"), (1000 + i, 1000 + i))
    removed = cache.enforce_cap(conn, 300_000)
    assert removed >= 4
    kept = {r[0][0] for r in conn.execute("SELECT blake3 FROM content WHERE has_preview=1")}
    assert {8, 9} <= kept and 0 not in kept
