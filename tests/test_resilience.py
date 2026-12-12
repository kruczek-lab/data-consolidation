"""Unplugs, read errors, pauses, restarts and rescans."""

import errno
import json
import os
import threading
import time

import pytest

from archivist import db, settings
from archivist.devices.fake import FakeHardware
from archivist.jobs import context as jobctx
from archivist.jobs.queue import queue_job, request
from archivist.scan import hashing
from archivist import worker as worker_mod
from archivist.worker import Worker
from tests.conftest import Notes, jobs_idle, register_attached, run_until


@pytest.fixture(autouse=True)
def fast_recheck(monkeypatch):
    monkeypatch.setattr(jobctx, "RECHECK_DELAY", 0)


def only(hw: FakeHardware, *drives):
    for k, d in hw.devices.items():
        (hw.plug if d["drive"] in drives else hw.unplug)(k)


def from_ui(worker, jid, action):
    """Send a request the way the web UI does: another process, its own connection."""
    def go():
        c = db.connect(worker.cfg.db_path)
        request(c, jid, action)
        c.close()
    threading.Thread(target=go, daemon=True).start()


def job(conn, jid):
    return db.fetch_one(conn, "SELECT * FROM job WHERE id=?", (jid,))


def test_unplug_mid_scan_pauses_and_resumes(worker, dataset, monkeypatch):
    hw = FakeHardware(dataset.root)
    only(hw, "wd2014")
    vid = register_attached(worker)["wd2014"]
    conn = worker.conn
    queue_job(conn, "inventory", vid)
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads)
    jid = queue_job(conn, "hash", vid)

    real = hashing.full_read
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 20:
            hw.unplug(hw.by_drive("wd2014"))   # yank the cable mid-scan
        return real(*a, **kw)

    monkeypatch.setattr(hashing, "full_read", flaky)
    run_until(worker, lambda: job(conn, jid)["state"] == "waiting_for_drive")
    assert job(conn, jid)["pause_reason"] == "drive_disconnected"
    # One clean event, not an error per remaining file.
    assert conn.execute("SELECT count(*) FROM io_error").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND hash_state='error'", (vid,)).fetchone()[0] == 0
    events = conn.execute("SELECT count(*) FROM event WHERE code IN ('job_waiting', 'drive_disconnected')").fetchone()[0]
    assert 1 <= events <= 3
    assert any(n[0] == "drive_disconnected" for n in worker.notify)

    done_before = conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND hash_state='full'", (vid,)).fetchone()[0]
    assert 0 < done_before
    hw.plug(hw.by_drive("wd2014"))
    run_until(worker, lambda: job(conn, jid)["state"] == "done")
    left = conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND hash_state NOT IN ('full', 'skipped')",
                        (vid,)).fetchone()[0]
    assert left == 0
    # It was recognised as the same drive without asking.
    assert db.fetch_one(conn, "SELECT match_state, volume_id FROM attached_device")["volume_id"] == vid


def test_a_few_bad_files_are_logged_and_skipped(worker, dataset, monkeypatch):
    hw = FakeHardware(dataset.root)
    only(hw, "wd2014")
    vid = register_attached(worker)["wd2014"]
    conn = worker.conn
    real = hashing.full_read
    bad = {b"IMG_0405.JPG", b"IMG_0406.JPG"}

    def failing(reader, path, size, meter, **kw):
        if os.path.basename(path) in bad:
            raise OSError(errno.EIO, "Input/output error")
        return real(reader, path, size, meter, **kw)

    monkeypatch.setattr(hashing, "full_read", failing)
    queue_job(conn, "inventory", vid, then_kind="hash")
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads and
              conn.execute("SELECT count(*) FROM job WHERE kind='hash' AND state='done'").fetchone()[0] == 1)
    errs = db.fetch_all(conn, "SELECT name, read_error FROM file WHERE hash_state='error'")
    assert {e["name"] for e in errs} == {"IMG_0405.JPG", "IMG_0406.JPG"}
    assert conn.execute("SELECT count(*) FROM io_error").fetchone()[0] == 2
    # One deduplicated event for the error burst.
    assert conn.execute("SELECT count(*) FROM event WHERE code='read_error'").fetchone()[0] == 1


def test_many_errors_pause_the_job(worker, dataset, monkeypatch):
    hw = FakeHardware(dataset.root)
    only(hw, "wd2014")
    vid = register_attached(worker)["wd2014"]
    conn = worker.conn
    queue_job(conn, "inventory", vid)
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads)

    def dying(reader, path, size, meter, **kw):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(hashing, "full_read", dying)
    jid = queue_job(conn, "hash", vid)
    run_until(worker, lambda: job(conn, jid)["state"] == "paused")
    j = job(conn, jid)
    assert j["pause_reason"] == "io_errors"
    assert conn.execute("SELECT count(*) FROM io_error").fetchone()[0] == settings.get(conn, "io_error_pause_threshold")
    assert any(n[0] == "drive_errors" for n in worker.notify)


def test_pause_resume_and_cancel(worker, dataset, monkeypatch):
    hw = FakeHardware(dataset.root)
    only(hw, "wd2014")
    vid = register_attached(worker)["wd2014"]
    conn = worker.conn
    queue_job(conn, "inventory", vid)
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads)
    real = hashing.full_read
    calls = {"n": 0}
    jid = queue_job(conn, "hash", vid)

    def pausing(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 10:
            from_ui(worker, jid, "pause")
        if calls["n"] >= 10:
            time.sleep(0.1)          # the job checks for a pause twice a second
        return real(*a, **kw)

    monkeypatch.setattr(hashing, "full_read", pausing)
    run_until(worker, lambda: job(conn, jid)["state"] == "paused")
    assert job(conn, jid)["pause_reason"] == "user"
    partial = conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND hash_state='full'", (vid,)).fetchone()[0]
    assert 0 < partial
    request(conn, jid, "resume")
    run_until(worker, lambda: job(conn, jid)["state"] == "done")
    # Cancel a queued job.
    j2 = queue_job(conn, "inventory", vid)
    request(conn, j2, "cancel")
    assert job(conn, j2)["state"] == "cancelled"


def test_restart_recovers_running_jobs(cfg, dataset, monkeypatch):
    hw = FakeHardware(dataset.root)
    only(hw, "wd2014")
    w1 = Worker(cfg, poll=0.05, notifier=Notes())
    vid = register_attached(w1)["wd2014"]
    jid = queue_job(w1.conn, "inventory", vid)
    # Simulate a power cut halfway: the job row says running, the process is gone.
    w1.conn.execute("UPDATE job SET state='running' WHERE id=?", (jid,))
    w1.conn.close()
    w2 = Worker(cfg, poll=0.05, notifier=Notes())
    assert w2.recover() == 1
    run_until(w2, lambda: job(w2.conn, jid)["state"] == "done")
    assert w2.conn.execute("SELECT count(*) FROM event WHERE code='job_recovered'").fetchone()[0] == 1


def test_inventory_resumes_after_interruption(worker, dataset, monkeypatch):
    from archivist.scan import inventory
    hw = FakeHardware(dataset.root)
    only(hw, "wd2014")
    vid = register_attached(worker)["wd2014"]
    conn = worker.conn
    real = inventory._list_dir
    calls = {"n": 0}
    jid = queue_job(conn, "inventory", vid)

    def stop_midway(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 4:
            from_ui(worker, jid, "pause")
        if calls["n"] >= 4:
            time.sleep(0.15)         # folders are committed in ~1 s batches, then the pause is honoured
        return real(*a, **kw)

    monkeypatch.setattr(inventory, "_list_dir", stop_midway)
    run_until(worker, lambda: job(conn, jid)["state"] == "paused")
    pending = conn.execute("SELECT count(*) FROM dir WHERE volume_id=? AND scan_state='pending'", (vid,)).fetchone()[0]
    assert pending > 0
    request(conn, jid, "resume")
    run_until(worker, lambda: job(conn, jid)["state"] == "done")
    expected = len([e for e in dataset.entries_for("wd2014") if e.type == "file" and e.expect != "absent"])
    assert conn.execute("SELECT count(*) FROM file WHERE volume_id=?", (vid,)).fetchone()[0] == expected
    # No duplicate rows from the resume.
    dup = conn.execute("SELECT count(*) FROM (SELECT dir_id, name_raw FROM file GROUP BY 1, 2 HAVING count(*) > 1)").fetchone()[0]
    assert dup == 0


def test_rescan_keeps_hashes_and_tracks_changes(worker, dataset):
    hw = FakeHardware(dataset.root)
    only(hw, "wd2014")
    vid = register_attached(worker)["wd2014"]
    conn = worker.conn
    queue_job(conn, "inventory", vid, then_kind="hash")
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads and
              conn.execute("SELECT count(*) FROM job WHERE kind='hash' AND state='done'").fetchone()[0] == 1)
    full = conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND hash_state='full'", (vid,)).fetchone()[0]
    drive = dataset.drive_path("wd2014")
    (drive / "Documents/Finance/Budget 2008.xls").unlink()
    (drive / "Documents/new note.txt").write_text("hello")
    queue_job(conn, "inventory", vid, then_kind="hash")
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads and
              conn.execute("SELECT count(*) FROM job WHERE kind='hash' AND state='done'").fetchone()[0] == 2)
    names = {r[0] for r in conn.execute("SELECT name FROM file WHERE volume_id=?", (vid,))}
    assert "Budget 2008.xls" not in names and "new note.txt" in names
    last = db.fetch_one(conn, "SELECT progress FROM job WHERE kind='hash' ORDER BY id DESC LIMIT 1")
    assert json.loads(last["progress"])["files_total"] == 1          # only the new file was read
    assert conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND hash_state='full'", (vid,)).fetchone()[0] == full


def test_same_serial_cards_ask_and_replug_is_recognised(worker, dataset):
    hw = FakeHardware(dataset.root)
    only(hw, "lexar")
    ids = register_attached(worker)
    conn = worker.conn
    assert "lexar" in ids
    only(hw)
    worker.tick()
    only(hw, "lexar")
    worker.tick()
    row = db.fetch_one(conn, "SELECT * FROM attached_device")
    assert row["match_state"] == "matched" and row["volume_id"] == ids["lexar"]
    only(hw, "lexar2")
    worker.tick()
    row = db.fetch_one(conn, "SELECT * FROM attached_device")
    assert row["match_state"] == "ambiguous"
    cands = json.loads(row["match_candidates"])
    assert cands[0]["volume_id"] == ids["lexar"]


def test_smart_mode_confirms_matches_on_reconnect(worker, dataset):
    hw = FakeHardware(dataset.root)
    conn = worker.conn
    settings.put(conn, "hash_mode", "smart")
    only(hw, "seagate2012")
    sea = register_attached(worker)["seagate2012"]
    queue_job(conn, "inventory", sea, then_kind="hash")
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads and
              conn.execute("SELECT count(*) FROM job WHERE kind='hash' AND state='done'").fetchone()[0] == 1)
    iso = db.fetch_one(conn, "SELECT * FROM file WHERE name='Win7_SP1.iso' AND volume_id=?", (sea,))
    assert iso["hash_state"] == "partial"                     # large, not media, no twin yet
    only(hw, "oldlaptop")
    lap = register_attached(worker)["oldlaptop"]
    queue_job(conn, "inventory", lap, then_kind="hash")
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads and
              conn.execute("SELECT count(*) FROM job WHERE kind='hash' AND state='done'").fetchone()[0] == 2)
    lap_iso = db.fetch_one(conn, "SELECT * FROM file WHERE name='Win7_SP1.iso' AND volume_id=?", (lap,))
    assert lap_iso["hash_state"] == "full"                    # possible twin: confirmed by a full read here
    iso = db.fetch_one(conn, "SELECT * FROM file WHERE id=?", (iso["id"],))
    assert iso["hash_state"] == "pending_reconnect" and iso["content_id"] is None
    assert db.fetch_one(conn, "SELECT pending_bytes FROM volume WHERE id=?", (sea,))["pending_bytes"] == iso["size"]
    only(hw, "seagate2012")                                   # plug the backup drive back in
    run_until(worker, lambda: db.fetch_one(conn, "SELECT hash_state FROM file WHERE id=?", (iso["id"],))["hash_state"] == "full")
    iso = db.fetch_one(conn, "SELECT * FROM file WHERE id=?", (iso["id"],))
    assert iso["content_id"] == lap_iso["content_id"]


def test_a_job_the_worker_keeps_dying_in_is_paused_not_restarted(cfg, dataset, monkeypatch):
    """Killed again and again mid-job (out of memory, say): after a few restarts within two
    hours, the job is paused with an explanation instead of being started yet again."""
    hw = FakeHardware(dataset.root)
    only(hw, "wd2014")
    w = Worker(cfg, poll=0.05, notifier=Notes())
    vid = register_attached(w)["wd2014"]
    jid = queue_job(w.conn, "inventory", vid)
    for n in range(1, worker_mod.CRASH_LIMIT):
        w.conn.execute("UPDATE job SET state='running' WHERE id=?", (jid,))
        assert w.recover() == 1
        assert job(w.conn, jid)["state"] == "queued", n
    w.conn.execute("UPDATE job SET state='running' WHERE id=?", (jid,))
    w.recover()
    j = job(w.conn, jid)
    assert (j["state"], j["pause_reason"]) == ("paused", "crashed")
    msg = w.conn.execute("SELECT message FROM event WHERE code='job_crash_loop'").fetchone()[0]
    assert "wd2014" in msg and "memory" in msg
    run_until(w, lambda: True)
    assert job(w.conn, jid)["state"] == "paused"
    # Resume is yours to press; restarts long ago don't count against it.
    w.conn.execute("UPDATE event SET first_ts='2000-01-01T00:00:00+00:00' WHERE code='job_recovered'")
    from_ui(w, jid, "resume")
    run_until(w, lambda: job(w.conn, jid)["state"] == "done")


def test_a_resumed_deep_scan_counts_what_it_had_done(worker, dataset, monkeypatch):
    """Paused or restarted, the deep scan skips files it has hashed, and its progress carries
    on from where it was rather than starting again from zero."""
    hw = FakeHardware(dataset.root)
    only(hw, "wd2014")
    vid = register_attached(worker)["wd2014"]
    conn = worker.conn
    inv = queue_job(conn, "inventory", vid)
    run_until(worker, lambda: job(conn, inv)["state"] == "done")
    eligible = conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND (flags & ?)=0",
                            (vid, int(hashing.NOT_HASHED))).fetchone()[0]
    jid = queue_job(conn, "hash", vid)
    real = hashing.full_read
    reads = {"n": 0}

    def pause_midway(*a, **kw):
        reads["n"] += 1
        if reads["n"] == 5:
            from_ui(worker, jid, "pause")
            time.sleep(1.5)          # hashes are saved every second or so, then the pause is honoured
        return real(*a, **kw)

    monkeypatch.setattr(hashing, "full_read", pause_midway)
    run_until(worker, lambda: job(conn, jid)["state"] == "paused")
    hashed = conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND hash_state='full'", (vid,)).fetchone()[0]
    assert 0 < hashed < eligible
    monkeypatch.setattr(hashing, "full_read", real)
    conn.execute("UPDATE job SET progress='{}' WHERE id=?", (jid,))     # only what the resumed scan reports
    request(conn, jid, "resume")
    run_until(worker, lambda: json.loads(job(conn, jid)["progress"]).get("files_total") is not None, timeout=10)
    first = json.loads(job(conn, jid)["progress"])
    assert first["files_total"] == eligible and first["files_done"] >= hashed
    run_until(worker, lambda: job(conn, jid)["state"] == "done")
    end = json.loads(job(conn, jid)["progress"])
    assert end["files_done"] == end["files_total"] == eligible
