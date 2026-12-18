"""Several archive disks, and the disks of the second copy: which second-copy disk holds the copy
of which archive disk, and where a repair finds a good copy across the set."""

from __future__ import annotations

from archivist import db
from archivist.archive import disks, mirror
from archivist.archive.repair import good_copies

TB = 10 ** 12


def _conn(tmp_path):
    conn = db.connect(tmp_path / "catalog.db")
    db.migrate(conn)
    return conn


def _disk(conn, role: str, no: int, size: int, label: str | None = None) -> int:
    return conn.execute("INSERT INTO volume (label, role, fs_type, set_no, size_bytes, fs_bytes, created_at) "
                        "VALUES (?, ?, 'ntfs', ?, ?, ?, 'now')",
                        (label or f"{role} {no}", role, no, size, size)).lastrowid


def _on(conn) -> dict[int, int | None]:
    return {d["set_no"]: d["copy_on"] for d in disks.of_role(conn, "destination")}


def test_each_archive_disk_is_copied_whole_onto_one_second_copy_disk(tmp_path):
    conn = _conn(tmp_path)
    a1, a2 = _disk(conn, "destination", 1, TB), _disk(conn, "destination", 2, TB)
    mirror.assign(conn)                                     # no second-copy disk yet: nothing happens
    assert _on(conn) == {1: None, 2: None}

    # A disk twice the size holds both.
    big = _disk(conn, "mirror", 1, 2 * TB)
    mirror.assign(conn)
    assert _on(conn) == {1: big, 2: big}
    assert [d["volume_id"] for d in mirror.dests_of(conn, big)] == [a1, a2]
    assert mirror.unplaced(conn) == []

    # A third archive disk doesn't fit beside them, until another disk joins the second copy.
    a3 = _disk(conn, "destination", 3, TB)
    mirror.assign(conn)
    assert [d["volume_id"] for d in mirror.unplaced(conn)] == [a3]
    # Disks sold as the same size differ by a few MB: a slightly smaller one still holds it.
    same = _disk(conn, "mirror", 2, TB - 30 * 10 ** 6)
    mirror.assign(conn)
    assert _on(conn) == {1: big, 2: big, 3: same} and mirror.unplaced(conn) == []

    # A disk too small for a whole archive disk holds none.
    a4 = _disk(conn, "destination", 4, TB)
    small = _disk(conn, "mirror", 3, TB // 2)
    mirror.assign(conn)
    assert [d["volume_id"] for d in mirror.unplaced(conn)] == [a4]
    assert mirror.dests_of(conn, small) == []
    # Where a copy is never changes once given (it's there already).
    _disk(conn, "mirror", 4, 4 * TB)
    mirror.assign(conn)
    assert _on(conn)[1] == big and _on(conn)[3] == same and _on(conn)[4] not in (None, small)


def test_the_disks_are_named_by_number_once_there_are_several(tmp_path):
    conn = _conn(tmp_path)
    _disk(conn, "destination", 1, TB, "Archive")
    _disk(conn, "mirror", 1, TB, "Archive copy")
    assert [disks.name(d) for d in disks.all_disks(conn)] == ["“Archive”", "the second copy “Archive copy”"]
    _disk(conn, "destination", 2, TB, "Archive 2")
    assert [disks.name(d) for d in disks.of_role(conn, "destination")] == [
        "archive disk 1 “Archive”", "archive disk 2 “Archive 2”"]


def test_a_repair_finds_good_copies_on_the_other_archive_disks(tmp_path):
    conn = _conn(tmp_path)
    a1, a2 = _disk(conn, "destination", 1, TB), _disk(conn, "destination", 2, TB)
    m1 = _disk(conn, "mirror", 1, 2 * TB, "Copy")
    blake = b"\x01" * 32

    def row(vid, path, state="ok"):
        return conn.execute("INSERT INTO archive_file (volume_id, dest_path, blake3, size, kind, copied_at, verified_at, "
                            "state) VALUES (?, ?, ?, 10, 'copy', 'now', 'now', ?)", (vid, path, blake, state)).lastrowid

    damaged = row(a1, "Files/a.txt")
    row(a2, "_Archivist/superseded/Files/b.txt", "superseded")      # the same bytes, kept on disk 2
    row(m1, "Files/a.txt")
    r = db.fetch_one(conn, "SELECT * FROM archive_file WHERE id=?", (damaged,))
    # Nothing connected: both disks are named as ones to plug in.
    now, waiting = good_copies(conn, r, a1)
    assert now == [] and waiting == {"Copy", "destination 2"}
    # Connected: the second copy first, then the other archive disk.
    for kname, vid, role, where in (("sdb1", m1, "mirror", tmp_path / "m"), ("sdc1", a2, "destination", tmp_path / "d2")):
        where.mkdir()
        conn.execute("INSERT INTO attached_device (kname, dev_path, info, match_state, volume_id, mount_path, first_seen, "
                     "updated_at) VALUES (?, ?, '{}', ?, ?, ?, 'now', 'now')", (kname, f"/dev/{kname}", role, vid, str(where)))
    now, waiting = good_copies(conn, r, a1)
    assert waiting == set()
    assert [(what, path) for what, path, _fid in now] == [
        ("the second copy “Copy”", str(tmp_path / "m" / "Files/a.txt").encode()),
        ("archive disk 2 “destination 2”", str(tmp_path / "d2" / "_Archivist/superseded/Files/b.txt").encode())]


def test_a_replaced_file_can_be_removed_when_its_replacement_is_on_another_archive_disk(cfg, tmp_path):
    """A later plan can put a file's replacement on another archive disk (copying fills them in
    order): removing replaced files must accept a healthy replacement anywhere in the set."""
    from archivist import settings
    from archivist.archive.purge import run_purge
    from archivist.jobs.context import JobContext
    from archivist.jobs.queue import queue_job

    conn = db.open_catalog(cfg.db_path)
    a1, a2 = _disk(conn, "destination", 1, TB), _disk(conn, "destination", 2, TB)
    root = tmp_path / "dest-1"
    (root / "_Archivist" / "superseded" / "Files").mkdir(parents=True)
    conn.execute("INSERT INTO attached_device (kname, dev_path, info, match_state, volume_id, mount_path, first_seen, "
                 "updated_at) VALUES ('sdb1', '/dev/sdb1', '{}', 'destination', ?, ?, 'now', 'now')", (a1, str(root)))

    def row(vid, path, state="ok", by=None, problem=None):
        return conn.execute("INSERT INTO archive_file (volume_id, dest_path, blake3, size, kind, copied_at, verified_at, "
                            "state, superseded_by, superseded_at, problem) VALUES (?, ?, ?, 10, 'copy', 'now', 'now', ?, "
                            "?, '2026-01-01T00:00:00', ?)",
                            (vid, path, bytes([len(path)]) * 32, state, by, problem)).lastrowid

    elsewhere = row(a2, "Files/a.txt")                              # the replacement, on archive disk 2
    damaged = row(a2, "Files/b.txt", problem="mismatch")            # one that read back wrong
    old = {}
    for name, by in (("a.txt", elsewhere), ("b.txt", damaged), ("c.txt", 999999)):
        path = f"_Archivist/superseded/Files/{name}"
        (root / path).write_bytes(b"old " + name.encode())
        old[name] = row(a1, path, "superseded", by=by)
    settings.put(conn, "dry_run", False)
    jid = queue_job(conn, "purge", a1, params={"before": "2026-06-01T00:00:00"})
    ctx = JobContext(conn, db.fetch_one(conn, "SELECT * FROM job WHERE id=?", (jid,)), cfg, None)
    text = run_purge(ctx)
    assert text.startswith("Removed 1 replaced file") and "Kept 2" in text, text
    assert sorted(p.name for p in (root / "_Archivist" / "superseded" / "Files").iterdir()) == ["b.txt", "c.txt"]
    assert not db.fetch_one(conn, "SELECT 1 FROM archive_file WHERE id=?", (old["a.txt"],))
    conn.close()


def test_the_second_copy_follows_a_replacement_on_another_archive_disk(tmp_path):
    conn = _conn(tmp_path)
    a1, a2 = _disk(conn, "destination", 1, TB), _disk(conn, "destination", 2, TB)
    m1, m2 = _disk(conn, "mirror", 1, TB), _disk(conn, "mirror", 2, TB)

    def row(vid, path, blake, state="ok", by=None, copy_of=None):
        return conn.execute("INSERT INTO archive_file (volume_id, dest_path, blake3, size, kind, copied_at, verified_at, "
                            "state, superseded_by, superseded_at, reason, copy_of) VALUES (?, ?, ?, 10, 'copy', 'now', "
                            "'now', ?, ?, ?, ?, ?)", (vid, path, blake, state, by, "now" if by else None,
                                                      "changed" if by else None, copy_of)).lastrowid

    new = row(a2, "Files/a.txt", b"\x02" * 32)                     # the new version, on archive disk 2
    old = row(a1, "_Archivist/superseded/Files/a.txt", b"\x01" * 32, "superseded", by=new)
    new_copy = row(m2, "Files/a.txt", b"\x02" * 32, copy_of=new)
    old_copy = row(m1, "Files/a.txt", b"\x01" * 32, copy_of=old)
    mirror._follow(conn, a1, m1)
    r = db.fetch_one(conn, "SELECT state, superseded_by FROM archive_file WHERE id=?", (old_copy,))
    assert r == {"state": "superseded", "superseded_by": new_copy}


def test_free_space_is_only_measured_on_the_disks_own_mount(tmp_path):
    """A folder whose mount went away is on the system disk: its free space is never taken for
    the archive disk's."""
    from archivist.devices import mounts
    conn = _conn(tmp_path)
    vid = _disk(conn, "destination", 1, 4 * TB)
    conn.execute("UPDATE volume SET free_bytes=?, fs_bytes=? WHERE id=?", (3 * TB, 4 * TB, vid))
    folder = tmp_path / "dest-1"
    folder.mkdir()
    dev = mounts.device_of(folder)
    assert disks.note_free(conn, vid, str(folder), dev + 1) is None      # not the device it was mounted from
    assert tuple(conn.execute("SELECT free_bytes, fs_bytes FROM volume WHERE id=?", (vid,)).fetchone()) == (3 * TB, 4 * TB)
    got = disks.note_free(conn, vid, str(folder), dev)
    assert got and tuple(conn.execute("SELECT free_bytes, fs_bytes FROM volume WHERE id=?", (vid,)).fetchone()) == got
