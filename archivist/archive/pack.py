"""Which archive disk each file goes on, when the archive spans several disks.

The archive disks fill in order, the way the archive reads: Music, then Photos, then Files,
then the quarantine, each in folder order. Folders stay together where that costs little:

* a folder that fits in the room left on the disk goes there whole;
* a folder too big for the room left, but small (at most 5% of a disk), moves whole to the
  next disk, so at most that little is left unused;
* a bigger folder is split between its subfolders and files, each placed the same way.

No file is ever split, so a single file larger than a whole disk can't go on disks of that
size (the plan says so). Sizes count what files take on the disk (rounded up to whole 4 KB
clusters, plus their entry in the folder), and each disk keeps the safety margin free and
room for the archive's own files (its README, the manifest and the lists).

Disks not registered yet are taken to be as large as Settings says (archive_disk_gb), or as
large as the last disk registered, or 1 TB. When a real disk turns out larger, smaller or
fuller than that, the files still to copy are packed again from that disk on: as soon as
it's registered (copy.control.refit, for an approved plan), and again when copying reaches it.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from archivist import db, settings

CLUSTER = 4096
ENTRY = 1024                    # a file's record in its folder (an NTFS MFT record is 1 KB)
SMALL_SHARE = 0.05              # folders up to this share of a disk move whole rather than split
DEFAULT_GB = 1000
RANK = {"Music": 0, "Photos": 1, "Files": 2, "_Quarantine": 3}
TODO = "p.plan_id=? AND p.pinned=0 AND p.copy_state IS NULL"
TOO_BIG = "It's bigger than a whole archive disk, so it can't be copied to disks of that size."


def alloc(size: int) -> int:
    """What a file of this size takes on the disk."""
    return -(-max(size or 0, 0) // CLUSTER) * CLUSTER + ENTRY


def own_files(n_files: int, total: int | None = None) -> int:
    """Room kept on each disk for the archive's own files: the README, report, manifest and
    the list of every file (catalog backups come out of the safety margin). A small disk
    keeps less: its manifest is small too."""
    fixed = 64 * 2 ** 20 if total is None else min(64 * 2 ** 20, total // 50)
    return fixed + 400 * max(n_files, 0)


def margin(conn, total: int) -> int:
    from archivist.plan.preflight import margin as keep
    return keep(conn, total)


def new_disk_bytes(conn) -> int:
    """The size assumed for archive disks not registered yet."""
    gb = int(settings.get(conn, "archive_disk_gb") or 0)
    if gb:
        return gb * 10 ** 9
    row = conn.execute("SELECT coalesce(fs_bytes, size_bytes) FROM volume WHERE role='destination' "
                       "ORDER BY coalesce(set_no, 0) DESC, id DESC LIMIT 1").fetchone()
    return int(row[0]) if row and row[0] else DEFAULT_GB * 10 ** 9


def usable(conn, total: int, n_files: int) -> int:
    return max(0, total - margin(conn, total) - own_files(n_files, total))


@dataclass
class Space:
    no: int
    room: int           # bytes free for new files
    cap: int            # bytes for files when it was empty
    vid: int | None = None
    label: str = ""
    total: int = 0      # its size


def spaces(conn, n_files: int) -> dict[int, Space]:
    """The registered archive disks by number, and the room each had when last connected."""
    out = {}
    for r in db.fetch_all(conn, "SELECT id, label, set_no, size_bytes, free_bytes, fs_bytes FROM volume "
                                "WHERE role='destination' AND set_no IS NOT NULL ORDER BY set_no"):
        total = r["fs_bytes"] or r["size_bytes"] or 0
        free = r["free_bytes"] if r["free_bytes"] is not None else total
        keep = margin(conn, total) + own_files(n_files, total)
        out[r["set_no"]] = Space(r["set_no"], max(0, free - keep), max(0, total - keep), r["id"], r["label"], total)
    return out


class Packer:
    def __init__(self, room: dict[int, Space], new_room: int, first: int = 1):
        self.spaces = room
        self.new_room = new_room
        self.no = max(1, first)
        self.used: dict[int, int] = defaultdict(int)
        self.last_known = max(room, default=0)

    def room(self, no: int) -> int:
        s = self.spaces.get(no)
        return (s.room if s else self.new_room) - self.used[no]

    def cap(self, no: int) -> int:
        s = self.spaces.get(no)
        return s.cap if s else self.new_room

    def find(self, need: int) -> bool:
        """Move on, from the disk being filled, to the first one with room for ``need`` bytes."""
        if self.new_room < need and all(self.room(n) < need for n in range(self.no, self.last_known + 1)):
            return False
        no = self.no
        while self.room(no) < need:
            no += 1
        self.no = no
        return True


def sort_key(path: str) -> tuple:
    parts = tuple(p.casefold() for p in path.split("/"))
    return RANK.get(path.split("/", 1)[0], 2), parts


def pack(items, room: dict[int, Space], new_room: int, first: int = 1) -> tuple[dict, list]:
    """Place ``items`` [(key, dest path, size)]: returns ({key: disk number}, [keys of files
    too big for any disk])."""
    rows = sorted(((sort_key(path), key, alloc(size)) for key, path, size in items), key=lambda r: r[0])
    prefix = [0]
    for r in rows:
        prefix.append(prefix[-1] + r[2])
    p = Packer(room, new_room, first)
    out: dict = {}
    too_big: list = []

    def assign(lo: int, hi: int) -> None:
        for k in range(lo, hi):
            out[rows[k][1]] = p.no
        p.used[p.no] += prefix[hi] - prefix[lo]

    def place_file(k: int) -> None:
        need = rows[k][2]
        if p.find(need):
            out[rows[k][1]] = p.no
            p.used[p.no] += need
        else:
            too_big.append(rows[k][1])

    def place(lo: int, hi: int, depth: int) -> None:
        total = prefix[hi] - prefix[lo]
        if total <= p.room(p.no):
            assign(lo, hi)
            return
        small = SMALL_SHARE * min(p.cap(p.no) or p.new_room, p.new_room or p.cap(p.no))
        if depth > 0 and total <= small and p.find(total):
            assign(lo, hi)
            return
        i = lo
        while i < hi:
            parts = rows[i][0][1]
            if len(parts) <= depth + 1:
                place_file(i)
                i += 1
                continue
            j = i + 1
            while j < hi and len(rows[j][0][1]) > depth + 1 and rows[j][0][1][depth] == parts[depth]:
                j += 1
            place(i, j, depth + 1)
            i = j

    if rows:
        place(0, len(rows), 0)
    return out, too_big


def plan_files(conn, plan_id: int) -> int:
    return conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=?", (plan_id,)).fetchone()[0]


def repack(conn, plan_id: int, from_no: int, *, full: int | None = None, skip=(), fail_too_big: bool = True) -> dict:
    """Place the plan's files still to copy on archive disk ``from_no`` and later again,
    from what the disks really have free. ``full``: a disk with no more room for them.
    ``skip``: items being written right now, which stay where they are. Files no disk can
    take fail (copying), or with ``fail_too_big=False`` are left without a disk, as a plan
    being made leaves them, so a later layout can still place them.

    Returns {"moved": files given another disk, "too_big": files no disk can take}.
    """
    skip = set(skip)
    rows = [r for r in conn.execute(f"SELECT p.id, p.dest_path, p.size, p.disk_no FROM plan_item p WHERE {TODO} "
                                    "AND (p.disk_no IS NULL OR p.disk_no>=?)", (plan_id, from_no)) if r[0] not in skip]
    n = plan_files(conn, plan_id)
    room = spaces(conn, n)
    if full is not None:
        if full in room:
            room[full].room = 0
        else:
            room[full] = Space(full, 0, 0)
    new_room = usable(conn, new_disk_bytes(conn), n)
    placed, too_big = pack([(r[0], r[1], r[2]) for r in rows], room, new_room, first=from_no)
    was = {r[0]: r[3] for r in rows}
    changes = [(no, item) for item, no in placed.items() if was.get(item) != no]
    changes += [(None, item) for item in too_big if not fail_too_big and was.get(item) is not None]
    if changes or too_big:
        with db.tx(conn):
            conn.executemany("UPDATE plan_item SET disk_no=? WHERE id=?", changes)
            if too_big and fail_too_big:
                conn.executemany("UPDATE plan_item SET copy_state='failed', error=? WHERE id=?",
                                 [(TOO_BIG, i) for i in too_big])
            save_overview(conn, plan_id)
    return {"moved": len(changes), "too_big": len(too_big)}


# ── what goes where, for the Plan page ──────────────────────────────────────────
def describe(rows) -> list[dict]:
    """``rows``: (disk number, dest path, size, pinned). For each disk: what's on it, and
    for each top folder the range of folders under it that this plan puts there."""
    disks: dict[int, dict] = {}
    tops: dict[str, set[int]] = defaultdict(set)
    for no, path, size, pinned in rows:
        if no is None:
            continue            # too big for any disk: the plan lists it as a problem
        d = disks.get(no)
        if d is None:
            d = disks[no] = {"no": no, "files": 0, "bytes": 0, "new_files": 0, "new_bytes": 0, "parts": {}}
        d["files"] += 1
        d["bytes"] += size
        if pinned:
            continue
        d["new_files"] += 1
        d["new_bytes"] += size
        parts = path.split("/")
        top = parts[0] if len(parts) > 1 else ""
        tops[top].add(no)
        part = d["parts"].get(top)
        if part is None:
            part = d["parts"][top] = {"top": top, "files": 0, "bytes": 0, "first": None, "last": None,
                                      "_f": None, "_l": None}
        part["files"] += 1
        part["bytes"] += size
        if len(parts) > 2:
            key = parts[1].casefold()
            if part["_f"] is None or key < part["_f"]:
                part["_f"], part["first"] = key, parts[1]
            if part["_l"] is None or key > part["_l"]:
                part["_l"], part["last"] = key, parts[1]
    out = []
    for no in sorted(disks):
        d = disks[no]
        parts = []
        for top in sorted(d["parts"], key=lambda t: (RANK.get(t, 2), t.casefold())):
            part = d["parts"][top]
            part.pop("_f")
            part.pop("_l")
            part["whole"] = len(tops[top]) == 1
            parts.append(part)
        d["parts"] = parts
        out.append(d)
    return out


def overview(conn, plan_id: int) -> list[dict]:
    return describe(conn.execute("SELECT disk_no, dest_path, size, pinned FROM plan_item WHERE plan_id=?", (plan_id,)))


def save_overview(conn, plan_id: int) -> None:
    import json
    row = conn.execute("SELECT summary FROM plan WHERE id=?", (plan_id,)).fetchone()
    if not row:
        return
    summary = json.loads(row[0] or "{}")
    summary["disks"] = overview(conn, plan_id)
    big = conn.execute("SELECT dest_path, size FROM plan_item WHERE plan_id=? AND pinned=0 AND ((disk_no IS NULL AND "
                       "copy_state IS NULL) OR (copy_state='failed' AND error=?)) ORDER BY size DESC",
                       (plan_id, TOO_BIG)).fetchall()
    if len(big) != summary.get("too_big", 0):
        summary["too_big"] = len(big)
        summary["too_big_bytes"] = big[0][1] if big else 0
        summary["too_big_examples"] = [f"{path} ({size:,} bytes)" for path, size in big[:12]]
    conn.execute("UPDATE plan SET summary=? WHERE id=?", (json.dumps(summary), plan_id))
