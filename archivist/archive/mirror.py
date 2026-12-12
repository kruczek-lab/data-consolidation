"""The 'mirror' job: bringing the second copy of the archive up to date.

The mirror holds what the destination holds, at the same places. Each file is read from
the destination and must hash to what the archive recorded while it's read (so a file that
rotted on the destination is never copied on: it's marked damaged there instead), written
to the mirror the same careful way as every copy, and read back from the mirror.

Files moved aside on the destination (``_Archivist/superseded/``) are moved the same way on
the mirror. Files on the mirror are never deleted: a mirror file that no longer matches the
destination is moved aside too. Only files the archive writes about itself (the README, the
manifest, the reports) are replaced with their newer version.
"""

from __future__ import annotations

import os

from blake3 import blake3

from archivist import db
from archivist.archive import disks, supersede
from archivist.archive.transfer import NotSame, Piece, ReadFailed, Transfer
from archivist.catalog import log_event
from archivist.jobs.context import JobContext, JobStopped
from archivist.safety.io import SourceReader
from archivist.util import human_bytes, now_iso

SYNC_FIELDS = ("state", "reason", "superseded_at")


def fingerprint(conn, dvid: int) -> str:
    """Changes whenever what the mirror should hold changes."""
    r = conn.execute("SELECT count(*), coalesce(max(id), 0), coalesce(max(copied_at), ''), "
                     "coalesce(max(superseded_at), ''), sum(CASE WHEN problem IS NULL THEN 0 ELSE 1 END), "
                     "coalesce(sum(length(dest_path)), 0) FROM archive_file WHERE volume_id=?", (dvid,)).fetchone()
    return ":".join(str(x or 0) for x in r)


def behind(conn, dvid: int, mvid: int) -> tuple[int, int]:
    """(files, bytes) the destination holds that the mirror doesn't, as it should be."""
    r = conn.execute(
        "SELECT count(*), coalesce(sum(d.size), 0) FROM archive_file d WHERE d.volume_id=? AND d.state='ok' "
        "AND d.problem IS NULL AND NOT EXISTS (SELECT 1 FROM archive_file m WHERE m.volume_id=? AND m.copy_of=d.id "
        "AND m.blake3=d.blake3 AND m.dest_path=d.dest_path AND m.problem IS NULL)", (dvid, mvid)).fetchone()
    return r[0], r[1]


def run_mirror(ctx: JobContext) -> str:
    conn = ctx.conn
    disks.need_writing_allowed(conn)
    mir = disks.by_volume(conn, ctx.volume_id)
    if not mir or mir["role"] != "mirror":
        return "Nothing to do: that disk isn't the second copy."
    dest = disks.disk(conn, "destination")
    if not disks.connected(dest):
        raise JobStopped("destination_disconnected", "The second copy is made from the destination, which isn't "
                                                     "connected.")
    writer = disks.writer_for(ctx, mir)
    droot = os.path.realpath(dest["mount_path"])
    ddev = os.stat(droot).st_dev
    reader = SourceReader([droot])
    dvid, mvid = dest["volume_id"], mir["volume_id"]
    mark = fingerprint(conn, dvid)
    ctx.report(force=True, phase="Tidying up", disk=mir["label"])
    try:
        swept = writer.sweep_partials()
    except OSError as e:
        raise disks.failure(ctx, mir, writer, e, "Tidying up") from None
    supersede.tidy(conn, mvid, writer)

    def dest_gone() -> bool:
        try:
            return os.stat(droot).st_dev != ddev or not os.listdir(droot)
        except OSError:
            return True

    drows = db.fetch_all(conn, "SELECT * FROM archive_file WHERE volume_id=? AND state IN ('ok', 'superseded') "
                               "ORDER BY dest_path", (dvid,))
    mrows = db.fetch_all(conn, "SELECT * FROM archive_file WHERE volume_id=?", (mvid,))
    by_copy = {m["copy_of"]: m for m in mrows if m["copy_of"] is not None}
    by_path = {m["dest_path"]: m for m in mrows}
    stats = {"moved": 0, "aside": 0, "adopted": 0, "dest_bad": 0}

    def taken(path: str) -> bool:
        return path in by_path or os.path.lexists(writer.resolve(path))

    # 1. Files the destination moved aside (or that changed there): the same on the mirror.
    ctx.report(force=True, phase="Following what moved on the destination")
    redo: set[int] = set()
    aside_of: dict[int, int] = {}       # destination row -> the mirror's old version of it, moved aside
    for d in drows:
        m = by_copy.get(d["id"])
        if m is None:
            continue
        ctx.check_stop()
        if bytes(m["blake3"]) != bytes(d["blake3"]):
            if d["kind"] == "generated" and m["kind"] == "generated":
                redo.add(d["id"])               # a newer README or manifest: replaced in place
                continue
            try:
                supersede.move_aside(conn, mvid, writer, m, "changed", None)
            except FileNotFoundError:
                conn.execute("UPDATE archive_file SET state='superseded', problem='missing', reason='changed', "
                             "superseded_at=? WHERE id=?", (now_iso(), m["id"]))
            except OSError as e:
                raise disks.failure(ctx, mir, writer, e, "Moving a file aside") from None
            conn.execute("UPDATE archive_file SET copy_of=NULL WHERE id=?", (m["id"],))
            aside_of[d["id"]] = m["id"]
            by_path.pop(m["dest_path"], None)
            by_copy.pop(d["id"], None)
            stats["aside"] += 1
            continue
        if m["dest_path"] != d["dest_path"] and not taken(d["dest_path"]):
            try:
                writer.move(m["dest_path"], d["dest_path"])
                writer.sync_dirs({str(writer.resolve(d["dest_path"]).parent), str(writer.resolve(m["dest_path"]).parent)})
            except FileNotFoundError:
                conn.execute("UPDATE archive_file SET problem='missing', checked_at=? WHERE id=?", (now_iso(), m["id"]))
                m = {**m, "problem": "missing"}
            except OSError as e:
                raise disks.failure(ctx, mir, writer, e, "Moving a file aside") from None
            else:
                conn.execute("UPDATE archive_file SET dest_path=?, moved_from=? WHERE id=?",
                             (d["dest_path"], m["dest_path"], m["id"]))
                by_path.pop(m["dest_path"], None)
                m = {**m, "dest_path": d["dest_path"], "moved_from": m["dest_path"]}
                by_path[m["dest_path"]] = m
                by_copy[d["id"]] = m
                stats["moved"] += 1

    # 2. What the mirror is missing, or holds damaged.
    t = Transfer(ctx, mir, writer)
    todo = [d for d in drows if d["state"] == "ok" and d["problem"] is None and (
        d["id"] not in by_copy or d["id"] in redo or by_copy[d["id"]]["problem"] is not None)]
    total_bytes = sum(d["size"] for d in todo)
    ctx.report(force=True, phase="Copying", files_total=len(todo), bytes_total=total_bytes, files_done=0, bytes_done=0)
    done_bytes = 0

    def record_new(d: dict):
        def on_done(p: Piece, where: str) -> None:
            now = now_iso()
            conn.execute(
                "INSERT INTO archive_file (volume_id, dest_path, content_id, blake3, size, kind, source_file_id, plan_id, "
                "copied_at, verified_at, checked_at, state, copy_of) VALUES (?,?,?,?,?,?,?,?,?,?,?,'ok',?) "
                "ON CONFLICT(volume_id, dest_path) DO UPDATE SET content_id=excluded.content_id, blake3=excluded.blake3, "
                "size=excluded.size, kind=excluded.kind, source_file_id=excluded.source_file_id, plan_id=excluded.plan_id, "
                "copied_at=excluded.copied_at, verified_at=excluded.verified_at, checked_at=excluded.checked_at, "
                "state='ok', problem=NULL, found=NULL, copy_of=excluded.copy_of",
                (mvid, where, d["content_id"], d["blake3"], d["size"], d["kind"], d["source_file_id"], d["plan_id"],
                 now, now, now, d["id"]))
            if d["id"] in aside_of:         # its old version, moved aside, was replaced by this
                conn.execute("UPDATE archive_file SET superseded_by=(SELECT id FROM archive_file WHERE volume_id=? "
                             "AND dest_path=?) WHERE id=?", (mvid, where, aside_of[d["id"]]))
        return on_done

    def record_again(m: dict, d: dict):
        def on_done(p: Piece, where: str) -> None:
            now = now_iso()
            conn.execute("UPDATE archive_file SET dest_path=?, content_id=?, blake3=?, size=?, kind=?, source_file_id=?, "
                         "plan_id=?, copied_at=?, verified_at=?, checked_at=?, state='ok', problem=NULL, found=NULL, "
                         "copy_of=? WHERE id=?", (where, d["content_id"], d["blake3"], d["size"], d["kind"],
                                                  d["source_file_id"], d["plan_id"], now, now, now, d["id"], m["id"]))
        return on_done

    def damaged_aside(m: dict):
        def before(p: Piece) -> None:
            if os.path.lexists(writer.resolve(m["dest_path"])):
                supersede.move_aside(conn, mvid, writer, m, "damaged", m["id"], blake=m["found"])
        return before

    try:
        for i, d in enumerate(todo):
            ctx.check_stop()
            ctx.report(current=d["dest_path"])
            m = by_copy.get(d["id"])
            src = os.path.join(droot, d["dest_path"])
            try:
                mtime = os.lstat(src).st_mtime_ns
            except OSError:
                mtime = None
            piece = Piece(target=d["dest_path"], size=d["size"], expect=bytes(d["blake3"]), mtime_ns=mtime,
                          read=lambda src=src: reader.read_chunks(os.fsencode(src)), shown=d["dest_path"],
                          on_done=record_new(d))
            if m is not None:
                piece.target = m["dest_path"]
                piece.on_done = record_again(m, d)
                if d["id"] in redo:
                    piece.replace = True        # the archive's own file, in a newer version
                elif m["problem"] in ("mismatch", "unreadable"):
                    piece.before_place = damaged_aside(m)
            elif taken(d["dest_path"]) and d["dest_path"] not in by_path:
                # A file the mirror's ledger doesn't know is at that place: if it's these bytes, keep it.
                if _same(writer, d["dest_path"], piece.expect, d["size"]):
                    now = now_iso()
                    conn.execute("INSERT INTO archive_file (volume_id, dest_path, content_id, blake3, size, kind, "
                                 "source_file_id, plan_id, copied_at, verified_at, checked_at, state, copy_of) "
                                 "VALUES (?,?,?,?,?,?,?,?,?,?,?,'ok',?)",
                                 (mvid, d["dest_path"], d["content_id"], d["blake3"], d["size"], d["kind"],
                                  d["source_file_id"], d["plan_id"], now, now, now, d["id"]))
                    stats["adopted"] += 1
                    done_bytes += d["size"]
                    continue
            try:
                t.write(piece)
            except NotSame as e:
                # The destination's copy isn't what was copied there: never copy it on.
                conn.execute("UPDATE archive_file SET problem='mismatch', found=?, checked_at=? WHERE id=?",
                             (e.digest, now_iso(), d["id"]))
                stats["dest_bad"] += 1
            except ReadFailed as e:
                if dest_gone():
                    raise JobStopped("destination_disconnected", "The destination was disconnected.") from None
                problem = "missing" if isinstance(e.exc, (FileNotFoundError, NotADirectoryError)) else "unreadable"
                conn.execute("UPDATE archive_file SET problem=?, checked_at=? WHERE id=?", (problem, now_iso(), d["id"]))
                stats["dest_bad"] += 1
            done_bytes += d["size"]
            ctx.report(files_done=i + 1, bytes_done=done_bytes, copied=t.files,
                       mbps=round(t.read_bytes / t.read_seconds / 1e6, 1) if t.read_seconds else None)
        t.flush()
    finally:
        t.close()

    # 3. What each file is (kept, or moved aside and why) follows the destination's ledger.
    by_copy = {m["copy_of"]: m for m in db.fetch_all(conn, "SELECT * FROM archive_file WHERE volume_id=? AND "
                                                           "copy_of IS NOT NULL", (mvid,))}
    with db.tx(conn):
        for d in drows:
            m = by_copy.get(d["id"])
            if m is None or bytes(m["blake3"]) != bytes(d["blake3"]):
                continue
            by = by_copy.get(d["superseded_by"]) if d["superseded_by"] is not None else None
            want = {"state": d["state"], "reason": d["reason"], "superseded_at": d["superseded_at"],
                    "superseded_by": by["id"] if by else None}
            if any(m[k] != v for k, v in want.items()):
                conn.execute("UPDATE archive_file SET state=?, reason=?, superseded_at=?, superseded_by=? WHERE id=?",
                             (want["state"], want["reason"], want["superseded_at"], want["superseded_by"], m["id"]))
    conn.execute("INSERT INTO meta (key, value) VALUES ('mirror_synced', ?) ON CONFLICT(key) DO UPDATE SET "
                 "value=excluded.value", (mark,))
    conn.execute("INSERT INTO meta (key, value) VALUES ('mirror_synced_at', ?) ON CONFLICT(key) DO UPDATE SET "
                 "value=excluded.value", (now_iso(),))

    left, left_b = behind(conn, dvid, mvid)
    text = (f"The second copy “{mir['label']}” is up to date: copied {t.files:,} file{'s' if t.files != 1 else ''} "
            f"({human_bytes(t.bytes)}), each read back and checked.")
    if stats["moved"]:
        text += f" Moved {stats['moved']:,} aside, as on the destination."
    if stats["aside"]:
        text += f" {stats['aside']:,} that no longer matched the destination were moved aside, not deleted."
    if stats["adopted"]:
        text += f" {stats['adopted']:,} were there already."
    if swept:
        text += f" Removed {swept} unfinished partial file{'s' if swept != 1 else ''}."
    if stats["dest_bad"]:
        text = (f"Copied {t.files:,} files ({human_bytes(t.bytes)}) to the second copy “{mir['label']}”. "
                f"{stats['dest_bad']:,} file{'s' if stats['dest_bad'] != 1 else ''} on the destination didn't read as "
                "they were copied, so they weren't copied on: see the Archive page to repair them.")
        log_event(conn, "error", "archive_problems", f"Making the second copy found {stats['dest_bad']:,} damaged or "
                  f"missing file{'s' if stats['dest_bad'] != 1 else ''} on the destination “{dest['label']}”.",
                  volume_id=dvid, job_id=ctx.job_id)
    elif left:
        text += f" {left:,} file{'s' if left != 1 else ''} ({human_bytes(left_b)}) couldn't be copied."
    ctx.notify("archive", f"{mir['label']}: second copy updated", text)
    return text


def _same(writer, path: str, expect: bytes, size: int) -> bool:
    try:
        p = writer.resolve(path)
        if not os.path.isfile(p) or os.path.islink(p) or os.path.getsize(p) != size:
            return False
        h = blake3()
        for chunk in writer.read_chunks(path):
            h.update(chunk)
        return h.digest() == expect
    except OSError:
        return False
