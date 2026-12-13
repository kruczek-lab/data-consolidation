"""Files a later plan replaced: moved aside to ``_Archivist/superseded/``, never deleted.

The archive only grows. When a newer approved plan no longer keeps a file that's already
on an archive disk, the file stays where it is unless something in the archive (on any of
its disks) takes its place, healthy and checked:

* the same bytes kept somewhere else in the archive (``duplicate``);
* a better copy of it that the archive holds (the duplicate rules dropped it in favour of
  a larger, original or longer version: ``replaced``);
* for a quarantined file, a good copy of what it should have been (``replaced``).

Then it's moved to ``_Archivist/superseded/<where it was>``. Anything else (a drive you
forgot, a file no plan mentions any more) stays where it is, part of the archive. Emptying
the superseded folder is a separate step you ask for (the purge job).
"""

from __future__ import annotations

import os

from blake3 import blake3

from archivist import db
from archivist.archive import disks
from archivist.jobs.context import JobContext
from archivist.plan.names import with_number
from archivist.safety.io import DestWriter
from archivist.util import now_iso

QUARANTINE = "_Quarantine/"


def kept_paths(conn, plan_id: int) -> set[str]:
    """Where the plan's files are in the archive (copied, quarantined, or there already)."""
    return {r[0] for r in conn.execute(
        "SELECT coalesce(copied_path, dest_path) FROM plan_item WHERE plan_id=? AND "
        "(pinned=1 OR copy_state IN ('done', 'quarantined'))", (plan_id,))}


def find(conn, vid: int, plan_id: int) -> list[tuple[dict, str, int]]:
    """(archive_file row, reason, the row that takes its place) for each file to move aside."""
    keep = kept_paths(conn, plan_id)
    rows = db.fetch_all(conn, "SELECT a.*, f.content_id AS file_content FROM archive_file a LEFT JOIN file f "
                              "ON f.id=a.source_file_id WHERE a.volume_id=? AND a.kind='copy' AND a.state='ok' "
                              "ORDER BY a.dest_path", (vid,))
    healthy: dict[bytes, int] = {}          # bytes -> a kept, healthy row holding them, on any disk of the set
    healthy_c: dict[int, int] = {}          # content -> such a row (a song with tags written in has bytes of its own)
    for rid, path, blake, content in conn.execute(
            "SELECT id, dest_path, blake3, content_id FROM archive_file WHERE volume_id IN (SELECT id FROM volume WHERE "
            "role=(SELECT role FROM volume WHERE id=?)) AND kind='copy' AND state='ok' AND problem IS NULL "
            "ORDER BY volume_id=? DESC, id", (vid, vid)):
        if path in keep:
            healthy.setdefault(bytes(blake), rid)
            if content is not None:
                healthy_c.setdefault(content, rid)
    out = [r for r in rows if r["dest_path"] not in keep and disks.listed(r["dest_path"])
           and not r["dest_path"].startswith(disks.SUPERSEDED + "/")]
    if not out:
        return []
    better = dict(conn.execute("SELECT content_id, better_id FROM outcome WHERE action='drop'").fetchall())
    hashes: dict[int, bytes] = {}

    def hash_of(cid: int) -> bytes | None:
        if cid not in hashes:
            row = conn.execute("SELECT blake3 FROM content WHERE id=?", (cid,)).fetchone()
            hashes[cid] = bytes(row[0]) if row else b""
        return hashes[cid] or None

    def kept_row(cid: int) -> int | None:
        h = hash_of(cid)
        return (healthy.get(h) if h is not None else None) or healthy_c.get(cid)

    found = []
    for r in out:
        mine = bytes(r["blake3"])
        by = healthy.get(mine)
        if by is None and r["content_id"] is not None:
            by = healthy_c.get(r["content_id"])
        if by is not None and by != r["id"]:
            found.append((r, "duplicate", by))
            continue
        quarantined = r["dest_path"].startswith(QUARANTINE)
        cid = r["content_id"]
        if cid is None:
            if quarantined:
                cid = r["file_content"]          # what the file should have been
            else:
                row = conn.execute("SELECT id FROM content WHERE blake3=?", (mine,)).fetchone()
                cid = row[0] if row else None
        if cid is None:
            continue
        if quarantined:
            k = kept_row(cid)
            if k is not None:
                found.append((r, "replaced", k))
                continue
        b, hops = better.get(cid), 0
        while b is not None and hops < 50:
            k = kept_row(b)
            if k is not None:
                found.append((r, "replaced", k))
                break
            b, hops = better.get(b), hops + 1
    return found


def aside_path(writer: DestWriter, path: str, taken) -> str:
    """A free place for it under _Archivist/superseded/, keeping where it was."""
    want = f"{disks.SUPERSEDED}/{path}"
    folder, _, name = want.rpartition("/")
    cand, n = want, 2
    while os.path.lexists(writer.resolve(cand)) or taken(cand):
        cand = f"{folder}/{with_number(name, n)}"
        n += 1
    return cand


def move_aside(conn, vid: int, writer: DestWriter, row: dict, reason: str, by: int | None, *,
               blake: bytes | None = None) -> str:
    """Move one archived file to _Archivist/superseded/ and record it there.

    ``blake``: what the file holds, when that isn't what the row says (a damaged file).
    """
    old = row["dest_path"]

    def taken(p: str) -> bool:
        # Kept unique across the set, so the disks' folders can be copied together without a clash.
        return conn.execute("SELECT 1 FROM archive_file WHERE volume_id IN (SELECT id FROM volume WHERE role="
                            "(SELECT role FROM volume WHERE id=?)) AND dest_path=?", (vid, p)).fetchone() is not None

    new = aside_path(writer, old, taken)
    writer.move(old, new)
    writer.sync_dirs({str(writer.resolve(new).parent), str(writer.resolve(old).parent)})
    now = now_iso()
    with db.tx(conn):
        if reason == "damaged":
            # The row stays where it was for the good copy that's coming; the damaged bytes get a row of their own.
            conn.execute(
                "INSERT INTO archive_file (volume_id, dest_path, content_id, blake3, size, kind, source_file_id, plan_id, "
                "copied_at, verified_at, state, problem, checked_at, moved_from, superseded_at, reason, superseded_by, "
                "copy_of) VALUES (?,?,?,?,?,?,?,?,?,?,'superseded',NULL,?,?,?,'damaged',?,NULL)",
                (vid, new, None, blake or b"", row["size"], row["kind"], row["source_file_id"], row["plan_id"],
                 row["copied_at"], row["verified_at"], now, old, now, row["id"]))
        else:
            conn.execute("UPDATE archive_file SET dest_path=?, state='superseded', moved_from=?, superseded_at=?, "
                         "reason=?, superseded_by=? WHERE id=?", (new, old, now, reason, by, row["id"]))
    return new


def tidy(conn, vid: int, writer: DestWriter) -> int:
    """Finish moves that were cut short: a file under both its old and new names, or moved
    on the disk but not yet in the catalog."""
    n = 0
    for r in db.fetch_all(conn, "SELECT id, dest_path, moved_from FROM archive_file WHERE volume_id=? AND "
                                "state='superseded' AND moved_from IS NOT NULL", (vid,)):
        try:
            if not conn.execute("SELECT 1 FROM archive_file WHERE volume_id=? AND dest_path=? AND state='ok'",
                                (vid, r["moved_from"])).fetchone() \
                    and writer.drop_extra_name(r["moved_from"], r["dest_path"]):
                n += 1
        except OSError:
            pass
    return n


def _recover(conn, vid: int, writer: DestWriter, row: dict) -> bool:
    """The row's file isn't at its place: was it moved aside already (by a move whose record
    was lost)? If the superseded folder holds exactly its bytes, record it there."""
    want = f"{disks.SUPERSEDED}/{row['dest_path']}"
    try:
        p = writer.resolve(want)
        if not os.path.isfile(p) or os.path.getsize(p) != row["size"]:
            return False
        h = blake3()
        for chunk in writer.read_chunks(want):
            h.update(chunk)
    except OSError:
        return False
    return h.digest() == bytes(row["blake3"])


def run(ctx: JobContext, d: dict, writer: DestWriter, plan_id: int) -> dict:
    """Move aside what the approved plan replaced. Returns {files, bytes, kept_outside}."""
    conn = ctx.conn
    vid = d["volume_id"]
    tidy(conn, vid, writer)
    moved = moved_bytes = 0
    for row, reason, by in find(conn, vid, plan_id):
        ctx.check_stop()
        try:
            move_aside(conn, vid, writer, row, reason, by)
        except FileNotFoundError:
            if _recover(conn, vid, writer, row):
                now = now_iso()
                conn.execute("UPDATE archive_file SET dest_path=?, state='superseded', moved_from=?, superseded_at=?, "
                             "reason=?, superseded_by=? WHERE id=?",
                             (f"{disks.SUPERSEDED}/{row['dest_path']}", row["dest_path"], now, reason, by, row["id"]))
            else:
                continue            # missing: the archive check reports it
        except OSError as e:
            raise disks.failure(ctx, d, writer, e, "Moving a replaced file aside") from None
        moved += 1
        moved_bytes += row["size"]
    return {"files": moved, "bytes": moved_bytes}
