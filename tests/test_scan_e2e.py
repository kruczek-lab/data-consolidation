"""End to end on the simulated drives: plug in, register, scan, compare with the ground truth."""

import os
import unicodedata

from archivist import db
from archivist.catalog import NOT_CONTENT, Flags
from archivist.devices.fake import FakeHardware
from archivist.jobs.queue import queue_job
from archivist.testdata import generator
from tests.conftest import jobs_idle, register_attached, run_until

EXPECT_FLAG = {"junk": Flags.JUNK, "system": Flags.SYSTEM, "placeholder": Flags.PLACEHOLDER,
               "symlink": Flags.SYMLINK, "special": Flags.SPECIAL, "hardlink_dup": Flags.HARDLINK_DUP}


def plug_all(dataset):
    hw = FakeHardware(dataset.root)
    for d in dataset.devices:
        hw.plug(d.kname)
    return hw


def scan_everything(worker, dataset, mode="full"):
    plug_all(dataset)
    from archivist import settings
    settings.put(worker.conn, "hash_mode", mode)
    ids = register_attached(worker)
    assert set(ids) == {d.drive for d in dataset.devices} - {"lexar2"} or set(ids) == {d.drive for d in dataset.devices}
    for vid in ids.values():
        queue_job(worker.conn, "inventory", vid, then_kind="hash")
    run_until(worker, lambda: jobs_idle(worker.conn) and not worker.threads, timeout=120)
    return ids


def catalog_index(conn):
    """(drive label, raw relative path) -> file row."""
    rows = db.fetch_all(conn, "SELECT f.*, d.path_raw, v.label, c.blake3 AS digest FROM file f JOIN dir d ON d.id=f.dir_id "
                              "JOIN volume v ON v.id=f.volume_id LEFT JOIN content c ON c.id=f.content_id")
    out = {}
    for r in rows:
        rel = (r["path_raw"] + b"/" + r["name_raw"]) if r["path_raw"] else r["name_raw"]
        out[(r["label"], os.fsdecode(rel))] = r
    return out


def test_full_scan_matches_ground_truth(worker, dataset):
    before = generator.checksum_tree(dataset.drives_dir)
    scan_everything(worker, dataset)
    conn = worker.conn
    states = db.fetch_all(conn, "SELECT kind, state, summary, error FROM job")
    assert all(s["state"] == "done" for s in states), states

    idx = catalog_index(conn)
    problems = []
    for e in dataset.entries:
        if e.type == "dir":
            continue
        row = idx.get((e.drive, e.path))
        if e.expect == "absent":
            if row is not None:
                problems.append(f"should not be cataloged: {e.drive}/{e.path}")
            continue
        if row is None:
            problems.append(f"missing from catalog: {e.drive}/{e.path}")
            continue
        if e.expect == "catalog":
            if row["flags"] & NOT_CONTENT:
                problems.append(f"unexpected flags {Flags(row['flags'])!r}: {e.drive}/{e.path}")
            if row["hash_state"] != "full" or row["digest"].hex() != e.blake3:
                problems.append(f"wrong or missing hash: {e.drive}/{e.path} ({row['hash_state']})")
        else:
            want = EXPECT_FLAG.get(e.expect)
            if want and not row["flags"] & want:
                problems.append(f"expected {e.expect}: {e.drive}/{e.path} got {Flags(row['flags'])!r}")
            if e.expect == "hardlink_dup" and (row["digest"] is None or row["digest"].hex() != e.blake3):
                problems.append(f"hard link didn't get the content hash: {e.drive}/{e.path}")
    assert not problems, "\n".join(problems)

    # Junk and trash folders were recorded but not entered.
    dirs = {(r["label"], r["path"]): r["scan_state"] for r in db.fetch_all(
        conn, "SELECT d.path, d.scan_state, v.label FROM dir d JOIN volume v ON v.id=d.volume_id")}
    assert dirs[("wd2014", "$RECYCLE.BIN")] == "trash"
    assert dirs[("wd2014", "System Volume Information")] == "junk"
    assert dirs[("lacie", ".Spotlight-V100")] == "junk"

    # Exact duplicates found = exact duplicates planted (100%, no extras).
    found = {}
    for (label, path), r in idx.items():
        if r["content_id"] and not r["flags"] & (NOT_CONTENT | Flags.HARDLINK_DUP):
            found.setdefault(r["digest"].hex(), set()).add((label, path))
    found = {h: v for h, v in found.items() if len(v) > 1}
    truth = {h: set(v) for h, v in dataset.duplicate_groups().items()}
    # lexar2 shares a serial with lexar; it is registered as its own drive here.
    assert found == truth

    # Nothing on the drives changed.
    assert generator.checksum_tree(dataset.drives_dir) == before


def test_unicode_and_traps(worker, dataset):
    scan_everything(worker, dataset)
    conn = worker.conn
    idx = catalog_index(conn)
    nfc = unicodedata.normalize("NFC", "unicode/Résumé.txt")
    nfd = unicodedata.normalize("NFD", "unicode/Résumé.txt")
    a, b = idx[("ext4usb", nfc)], idx[("ext4usb", nfd)]
    assert a["name"] == b["name"] == unicodedata.normalize("NFC", "Résumé.txt")
    assert a["name_raw"] != b["name_raw"]
    # Same size and same first/last 64 KiB, but different content.
    ta, tb = idx[("ext4usb", "traps/trap_a.bin")], idx[("seagate2012", "traps/trap_b.bin")]
    assert ta["partial_hash"] == tb["partial_hash"]
    assert ta["content_id"] != tb["content_id"]
    # NFD-named file on the Mac drive equals the NFC one on wd2014: same content, same display name.
    mac = idx[("lacie", unicodedata.normalize("NFD", "Documents/Café menu.txt"))]
    win = idx[("wd2014", "Documents/Café menu.txt")]
    assert mac["content_id"] == win["content_id"] and mac["name"] == win["name"]


def test_system_drive_profiles(worker, dataset):
    scan_everything(worker, dataset)
    vols = {v["label"]: v for v in db.fetch_all(worker.conn, "SELECT * FROM volume")}
    assert vols["oldlaptop"]["profile"] == "windows_system"
    assert vols["macbook"]["profile"] == "macos_system"
    assert vols["wd2014"]["profile"] is None
    assert vols["oldlaptop"]["skipped_bytes"] > 0


def test_unique_bytes(worker, dataset):
    scan_everything(worker, dataset)
    vols = {v["label"]: v for v in db.fetch_all(worker.conn, "SELECT * FROM volume")}
    # Everything on the backup drive also exists elsewhere, except its trap and same-size files
    # (and the photo re-saved for the web, whose bytes are its own).
    seagate_unique = sum(e.size for e in dataset.entries_for("seagate2012")
                         if e.path.startswith(("traps/", "Backup old/web/")))
    assert vols["seagate2012"]["unique_bytes"] == seagate_unique
    assert vols["seagate2012"]["unique_estimate"] == 0
    assert vols["wd2014"]["unique_bytes"] > 0


def test_a_drive_whose_mount_changed_during_a_scan_is_listed_again(worker, dataset, monkeypatch):
    """Unplugged, or its mount gone (and maybe back) while it was listed: some folders may have been
    listed from the empty folder a mount leaves behind. No file is taken as gone from that: the
    scan waits for the drive and lists it all again."""
    from archivist.jobs.context import JobContext
    plug_all(dataset)
    conn = worker.conn
    vid = next(iter(register_attached(worker).values()))
    queue_job(conn, "inventory", vid)
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads, timeout=60)

    def count():
        return conn.execute("SELECT count(*) FROM file WHERE volume_id=?", (vid,)).fetchone()[0]

    files, rev = count(), conn.execute("SELECT scan_rev FROM volume WHERE id=?", (vid,)).fetchone()[0]
    assert files
    real, calls = JobContext.drive_present, []

    def drive_present(self):
        calls.append(1)
        return False if len(calls) == 1 else real(self)

    monkeypatch.setattr(JobContext, "drive_present", drive_present)
    jid = queue_job(conn, "inventory", vid)
    # It stops as the drive's mount changed, and (resuming by itself, as it does by default when
    # the drive is there) lists the whole drive again under a new number.
    run_until(worker, lambda: conn.execute("SELECT state FROM job WHERE id=?", (jid,)).fetchone()[0] == "done"
              and not worker.threads, timeout=60)
    assert len(calls) == 2 and count() == files
    assert conn.execute("SELECT count(*) FROM event WHERE code='job_waiting' AND job_id=?", (jid,)).fetchone()[0] == 1
    assert conn.execute("SELECT scan_rev FROM volume WHERE id=?", (vid,)).fetchone()[0] == rev + 2
