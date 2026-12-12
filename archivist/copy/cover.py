"""The drive-swap planner: which drives to connect, and in which order, to copy everything
that goes on the archive disk being filled.

Identical bytes can be read from any drive that has them, so each item still to copy is
given to one drive: greedily, the drive holding the most of what's left, until everything
is covered. Drives whose health is in doubt come last and are read only for what no other
drive holds, and a connected drive wins a tie, so you swap drives as little as possible.
"""

from __future__ import annotations

import sqlite3

from archivist.catalog import Flags

# Copies that can't serve as a source: not a regular file, or bytes Linux can't read.
UNREADABLE = int(Flags.SYMLINK | Flags.PLACEHOLDER | Flags.EFS | Flags.DECMPFS | Flags.SPECIAL)
TODO = "p.plan_id=? AND p.pinned=0 AND p.copy_state IS NULL"
ON_DISK = " AND p.disk_no=?"
DOUBTFUL = ("at_risk", "caution")


def current_disk(conn: sqlite3.Connection, plan_id: int) -> int | None:
    """The archive disk copying is filling: the first one with files still to copy."""
    row = conn.execute(f"SELECT min(p.disk_no) FROM plan_item p WHERE {TODO} AND p.disk_no IS NOT NULL",
                       (plan_id,)).fetchone()
    return row[0] if row else None


def health(conn: sqlite3.Connection) -> dict[int, str]:
    """Each drive's latest health verdict (good | caution | at_risk | unknown)."""
    return {r[0]: r[1] for r in conn.execute(
        "SELECT s.volume_id, s.verdict FROM smart_snapshot s JOIN (SELECT volume_id, max(id) AS id FROM smart_snapshot "
        "GROUP BY volume_id) m ON m.id=s.id")}


def connected(conn: sqlite3.Connection) -> set[int]:
    return {r[0] for r in conn.execute("SELECT volume_id FROM attached_device WHERE match_state='matched' "
                                       "AND volume_id IS NOT NULL")}


def _candidates(conn: sqlite3.Connection, plan_id: int, no: int) -> None:
    """temp.cover_cand: every (item still to copy to archive disk ``no``, drive that has a
    readable copy of it)."""
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS cover_cand (item INTEGER, vol INTEGER, size INTEGER)")
    conn.execute("DELETE FROM temp.cover_cand")
    tried = "(p.tried IS NULL OR instr(p.tried, ',' || f.volume_id || ',') = 0)"
    conn.execute(
        f"INSERT INTO temp.cover_cand SELECT DISTINCT p.id, f.volume_id, p.size FROM plan_item p "
        f"JOIN file f ON f.content_id=p.content_id JOIN volume v ON v.id=f.volume_id "
        f"WHERE {TODO}{ON_DISK} AND p.content_id IS NOT NULL AND v.role='source' AND (f.flags & ?)=0 AND {tried}",
        (plan_id, no, UNREADABLE))
    conn.execute(
        f"INSERT INTO temp.cover_cand SELECT p.id, f.volume_id, p.size FROM plan_item p JOIN file f ON f.id=p.file_id "
        f"WHERE {TODO}{ON_DISK} AND p.content_id IS NULL AND (f.flags & ?)=0 AND {tried}", (plan_id, no, UNREADABLE))
    conn.execute("CREATE INDEX IF NOT EXISTS temp.cover_cand_item ON cover_cand(item)")
    conn.execute("CREATE INDEX IF NOT EXISTS temp.cover_cand_vol ON cover_cand(vol)")


def assign(conn: sqlite3.Connection, plan_id: int, no: int | None = None) -> dict:
    """Give every item still to copy to archive disk ``no`` (by default the one being filled)
    a drive to read it from (plan_item.source_volume_id).

    Returns {"disk": no, "drives": [{volume_id, label, files, bytes, connected, health}] in the
    order to connect them, "uncovered": {files, bytes}} — uncovered items have no drive left
    to try.
    """
    if no is None:
        no = current_disk(conn, plan_id)
    conn.execute("UPDATE plan_item SET source_volume_id=NULL WHERE plan_id=? AND pinned=0 AND copy_state IS NULL",
                 (plan_id,))
    if no is None:
        return {"disk": None, "drives": [], "uncovered": {"files": 0, "bytes": 0}}
    _candidates(conn, plan_id, no)
    verdicts = health(conn)
    plugged = connected(conn)
    labels = dict(conn.execute("SELECT id, label FROM volume"))
    order: list[dict] = []
    for doubtful in (False, True):
        while True:
            rows = conn.execute("SELECT vol, count(*), sum(size) FROM temp.cover_cand GROUP BY vol").fetchall()
            rows = [r for r in rows if (verdicts.get(r[0]) in DOUBTFUL) == doubtful]
            if not rows:
                break
            vol, n, size = max(rows, key=lambda r: (r[2] or 0, r[1], r[0] in plugged, -r[0]))
            conn.execute("UPDATE plan_item SET source_volume_id=? WHERE id IN "
                         "(SELECT item FROM temp.cover_cand WHERE vol=?)", (vol, vol))
            conn.execute("DELETE FROM temp.cover_cand WHERE item IN (SELECT item FROM temp.cover_cand WHERE vol=?)",
                         (vol,))
            order.append({"volume_id": vol, "label": labels.get(vol, f"Drive {vol}"), "files": n, "bytes": size or 0,
                          "connected": vol in plugged, "health": verdicts.get(vol, "unknown")})
    left = conn.execute(f"SELECT count(*), coalesce(sum(size), 0) FROM plan_item p WHERE {TODO}{ON_DISK} "
                        "AND p.source_volume_id IS NULL", (plan_id, no)).fetchone()
    conn.execute("DROP TABLE temp.cover_cand")
    return {"disk": no, "drives": order, "uncovered": {"files": left[0], "bytes": left[1]}}


def needed(conn: sqlite3.Connection, plan_id: int) -> list[dict]:
    """The drives still to connect, from the last assignment, in order."""
    plugged = connected(conn)
    verdicts = health(conn)
    out = []
    for vol, label, n, size in conn.execute(
            f"SELECT p.source_volume_id, v.label, count(*), sum(p.size) FROM plan_item p JOIN volume v "
            f"ON v.id=p.source_volume_id WHERE {TODO} GROUP BY p.source_volume_id", (plan_id,)):
        out.append({"volume_id": vol, "label": label, "files": n, "bytes": size or 0, "connected": vol in plugged,
                    "health": verdicts.get(vol, "unknown")})
    jobs = {r[0]: r[1] for r in conn.execute("SELECT volume_id, id FROM job WHERE kind='copy' AND state IN "
                                            "('queued','running','paused','waiting_for_drive')")}
    out.sort(key=lambda d: jobs.get(d["volume_id"], 1 << 60))
    return out
