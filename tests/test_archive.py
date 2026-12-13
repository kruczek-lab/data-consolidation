"""Phase 6: looking after the archive once it's copied.

One simulated set of drives is scanned and copied once for the module; the tests then run
in order on that archive: checking it, damage found and repaired (from a source drive, then
from the second copy), the second copy itself, better copies found later (moved aside,
never deleted), removing them, dry run, the monthly check, and a check cut short.
"""

from __future__ import annotations

import gzip
import json
import shutil
from pathlib import Path

import pytest
from blake3 import blake3

from archivist import db, settings
from archivist.archive import control as archive_control, disks, status, verify
from archivist.config import Config
from archivist.copy import control
from archivist.jobs.queue import queue_job
from archivist.plan import build
from archivist.safety.io import PARTIAL_PREFIX
from archivist.testdata import generator
from archivist.web import plan as plan_views
from tests.conftest import copy_dataset, jobs_idle, register_attached, run_until
from tests.test_scan_e2e import plug_all

ARCHIVE_KINDS = ("copy", "finish", "verify", "mirror", "repair", "purge")


def _b3(path: Path) -> bytes:
    h = blake3()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.digest()


def _active(conn):
    marks = ",".join("?" * len(ARCHIVE_KINDS))
    return db.fetch_all(conn, f"SELECT id, kind, volume_id, state, pause_reason, error FROM job WHERE kind IN ({marks}) "
                              "AND state IN ('queued','running','waiting_for_drive')", ARCHIVE_KINDS)


def _settle(w, timeout=180):
    try:
        run_until(w, lambda: not _active(w.conn) and not w.threads, timeout=timeout)
    except AssertionError:
        raise AssertionError(f"archive jobs didn't finish: {_active(w.conn)}") from None


def _run(w, kind, vid=None, **kw):
    jid = queue_job(w.conn, kind, vid, **kw)
    _settle(w)
    return db.fetch_one(w.conn, "SELECT * FROM job WHERE id=?", (jid,))


def _plug(w, hw, knames) -> None:
    vols = {r[0]: r[1] for r in w.conn.execute("SELECT label, id FROM volume WHERE role='source'")}
    for k in knames:
        hw.plug(k)
    w.tick()
    for row in db.fetch_all(w.conn, "SELECT kname FROM attached_device WHERE match_state='ambiguous'"):
        w.conn.execute("UPDATE attached_device SET match_state='link_requested', volume_id=? WHERE kname=?",
                       (vols[hw.devices[row["kname"]]["drive"]], row["kname"]))
    w.tick()


def _register(w, hw, kname, label, role):
    w.tick()
    row = db.fetch_one(w.conn, "SELECT * FROM attached_device WHERE kname=?", (kname,))
    assert row and row["match_state"] == "new", row
    info = json.loads(row["info"])
    info["requested_label"] = label
    info["requested_role"] = role
    w.conn.execute("UPDATE attached_device SET match_state='dest_requested', info=? WHERE kname=?",
                   (json.dumps(info), kname))
    w.tick()
    return db.fetch_one(w.conn, "SELECT * FROM attached_device WHERE kname=?", (kname,))


class A:
    """The module's archive."""


@pytest.fixture(scope="module")
def arc(dataset_template, tmp_path_factory):
    from archivist.worker import Worker
    tmp = tmp_path_factory.mktemp("archive")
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
        hw = w.probe.hw
        kname = hw.add_blank_disk()
        assert _register(w, hw, kname, "Archive", "destination")["match_state"] == "destination"
        queue_job(w.conn, "plan")
        run_until(w, lambda: jobs_idle(w.conn) and not w.threads, timeout=60)
        pid = w.conn.execute("SELECT id FROM plan WHERE state='ready'").fetchone()[0]
        plan_views.approve(w.conn, pid)
        before = generator.checksum_tree(ds.drives_dir)
        control.start(w.conn)
        _settle(w)
        a = A()
        a.w, a.ds, a.hw, a.kname, a.before = w, ds, hw, kname, before
        a.dest = disks.disk(w.conn, "destination")
        a.dvid = a.dest["volume_id"]
        a.root = hw.dest_dir
        yield a
    finally:
        w.stopping.set()
        for t in list(w.threads.values()):
            t.join(10)


def _copies(conn, vid, n=1, skip=()):
    rows = db.fetch_all(conn, "SELECT * FROM archive_file WHERE volume_id=? AND kind='copy' AND state='ok' "
                              "AND content_id IS NOT NULL AND size > 16 AND dest_path NOT LIKE '\\_Quarantine/%' ESCAPE '\\' "
                              "AND problem IS NULL ORDER BY id", (vid,))
    rows = [r for r in rows if r["dest_path"] not in skip]
    assert len(rows) >= n
    return rows[:n]


def _damage(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[len(data) // 2] ^= 0xFF
    path.chmod(0o644)
    path.write_bytes(bytes(data))


def _row(conn, aid):
    return db.fetch_one(conn, "SELECT * FROM archive_file WHERE id=?", (aid,))


def _sources_unchanged(a):
    _plug(a.w, a.hw, [d.kname for d in a.ds.devices])
    assert generator.checksum_tree(a.ds.drives_dir) == a.before


# ── checking ───────────────────────────────────────────────────────────────────
def test_01_a_check_reads_every_file_back_and_lists_strangers_without_touching_them(arc):
    w, conn = arc.w, arc.w.conn
    (arc.root / "Files").mkdir(exist_ok=True)
    stray = arc.root / "Files" / "put here by hand.txt"
    stray.write_bytes(b"not Archivist's")
    sysdir = arc.root / "System Volume Information"
    sysdir.mkdir(exist_ok=True)
    (sysdir / "tracking.log").write_bytes(b"windows")
    w.helper.calls.clear()
    job = _run(w, "verify", arc.dvid)
    assert job["state"] == "done", job
    run = db.fetch_one(conn, "SELECT * FROM verify_run WHERE volume_id=? ORDER BY id DESC LIMIT 1", (arc.dvid,))
    n = conn.execute("SELECT count(*) FROM archive_file WHERE volume_id=?", (arc.dvid,)).fetchone()[0]
    assert run["state"] == "done" and run["files"] == n and run["ok"] == n, dict(run)
    assert run["missing"] == run["mismatch"] == run["unreadable"] == 0
    assert run["unexpected"] == 1                    # the stray file; Windows' own folder isn't counted
    assert status.unexpected(conn, arc.dvid)["items"][0]["path"] == "Files/put here by hand.txt"
    assert stray.read_bytes() == b"not Archivist's"
    assert ("flush_destination", f"/dev/{arc.kname}") in w.helper.calls
    assert "every file is exactly as it was copied" in job["summary"]
    assert not conn.execute("SELECT 1 FROM archive_file WHERE volume_id=? AND (problem IS NOT NULL OR checked_at IS NULL)",
                            (arc.dvid,)).fetchone()
    stray.unlink()
    shutil.rmtree(sysdir)


def test_02_damage_is_found_and_repaired_from_a_source_drive(arc):
    w, conn = arc.w, arc.w.conn
    bad, gone = _copies(conn, arc.dvid, 2)
    _damage(arc.root / bad["dest_path"])
    damaged_hash = _b3(arc.root / bad["dest_path"])
    (arc.root / gone["dest_path"]).unlink()
    job = _run(w, "verify", arc.dvid)
    assert "2 " not in job["summary"] or "missing" in job["summary"]
    assert _row(conn, bad["id"])["problem"] == "mismatch" and _row(conn, bad["id"])["found"] == damaged_hash
    assert _row(conn, gone["id"])["problem"] == "missing"
    assert conn.execute("SELECT 1 FROM event WHERE code='archive_problems'").fetchone()
    card = status.card(conn, arc.dest)
    assert card["problems"] == {"missing": 1, "mismatch": 1, "unreadable": 0, "total": 2}
    listed = status.problems(conn, arc.dvid)
    assert listed["total"] == 2 and all(it["fix"]["now"] for it in listed["items"]), listed

    job = _run(w, "repair", arc.dvid)
    assert job["state"] == "done" and "Repaired 2 files" in job["summary"], job
    for r in (bad, gone):
        assert _b3(arc.root / r["dest_path"]) == bytes(r["blake3"])
        assert _row(conn, r["id"])["problem"] is None
    # The damaged file wasn't deleted: it's kept aside, recorded as what it is.
    aside = db.fetch_one(conn, "SELECT * FROM archive_file WHERE volume_id=? AND reason='damaged'", (arc.dvid,))
    assert aside["state"] == "superseded" and aside["moved_from"] == bad["dest_path"]
    assert aside["dest_path"] == f"{disks.SUPERSEDED}/{bad['dest_path']}" and aside["superseded_by"] == bad["id"]
    assert _b3(arc.root / aside["dest_path"]) == damaged_hash == bytes(aside["blake3"])
    assert not list(arc.root.rglob(PARTIAL_PREFIX + "*"))
    job = _run(w, "verify", arc.dvid)
    assert "every file is exactly as it was copied" in job["summary"], job["summary"]
    _sources_unchanged(arc)


def test_03_repair_says_which_drives_to_connect(arc):
    w, conn, hw = arc.w, arc.w.conn, arc.hw
    (r,) = _copies(conn, arc.dvid, 1, skip={x["moved_from"] for x in db.fetch_all(
        conn, "SELECT moved_from FROM archive_file WHERE moved_from IS NOT NULL")})
    _damage(arc.root / r["dest_path"])
    _run(w, "verify", arc.dvid)
    for d in arc.ds.devices:
        hw.unplug(d.kname)
    w.tick()
    job = _run(w, "repair", arc.dvid)
    assert job["state"] == "done" and "Repaired 0 files" in job["summary"] and "Connect “" in job["summary"], job
    assert _row(conn, r["id"])["problem"] == "mismatch"
    assert status.problems(conn, arc.dvid)["items"][0]["fix"]["connect"]
    _plug(w, hw, [d.kname for d in arc.ds.devices])
    job = _run(w, "repair", arc.dvid)
    assert "Repaired 1 file " in job["summary"], job["summary"]
    assert _row(conn, r["id"])["problem"] is None and _b3(arc.root / r["dest_path"]) == bytes(r["blake3"])
    _sources_unchanged(arc)


def test_03b_a_song_with_tags_written_in_is_repaired_with_the_same_tags(arc):
    """A song whose copy got the tags it lacked (Settings → Music → Write missing tags into the
    archived songs) is made again from the original on its source drive, with the same tags:
    the same bytes as were archived. If they can't be written the same way, the original goes
    back unchanged."""
    from archivist.music import retag
    w, conn = arc.w, arc.w.conn
    r = db.fetch_one(conn, "SELECT a.* FROM archive_file a JOIN content c ON c.id=a.content_id WHERE a.volume_id=? "
                           "AND a.kind='copy' AND a.state='ok' AND a.problem IS NULL AND c.health='healthy' AND "
                           "(lower(a.dest_path) LIKE '%.mp3' OR lower(a.dest_path) LIKE '%.flac' OR lower(a.dest_path) "
                           "LIKE '%.m4a') ORDER BY a.id LIMIT 1", (arc.dvid,))
    assert r, "the test drives have songs"
    path = arc.root / r["dest_path"]
    tags = {"artist": "Marta Reyes", "album": "Night Trains"}
    tagged = retag.apply(path.read_bytes(), r["dest_path"].rpartition(".")[2].lower(), tags)
    path.chmod(0o644)
    path.write_bytes(tagged)
    conn.execute("UPDATE archive_file SET blake3=?, size=?, tags=? WHERE id=?",
                 (blake3(tagged).digest(), len(tagged), json.dumps(tags), r["id"]))

    def damage_and_repair():
        _damage(path)
        _run(w, "verify", arc.dvid)
        assert _row(conn, r["id"])["problem"] == "mismatch"
        job = _run(w, "repair", arc.dvid)
        assert job["state"] == "done" and "Repaired 1 file " in job["summary"], job
        return _row(conn, r["id"])

    got = damage_and_repair()
    assert got["problem"] is None and got["tags"] and bytes(got["blake3"]) == blake3(tagged).digest() == _b3(path)
    # The archived bytes no longer match what its tags give (a newer tag writer, say).
    conn.execute("UPDATE archive_file SET tags=? WHERE id=?", (json.dumps({"artist": "Someone Else"}), r["id"]))
    got = damage_and_repair()
    original = conn.execute("SELECT blake3, size FROM content WHERE id=?", (r["content_id"],)).fetchone()
    assert got["problem"] is None and got["tags"] is None
    assert bytes(got["blake3"]) == bytes(original[0]) == _b3(path) and got["size"] == original[1]
    assert conn.execute("SELECT 1 FROM event WHERE code='repaired_untagged'").fetchone()
    job = _run(w, "verify", arc.dvid)
    assert "every file is exactly as it was copied" in job["summary"], job["summary"]
    _sources_unchanged(arc)


# ── the second copy ────────────────────────────────────────────────────────────
def test_04_a_second_disk_becomes_the_second_copy(arc):
    w, conn, hw = arc.w, arc.w.conn, arc.hw
    k = hw.add_blank_disk("sdy1", label="Copy disk")
    row = _register(w, hw, k, "Archive copy", "mirror")
    assert row["match_state"] == "mirror", row
    assert ("register_destination", f"/dev/{k}", "mirror") in w.helper.calls
    assert "# mirror Archive copy" in w.cfg.writable_disks_file.read_text()
    mir = disks.disk(conn, "mirror")
    assert mir["role"] == "mirror" and disks.connected(mir) and Path(mir["mount_path"]) == hw.mirror_dir
    # Another blank disk becomes second-copy disk 2. The first one has room for archive disk 1's
    # copy, so it holds nothing yet.
    k3 = hw.add_blank_disk("sdx1", label="Third")
    row = _register(w, hw, k3, "Third copy", "mirror")
    assert row["match_state"] == "mirror", row
    mir2 = disks.by_volume(conn, row["volume_id"])
    assert mir2["set_no"] == 2 and Path(mir2["mount_path"]) == hw.mirror_dir.with_name("mirror-2")
    assert disks.name(mir2) == "second-copy disk 2 “Third copy”"
    from archivist.archive import mirror as archive_mirror
    archive_mirror.assign(conn)
    assert [d["volume_id"] for d in archive_mirror.dests_of(conn, mir["volume_id"])] == [arc.dvid]
    assert archive_mirror.dests_of(conn, mir2["volume_id"]) == []
    assert not archive_mirror.sources_connected(conn, mir2["volume_id"])
    hw.unplug(k3)
    w.tick()

    # Plugged in with copying done, it's brought up to date by itself. (The repairs above moved
    # files aside, so the archive disk's own files, its README, manifest and report, are written
    # again first, and that starts the second copy.)
    w._archive_looked = 0
    w.tick()
    refresh = db.fetch_one(conn, "SELECT * FROM job WHERE kind='finish' ORDER BY id DESC LIMIT 1")
    assert refresh["volume_id"] == arc.dvid and json.loads(refresh["params"])["refresh"], refresh
    assert refresh["state"] in ("queued", "running")
    _settle(w)
    assert db.fetch_one(conn, "SELECT state FROM job WHERE id=?", (refresh["id"],))["state"] == "done"
    assert db.fetch_one(conn, "SELECT 1 FROM job WHERE kind='mirror'"), "the second copy wasn't started"
    job = db.fetch_one(conn, "SELECT * FROM job WHERE kind='mirror' ORDER BY id DESC LIMIT 1")
    assert job["state"] == "done" and "up to date" in job["summary"], job
    mvid = mir["volume_id"]
    want = [d for d in db.fetch_all(conn, "SELECT * FROM archive_file WHERE volume_id=? AND state='ok'", (arc.dvid,))
            if d["dest_path"] not in disks.OWN_FILES]          # each disk writes its own README, manifest, report
    got = {r["copy_of"]: r for r in db.fetch_all(conn, "SELECT * FROM archive_file WHERE volume_id=?", (mvid,))}
    for d in want:
        m = got[d["id"]]
        assert m["dest_path"] == d["dest_path"] and m["blake3"] == d["blake3"] and m["problem"] is None
        p = hw.mirror_dir / d["dest_path"]
        assert _b3(p) == bytes(d["blake3"])
        assert p.stat().st_mtime_ns == (arc.root / d["dest_path"]).stat().st_mtime_ns
    assert ("flush_destination", f"/dev/{k}") in w.helper.calls
    card = status.card(conn, mir)
    assert card["behind"] == {"files": 0, "bytes": 0} and card["synced_at"]
    assert [h["volume_id"] for h in card["holds"]] == [arc.dvid]
    assert status.card(conn, disks.by_volume(conn, arc.dvid))["copy"]["volume_id"] == mvid
    # Its own README, and the whole archive's manifest.
    readme = (hw.mirror_dir / "README.txt").read_text()
    assert "second-copy disk 1 of 2" in readme and "copy of" in readme, readme
    with gzip.open(hw.mirror_dir / "_Archivist" / "manifest.csv.gz", "rt", encoding="utf-8-sig") as fh:
        assert "archive_disk" in fh.readline()
    assert not list(hw.mirror_dir.rglob(PARTIAL_PREFIX + "*"))
    # Nothing changed since: nothing is started again.
    w._archive_looked = 0
    w.tick()
    assert not _active(conn)
    job = _run(w, "verify", mvid)
    assert "every file is exactly as it was copied" in job["summary"], job["summary"]


def test_05_damage_is_repaired_from_the_second_copy_and_never_copied_onto_it(arc):
    w, conn, hw = arc.w, arc.w.conn, arc.hw
    mir = disks.disk(conn, "mirror")
    taken = {x[0] for x in conn.execute("SELECT moved_from FROM archive_file WHERE moved_from IS NOT NULL")}
    c, d = _copies(conn, arc.dvid, 2, skip=taken)
    # c: damaged on the destination, with every source drive unplugged: the second copy has it.
    _damage(arc.root / c["dest_path"])
    _run(w, "verify", arc.dvid)
    for dev in arc.ds.devices:
        hw.unplug(dev.kname)
    w.tick()
    job = _run(w, "repair", arc.dvid)
    assert "Repaired 1 file " in job["summary"], job["summary"]
    assert _b3(arc.root / c["dest_path"]) == bytes(c["blake3"])
    _plug(w, hw, [dev.kname for dev in arc.ds.devices])

    # d: gone from the second copy, and damaged on the destination: the damage isn't copied on.
    (hw.mirror_dir / d["dest_path"]).unlink()
    _run(w, "verify", mir["volume_id"])
    _damage(arc.root / d["dest_path"])
    job = _run(w, "mirror", mir["volume_id"])
    assert job["state"] == "done" and "didn't read as they were copied" in job["summary"], job["summary"]
    assert not (hw.mirror_dir / d["dest_path"]).exists()
    assert not list(hw.mirror_dir.rglob(PARTIAL_PREFIX + "*"))
    assert _row(conn, d["id"])["problem"] == "mismatch"           # found on the destination while copying it
    _run(w, "repair", arc.dvid)                                     # from a source drive
    job = _run(w, "mirror", mir["volume_id"])
    assert _b3(hw.mirror_dir / d["dest_path"]) == bytes(d["blake3"])
    assert status.card(conn, mir)["behind"]["files"] == 0
    _sources_unchanged(arc)


# ── better copies found later ──────────────────────────────────────────────────
def test_06_a_file_a_later_plan_replaces_is_moved_aside_on_both_disks_never_deleted(arc):
    w, conn, hw = arc.w, arc.w.conn, arc.hw
    pid = conn.execute("SELECT id FROM plan WHERE state='approved'").fetchone()[0]
    taken = {x[0] for x in conn.execute("SELECT moved_from FROM archive_file WHERE moved_from IS NOT NULL")}
    old, better, orphan = _copies(conn, arc.dvid, 3, skip=taken)
    # As if a later scan found a better copy of `old` (the rules drop it for `better`, which the
    # archive holds), and `orphan` is in no plan any more with nothing replacing it.
    conn.execute("INSERT INTO outcome (content_id, action, better_id, rule) VALUES (?, 'drop', ?, 'test') "
                 "ON CONFLICT(content_id) DO UPDATE SET action='drop', better_id=excluded.better_id",
                 (old["content_id"], better["content_id"]))
    conn.execute("DELETE FROM plan_item WHERE plan_id=? AND coalesce(copied_path, dest_path) IN (?, ?)",
                 (pid, old["dest_path"], orphan["dest_path"]))
    job = _run(w, "finish")
    assert job["state"] == "done" and "Moved 1 file" in job["summary"], job["summary"]
    aside = f"{disks.SUPERSEDED}/{old['dest_path']}"
    assert not (arc.root / old["dest_path"]).exists()
    assert _b3(arc.root / aside) == bytes(old["blake3"])
    r = _row(conn, old["id"])
    assert (r["state"], r["reason"], r["dest_path"], r["moved_from"], r["superseded_by"]) == (
        "superseded", "replaced", aside, old["dest_path"], better["id"])
    # The file nothing replaces stays where it is, part of the archive.
    assert _row(conn, orphan["id"])["state"] == "ok" and (arc.root / orphan["dest_path"]).exists()
    with gzip.open(arc.root / "_Archivist" / "manifest.csv.gz", "rt", encoding="utf-8-sig") as fh:
        manifest = fh.read()
    assert old["dest_path"] not in manifest and orphan["dest_path"] in manifest
    assert "Moved aside" in (arc.root / "_Archivist" / "report.html").read_text()
    assert "superseded" in (arc.root / "README.txt").read_text()

    # The finish job brings the second copy up to date: moved aside the same way.
    mir = disks.disk(conn, "mirror")
    m = db.fetch_one(conn, "SELECT * FROM archive_file WHERE volume_id=? AND copy_of=?", (mir["volume_id"], old["id"]))
    mb = db.fetch_one(conn, "SELECT * FROM archive_file WHERE volume_id=? AND copy_of=?", (mir["volume_id"], better["id"]))
    assert (m["state"], m["dest_path"], m["reason"], m["superseded_by"]) == ("superseded", aside, "replaced", mb["id"])
    assert not (hw.mirror_dir / old["dest_path"]).exists() and _b3(hw.mirror_dir / aside) == bytes(old["blake3"])
    # The manifest changed: the second copy has the new one, and its own README.
    assert _b3(hw.mirror_dir / "_Archivist/manifest.csv.gz") == _b3(arc.root / "_Archivist/manifest.csv.gz")
    assert "second copy" in (hw.mirror_dir / "README.txt").read_text()
    assert not (hw.mirror_dir / "_Archivist" / "report.html").exists()
    arc.replaced = (old, better)
    job = _run(w, "verify", arc.dvid)
    assert "every file is exactly as it was copied" in job["summary"], job["summary"]


def test_07_removing_replaced_files_needs_the_disk_name_and_a_healthy_replacement(arc):
    w, conn = arc.w, arc.w.conn
    old, better = arc.replaced
    with pytest.raises(archive_control.ArchiveError, match="Type the disk's name"):
        archive_control.purge(conn, arc.dvid, "archive")
    # What replaced it is damaged: it's kept.
    conn.execute("UPDATE archive_file SET problem='mismatch' WHERE id=?", (better["id"],))
    jid = archive_control.purge(conn, arc.dvid, "Archive")
    _settle(w)
    job = db.fetch_one(conn, "SELECT * FROM job WHERE id=?", (jid,))
    assert "Kept 1" in job["summary"], job["summary"]
    aside = arc.root / disks.SUPERSEDED / old["dest_path"]
    assert aside.exists() and _row(conn, old["id"])
    conn.execute("UPDATE archive_file SET problem=NULL WHERE id=?", (better["id"],))
    archive_control.purge(conn, arc.dvid, "Archive")
    _settle(w)
    assert not aside.exists() and _row(conn, old["id"]) is None
    assert not conn.execute("SELECT 1 FROM archive_file WHERE volume_id=? AND state='superseded'", (arc.dvid,)).fetchone()
    assert not [p for p in (arc.root / disks.SUPERSEDED).rglob("*")]       # no empty folders left
    # The second copy keeps its own until you remove them there.
    mir = disks.disk(conn, "mirror")
    assert (arc.hw.mirror_dir / disks.SUPERSEDED / old["dest_path"]).exists()
    assert status.card(conn, mir)["superseded"]["files"] >= 1
    _sources_unchanged(arc)


# ── dry run, schedules, interruptions ──────────────────────────────────────────
def test_08_dry_run_writes_nothing_to_the_archive_disks(arc):
    w, conn = arc.w, arc.w.conn
    mir = disks.disk(conn, "mirror")
    settings.put(conn, "dry_run", True)
    try:
        for call in (lambda: archive_control.repair(conn, arc.dvid), lambda: archive_control.update_mirror(conn),
                     lambda: archive_control.purge(conn, mir["volume_id"], mir["label"])):
            with pytest.raises(archive_control.ArchiveError, match="Dry run is on"):
                call()
        jid = queue_job(conn, "mirror", mir["volume_id"])
        run_until(w, lambda: db.fetch_one(conn, "SELECT state FROM job WHERE id=?", (jid,))["state"] == "paused")
        assert db.fetch_one(conn, "SELECT pause_reason FROM job WHERE id=?", (jid,))["pause_reason"] == "dry_run"
        conn.execute("UPDATE job SET state='cancelled' WHERE id=?", (jid,))
        archive_control.check(conn, arc.dvid)          # checking only reads: fine in dry run
        _settle(w)
    finally:
        settings.put(conn, "dry_run", False)


def test_09_each_disk_is_checked_once_a_month_by_itself(arc):
    w, conn = arc.w, arc.w.conn
    mir = disks.disk(conn, "mirror")
    w._archive_looked = 0
    w.schedule_archive()            # the disk's own files, then its second copy, catch up with the removal first
    _settle(w)
    w._archive_looked = 0
    w.schedule_archive()
    assert not _active(conn), "checked again too soon"
    conn.execute("UPDATE verify_run SET finished_at='2020-01-01T00:00:00+00:00' WHERE volume_id=?", (arc.dvid,))
    w._archive_looked = 0
    w.schedule_archive()
    jobs = _active(conn)
    assert [(j["kind"], j["volume_id"]) for j in jobs] == [("verify", arc.dvid)], jobs
    assert json.loads(conn.execute("SELECT params FROM job WHERE id=?", (jobs[0]["id"],)).fetchone()[0])["scheduled"]
    assert status.next_check(conn, mir["volume_id"])
    settings.put(conn, "scrub_days", 0)
    try:
        assert status.next_check(conn, arc.dvid) is None
    finally:
        settings.put(conn, "scrub_days", 30)
    _settle(w)
    run = db.fetch_one(conn, "SELECT * FROM verify_run WHERE volume_id=? ORDER BY id DESC LIMIT 1", (arc.dvid,))
    assert run["scheduled"] == 1 and run["state"] == "done"


def test_10_a_check_cut_short_by_unplugging_goes_on_where_it_stopped(arc, monkeypatch):
    w, conn, hw = arc.w, arc.w.conn, arc.hw
    real = verify._hash
    calls = {"n": 0}

    def flaky(reader, path, ctx):
        calls["n"] += 1
        if calls["n"] == 6:
            hw.unplug(arc.kname)            # yank the destination's cable mid-check
        return real(reader, path, ctx)

    monkeypatch.setattr(verify, "_hash", flaky)
    jid = queue_job(conn, "verify", arc.dvid)
    run_until(w, lambda: db.fetch_one(conn, "SELECT state FROM job WHERE id=?", (jid,))["state"] == "waiting_for_drive",
              timeout=60)
    run = db.fetch_one(conn, "SELECT * FROM verify_run WHERE volume_id=? ORDER BY id DESC LIMIT 1", (arc.dvid,))
    assert run["state"] == "running" and 0 < run["files"] < 10
    assert not conn.execute("SELECT 1 FROM archive_file WHERE volume_id=? AND problem IS NOT NULL",
                            (arc.dvid,)).fetchone(), "an unplugged disk isn't a missing file"
    hw.plug(arc.kname)
    _settle(w)
    job = db.fetch_one(conn, "SELECT * FROM job WHERE id=?", (jid,))
    assert job["state"] == "done", job
    n = conn.execute("SELECT count(*) FROM archive_file WHERE volume_id=?", (arc.dvid,)).fetchone()[0]
    after = db.fetch_one(conn, "SELECT * FROM verify_run WHERE id=?", (run["id"],))
    assert after["state"] == "done" and after["files"] == n and after["ok"] == n, dict(after)


def test_11_the_archive_page(arc):
    conn = arc.w.conn
    ov = status.overview(conn)
    assert [(d["role"], d["set_no"]) for d in ov["disks"]] == [("destination", 1), ("mirror", 1), ("mirror", 2)]
    dest, mir, mir2 = ov["disks"]
    assert dest["connected"] and dest["files"] > 0 and dest["last_check"]["state"] == "done"
    assert dest["next_check"] and mir["behind"]["files"] == 0 and mir["superseded"]["files"] >= 1
    assert dest["copy"]["volume_id"] == mir["volume_id"] and not dest["copy"]["behind"]["files"]
    assert mir2["holds"] == [] and not mir2["connected"] and ov["unplaced"] == []
    assert ov["due"] and ov["due"]["volume_id"] in (dest["volume_id"], mir["volume_id"]) and not ov["due"]["overdue"]
    sup = status.superseded(conn, mir["volume_id"])
    assert sup["total"] >= 1 and sup["items"][0]["was"] and sup["items"][0]["why"]
    with pytest.raises(KeyError):
        status.problems(conn, 9999)
    _sources_unchanged(arc)
