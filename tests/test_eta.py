"""How long copying will take: learnt from the batches the copier writes and checks."""

import pytest

from archivist import db
from archivist.copy import eta
from archivist.util import now_iso


def _batch(conn, files, mb, per_file, per_mb, read_mbps):
    read = mb / read_mbps
    return eta.record(conn, files, int(mb * 1e6), files * per_file + mb * per_mb + read, read, int(mb * 1e6))


def test_the_pace_starts_from_a_guess_and_learns_from_each_batch(tmp_path):
    conn = db.open_catalog(tmp_path / "c.db")
    first = eta.pace(conn)
    assert (first.per_file, first.per_mb) == pytest.approx((eta.PRIOR_FILE_S, eta.PRIOR_MB_S))
    assert first.seconds(1000, 0) == pytest.approx(10)
    # A disk that takes 20 ms a file and a second per 50 MB, besides reading the old drive at
    # 100 MB/s: batches of small files and of big ones tell the two apart.
    for i in range(200):
        p = _batch(conn, *((400, 200) if i % 2 else (5, 2000)), 0.02, 1 / 50, 100)
    assert p.per_file == pytest.approx(0.02, rel=0.1) and p.per_mb == pytest.approx(1 / 50, rel=0.1)
    assert p.read_bps == pytest.approx(100e6, rel=0.01)
    assert eta.pace(conn) == p                                    # kept: the next job starts from it
    # 100,000 photos of 3 MB from a drive that reads at 30 MB/s.
    assert p.seconds(100_000, 300e9, 30e6) == pytest.approx(2000 + 6000 + 10000, rel=0.1)


def test_the_pace_follows_the_disk_as_it_is_now(tmp_path):
    conn = db.open_catalog(tmp_path / "c.db")
    for i in range(100):
        _batch(conn, *((400, 200) if i % 2 else (5, 2000)), 0.02, 1 / 50, 100)
    # The archive disk slows to half its speed (it's filling up, or getting warm): within an hour
    # of copying, that's what counts.
    for i in range(100):
        p = _batch(conn, *((400, 200) if i % 2 else (5, 2000)), 0.02, 1 / 25, 100)
    assert p.per_mb == pytest.approx(1 / 25, rel=0.1)


def test_each_drive_is_counted_at_its_own_read_speed(tmp_path):
    conn = db.open_catalog(tmp_path / "c.db")
    fast, slow, never = (conn.execute("INSERT INTO volume (label, role, created_at) VALUES (?, 'source', ?)",
                                      (name, now_iso())).lastrowid for name in ("USB 3", "USB 2", "never read"))
    for vid, mbps in ((fast, 150.0), (slow, 30.0)):
        conn.execute("INSERT INTO connection (volume_id, kname, dev_path, attached_at, measured_read_mbps) "
                     "VALUES (?, 'sdb', '/dev/sdb', ?, ?)", (vid, now_iso(), mbps))
    p = eta.pace(conn)
    secs = {vid: eta.drive_seconds(conn, p, vid, 1000, 30_000_000_000) for vid in (fast, slow, never)}
    assert secs[slow] - secs[fast] == pytest.approx(30e9 / 30e6 - 30e9 / 150e6, abs=2)
    # A drive never measured counts at the speed the others read while copying, or a usual one.
    assert secs[fast] < secs[never] < secs[slow]
