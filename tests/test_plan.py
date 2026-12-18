"""Phase 6: the copy plan on the simulated drives, scanned and decided by the real worker.

Where each kept file goes, that nothing is lost, that every path is safe for NTFS and
unique ignoring capitals, that files already in the archive keep their place, and that
a plan is rebuilt when what it was built from changes.
"""

import json
import sqlite3

import pytest

from archivist import db, settings
from archivist.catalog import NOT_CONTENT
from archivist.config import Config
from archivist.jobs.queue import queue_job
from archivist.plan import build
from archivist.plan.job import stale
from archivist.plan.names import safe_name
from archivist.util import now_iso
from archivist.web import plan as plan_views
from tests.conftest import copy_dataset, jobs_idle, register_attached, run_until
from tests.test_scan_e2e import catalog_index, plug_all

NC = int(NOT_CONTENT)
WINDOWS = set('<>:"/\\|?*')


@pytest.fixture(scope="module")
def decided(dataset_template, tmp_path_factory):
    from archivist.worker import Worker
    tmp = tmp_path_factory.mktemp("plan")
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
        # Scans, then the duplicate search, which also decides what to keep.
        run_until(w, lambda: jobs_idle(w.conn) and not w.threads and build.ready(w.conn) is None, timeout=300)
        jobs = db.fetch_all(w.conn, "SELECT kind, state, error FROM job")
        assert all(j["state"] == "done" for j in jobs), jobs
        yield w, ds, tmp, cfg
    finally:
        w.stopping.set()
        for t in list(w.threads.values()):
            t.join(10)


@pytest.fixture(scope="module")
def planned(decided):
    w, ds, tmp, _ = decided
    # Nothing is planned until you ask for the first plan.
    w.schedule()
    assert not stale(w.conn) and not w.conn.execute("SELECT 1 FROM job WHERE kind='plan'").fetchone()
    queue_job(w.conn, "plan")
    run_until(w, lambda: jobs_idle(w.conn) and not w.threads, timeout=60)
    job = db.fetch_one(w.conn, "SELECT state, summary, error FROM job WHERE kind='plan'")
    assert job["state"] == "done", job
    assert "Plan ready" in job["summary"] and "Plan page" in job["summary"]
    pid = w.conn.execute("SELECT id FROM plan WHERE state='ready'").fetchone()[0]
    return w.conn, ds, pid, catalog_index(w.conn)


def _items(conn, pid):
    return db.fetch_all(conn, "SELECT * FROM plan_item WHERE plan_id=? ORDER BY dest_path", (pid,))


def _paths(conn, pid):
    return {r["dest_path"] for r in _items(conn, pid)}


def _copy(conn, tmp_path) -> sqlite3.Connection:
    """A separate copy of the catalog, for tests that change it."""
    path = tmp_path / "copy.db"
    out = sqlite3.connect(path)
    conn.backup(out)
    out.close()
    return db.open_catalog(path)


def _summary(conn, pid):
    row = conn.execute("SELECT summary, preflight FROM plan WHERE id=?", (pid,)).fetchone()
    return json.loads(row[0]), json.loads(row[1])


# ── nothing lost ───────────────────────────────────────────────────────────────
def test_every_file_found_is_archived_or_left_out_for_a_reason(planned):
    conn, ds, pid, idx = planned
    in_plan = {r["content_id"] for r in _items(conn, pid)}
    better = dict(conn.execute("SELECT content_id, better_id FROM outcome WHERE action='drop'").fetchall())
    player = {r[0] for r in conn.execute("SELECT content_id FROM music_extra WHERE role IN ('player_db', 'player_art')")}
    missing = []
    for e in ds.entries:
        if e.type != "file" or e.expect != "catalog":
            continue
        row = idx[(e.drive, e.path)]
        cid = row["content_id"]
        assert cid, (e.drive, e.path)
        if cid in in_plan or cid in player:
            continue
        if better.get(cid) in in_plan:
            continue
        missing.append(f"{e.drive}: {e.path}")
    assert not missing, "\n".join(missing)
    assert build.unaccounted(conn, build.Builder(conn).run()) == []
    _, pre = _summary(conn, pid)
    assert not [c for c in pre if c["level"] == "error"], pre


def test_each_content_is_archived_once_except_where_it_must_be_kept_twice(planned):
    conn, _, pid, _ = planned
    twice = conn.execute(
        "SELECT p.content_id, count(*) FROM plan_item p JOIN content c ON c.id=p.content_id WHERE p.plan_id=? "
        "AND c.size > 0 GROUP BY p.content_id HAVING count(*) > 1", (pid,)).fetchall()
    for cid, n in twice:
        rows = db.fetch_all(conn, "SELECT p.dest_path, f.atomic_item_id FROM plan_item p JOIN file f ON f.id=p.file_id "
                                  "WHERE p.plan_id=? AND p.content_id=?", (pid, cid))
        # A library or app is copied whole, even what's also loose elsewhere; covers go with each album.
        loose = [r for r in rows if r["atomic_item_id"] is None and not r["dest_path"].startswith("Music/")]
        assert len(loose) <= 1, rows


# ── where things go ────────────────────────────────────────────────────────────
def test_documents_keep_their_folders(planned):
    conn, _, pid, _ = planned
    paths = _paths(conn, pid)
    for p in ["Files/wd2014/Documents/Finance/Budget 2008.xls",
              "Files/wd2014/Work/Clients/Acme/Invoice 01.pdf",
              "Files/oldlaptop/Documents and Settings/Owner/My Documents/Letter to bank.doc",
              "Files/wd2014/Lightroom/Lightroom Catalog.lrcat",
              "Files/ext4usb/unicode/🎉 party.txt",
              "Files/wd2014/empty.txt"]:
        assert p in paths, p
    # Every document not renamed, and not in a folder that's a copy of another, is at its own path.
    labels = build.labels(conn)
    parent = dict(conn.execute("SELECT id, parent_id FROM dir").fetchall())
    merged = {r[0] for r in conn.execute("SELECT m.ref_id FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
                                         "WHERE g.kind='folder' AND m.decision='drop' AND m.merge_into IS NOT NULL")}

    def in_merged(d):
        while d is not None:
            if d in merged:
                return True
            d = parent.get(d)
        return False

    checked = 0
    for r in db.fetch_all(conn, "SELECT p.dest_path, f.volume_id, f.name, f.dir_id, d.path FROM plan_item p "
                                "JOIN file f ON f.id=p.file_id JOIN dir d ON d.id=f.dir_id WHERE p.plan_id=? "
                                "AND p.section='files' AND p.renamed IS NULL", (pid,)):
        if not in_merged(r["dir_id"]):
            assert r["dest_path"] == "/".join(x for x in ["Files", labels[r["volume_id"]], r["path"], r["name"]] if x)
            checked += 1
    assert checked > 50


def test_copies_of_folders_join_the_kept_folder(planned):
    conn, _, pid, _ = planned
    paths = _paths(conn, pid)
    # The work folder exists three times (once renamed and flattened): archived once, from wd2014.
    assert len([p for p in paths if p.endswith("/Invoice 01.pdf")]) == 3          # Acme, Birch, Corvo
    assert not [p for p in paths if p.startswith("Files/seagate2012/Work") or "Work backup 2012" in p]
    # Holiday 2010 is on two drives, each with a photo the other lacks: one folder with all 13.
    holiday = sorted(p for p in paths if "/Holiday 2010/" in p)
    assert holiday == [f"Photos/2010/Holiday 2010/P{n}.JPG" for n in range(1000, 1013)]


def test_libraries_are_copied_whole_once(planned):
    conn, _, pid, _ = planned
    paths = _paths(conn, pid)
    lib = "Files/lacie/Pictures/iPhoto Library.photolibrary/"
    inside = sorted(p[len(lib):] for p in paths if p.startswith(lib))
    assert inside == ["AlbumData.xml"] + [f"Masters/2011/08/14/DSCN{n:04d}.JPG" for n in range(870, 875)]
    assert not [p for p in paths if "macbook" in p and "iPhoto Library" in p]
    s, _ = _summary(conn, pid)
    assert s["left_out"]["identical_item"] == 6


def test_photos_are_filed_by_year_and_folder(planned):
    conn, _, pid, _ = planned
    paths = _paths(conn, pid)
    for p in ["Photos/2009/Christmas 2009/IMG_0401.JPG", "Photos/2011/Lake 2011/DSCN0885.JPG",
              "Photos/2012/Soccer 2012/IMG_2004.JPG", "Photos/2008/2008-06 camera import/DSC00001.JPG",
              "Photos/2008/2008-06 camera import (lexar2)/DSC00031.JPG"]:
        assert p in paths, p
    # A photo's companions stay with it: raw + JPEG + sidecar, and a live photo's clip and edit.
    stem = "Photos/2013/RAW 2013/IMG_3001"
    assert {f"{stem}.DNG", f"{stem}.JPG", f"{stem}.xmp"} <= paths
    assert {"Photos/2015/Live/IMG_5001.JPG", "Photos/2015/Live/IMG_5001.MOV", "Photos/2015/Live/IMG_E5001.JPG"} <= paths
    # The same file name, a different picture: both kept, in their own folders.
    assert "Photos/2011/photos for printing/DSCN0877.jpg" in paths


def test_damaged_files_go_to_quarantine_or_are_flagged(planned):
    conn, _, pid, _ = planned
    labels = build.labels(conn)
    items = {r["content_id"]: r for r in _items(conn, pid)}
    quarantined = [r[0] for r in conn.execute("SELECT content_id FROM outcome WHERE action='quarantine'")]
    assert quarantined
    for cid in quarantined:
        it = items[cid]
        f = db.fetch_one(conn, "SELECT f.volume_id, f.name, d.path FROM file f JOIN dir d ON d.id=f.dir_id WHERE f.id=?",
                         (it["file_id"],))
        assert it["section"] == "quarantine"
        assert it["dest_path"] == "/".join(x for x in ["_Quarantine", labels[f["volume_id"]], f["path"], f["name"]] if x)
    assert "_Quarantine/ext4usb/recovered/damaged/header gone.jpg" in {items[c]["dest_path"] for c in quarantined}
    for (cid,) in conn.execute("SELECT content_id FROM outcome WHERE action='keep_flagged'"):
        assert items[cid]["flagged"] == 1 and items[cid]["section"] != "quarantine"
    s, pre = _summary(conn, pid)
    assert s["quarantine"] == len(quarantined)
    assert any(c["key"] == "quarantine" for c in pre)


def test_left_out_files_are_counted(planned):
    conn, _, pid, _ = planned
    s, pre = _summary(conn, pid)
    lo = s["left_out"]
    for flag, key in ((1, "junk"), (2, "system"), (8, "shortcut"), (16, "placeholder"), (256, "special")):
        n = conn.execute("SELECT count(*) FROM file WHERE (flags & ?)<>0", (flag,)).fetchone()[0]
        assert lo.get(key, 0) == n, key
    drops = conn.execute("SELECT count(*) FROM outcome WHERE action='drop'").fetchone()[0]
    assert lo["duplicate"] == drops
    assert {c["key"] for c in pre} >= {"space", "duplicates", "skipped", "renamed_windows", "renamed_clash"}


# ── names ──────────────────────────────────────────────────────────────────────
def _check_paths(paths):
    seen, dirs = {}, set()
    for p in paths:
        assert p.split("/", 1)[0] in ("Music", "Photos", "Files", "_Quarantine"), p
        key = p.casefold()
        assert key not in seen, (p, seen.get(key))
        seen[key] = p
        segs = p.split("/")
        for i, seg in enumerate(segs):
            assert seg and safe_name(seg)[0] == seg, (p, seg)
            assert not WINDOWS & set(seg) and not seg.endswith((".", " ")), p
        for i in range(1, len(segs)):
            dirs.add("/".join(segs[:i]).casefold())
    clash = dirs & set(seen)
    assert not clash, clash               # a file named like a folder
    assert not {r.casefold() for r in build.RESERVED} & set(seen)


def test_every_path_is_safe_and_unique(planned):
    conn, _, pid, _ = planned
    _check_paths(_paths(conn, pid))
    s, _ = _summary(conn, pid)
    assert s["renamed"] == {"windows": 5, "clash": 2}
    ex = {e["to"].rsplit("/", 1)[1] for e in s["renamed_examples"]["windows"]}
    assert "CON_.txt" in ex
    assert {e["to"].rsplit("/", 1)[1] for e in s["renamed_examples"]["clash"]} == {"report (2).txt", "Résumé (2).txt"}


@pytest.mark.parametrize("layout", ["date", "origin"])
def test_other_photo_layouts(planned, layout, tmp_path):
    conn = _copy(planned[0], tmp_path)
    settings.put(conn, "photo_layout", layout)
    pid = build.build_plan(conn)
    paths = _paths(conn, pid)
    _check_paths(paths)
    assert build.unaccounted(conn, build.Builder(conn).run()) == []
    if layout == "date":
        assert "Photos/2009/2009-12/IMG_0401.JPG" in paths
        # A live photo and its clip and edit share the still picture's date.
        assert {"Photos/2015/2015-06/IMG_5001.JPG", "Photos/2015/2015-06/IMG_5001.MOV",
                "Photos/2015/2015-06/IMG_E5001.JPG"} <= paths
    else:
        assert "Photos/wd2014/My Pictures/2009/Christmas 2009/IMG_0401.JPG" in paths
        assert "Photos/wd2014/My Pictures/RAW 2013/IMG_3001.xmp" in paths
    assert len(paths) == len(_paths(planned[0], planned[2]))


def test_folder_sums_add_up(planned):
    conn, _, pid, _ = planned
    items = _items(conn, pid)
    s, _ = _summary(conn, pid)
    assert s["files"] == len(items) and s["bytes"] == sum(i["size"] for i in items)
    folders = {r["path"]: r for r in db.fetch_all(conn, "SELECT * FROM plan_folder WHERE plan_id=?", (pid,))}
    assert folders[""]["files"] == len(items) and folders[""]["new_files"] == s["new_files"]
    for path, f in folders.items():
        under = [i for i in items if path == "" or i["dest_path"].startswith(path + "/")]
        assert f["files"] == len(under) and f["bytes"] == sum(i["size"] for i in under), path
        if path:
            assert f["parent"] in folders
    for i in items:
        assert i["dest_dir"] == i["dest_path"].rpartition("/")[0] and i["dest_dir"] in folders


# ── files already in the archive ───────────────────────────────────────────────
def _archived(conn, vol, path, cid, size=1):
    conn.execute("INSERT INTO archive_file (volume_id, dest_path, content_id, blake3, size, kind, copied_at, verified_at) "
                 "VALUES (?,?,?,?,?, 'copy', ?, ?)", (vol, path, cid, b"x" * 32, size, now_iso(), now_iso()))


def test_files_already_archived_keep_their_place(planned, tmp_path):
    conn0, _, pid0, idx = planned
    conn = _copy(conn0, tmp_path)
    vol = conn.execute("INSERT INTO volume (label, role, fs_type, created_at) VALUES ('Archive', 'destination', 'ntfs', ?)",
                       (now_iso(),)).lastrowid
    old = {r["dest_path"]: r for r in _items(conn, pid0)}
    budget = old["Files/wd2014/Documents/Finance/Budget 2008.xls"]["content_id"]
    xmas = old["Photos/2009/Christmas 2009/IMG_0401.JPG"]["content_id"]
    notes = old["Files/kingston/notes.txt"]["content_id"]
    # Archived by an earlier plan, at places this plan wouldn't choose now...
    _archived(conn, vol, "Files/old pc/Budget 2008.xls", budget)
    _archived(conn, vol, "Photos/2009/Xmas at home/IMG_0401.JPG", xmas)
    # ...and a file that isn't on any drive now, where a new file would go.
    _archived(conn, vol, "Files/kingston/notes.txt", None)
    pid = build.build_plan(conn)
    items = {r["dest_path"]: r for r in _items(conn, pid)}
    assert items["Files/old pc/Budget 2008.xls"]["pinned"] == 1
    assert "Files/wd2014/Documents/Finance/Budget 2008.xls" not in items
    # The rest of that photo folder joins the folder already in the archive.
    assert items["Photos/2009/Xmas at home/IMG_0401.JPG"]["pinned"] == 1
    assert items["Photos/2009/Xmas at home/IMG_0402.JPG"]["pinned"] == 0
    assert not [p for p in items if p.startswith("Photos/") and "/Christmas 2009/" in p]
    # A new file never takes an archived file's name.
    assert items["Files/kingston/notes (2).txt"]["content_id"] == notes
    assert items["Files/kingston/notes (2).txt"]["renamed"] == "clash"
    _check_paths(set(items) | {"Files/kingston/notes.txt"})
    s, pre = _summary(conn, pid)
    assert s["new_files"] == s["files"] - 2
    assert any(c["key"] == "pinned" for c in pre)
    folders = {r["path"]: r for r in db.fetch_all(conn, "SELECT * FROM plan_folder WHERE plan_id=?", (pid,))}
    assert folders["Photos/2009/Xmas at home"]["new_files"] == folders["Photos/2009/Xmas at home"]["files"] - 1


def test_the_plan_says_how_many_archive_disks_it_needs(planned, tmp_path):
    from archivist.archive import pack
    conn = _copy(planned[0], tmp_path)
    pid = build.build_plan(conn)
    summary, pre = _summary(conn, pid)
    assert pre[0]["key"] == "space" and pre[0]["level"] == "warn"           # no archive disk yet
    assert [d["no"] for d in summary["disks"]] == [1]                       # it all fits on one 1 TB disk
    # Archive disk 1 is registered, with room for about half of what's new.
    settings.put(conn, "dest_margin_percent", 0)
    settings.put(conn, "dest_margin_gb", 0)
    settings.put(conn, "archive_disk_gb", 1)       # disks still to add: 1 GB (else: like the last one registered)
    half = summary["new_bytes"] // 2
    total = half                                    # a disk with room for exactly half, once its own files are kept
    while pack.usable(conn, total, summary["files"]) < half:
        total += half - pack.usable(conn, total, summary["files"])
    conn.execute("INSERT INTO volume (label, role, fs_type, set_no, size_bytes, fs_bytes, free_bytes, created_at) "
                 "VALUES ('Archive 1', 'destination', 'ntfs', 1, ?, ?, ?, ?)", (total, total, total, now_iso()))
    pid = build.build_plan(conn)
    summary, pre = _summary(conn, pid)
    disks = summary["disks"]
    assert [d["no"] for d in disks] == [1, 2]
    assert 0 < disks[0]["new_bytes"] <= half
    assert disks[0]["new_bytes"] + disks[1]["new_bytes"] == summary["new_bytes"]
    assert disks[0]["parts"][0]["top"] == "Music"                          # the archive starts with Music
    space = next(c for c in pre if c["key"] == "space")
    assert space["level"] == "info" and space["title"] == "1 more archive disk needed", space
    # The disks fill in order: everything on disk 1 comes before everything on disk 2.
    rows = conn.execute("SELECT dest_path, disk_no FROM plan_item WHERE plan_id=?", (pid,)).fetchall()
    order = [no for _, no in sorted(rows, key=lambda r: pack.sort_key(r[0]))]
    assert order == sorted(order) and set(order) == {1, 2}
    # More disks needed doesn't stop the plan being approved: copying asks for them.
    card = plan_views.overview(conn)["plan"]
    assert card["id"] == pid and card["can_approve"], card["why_not"]
    assert [d["registered"] for d in card["summary"]["disks"]] == [True, False]
    # A file bigger than a whole disk can't be copied to disks that size: said, but not blocking.
    settings.put(conn, "dest_margin_gb", 10000)
    pid = build.build_plan(conn)
    summary, pre = _summary(conn, pid)
    big = next(c for c in pre if c["key"] == "too_big")
    assert big["level"] == "warn" and summary["too_big"] == summary["new_files"]
    assert conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND disk_no IS NULL", (pid,)).fetchone()[0] \
        == summary["too_big"]
    assert conn.execute("SELECT count(*) FROM plan").fetchone()[0] == 1   # only the latest unapproved plan is kept
    assert plan_views.overview(conn)["plan"]["can_approve"]


def test_an_approved_plan_is_laid_out_again_on_a_bigger_archive_disk(planned, tmp_path, monkeypatch):
    """Approved while disks were taken to be small (1 TB, say), then a 4 TB disk is registered:
    the plan shows everything on it at once, not only once copying reaches it."""
    from archivist.archive import pack
    from archivist.copy import control
    conn = _copy(planned[0], tmp_path)
    settings.put(conn, "dest_margin_percent", 0)
    settings.put(conn, "dest_margin_gb", 0)
    assert control.refit(conn) is None                                     # no approved plan: nothing to do
    pid = build.build_plan(conn)
    summary, _ = _summary(conn, pid)
    third = summary["new_bytes"] // 3
    small = third
    while pack.usable(conn, small, summary["files"]) < third:
        small += third - pack.usable(conn, small, summary["files"])
    with monkeypatch.context() as m:
        m.setattr(pack, "new_disk_bytes", lambda conn: small)
        pid = build.build_plan(conn)
        assert len(_summary(conn, pid)[0]["disks"]) >= 2
        plan_views.approve(conn, pid)
    card = plan_views.overview(conn)["plan"]
    assert card["state"] == "approved" and len(card["summary"]["disks"]) >= 2
    big = 50 * summary["new_bytes"]
    conn.execute("INSERT INTO volume (label, role, fs_type, set_no, size_bytes, fs_bytes, free_bytes, created_at) "
                 "VALUES ('Archive 1', 'destination', 'ntfs', 1, ?, ?, ?, ?)", (big, big, big, now_iso()))
    out = control.refit(conn)
    assert out["moved"] > 0 and out["too_big"] == 0
    assert {r[0] for r in conn.execute("SELECT disk_no FROM plan_item WHERE plan_id=?", (pid,))} == {1}
    card = plan_views.overview(conn)["plan"]
    assert [(d["no"], d["label"]) for d in card["summary"]["disks"]] == [(1, "Archive 1")]
    space = next(c for c in card["preflight"] if c["key"] == "space")
    assert space["title"] == "Fits on your archive disks", space
    assert "now needs 1 archive disk." in conn.execute(
        "SELECT message FROM event WHERE code='plan_refit'").fetchone()[0]
    assert control.refit(conn) is None                                     # done until the disks change again

    # Room kept free in Settings that no disk can give: the files are left without a disk (as a
    # plan being made leaves them), not failed, and are placed again once it's put back.
    n = conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND pinned=0", (pid,)).fetchone()[0]
    settings.put(conn, "dest_margin_gb", 10000)
    assert control.refit(conn)["too_big"] == n
    assert not conn.execute("SELECT 1 FROM plan_item WHERE plan_id=? AND copy_state IS NOT NULL", (pid,)).fetchone()
    card = plan_views.overview(conn)["plan"]
    assert next(c for c in card["preflight"] if c["key"] == "too_big")["count"] == n
    settings.put(conn, "dest_margin_gb", 0)
    assert control.refit(conn)["moved"] == n
    assert {r[0] for r in conn.execute("SELECT disk_no FROM plan_item WHERE plan_id=?", (pid,))} == {1}
    card = plan_views.overview(conn)["plan"]
    assert not [c for c in card["preflight"] if c["key"] == "too_big"] and card["summary"]["too_big"] == 0

    # Once copying has reached a disk, that disk is left to it: it knows what still fits (it
    # may have said it's full). Only the disks after it are laid out again.
    first = conn.execute("SELECT min(id) FROM plan_item WHERE plan_id=? AND pinned=0", (pid,)).fetchone()[0]
    conn.execute("UPDATE plan_item SET copy_state='done' WHERE id=?", (first,))
    conn.execute("UPDATE volume SET free_bytes=0 WHERE set_no=1")
    settings.put(conn, "archive_disk_gb", 1)
    assert control.refit(conn) == {"moved": 0, "too_big": 0}
    assert {r[0] for r in conn.execute("SELECT disk_no FROM plan_item WHERE plan_id=?", (pid,))} == {1}


def test_room_left_on_a_disk_copying_moved_past_is_used(planned, tmp_path):
    """Copying reached archive disk 1 while its mount had gone, so the room measured for it was
    the system disk's (about 46 GB of a 4 TB disk): it filled that much, called the disk done
    and asked for disk 2. Once the disk's real room is known, what's waiting for disk 2 goes on
    disk 1 after all; files failed only for how things stood are decided again; drives
    no longer needed say why they're taken off the queue."""
    from archivist.copy import control, cover
    conn = _copy(planned[0], tmp_path)
    settings.put(conn, "dest_margin_percent", 0)
    settings.put(conn, "dest_margin_gb", 0)
    pid = build.build_plan(conn)
    plan_views.approve(conn, pid)
    big = 4 * 10 ** 12
    vid = conn.execute("INSERT INTO volume (label, role, fs_type, set_no, size_bytes, fs_bytes, free_bytes, created_at) "
                       "VALUES ('Archive 1', 'destination', 'ntfs', 1, ?, ?, ?, ?)", (big, big, big, now_iso())).lastrowid
    control.refit(conn)
    settings.put(conn, "dry_run", False)
    ids = [r[0] for r in conn.execute("SELECT id FROM plan_item WHERE plan_id=? AND pinned=0 ORDER BY dest_path", (pid,))]
    assert len(ids) > 10
    done, rest = ids[:5], ids[5:]
    marks = ",".join("?" * len(done))
    conn.execute(f"UPDATE plan_item SET copy_state='done', disk_no=1 WHERE id IN ({marks})", done)
    marks = ",".join("?" * len(rest))
    conn.execute(f"UPDATE plan_item SET disk_no=2 WHERE id IN ({marks})", rest)
    conn.execute("UPDATE plan_item SET copy_state='failed', error=?, disk_no=NULL WHERE id=?", (control.TOO_BIG, rest[0]))
    conn.execute("UPDATE plan_item SET copy_state='failed', error=? WHERE id=?", (control.NO_SOURCE, rest[1]))
    conn.execute("UPDATE plan_item SET copy_state='failed', error='Reading it failed twice: Input/output error.' "
                 "WHERE id=?", (rest[2],))
    conn.execute("UPDATE volume SET free_bytes=? WHERE id=?", (big - 10 ** 9, vid))
    spare = conn.execute("INSERT INTO volume (label, role, fs_type, created_at) VALUES ('Spare', 'source', 'ntfs', ?)",
                         (now_iso(),)).lastrowid
    for k, v in (("copy_plan_id", pid), ("copy_disk", 2)):
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (k, str(v)))
    conn.execute("INSERT INTO job (kind, volume_id, state, pause_reason, created_at) "
                 "VALUES ('copy', ?, 'waiting_for_drive', 'destination', ?)", (spare, now_iso()))
    assert cover.current_disk(conn, pid) == 2

    out = control.reclaim(conn)
    assert out and out["moved"] >= len(rest) - 2 and out["freed"] == 2, out
    assert cover.current_disk(conn, pid) == 1
    assert not conn.execute("SELECT 1 FROM plan_item WHERE plan_id=? AND disk_no=2 AND copy_state IS NULL",
                            (pid,)).fetchone()
    states = dict(conn.execute("SELECT id, coalesce(copy_state, 'todo') FROM plan_item WHERE id IN (?, ?, ?)",
                               rest[:3]).fetchall())
    assert states[rest[0]] == "todo" and states[rest[2]] == "failed", states
    assert states[rest[1]] in ("todo", "failed")      # decided again: failed only if no drive has it
    msg = conn.execute("SELECT message FROM event WHERE code='plan_reclaimed'").fetchone()[0]
    assert "Archive disk 1 “Archive 1” has far more room" in msg and "disk 2 isn't needed yet" in msg, msg
    assert conn.execute("SELECT value FROM meta WHERE key='copy_disk'").fetchone()[0] == "1"
    job = db.fetch_one(conn, "SELECT state, summary FROM job WHERE volume_id=?", (spare,))
    assert job["state"] == "cancelled" and "Not needed for archive disk 1" in job["summary"], job
    dropped = conn.execute("SELECT message FROM event WHERE code='copy_dropped'").fetchone()[0]
    assert "“Spare” isn't needed for archive disk 1" in dropped and "you didn't cause it" in dropped, dropped
    assert conn.execute("SELECT count(*) FROM job WHERE kind='copy' AND state='queued'").fetchone()[0] >= 1
    assert control.reclaim(conn) is None                                  # nothing more to take back

    # A disk copying left behind with only a few files' worth of room is left alone...
    conn.execute("UPDATE plan_item SET disk_no=2 WHERE plan_id=? AND pinned=0 AND copy_state IS NULL", (pid,))
    conn.execute("UPDATE meta SET value='2' WHERE key='copy_disk'")
    conn.execute("UPDATE volume SET free_bytes=? WHERE id=?", (2 ** 30, vid))
    assert control.reclaim(conn) is None and cover.current_disk(conn, pid) == 2
    # ...and so is one with room, once copying has put files on the next disk.
    first = conn.execute("SELECT min(id) FROM plan_item WHERE plan_id=? AND disk_no=2 AND copy_state IS NULL",
                         (pid,)).fetchone()[0]
    conn.execute("UPDATE plan_item SET copy_state='done' WHERE id=?", (first,))
    conn.execute("UPDATE volume SET free_bytes=? WHERE id=?", (big - 10 ** 9, vid))
    assert control.reclaim(conn) is None and cover.current_disk(conn, pid) == 2
    # Paused by you: the files go back on disk 1, but nothing starts until you press Resume.
    conn.execute("UPDATE plan_item SET copy_state=NULL WHERE id=?", (first,))
    conn.execute("UPDATE volume SET free_bytes=? WHERE id=?", (big - 2 * 10 ** 9, vid))   # measured again
    conn.execute("UPDATE job SET state='paused', pause_reason='user' WHERE kind='copy' AND state='queued'")
    paused = conn.execute("SELECT count(*) FROM job WHERE state='paused'").fetchone()[0]
    assert control.reclaim(conn) and cover.current_disk(conn, pid) == 1
    assert conn.execute("SELECT count(*) FROM job WHERE state='paused'").fetchone()[0] == paused
    assert not conn.execute("SELECT 1 FROM job WHERE state='queued'").fetchone()
    # A disk copying found full stays done, whatever free space it shows (out of room for new
    # files before out of bytes).
    conn.execute("UPDATE plan_item SET disk_no=2 WHERE plan_id=? AND pinned=0 AND copy_state IS NULL", (pid,))
    conn.execute("UPDATE meta SET value='2' WHERE key='copy_disk'")
    conn.execute("UPDATE volume SET free_bytes=? WHERE id=?", (big - 3 * 10 ** 9, vid))
    control.mark_full(conn, pid, 1)
    assert control.full_disks(conn, pid) == {1}
    assert control.reclaim(conn) is None and cover.current_disk(conn, pid) == 2


def test_a_drive_is_only_marked_unable_for_the_disk_its_job_copied_to(planned, tmp_path):
    """A drive's job for archive disk 1 ended just as disk 1 had nothing more to copy, so the
    disk being filled was already disk 2: the drive was marked as unable to give everything on
    disk 2 it was the drive for, although it was never asked for any of it, and the files only
    it holds were listed as couldn't be copied (28,641 of them). Only the disk the job copied
    to counts; marks left by the fault are forgotten once; Resume asks for every drive needed."""
    from archivist.copy import control, cover
    conn = _copy(planned[0], tmp_path)
    pid = build.build_plan(conn)
    plan_views.approve(conn, pid)
    big = 4 * 10 ** 12
    for no in (1, 2):
        conn.execute("INSERT INTO volume (label, role, fs_type, set_no, size_bytes, fs_bytes, free_bytes, created_at) "
                     "VALUES (?, 'destination', 'ntfs', ?, ?, ?, ?, ?)", (f"Archive {no}", no, big, big, big, now_iso()))
    settings.put(conn, "dry_run", False)
    ids = [r[0] for r in conn.execute("SELECT id FROM plan_item WHERE plan_id=? AND pinned=0 ORDER BY dest_path", (pid,))]
    done, rest = ids[:5], ids[5:]
    conn.execute(f"UPDATE plan_item SET copy_state='done', disk_no=1 WHERE id IN ({','.join('?' * len(done))})", done)
    conn.execute(f"UPDATE plan_item SET disk_no=2 WHERE id IN ({','.join('?' * len(rest))})", rest)
    for k, v in (("copy_plan_id", pid), ("copy_disk", 1)):
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (k, str(v)))
    conn.execute("DELETE FROM meta WHERE key=?", (control.TRIES_CHECKED,))
    out = cover.assign(conn, pid)
    assert out["disk"] == 2 and out["drives"], out
    drive = out["drives"][0]["volume_id"]
    mine = out["drives"][0]["files"]
    failed_before = conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND copy_state='failed'",
                                 (pid,)).fetchone()[0]

    # The drive's job for disk 1 ends: nothing on disk 2 has been asked of it yet.
    control.after_drive(conn, pid, drive, 1)
    assert not conn.execute("SELECT 1 FROM plan_item WHERE plan_id=? AND tried IS NOT NULL", (pid,)).fetchone()
    assert conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND copy_state='failed'",
                        (pid,)).fetchone()[0] == failed_before
    assert conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND copy_state IS NULL AND source_volume_id=?",
                        (pid, drive)).fetchone()[0] == mine
    assert conn.execute("SELECT 1 FROM job WHERE kind='copy' AND volume_id=? AND state='queued'", (drive,)).fetchone()
    assert conn.execute("SELECT value FROM meta WHERE key='copy_disk'").fetchone()[0] == "2"

    # Its job for disk 2 ends with files still given to it: those weren't readable there after
    # all, so the next drive with a copy gets them (or, with none, they couldn't be copied).
    control.after_drive(conn, pid, drive, 2)
    marked = conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND instr(tried, ?) > 0",
                          (pid, f",{drive},")).fetchone()[0]
    assert marked == mine
    assert not conn.execute("SELECT 1 FROM plan_item WHERE plan_id=? AND copy_state IS NULL AND source_volume_id=?",
                            (pid, drive)).fetchone()

    # That is also what the fault left behind: marks with no failed attempt. Forgotten once,
    # while a file that really failed to read keeps its marks.
    real = conn.execute("SELECT id FROM plan_item WHERE plan_id=? AND instr(tried, ?) > 0 ORDER BY id LIMIT 2",
                        (pid, f",{drive},")).fetchall()
    conn.execute("UPDATE plan_item SET attempts=1, copy_state='failed', error='Reading it failed twice: Input/output "
                 "error.' WHERE id=?", (real[0][0],))
    conn.execute("UPDATE plan_item SET attempts=1, copy_state=NULL, error='Reading it failed: Input/output error.' "
                 "WHERE id=?", (real[1][0],))
    conn.execute("UPDATE job SET state='done' WHERE kind='finish'")       # disk 1's own files were written
    conn.execute("UPDATE job SET state='paused', pause_reason='user' WHERE kind='copy' AND state IN ('queued', "
                 "'waiting_for_drive')")
    conn.execute("UPDATE job SET state='cancelled' WHERE kind='copy' AND volume_id=?", (drive,))
    fixed = control.recheck_tries(conn)
    assert fixed and fixed["cleared"] == marked - 2, (fixed, marked)
    left = dict(conn.execute("SELECT id, tried FROM plan_item WHERE plan_id=? AND tried IS NOT NULL", (pid,)).fetchall())
    assert set(left) == {real[0][0], real[1][0]}, left
    assert conn.execute("SELECT copy_state FROM plan_item WHERE id=?", (real[0][0],)).fetchone()[0] == "failed"
    msg = conn.execute("SELECT message FROM event WHERE code='copy_tries_fixed'").fetchone()[0]
    assert f"{marked - 2:,} files were marked as unreadable on a drive that was never asked" in msg, msg
    assert "Nothing was read, written or lost" in msg
    # Paused: given to their drives again, but nothing starts until Resume...
    assert conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND copy_state IS NULL AND source_volume_id=?",
                        (pid, drive)).fetchone()[0] == mine - 2
    assert not conn.execute("SELECT 1 FROM job WHERE state='queued'").fetchone()
    assert control.recheck_tries(conn) is None                           # once only
    # ...which asks for every drive the disk needs, the one whose job was dropped too.
    paused = conn.execute("SELECT count(*) FROM job WHERE state='paused'").fetchone()[0]
    assert control.resume(conn) >= paused
    wanted = {d["volume_id"] for d in cover.assign(conn, pid)["drives"]}
    queued = {r[0] for r in conn.execute("SELECT volume_id FROM job WHERE kind='copy' AND state='queued'")}
    assert drive in queued and wanted <= queued, (wanted, queued)
    assert not conn.execute("SELECT 1 FROM job WHERE state='paused'").fetchone()
    # A job asked to pause that hasn't stopped yet just goes on.
    conn.execute("UPDATE job SET state='running', requested='pause' WHERE id=(SELECT min(id) FROM job WHERE "
                 "kind='copy' AND state='queued')")
    control.resume(conn)
    assert not conn.execute("SELECT 1 FROM job WHERE requested='pause'").fetchone()


def test_diagnose_reports_the_plan_disks_jobs_and_events(planned, tmp_path, capsys):
    from archivist import cli
    from archivist.diagnose import report
    conn = _copy(planned[0], tmp_path)
    pid = build.build_plan(conn)
    plan_views.approve(conn, pid)
    conn.execute("INSERT INTO volume (label, role, fs_type, set_no, size_bytes, fs_bytes, free_bytes, created_at) "
                 "VALUES ('Archive 1', 'destination', 'ntfs', 1, 4000000000000, 98000000000, 46000000000, ?)",
                 (now_iso(),))
    conn.execute("UPDATE plan_item SET copy_state='failed', error='It went wrong.', tried=',1,' WHERE id=(SELECT "
                 "min(id) FROM plan_item WHERE plan_id=? AND pinned=0)", (pid,))
    text = report(conn)
    for part in ("== Plan ==", f"Approved plan {pid}", "Files by archive disk:", "couldn't be copied",
                 "1 files", "It went wrong.", "(tried elsewhere): 1", "drives/1 ", "1 files, 1 of them with no failed",
                 "Marks from drives never asked, checked:", "== Archive disks ==", "Archive 1", "4.0 TB", "98.0 GB",
                 "== Drives ==", "== Jobs", "== Events", "== Mounted under /srv/archivist ==", "journalctl -u archivist-worker"):
        assert part in text, (part, text)
    # From the command line, reading the catalog only.
    data = tmp_path / "data"
    data.mkdir()
    conn.execute("VACUUM INTO ?", (str(data / "catalog.db"),))
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(f'data_dir = "{data}"\n')
    assert cli.main(["--config", str(cfg_file), "diagnose", "--events", "5"]) == 0
    out = capsys.readouterr().out
    assert f"Approved plan {pid}" in out and "== Events (latest 5" in out


# ── the Plan screen ────────────────────────────────────────────────────────────
def _api(decided):
    import warnings
    warnings.filterwarnings("ignore", message=".*httpx.*")
    from starlette.testclient import TestClient
    from archivist.web.app import create_app
    from archivist.web.auth import hash_password
    w, _, _, cfg = decided
    settings.put(w.conn, settings.PASSWORD_KEY, hash_password("pw"))
    c = TestClient(create_app(cfg), client=("192.168.1.20", 51000))
    assert c.post("/api/auth/login", json={"password": "pw"}, headers={"X-Archivist": "1"}).status_code == 200

    def call(method, path, code=200, **kw):
        r = c.request(method, path, headers={"X-Archivist": "1"}, **kw)
        assert r.status_code == code, (path, r.text)
        return r
    return call


def test_the_plan_screen(planned, decided):
    conn, _, pid, _ = planned
    call = _api(decided)
    o = call("GET", "/api/plan").json()
    assert o["can_build"] and not o["building"] and o["dry_run"] is True and o["approved"] is None
    card = o["plan"]
    assert card["id"] == pid and card["state"] == "ready" and not card["stale"] and card["can_approve"], card
    assert card["summary"]["files"] == len(_items(conn, pid))
    assert {x["key"] for x in card["left_out"]} >= {"duplicate", "junk", "system"}
    assert all(x["text"] != x["key"] for x in card["left_out"])
    # Browsing, from the top.
    top = call("GET", f"/api/plan/{pid}/browse").json()
    assert [f["name"] for f in top["folders"]] == ["_Quarantine", "Files", "Music", "Photos"]
    assert top["folder"]["files"] == card["summary"]["files"]
    xmas = call("GET", f"/api/plan/{pid}/browse", params={"path": "Photos/2009/Christmas 2009"}).json()
    assert xmas["files_total"] == 20 and [c["name"] for c in xmas["crumbs"]] == ["Archive", "Photos", "2009",
                                                                                   "Christmas 2009"]
    f = xmas["files"][0]
    assert f["name"] == "IMG_0401.JPG" and f["from_drive"] in ("wd2014", "seagate2012") and f["hex"]
    call("GET", f"/api/plan/{pid}/browse", 404, params={"path": "Photos/nowhere"})
    # Searching, and the lists worth a look.
    found = call("GET", f"/api/plan/{pid}/search", params={"q": "budget 2"}).json()["items"]
    assert [x["path"] for x in found] == ["Files/wd2014/Documents/Finance/Budget 2008.xls"]
    assert call("GET", f"/api/plan/{pid}/search", params={"q": "100%"}).json()["items"] == []
    ren = call("GET", f"/api/plan/{pid}/list/renamed").json()
    assert ren["total"] == 7 and all(x["renamed_text"] for x in ren["items"])
    q = call("GET", f"/api/plan/{pid}/list/quarantine").json()
    assert q["total"] == card["summary"]["quarantine"]
    call("GET", f"/api/plan/{pid}/list/nonsense", 404)
    # Exports.
    text = call("GET", f"/api/plan/{pid}/plan.csv").content.decode("utf-8-sig")
    lines = text.splitlines()
    assert lines[0].startswith("archive_path,section,size") and len(lines) == card["summary"]["files"] + 1
    assert any(line.startswith("Files/ext4usb/unicode/🎉 party.txt,files,") for line in lines)
    page = call("GET", f"/api/plan/{pid}/plan.html").text
    assert "Archivist copy plan" in page and "Damaged files going to _Quarantine" in page and "<script" not in page
    # Home sends you here once everything is decided.
    step = call("GET", "/api/status").json()["next_step"]
    assert step["title"] == "Look over the plan and approve it" and step["href"] == "/plan", step
    # Approving.
    o = call("POST", f"/api/plan/{pid}/approve").json()
    assert o["plan"]["state"] == "approved" and not o["plan"]["can_approve"]
    assert "already approved" in call("POST", f"/api/plan/{pid}/approve", 409).json()["error"]
    assert conn.execute("SELECT 1 FROM event WHERE code='plan_approved'").fetchone()
    assert call("GET", "/api/status").json()["next_step"]["title"] == "The plan is approved"


# ── kept up to date ────────────────────────────────────────────────────────────
def test_a_stale_plan_is_rebuilt_by_itself(planned, decided):
    w = decided[0]
    conn, _, pid, _ = planned
    conn.execute("UPDATE plan SET state='approved', approved_at=coalesce(approved_at, ?) WHERE id=?", (now_iso(), pid))
    assert not stale(conn)
    call = _api(decided)
    settings.put(conn, "photo_layout", "date")
    try:
        assert stale(conn)
        run_until(w, lambda: jobs_idle(conn) and not w.threads and
                  conn.execute("SELECT count(*) FROM plan").fetchone()[0] == 2, timeout=60)
        new = db.fetch_one(conn, "SELECT * FROM plan WHERE state='ready'")
        assert new["compared_with"] == pid
        assert json.loads(new["settings"])["photo_layout"] == "date"
        assert not stale(conn)
        # The approved plan is kept as it was, for the list of changes.
        assert conn.execute("SELECT state FROM plan WHERE id=?", (pid,)).fetchone()[0] == "approved"
        o = call("GET", "/api/plan").json()
        assert o["plan"]["id"] == new["id"] and o["approved"]["id"] == pid and o["plan"]["can_approve"]
        ch = o["plan"]["changes"]
        photos = conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND section='photos'", (pid,)).fetchone()[0]
        assert ch["added"] == 0 and ch["removed"] == 0 and 0 < ch["moved"] <= photos
        moved = call("GET", f"/api/plan/{new['id']}/changes/moved").json()
        assert moved["total"] == ch["moved"]
        it = next(x for x in moved["items"] if x["path"] == "Photos/2009/2009-12/IMG_0401.JPG")
        assert it["was"] == "Photos/2009/Christmas 2009/IMG_0401.JPG"
        assert call("GET", f"/api/plan/{new['id']}/changes/added").json()["total"] == 0
        # Approving the new plan replaces the old one.
        call("POST", f"/api/plan/{new['id']}/approve")
        assert conn.execute("SELECT state FROM plan WHERE id=?", (pid,)).fetchone()[0] == "replaced"
        assert conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=?", (pid,)).fetchone()[0] == 0
        call("GET", f"/api/plan/{pid}/browse", 404)
    finally:
        settings.put(conn, "photo_layout", "folder")
    # A stale plan can't be approved; it's made again first.
    run_until(w, lambda: jobs_idle(conn) and not w.threads and not stale(conn), timeout=60)
    latest = conn.execute("SELECT id FROM plan ORDER BY id DESC LIMIT 1").fetchone()[0]
    settings.put(conn, "photo_layout", "origin")
    try:
        err = call("POST", f"/api/plan/{latest}/approve", 409).json()["error"]
        assert "changed since this plan was made" in err
    finally:
        settings.put(conn, "photo_layout", "folder")


def test_no_plan_before_the_scans_are_decided(tmp_path):
    conn = db.open_catalog(tmp_path / "catalog.db")
    assert "Scan a drive first" in build.ready(conn)
    with pytest.raises(RuntimeError):
        build.build_plan(conn)
    assert not stale(conn)
