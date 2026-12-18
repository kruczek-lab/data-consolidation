"""Phase 6 copying: the approved plan copied onto the destination, every copy checked.

One simulated set of drives is scanned once for the module; each test starts copying
from an empty destination (``fresh``) and checks the archive against the catalog and
the generator's ground truth. Fault tests break things on purpose: a source file that
rotted, an unplugged destination, a full one, a copy that reads back wrong.
"""

from __future__ import annotations

import csv
import errno
import gzip
import json
import os
import shutil
from pathlib import Path

import pytest
from blake3 import blake3

from archivist import db, settings
from archivist.config import Config
from archivist.copy import control, cover, engine
from archivist.jobs import context as job_context
from archivist.jobs.queue import queue_job
from archivist.plan import build
from archivist.plan.names import with_number
from archivist.safety import io as safe_io
from archivist.safety.io import PARTIAL_PREFIX
from archivist.util import CHUNK
from archivist.testdata import generator
from archivist.web import plan as plan_views
from tests.conftest import copy_dataset, jobs_idle, register_attached, run_until
from tests.test_scan_e2e import plug_all


def _b3(path: Path) -> bytes:
    h = blake3()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.digest()


@pytest.fixture(scope="module")
def setup(dataset_template, tmp_path_factory):
    """Scanned, decided, a destination registered and a plan approved."""
    from archivist.worker import Worker
    tmp = tmp_path_factory.mktemp("copy")
    ds = copy_dataset(dataset_template, tmp / "ds")
    cfg = Config(data_dir=tmp / "data", etc_dir=tmp / "etc", source_root=ds.drives_dir,
                 dest_root=ds.root / "destination", fake_devices=ds.root, helper_socket=tmp / "helper.sock")
    cfg.ensure_dirs()
    plug_all(ds)
    w = Worker(cfg, poll=0.05, notifier=lambda *a: None)
    w.recover()
    try:
        settings.put(w.conn, "hash_mode", "full")
        for vid in register_attached(w).values():
            queue_job(w.conn, "inventory", vid, then_kind="hash")
        run_until(w, lambda: jobs_idle(w.conn) and not w.threads and build.ready(w.conn) is None, timeout=300)
        # A new, empty disk becomes the destination (as the Drives page does it).
        hw = w.probe.hw
        kname = hw.add_blank_disk()
        w.tick()
        row = db.fetch_one(w.conn, "SELECT * FROM attached_device WHERE kname=?", (kname,))
        assert row and row["match_state"] == "new", row
        info = json.loads(row["info"])
        info["requested_label"] = "Archive"
        w.conn.execute("UPDATE attached_device SET match_state='dest_requested', info=? WHERE kname=?",
                       (json.dumps(info), kname))
        w.tick()
        row = db.fetch_one(w.conn, "SELECT * FROM attached_device WHERE kname=?", (kname,))
        assert row["match_state"] == "destination", row
        queue_job(w.conn, "plan")
        run_until(w, lambda: jobs_idle(w.conn) and not w.threads, timeout=60)
        pid = w.conn.execute("SELECT id FROM plan WHERE state='ready'").fetchone()[0]
        plan_views.approve(w.conn, pid)
        before = generator.checksum_tree(ds.drives_dir)
        yield w, ds, hw, kname, before
    finally:
        w.stopping.set()
        for t in list(w.threads.values()):
            t.join(10)


def _dest(hw, no: int = 1) -> Path:
    return hw.dest_dir if no == 1 else hw.dest_dir.with_name(f"{hw.dest_dir.name}-{no}")


def _reset(w, hw) -> None:
    """An empty destination and nothing copied, for the next test."""
    for j in control.active_jobs(w.conn):
        if j["state"] == "running":
            w.conn.execute("UPDATE job SET requested='cancel' WHERE id=?", (j["id"],))
        else:
            w.conn.execute("UPDATE job SET state='cancelled' WHERE id=?", (j["id"],))
    run_until(w, lambda: not w.threads, timeout=30)
    for j in control.active_jobs(w.conn):
        w.conn.execute("UPDATE job SET state='cancelled' WHERE id=?", (j["id"],))
    d = _dest(hw)
    if d.exists():
        shutil.rmtree(d)
    d.mkdir()
    w.conn.execute("DELETE FROM archive_file")
    w.conn.execute("UPDATE plan_item SET copy_state=NULL, tried=NULL, copied_path=NULL, copied_from=NULL, attempts=0, "
                   "error=NULL, source_volume_id=NULL, pinned=0, tags=NULL")
    w.conn.execute("DELETE FROM meta WHERE key IN ('copy_plan_id', 'copy_started_at')")
    settings.put(w.conn, "dry_run", True)
    settings.put(w.conn, "dest_margin_gb", 10)


def _plug(w, hw, knames) -> None:
    """Plug drives in, and say which is which where they're identical clones (the Drives
    page asks you that for drives it can't tell apart)."""
    vols = {r[0]: r[1] for r in w.conn.execute("SELECT label, id FROM volume WHERE role='source'")}
    for k in knames:
        hw.plug(k)
    w.tick()
    for row in db.fetch_all(w.conn, "SELECT kname FROM attached_device WHERE match_state='ambiguous'"):
        w.conn.execute("UPDATE attached_device SET match_state='link_requested', volume_id=? WHERE kname=?",
                       (vols[hw.devices[row["kname"]]["drive"]], row["kname"]))
    w.tick()


@pytest.fixture
def fresh(setup):
    w, ds, hw, kname, before = setup
    _reset(w, hw)
    _plug(w, hw, [d.kname for d in ds.devices])
    assert len(cover.connected(w.conn)) == len(ds.devices)
    yield setup
    # Whatever a test did, the source drives are exactly as they were.
    _plug(w, hw, [d.kname for d in ds.devices])
    assert generator.checksum_tree(ds.drives_dir) == before


def _copy_all(w, timeout=180):
    control.start(w.conn)
    _wait_idle(w, timeout)


def _wait_idle(w, timeout=180):
    try:
        run_until(w, lambda: not control.active_jobs(w.conn) and not w.threads, timeout=timeout)
    except AssertionError:
        jobs = db.fetch_all(w.conn, "SELECT id, kind, volume_id, state, pause_reason, error, progress FROM job "
                                    "WHERE kind IN ('copy','finish') ORDER BY id")
        devices = db.fetch_all(w.conn, "SELECT kname, match_state, volume_id, mount_path, mount_error FROM attached_device")
        raise AssertionError(f"copying didn't finish: {jobs} devices: {devices}") from None


def _plan_id(conn):
    return conn.execute("SELECT id FROM plan WHERE state='approved'").fetchone()[0]


def _check_archive(w, hw):
    """Every item copied and checked, byte for byte, dated, and nothing half-written left."""
    conn = w.conn
    pid = _plan_id(conn)
    items = db.fetch_all(conn, "SELECT p.*, c.blake3 FROM plan_item p LEFT JOIN content c ON c.id=p.content_id "
                               "WHERE p.plan_id=?", (pid,))
    assert items
    tagged = {r[0] for r in conn.execute("SELECT dest_path FROM archive_file WHERE tags IS NOT NULL AND state='ok'")}
    for it in items:
        assert it["copy_state"] in ("done", "quarantined") or it["pinned"], (it["dest_path"], it["copy_state"], it["error"])
        where = _dest(hw, it["disk_no"] or 1) / (it["copied_path"] or it["dest_path"])
        assert where.is_file(), where
        if it["copy_state"] == "done" and it["blake3"] is not None and (it["copied_path"] or it["dest_path"]) not in tagged:
            assert _b3(where) == it["blake3"], where
            assert where.stat().st_size == it["size"]
            if it["mtime_ns"]:
                assert where.stat().st_mtime_ns == it["mtime_ns"], where
    ledger = db.fetch_all(conn, "SELECT a.*, coalesce(v.set_no, 1) AS disk FROM archive_file a JOIN volume v "
                                "ON v.id=a.volume_id WHERE a.state='ok'")
    for r in ledger:
        assert _b3(_dest(hw, r["disk"]) / r["dest_path"]) == r["blake3"], r["dest_path"]
    for no in {r["disk"] for r in ledger} | {1}:
        partials = [p for p in _dest(hw, no).rglob("*") if p.name.startswith(PARTIAL_PREFIX)]
        assert not partials, partials
    return items, ledger


# ── the whole run ──────────────────────────────────────────────────────────────
def test_copies_everything_and_checks_every_copy(fresh):
    w, ds, hw, kname, before = fresh
    conn = w.conn
    with pytest.raises(ValueError, match="Start copying"):
        settings.validate_update("dry_run", False)
    st = control.status(conn)
    assert st["can_start"] and not st["started"] and st["dry_run"]
    _copy_all(w)
    assert not settings.get(conn, "dry_run")
    jobs = db.fetch_all(conn, "SELECT kind, state, error, summary FROM job WHERE kind IN ('copy','finish')")
    assert jobs and all(j["state"] == "done" for j in jobs if j["state"] != "cancelled"), jobs
    assert any(j["kind"] == "finish" and j["state"] == "done" for j in jobs)
    items, ledger = _check_archive(w, hw)
    copies = [r for r in ledger if r["kind"] == "copy"]
    assert len(copies) == len(items)
    # Each copy was read back after the destination's cache was emptied.
    assert ("flush_destination", f"/dev/{kname}") in w.helper.calls
    st = control.status(conn)
    assert st["finished"] and st["left_files"] == 0 and st["failed_files"] == 0, st

    # The archive's own files.
    dest = _dest(hw)
    readme = (dest / "README.txt").read_text(encoding="utf-8")
    assert "byte-for-byte" in readme and f"{len(items):,} files" in readme
    with gzip.open(dest / "_Archivist" / "manifest.csv.gz", "rt", encoding="utf-8-sig") as fh:
        manifest = fh.read().splitlines()
    assert manifest[0].startswith("path,size,blake3") and len(manifest) == len(copies) + 1
    with gzip.open(dest / "_Archivist" / "every-file.csv.gz", "rt", encoding="utf-8-sig") as fh:
        every = fh.read().splitlines()
    n_files = conn.execute("SELECT count(*) FROM file f JOIN volume v ON v.id=f.volume_id WHERE v.role='source'").fetchone()[0]
    assert len(every) == n_files + 1
    assert not any(",not archived yet," in line for line in every)
    assert (dest / "_Archivist" / "report.html").read_text().count("<tr>") > 3
    if any(it["section"] == "quarantine" for it in items):
        assert "Quarantine" in (dest / "_Quarantine" / "QUARANTINE.html").read_text()
    gen = [r for r in ledger if r["kind"] == "generated"]
    assert {"README.txt", "_Archivist/manifest.csv.gz", "_Archivist/report.html"} <= {r["dest_path"] for r in gen}

    # The next plan keeps everything where it is, and copying it again copies nothing.
    queue_job(conn, "plan")
    run_until(w, lambda: jobs_idle(conn) and not w.threads, timeout=60)
    new = conn.execute("SELECT id FROM plan WHERE state='ready'").fetchone()[0]
    assert conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND pinned=0", (new,)).fetchone()[0] == 0
    plan_views.approve(conn, new)
    _copy_all(w)
    assert conn.execute("SELECT count(*) FROM archive_file WHERE kind='copy'").fetchone()[0] == len(copies)


# ── faults ─────────────────────────────────────────────────────────────────────
def _src_path(conn, fid) -> bytes:
    r = conn.execute("SELECT a.mount_path, d.path_raw, f.name_raw FROM file f JOIN dir d ON d.id=f.dir_id "
                     "JOIN attached_device a ON a.volume_id=f.volume_id WHERE f.id=?", (fid,)).fetchone()
    mount, path_raw, name_raw = os.fsencode(r[0]), r[1] or b"", r[2]
    return os.path.normpath(mount + b"/" + path_raw + b"/" + name_raw if path_raw else mount + b"/" + name_raw)


def _items_with_copies(conn, pid, n_drives: str, limit=2):
    """Unpinned items whose bytes are on exactly one / at least two source drives."""
    return db.fetch_all(conn,
        "SELECT p.id, p.content_id, p.dest_path, p.size, count(DISTINCT f.volume_id) AS drives FROM plan_item p "
        "JOIN file f ON f.content_id=p.content_id JOIN volume v ON v.id=f.volume_id "
        f"WHERE p.plan_id=? AND p.section<>'quarantine' AND p.size>0 AND v.role='source' AND (f.flags & ?)=0 "
        f"GROUP BY p.id HAVING count(DISTINCT f.volume_id) {n_drives} ORDER BY p.id LIMIT ?",
        (pid, cover.UNREADABLE, limit))


def _holders(conn, cid):
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT f.volume_id FROM file f JOIN volume v ON v.id=f.volume_id WHERE f.content_id=? "
        "AND v.role='source' AND (f.flags & ?)=0", (cid, cover.UNREADABLE))]


def _files_of(conn, cid, vols):
    marks = ",".join("?" * len(vols))
    return [r[0] for r in conn.execute(f"SELECT id FROM file WHERE content_id=? AND volume_id IN ({marks})", (cid, *vols))]


def test_copying_says_how_long_each_drive_will_take(fresh):
    from archivist.copy import eta
    w, ds, hw, kname, before = fresh
    conn = w.conn
    conn.execute("DELETE FROM meta WHERE key=?", (eta.KEY,))
    control.start(conn)
    st = control.status(conn)
    assert st["started"] and st["drives"] and all(d["seconds"] >= 0 for d in st["drives"]), st["drives"]
    assert max(d["seconds"] for d in st["drives"]) > 0          # the test drives are small: a second or so
    assert st["seconds_left"] == sum(d["seconds"] for d in st["drives"]) + st["later_seconds"]
    _wait_idle(w)
    # Each copy job said how long it had left as it went (none, at the end), and copying learnt
    # its pace from the batches it wrote and checked, for the next estimate.
    progs = [json.loads(r[0]) for r in conn.execute("SELECT progress FROM job WHERE kind='copy' AND state='done'")]
    assert progs and all(p.get("eta_seconds") == 0 for p in progs if p.get("files_total")), progs
    assert conn.execute("SELECT 1 FROM meta WHERE key=?", (eta.KEY,)).fetchone()
    st = control.status(conn)
    assert st["finished"] and st["seconds_left"] == 0


def test_rotten_or_unreadable_files_come_from_another_drive_or_go_to_quarantine(fresh, monkeypatch):
    """A file that reads differently from its scan, or not at all, is taken from the next
    drive that has it; with no other drive, what was read goes to quarantine."""
    w, ds, hw, kname, before = fresh
    conn = w.conn
    pid = _plan_id(conn)
    monkeypatch.setattr(job_context, "RECHECK_DELAY", 0.01)
    rotten_item, failing_item = _items_with_copies(conn, pid, ">= 2")
    only = _items_with_copies(conn, pid, "= 1", limit=1)[0]
    order = [d["volume_id"] for d in cover.assign(conn, pid)["drives"]]

    def pos(v):
        return order.index(v) if v in order else 1000 + v

    bad: dict[bytes, str] = {}
    expect_tried = {}
    for item, how in ((rotten_item, "rot"), (failing_item, "eio")):
        holders = sorted(_holders(conn, item["content_id"]), key=pos)
        good = holders[-1]              # the last drive to be asked has the good copy
        for fid in _files_of(conn, item["content_id"], holders[:-1]):
            bad[_src_path(conn, fid)] = how
        expect_tried[item["id"]] = (holders[0], good)
    for fid in _files_of(conn, only["content_id"], _holders(conn, only["content_id"])):
        bad[_src_path(conn, fid)] = "rot"

    real = safe_io.SourceReader.read_chunks

    def faulty(self, path, chunk=CHUNK, on_read=None):
        how = bad.get(os.path.normpath(os.fsencode(path)))
        if how == "eio":
            raise OSError(errno.EIO, "Input/output error")
        first = True
        for buf in real(self, path, chunk, on_read):
            if first and how == "rot":
                buf = bytes([buf[0] ^ 0xFF]) + buf[1:]
            first = False
            yield buf

    monkeypatch.setattr(safe_io.SourceReader, "read_chunks", faulty)
    _copy_all(w)
    items, ledger = _check_archive(w, hw)
    by_id = {it["id"]: it for it in items}

    for iid, (first, good) in expect_tried.items():
        it = by_id[iid]
        assert it["copy_state"] == "done", it
        assert f",{first}," in (it["tried"] or ""), it
        assert conn.execute("SELECT volume_id FROM file WHERE id=?", (it["copied_from"],)).fetchone()[0] == good
    assert conn.execute("SELECT count(*) FROM event WHERE code='read_mismatch'").fetchone()[0] >= 1
    assert conn.execute("SELECT count(*) FROM io_error WHERE op='copy'").fetchone()[0] >= 1

    q = by_id[only["id"]]
    assert q["copy_state"] == "quarantined" and q["copied_path"].startswith("_Quarantine/"), q
    dest = _dest(hw)
    assert not (dest / q["dest_path"]).exists()
    got = (dest / q["copied_path"]).read_bytes()
    assert got != b"" and _b3(dest / q["copied_path"]) != q["blake3"]       # what the drive gave, kept as it was
    row = db.fetch_one(conn, "SELECT * FROM archive_file WHERE dest_path=?", (q["copied_path"],))
    assert row and row["content_id"] is None and row["size"] == len(got)
    assert q["copied_path"].rpartition("/")[2] in (dest / "_Quarantine" / "QUARANTINE.html").read_text()
    with gzip.open(dest / "_Archivist" / "every-file.csv.gz", "rt", encoding="utf-8-sig") as fh:
        assert "quarantined" in fh.read()
    st = control.status(conn)
    assert st["finished"] and st["quarantined_files"] == 1 and st["failed_files"] == 0, st
    probs = control.problems(conn, pid)
    assert [p["state"] for p in probs["items"]] == ["quarantined"]


def test_unplugged_destination_waits_and_carries_on(fresh, monkeypatch):
    w, ds, hw, kname, before = fresh
    conn = w.conn
    monkeypatch.setattr(engine, "BATCH_FILES", 5)
    monkeypatch.setattr(engine, "RECHECK_DELAY", 0.05)
    real_place = safe_io.DestWriter.place
    placed = {"n": 0}

    def place(self, tmp, final):
        placed["n"] += 1
        if placed["n"] == 12:
            hw.unplug(kname)            # the cable comes out between two files
        return real_place(self, tmp, final)

    monkeypatch.setattr(safe_io.DestWriter, "place", place)
    control.start(conn)
    run_until(w, lambda: control.status(conn)["waiting_for_destination"], timeout=60)
    # Nothing was written where the destination had been mounted.
    assert not hw.dest_dir.exists()
    n = conn.execute("SELECT count(*) FROM archive_file").fetchone()[0]
    assert n >= 5, n
    st = control.status(conn)
    assert st["waiting_for_destination"] and not st["running"] and st["left_files"] > 0
    assert conn.execute("SELECT count(*) FROM event WHERE code='destination_unplugged'").fetchone()[0] == 1
    hw.plug(kname)
    _wait_idle(w)
    _check_archive(w, hw)
    assert control.status(conn)["finished"]


def test_unplugged_while_reading_back_waits_for_the_disk(fresh, monkeypatch):
    """Copies that vanish because the disk went away aren't bad copies: copying waits for it."""
    w, ds, hw, kname, before = fresh
    conn = w.conn
    monkeypatch.setattr(engine, "BATCH_FILES", 5)
    monkeypatch.setattr(engine, "RECHECK_DELAY", 0.05)
    real = safe_io.DestWriter.read_chunks
    reads = {"n": 0}

    def read_chunks(self, path, chunk=CHUNK):
        if PARTIAL_PREFIX in str(path):
            reads["n"] += 1
            if reads["n"] == 7:
                hw.unplug(kname)        # the cable comes out while a batch is being read back
        return real(self, path, chunk)

    monkeypatch.setattr(safe_io.DestWriter, "read_chunks", read_chunks)
    control.start(conn)
    run_until(w, lambda: control.status(conn)["waiting_for_destination"], timeout=60)
    assert not control.status(conn)["paused"]
    assert not conn.execute("SELECT count(*) FROM event WHERE code IN ('verify_failed', 'copy_destination_errors')"
                            ).fetchone()[0]
    assert not hw.dest_dir.exists()
    hw.plug(kname)
    _wait_idle(w)
    _check_archive(w, hw)
    assert control.status(conn)["finished"]


def test_unplugged_while_writing_the_readme_waits_for_the_disk(fresh, monkeypatch):
    w, ds, hw, kname, before = fresh
    conn = w.conn
    monkeypatch.setattr(engine, "RECHECK_DELAY", 0.05)
    real = safe_io.DestWriter.write_atomic
    calls = {"n": 0}

    def write_atomic(self, path, data, *a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            hw.unplug(kname)            # the cable comes out while the disk's own files are written
        return real(self, path, data, *a, **kw)

    monkeypatch.setattr(safe_io.DestWriter, "write_atomic", write_atomic)
    control.start(conn)

    def finish_job():
        return db.fetch_one(conn, "SELECT * FROM job WHERE kind='finish' ORDER BY id DESC LIMIT 1")

    run_until(w, lambda: (finish_job() or {}).get("state") in ("waiting_for_drive", "paused", "failed"), timeout=60)
    job = finish_job()
    assert job["state"] == "waiting_for_drive" and job["pause_reason"] == "destination", job
    assert not hw.dest_dir.exists()
    hw.plug(kname)
    _wait_idle(w)
    _check_archive(w, hw)
    assert control.status(conn)["finished"]


def _corrupt_readback(monkeypatch, limit, seen):
    real = safe_io.DestWriter.read_chunks

    def flaky(self, path, chunk=CHUNK):
        first = True
        for buf in real(self, path, chunk):
            name = str(path)
            if first and buf and len(seen) < limit and PARTIAL_PREFIX in name and name not in seen:
                seen.append(name)
                buf = bytes([buf[0] ^ 1]) + buf[1:]
            first = False
            yield buf

    monkeypatch.setattr(safe_io.DestWriter, "read_chunks", flaky)
    return real


def test_a_copy_that_reads_back_wrong_is_copied_again(fresh, monkeypatch):
    w, ds, hw, kname, before = fresh
    conn = w.conn
    seen: list[str] = []
    _corrupt_readback(monkeypatch, 2, seen)
    _copy_all(w)
    assert len(seen) == 2
    items, _ = _check_archive(w, hw)
    assert all(it["copy_state"] == "done" for it in items if it["section"] != "quarantine")
    assert conn.execute("SELECT count(*) FROM event WHERE code='verify_failed'").fetchone()[0] >= 1
    assert control.status(conn)["finished"]


def test_a_destination_that_keeps_reading_back_wrong_stops_copying(fresh, monkeypatch):
    w, ds, hw, kname, before = fresh
    conn = w.conn
    seen: list[str] = []
    real = _corrupt_readback(monkeypatch, 10 ** 6, seen)
    control.start(conn)
    run_until(w, lambda: control.status(conn)["paused_reason"] == "destination_errors", timeout=60)
    assert len(seen) == engine.MAX_VERIFY_FAILURES
    assert "may be failing" in control.status(conn)["paused_text"]
    # Nothing that read back wrong was kept, under its name or half-written.
    assert not [p for p in _dest(hw).rglob("*") if p.is_file() and p.name.startswith(PARTIAL_PREFIX)]
    monkeypatch.setattr(safe_io.DestWriter, "read_chunks", real)
    assert control.resume(conn) >= 1
    _wait_idle(w)
    _check_archive(w, hw)
    assert control.status(conn)["finished"]


# ── a mount that goes away ─────────────────────────────────────────────────────
def test_a_drive_whose_mount_went_away_is_mounted_again(fresh, monkeypatch):
    """Restarting the helper (as updates do) used to unmount the NTFS drives while they stayed
    plugged in, leaving their folders empty. Nothing uses such a folder: the worker sees it isn't
    on the device the drive was mounted as, and mounts the drive again."""
    from archivist.devices import mounts
    from archivist.helper.service import HelperError
    w, ds, hw, kname, before = fresh
    conn = w.conn
    dest = db.fetch_one(conn, "SELECT * FROM attached_device WHERE kname=?", (kname,))
    src = db.fetch_one(conn, "SELECT * FROM attached_device WHERE match_state='matched' ORDER BY kname LIMIT 1")
    assert dest["mount_dev"] == mounts.device_of(dest["mount_path"]) and src["mount_dev"] is not None
    for row in (dest, src):
        conn.execute("UPDATE attached_device SET mount_dev=? WHERE kname=?", (row["mount_dev"] + 1, row["kname"]))
    assert engine.destination(conn) is None and not w._mounted(src["volume_id"])
    w.helper.calls.clear()
    w.tick()
    assert ("mount_destination", kname, "destination", 1) in w.helper.calls
    assert any(c[0] == "mount_source" and c[1] == src["kname"] for c in w.helper.calls)
    for row in (dest, src):
        now = db.fetch_one(conn, "SELECT * FROM attached_device WHERE kname=?", (row["kname"],))
        assert now["match_state"] == row["match_state"] and now["mount_dev"] == mounts.device_of(now["mount_path"])
    assert engine.destination(conn) and w._mounted(src["volume_id"])
    assert conn.execute("SELECT count(*) FROM event WHERE code='mount_restored'").fetchone()[0] == 2
    # Mounted by an Archivist that didn't note the device yet: it's noted (here the folder isn't a
    # mount, as in this fake world, so the drive is mounted again).
    conn.execute("UPDATE attached_device SET mount_dev=NULL WHERE kname=?", (src["kname"],))
    w.tick()
    assert conn.execute("SELECT mount_dev FROM attached_device WHERE kname=?", (src["kname"],)).fetchone()[0] is not None
    # Mounting it again fails: it's shown as needing a replug, and copying waits for it.
    def refuse(*a, **k):
        raise HelperError("the disk didn't answer")
    monkeypatch.setattr(w.helper, "mount_destination", refuse)
    conn.execute("UPDATE attached_device SET mount_dev=mount_dev+1 WHERE kname=?", (kname,))
    w.tick()
    row = db.fetch_one(conn, "SELECT * FROM attached_device WHERE kname=?", (kname,))
    assert row["match_state"] == "error" and row["mount_path"] is None and "Unplug it" in row["mount_error"]
    assert engine.destination(conn) is None
    assert conn.execute("SELECT count(*) FROM event WHERE code='mount_lost'").fetchone()[0] == 1
    # Unplugged and plugged back in: an archive disk again.
    monkeypatch.undo()
    conn.execute("DELETE FROM attached_device WHERE kname=?", (kname,))
    w.tick()
    assert db.fetch_one(conn, "SELECT match_state FROM attached_device WHERE kname=?", (kname,))["match_state"] == "destination"
    assert engine.destination(conn)


def _refuse_first_write(monkeypatch, then=None) -> list:
    """The first file written on the archive disk is refused, as writing into a folder that
    belongs to root is."""
    real = safe_io.DestWriter.open_partial
    refused: list = []

    def open_partial(self, final, tag):
        if not refused:
            refused.append(str(final))
            if then:
                then()
            path = str(self.partial_path(final, tag))
            raise PermissionError(errno.EACCES, "Permission denied", path)
        return real(self, final, tag)

    monkeypatch.setattr(safe_io.DestWriter, "open_partial", open_partial)
    return refused


def test_writing_refused_on_a_mounted_archive_disk_is_not_called_damage(fresh, monkeypatch):
    w, ds, hw, kname, before = fresh
    conn = w.conn
    refused = _refuse_first_write(monkeypatch)
    control.start(conn)
    run_until(w, lambda: control.status(conn)["paused_reason"] == "destination_denied", timeout=60)
    text = control.status(conn)["paused_text"]
    folder = os.path.dirname(refused[0])
    assert (f"was refused in “{folder}”: Permission denied." if folder else "in its top folder") in text
    assert "isn't damage to the disk" in text and "chkdsk" not in text and "Resume" in text
    monkeypatch.undo()
    # Paused long ago, as a stop you find later is: going on isn't taken for a stalled read,
    # and the Plan page says it's getting ready until the first file.
    jid, prog = conn.execute("SELECT id, progress FROM job WHERE kind='copy' AND state='paused'").fetchone()
    conn.execute("UPDATE job SET progress=? WHERE id=?",
                 (json.dumps({**json.loads(prog), "updated_at": "2026-01-01T00:00:00+00:00"}), jid))
    phases = []
    real_fit = control.fit_disk

    def fit_disk(c, *a):
        phases.append(json.loads(c.execute("SELECT progress FROM job WHERE id=?", (jid,)).fetchone()[0]))
        return real_fit(c, *a)

    monkeypatch.setattr(control, "fit_disk", fit_disk)
    assert control.resume(conn) >= 1
    _wait_idle(w)
    _check_archive(w, hw)
    assert control.status(conn)["finished"]
    assert phases and phases[0]["phase"] == "Getting ready" and "stop_message" not in phases[0]
    assert not conn.execute("SELECT 1 FROM event WHERE code='read_stall' AND job_id=?", (jid,)).fetchone()


def test_writing_refused_because_the_disks_mount_went_away_waits_and_goes_on(fresh, monkeypatch):
    """What happened after an update restarted the helper: the archive disk's folder was left
    empty (and belongs to root, so writing there is refused). Copying waits instead of stopping
    with an error, the disk is mounted again, and copying goes on by itself."""
    from archivist.devices import mounts
    w, ds, hw, kname, before = fresh
    conn = w.conn
    first = conn.execute("SELECT coalesce(max(id), 0) FROM event").fetchone()[0]
    path = db.fetch_one(conn, "SELECT mount_path FROM attached_device WHERE kname=?", (kname,))["mount_path"]
    gone = {"on": False}
    real_live, real_mount = mounts.live, w.helper.mount_destination

    def live(m):
        return False if gone["on"] and m and m.get("mount_path") == path else real_live(m)

    def mount_destination(*a, **k):
        gone["on"] = False
        return real_mount(*a, **k)

    monkeypatch.setattr(mounts, "live", live)
    monkeypatch.setattr(w.helper, "mount_destination", mount_destination)
    refused = _refuse_first_write(monkeypatch, then=lambda: gone.update(on=True))
    w.helper.calls.clear()
    _copy_all(w)
    assert refused and not gone["on"]
    assert ("unmount", path, True) in w.helper.calls          # what was left of the mount, then mounted again
    assert ("mount_destination", kname, "destination", 1) in w.helper.calls
    codes = {r[0] for r in conn.execute("SELECT code FROM event WHERE id>?", (first,))}
    assert "destination_unplugged" in codes
    assert not codes & {"copy_destination_errors", "copy_destination_denied"}
    _check_archive(w, hw)
    assert control.status(conn)["finished"]


def _tag_songs(conn, n: int = 3) -> list[dict]:
    """Songs in the plan given tags to write, as the plan does with "write missing tags" on."""
    rows = db.fetch_all(conn,
        "SELECT p.id, p.dest_path, p.content_id, am.lossless FROM plan_item p JOIN audio_meta am ON "
        "am.content_id=p.content_id JOIN audio_analysis aa ON aa.content_id=p.content_id JOIN content c ON "
        "c.id=p.content_id WHERE p.plan_id=? AND p.pinned=0 AND c.health='healthy' AND "
        "(lower(p.dest_path) LIKE '%.mp3' OR lower(p.dest_path) LIKE '%.flac' OR lower(p.dest_path) LIKE '%.m4a') "
        "AND (CASE WHEN am.lossless THEN aa.pcm_md5 ELSE aa.audio_md5 END) IS NOT NULL ORDER BY p.id LIMIT ?",
        (_plan_id(conn), n))
    assert rows, "the test drives have songs"
    for r in rows:
        conn.execute("UPDATE plan_item SET tags=? WHERE id=?",
                     (json.dumps({"artist": "Marta Reyes", "album": "Night Trains", "date": "2009"}), r["id"]))
    return rows


def test_songs_get_their_missing_tags_written_into_the_copy(fresh):
    """The archive's copy gets the tags; the original is untouched (checked by ``fresh``), and
    the copy's sound is the original's."""
    import mutagen
    from archivist.integrity import av
    w, ds, hw, kname, before = fresh
    conn = w.conn
    songs = _tag_songs(conn)
    _copy_all(w)
    _check_archive(w, hw)
    for s in songs:
        row = db.fetch_one(conn, "SELECT a.*, c.blake3 AS original, aa.audio_md5, aa.pcm_md5 FROM archive_file a "
                                 "JOIN content c ON c.id=a.content_id JOIN audio_analysis aa ON aa.content_id=a.content_id "
                                 "WHERE a.dest_path=? AND a.state='ok'", (s["dest_path"],))
        path = _dest(hw) / s["dest_path"]
        assert row["tags"] and row["blake3"] != row["original"] and _b3(path) == row["blake3"]
        assert row["size"] == path.stat().st_size
        f = mutagen.File(path, easy=True)
        assert f["artist"] == ["Marta Reyes"] and f["album"] == ["Night Trains"], path
        assert av.sound_checksum(str(path), bool(s["lossless"])) == (row["pcm_md5"] if s["lossless"] else row["audio_md5"])
    job = conn.execute("SELECT summary FROM job WHERE kind='copy' AND summary LIKE '%tags they lacked%'").fetchone()
    assert job, "the copy job says how many songs got tags"
    with gzip.open(_dest(hw) / "_Archivist" / "manifest.csv.gz", "rt", encoding="utf-8-sig") as fh:
        rows = {r["path"]: r for r in csv.DictReader(fh)}
    m = rows[songs[0]["dest_path"]]
    assert m["tags_written"] == "artist, album, year" and m["original_blake3"]
    readme = (_dest(hw) / "README.txt").read_text(encoding="utf-8")
    assert f"except for {len(songs)} songs that got the" in readme


def test_a_tagged_copy_whose_sound_differs_is_never_kept(fresh, monkeypatch):
    from archivist.integrity import av
    w, ds, hw, kname, before = fresh
    conn = w.conn
    songs = _tag_songs(conn, 2)
    monkeypatch.setattr(av, "sound_checksum", lambda path, lossless, timeout=600.0: "not the same")
    since = conn.execute("SELECT coalesce(max(id), 0) FROM event").fetchone()[0]      # the module shares one log
    _copy_all(w)
    _check_archive(w, hw)
    for s in songs:
        row = db.fetch_one(conn, "SELECT a.tags, a.blake3, c.blake3 AS original FROM archive_file a JOIN content c "
                                 "ON c.id=a.content_id WHERE a.dest_path=? AND a.state='ok'", (s["dest_path"],))
        assert row["tags"] is None and row["blake3"] == row["original"]       # the original, unchanged
    assert conn.execute("SELECT count(*) FROM event WHERE code='tags_not_written' AND id>?", (since,)).fetchone()[0]
    assert not conn.execute("SELECT count(*) FROM event WHERE code='verify_failed' AND id>?", (since,)).fetchone()[0]


def test_files_already_on_the_destination_are_never_replaced(fresh):
    w, ds, hw, kname, before = fresh
    conn = w.conn
    pid = _plan_id(conn)
    dest = _dest(hw)
    rows = db.fetch_all(conn, "SELECT p.*, c.blake3 FROM plan_item p JOIN content c ON c.id=p.content_id "
                              "WHERE p.plan_id=? AND p.size>0 AND p.section<>'quarantine' AND p.mtime_ns IS NOT NULL "
                              "ORDER BY p.id", (pid,))
    rows = [r for r in rows if r["dest_path"].rpartition("/")[2].upper() != r["dest_path"].rpartition("/")[2]]
    same, other, capitals = rows[:3]
    # Identical bytes already there (an earlier copy by hand): kept, not copied again.
    fid = conn.execute("SELECT id FROM file WHERE content_id=? ORDER BY id LIMIT 1", (same["content_id"],)).fetchone()[0]
    target = dest / same["dest_path"]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(Path(os.fsdecode(_src_path(conn, fid))).read_bytes())
    os.utime(target, ns=(same["mtime_ns"], same["mtime_ns"]))
    ino = target.stat().st_ino
    # Something else under the planned name, and under the same name in capitals.
    theirs = dest / other["dest_path"]
    theirs.parent.mkdir(parents=True, exist_ok=True)
    theirs.write_bytes(b"someone else's file")
    folder, _, name = capitals["dest_path"].rpartition("/")
    upper = dest / folder / name.upper()
    upper.parent.mkdir(parents=True, exist_ok=True)
    upper.write_bytes(b"another one")

    _copy_all(w)
    items, ledger = _check_archive(w, hw)
    by_id = {it["id"]: it for it in items}
    assert by_id[same["id"]]["copy_state"] == "done" and by_id[same["id"]]["copied_path"] is None
    assert target.stat().st_ino == ino                     # adopted as it was
    assert theirs.read_bytes() == b"someone else's file"
    f, _, n = other["dest_path"].rpartition("/")
    assert by_id[other["id"]]["copied_path"] == f"{f}/{with_number(n, 2)}"
    assert upper.read_bytes() == b"another one"
    assert by_id[capitals["id"]]["copied_path"] == f"{folder}/{with_number(name, 2)}"
    paths = {r["dest_path"] for r in ledger}
    assert other["dest_path"] not in paths and f"{folder}/{name.upper()}" not in paths
    with gzip.open(dest / "_Archivist" / "manifest.csv.gz", "rt", encoding="utf-8-sig") as fh:
        text = fh.read()
    assert with_number(n, 2) in text


def test_drives_can_be_connected_one_at_a_time(fresh):
    w, ds, hw, kname, before = fresh
    conn = w.conn
    knames = {r[0]: r[1] for r in conn.execute("SELECT volume_id, kname FROM attached_device WHERE match_state='matched'")}
    for d in ds.devices:
        hw.unplug(d.kname)
    run_until(w, lambda: not cover.connected(conn), timeout=30)
    last_job = conn.execute("SELECT max(id) FROM job").fetchone()[0]
    last_event = conn.execute("SELECT coalesce(max(id), 0) FROM event").fetchone()[0]
    control.start(conn)
    run_until(w, lambda: control.active_jobs(conn) and all(j["state"] == "waiting_for_drive"
                                                           for j in control.active_jobs(conn)), timeout=30)
    st = control.status(conn)
    assert st["drives"] and not any(d["connected"] for d in st["drives"]) and st["left_files"] > 0
    first = st["drives"][0]
    _plug(w, hw, [knames[first["volume_id"]]])
    run_until(w, lambda: conn.execute("SELECT 1 FROM job WHERE kind='copy' AND volume_id=? AND state='done' AND id>?",
                                      (first["volume_id"], last_job)).fetchone(), timeout=120)
    # The job is marked done a moment before its "connect the next drive" message is written.
    next_msg = "SELECT message FROM event WHERE code='copy_next' AND id>? ORDER BY id DESC LIMIT 1"
    run_until(w, lambda: db.fetch_one(conn, next_msg, (last_event,)), timeout=30)
    nxt = db.fetch_one(conn, next_msg, (last_event,))
    assert "connect “" in nxt["message"], nxt
    st = control.status(conn)
    assert first["volume_id"] not in [d["volume_id"] for d in st["drives"]]
    assert st["done_files"] > 0 and not st["finished"]
    _plug(w, hw, [d.kname for d in ds.devices])
    _wait_idle(w)
    _check_archive(w, hw)
    assert control.status(conn)["finished"]


def test_dry_run_back_on_pauses_and_a_new_plan_waits_for_start(fresh, monkeypatch):
    w, ds, hw, kname, before = fresh
    conn = w.conn
    monkeypatch.setattr(engine, "BATCH_FILES", 5)
    real_verify = engine.Copier.verify
    batches = {"n": 0}

    def verify(self, batch):
        out = real_verify(self, batch)
        batches["n"] += 1
        if batches["n"] == 2:
            settings.put(self.conn, "dry_run", True)
        return out

    monkeypatch.setattr(engine.Copier, "verify", verify)
    control.start(conn)
    run_until(w, lambda: control.status(conn)["paused_reason"] == "dry_run", timeout=60)
    with pytest.raises(control.CopyError, match="Dry run is on"):
        control.resume(conn)
    copied = conn.execute("SELECT count(*) FROM archive_file WHERE kind='copy'").fetchone()[0]
    assert 0 < copied <= 10, copied
    # The other drives' jobs wait too: nothing more is copied while dry run is on.
    run_until(w, lambda: True)
    assert not w.threads and control.status(conn)["paused"]

    # A new plan can't be approved while a copy job runs; paused is fine, and it needs Start again.
    pj = queue_job(conn, "plan")
    run_until(w, lambda: conn.execute("SELECT state FROM job WHERE id=?", (pj,)).fetchone()[0] == "done", timeout=60)
    new = conn.execute("SELECT id FROM plan WHERE state='ready'").fetchone()[0]
    jid = conn.execute("INSERT INTO job (kind, state, params, created_at) VALUES ('finish', 'running', '{}', '')").lastrowid
    with pytest.raises(plan_views.PlanError, match="Copying is under way"):
        plan_views.approve(conn, new)
    conn.execute("DELETE FROM job WHERE id=?", (jid,))
    plan_views.approve(conn, new)
    assert not control.active_jobs(conn)
    st = control.status(conn)
    assert not st["started"] and st["dry_run"] and st["can_start"], st
    assert conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND pinned=1", (new,)).fetchone()[0] == copied
    _copy_all(w)
    _check_archive(w, hw)
    assert control.status(conn)["finished"]


def test_copying_from_the_web_pages(fresh):
    w, ds, hw, kname, before = fresh
    from archivist.web.app import create_app
    from tests.test_web import H, logged_in
    c = logged_in(create_app(w.cfg), w.cfg)
    st = c.get("/api/copy").json()
    assert st["can_start"] and not st["started"] and st["dry_run"]
    assert c.get("/api/plan").json()["copy"]["can_start"]
    assert c.get("/api/status").json()["next_step"]["title"] == "Start copying"
    assert c.patch("/api/settings", json={"dry_run": False}, headers=H).status_code == 400
    r = c.post("/api/copy/resume", headers=H)
    assert r.status_code == 409 and "Dry run is on" in r.json()["error"]
    st = c.post("/api/copy/start", headers=H).json()
    assert st["started"] and not st["dry_run"]
    assert c.get("/api/settings").json()["dry_run"] is False
    _wait_idle(w)
    st = c.get("/api/copy").json()
    assert st["finished"] and st["done_files"] == st["files"]
    assert c.get("/api/status").json()["next_step"]["title"] == "The archive is complete"
    assert c.get("/api/copy/problems").json()["total"] == 0
    jobs = c.get("/api/jobs").json()
    copy_jobs = [j for j in (jobs["jobs"] if isinstance(jobs, dict) else jobs) if j["kind"] == "copy"]
    assert copy_jobs and copy_jobs[0]["kind_label"] == "Copying"
    # Dry run back on, from Settings.
    assert c.patch("/api/settings", json={"dry_run": True}, headers=H).json()["dry_run"] is True
    assert c.get("/api/copy").json()["dry_run"]


# ── several archive disks (keep this last: it registers a second disk) ──────────
def _add_archive_disk(w, hw, kname: str, label: str) -> None:
    """A new blank disk, used for the archive (as the Drives page does it)."""
    hw.add_blank_disk(kname)
    w.tick()
    row = db.fetch_one(w.conn, "SELECT * FROM attached_device WHERE kname=?", (kname,))
    assert row and row["match_state"] == "new", row
    info = json.loads(row["info"])
    info["requested_label"] = label
    w.conn.execute("UPDATE attached_device SET match_state='dest_requested', info=? WHERE kname=?",
                   (json.dumps(info), kname))
    w.tick()
    row = db.fetch_one(w.conn, "SELECT * FROM attached_device WHERE kname=?", (kname,))
    assert row["match_state"] == "destination", row


def test_a_full_archive_disk_goes_on_to_the_next(fresh, monkeypatch):
    w, ds, hw, kname, before = fresh
    conn = w.conn
    pid = _plan_id(conn)
    assert conn.execute("SELECT count(DISTINCT disk_no) FROM plan_item WHERE plan_id=?", (pid,)).fetchone()[0] == 1

    # The disk says it's full part way through: what's left of it goes on archive disk 2.
    real_write = safe_io.DestWriter.write
    writes = {"n": 0}

    def write(fd, data):
        writes["n"] += 1
        if writes["n"] == 20:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_write(fd, data)

    monkeypatch.setattr(safe_io.DestWriter, "write", staticmethod(write))
    control.start(conn)
    run_until(w, lambda: control.status(conn)["waiting_for_destination"] and not w.threads, timeout=120)
    monkeypatch.setattr(safe_io.DestWriter, "write", staticmethod(real_write))
    st = control.status(conn)
    assert st["disk"] == {"no": 2, "label": None, "registered": False, "connected": False}, st["disk"]
    assert st["disks_total"] == 2 and not st["finished"] and not st["paused"]
    on = dict(conn.execute("SELECT disk_no, count(*) FROM plan_item WHERE plan_id=? AND copy_state='done' "
                           "GROUP BY disk_no", (pid,)).fetchall())
    assert on.get(1, 0) >= 1 and not on.get(2), on
    left = conn.execute(f"SELECT count(*) FROM plan_item p WHERE {cover.TODO} AND p.disk_no=2", (pid,)).fetchone()[0]
    assert left > 0
    assert conn.execute("SELECT count(*) FROM event WHERE code='disk_full'").fetchone()[0] == 1
    # Disk 1 got its own files when copying moved past it.
    readme = (_dest(hw) / "README.txt").read_text()
    assert "archive disk 1 of 2" in readme and "Disk 2: still to come" in readme
    assert not _dest(hw, 2).exists()

    # A second blank disk: copying goes on by itself, onto it.
    _add_archive_disk(w, hw, "sdy1", "Archive 2")
    _wait_idle(w)
    st = control.status(conn)
    assert st["finished"], st
    items, ledger = _check_archive(w, hw)
    on = dict(conn.execute("SELECT disk_no, count(*) FROM plan_item WHERE plan_id=? AND copy_state='done' "
                           "GROUP BY disk_no", (pid,)).fetchall())
    assert on.get(1) and on.get(2), on
    # Each file is on one disk only, and the folders continue from one disk to the next.
    paths = [r["dest_path"] for r in ledger if r["kind"] == "copy"]
    assert len(paths) == len(set(paths))
    for no in (1, 2):
        text = (_dest(hw, no) / "README.txt").read_text()
        assert f"archive disk {no} of 2" in text and "still to come" not in text, text
        with gzip.open(_dest(hw, no) / "_Archivist" / "manifest.csv.gz", "rt", encoding="utf-8-sig") as fh:
            rows = list(csv.DictReader(fh))
        assert len(rows) == len(paths)
        assert {r["archive_disk"] for r in rows} == {"1", "2"}
        assert {r["path"] for r in rows if r["archive_disk"] == str(no)} == {
            r["dest_path"] for r in ledger if r["kind"] == "copy" and r["disk"] == no}
