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
