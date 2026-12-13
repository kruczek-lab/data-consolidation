"""The 'mirror' job: bringing the second copy of the archive up to date.

The second copy is a set of disks of its own (one, or several). Each archive disk's copy
sits whole on one second-copy disk: the first one with room for all that archive disk can
hold. So two disks of the same size pair up, and a larger disk holds several archive disks
(a 2 TB disk holds two 1 TB ones). On it, every file is at the same place as on its archive
disk; the archive's folders continue from disk to disk, so nothing clashes.

Each file is read from its archive disk and must hash to what the archive recorded while
it's read (so a file that rotted there is never copied on: it's marked damaged instead),
written to the second-copy disk the same careful way as every copy, and read back from it.
The job copies from whichever of its archive disks are connected; the others when they are.

Files moved aside on an archive disk (``_Archivist/superseded/``) are moved the same way on
the second copy. Files on the second copy are never deleted: one that no longer matches its
archive disk is moved aside too. Only files the archive writes about itself (the playlists)
are replaced with their newer version, and each second-copy disk writes its own README and
the whole archive's manifest.
"""

from __future__ import annotations

import os
from collections import Counter, defaultdict

from blake3 import blake3

from archivist import db
from archivist.archive import disks, pack, supersede
from archivist.archive.transfer import NotSame, Piece, ReadFailed, Transfer
from archivist.catalog import log_event
from archivist.jobs.context import JobContext, JobStopped
from archivist.jobs.queue import queue_job
from archivist.safety.io import SourceReader
from archivist.util import human_bytes, now_iso

SYNC_FIELDS = ("state", "reason", "superseded_at")
MARGIN_SHARE = 0.5      # a second-copy disk may use half its safety margin: disks sold as one size differ by a few MB
_OWN = "(" + ",".join(f"'{p}'" for p in disks.OWN_FILES) + ")"


def fingerprint(conn, dvid: int) -> str:
    """Changes whenever what the second copy of this archive disk should hold changes."""
    r = conn.execute("SELECT count(*), coalesce(max(id), 0), coalesce(max(copied_at), ''), "
                     "coalesce(max(superseded_at), ''), sum(CASE WHEN problem IS NULL THEN 0 ELSE 1 END), "
                     f"coalesce(sum(length(dest_path)), 0) FROM archive_file WHERE volume_id=? AND dest_path NOT IN {_OWN}",
                     (dvid,)).fetchone()
    return ":".join(str(x or 0) for x in r)


def behind(conn, dvid: int, mvid: int) -> tuple[int, int]:
    """(files, bytes) the archive disk holds that its second copy doesn't, as it should be."""
    r = conn.execute(
        "SELECT count(*), coalesce(sum(d.size), 0) FROM archive_file d WHERE d.volume_id=? AND d.state='ok' "
        f"AND d.problem IS NULL AND d.dest_path NOT IN {_OWN} AND NOT EXISTS (SELECT 1 FROM archive_file m "
        "WHERE m.volume_id=? AND m.copy_of=d.id AND m.blake3=d.blake3 AND m.dest_path=d.dest_path AND m.problem IS NULL)",
        (dvid, mvid)).fetchone()
    return r[0], r[1]


def reserve(conn, d: dict) -> int:
    """What an archive disk can come to hold: all the room it has for files."""
    total = d.get("fs_bytes") or d.get("size_bytes") or 0
    used = conn.execute("SELECT coalesce(sum(size), 0) FROM archive_file WHERE volume_id=? AND state IN "
                        "('ok', 'superseded')", (d["volume_id"],)).fetchone()[0]
    return max(used, total - pack.margin(conn, total))


def room(conn, m: dict) -> int:
    total = m.get("fs_bytes") or m.get("size_bytes") or 0
    return total - int(pack.margin(conn, total) * MARGIN_SHARE)


def assign(conn) -> None:
    """Give each archive disk that has no second-copy disk yet the first one with room for all
    it can hold."""
    mirrors = disks.of_role(conn, "mirror")
    if not mirrors:
        return
    ids = {m["volume_id"] for m in mirrors}
    dests = disks.of_role(conn, "destination")
    load: dict[int, int] = defaultdict(int)
    for d in dests:
        if d["copy_on"] in ids:
            load[d["copy_on"]] += reserve(conn, d)
    for d in dests:
        if d["copy_on"] in ids:
            continue
        need = reserve(conn, d)
        for m in mirrors:
            if load[m["volume_id"]] + need <= room(conn, m):
                conn.execute("UPDATE volume SET copy_on=? WHERE id=?", (m["volume_id"], d["volume_id"]))
                load[m["volume_id"]] += need
                break


def dests_of(conn, mvid: int) -> list[dict]:
    """The archive disks whose second copy is on this disk."""
    return [d for d in disks.of_role(conn, "destination") if d["copy_on"] == mvid]


def unplaced(conn) -> list[dict]:
    """Archive disks no second-copy disk has room for (yet)."""
    ids = {m["volume_id"] for m in disks.of_role(conn, "mirror")}
    return [d for d in disks.of_role(conn, "destination") if d["copy_on"] not in ids]


def sources_connected(conn, mvid: int) -> bool:
    assign(conn)
    return any(disks.connected(d) for d in dests_of(conn, mvid))


def queue_for(conn, dvid: int) -> bool:
    """Queue the update of the second copy of this archive disk, if it has one."""
    assign(conn)
    row = conn.execute("SELECT v.copy_on FROM volume v JOIN volume m ON m.id=v.copy_on AND m.role='mirror' "
                       "WHERE v.id=?", (dvid,)).fetchone()
    if not row:
        return False
    queue_job(conn, "mirror", row[0])
    return True


def mark_synced(conn, dvid: int, mark: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (f"mirror_synced:{dvid}", mark))
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (f"mirror_synced_at:{dvid}", now_iso()))


def synced(conn, dvid: int) -> tuple[str | None, str | None]:
    """(fingerprint, when) of the last update of this archive disk's second copy."""
    rows = dict(conn.execute("SELECT key, value FROM meta WHERE key IN (?, ?)",
                             (f"mirror_synced:{dvid}", f"mirror_synced_at:{dvid}")).fetchall())
    return rows.get(f"mirror_synced:{dvid}"), rows.get(f"mirror_synced_at:{dvid}")


def run_mirror(ctx: JobContext) -> str:
    conn = ctx.conn
    disks.need_writing_allowed(conn)
    mir = disks.by_volume(conn, ctx.volume_id)
    if not mir or mir["role"] != "mirror":
        return "Nothing to do: that disk isn't part of the second copy."
    assign(conn)
    mir = disks.by_volume(conn, ctx.volume_id)
    who = disks.name(mir)
    mine = dests_of(conn, mir["volume_id"])
    if not mine:
        return (f"Nothing to copy to {who} yet: every archive disk's second copy is on another disk, or "
                "too big for this one.")
    ready = [d for d in mine if disks.connected(d)]
    if not ready:
        names = " and ".join(disks.name(d) for d in mine)
        raise JobStopped("destination_disconnected", f"{who[0].upper()}{who[1:]} holds the copy of {names}, which "
                                                     f"{'isn' if len(mine) == 1 else 'aren'}'t connected.")
    writer = disks.writer_for(ctx, mir)
    mvid = mir["volume_id"]
    ctx.report(force=True, phase="Tidying up", disk=mir["label"])
    try:
        swept = writer.sweep_partials()
    except OSError as e:
        raise disks.failure(ctx, mir, writer, e, "Tidying up") from None
    supersede.tidy(conn, mvid, writer)
    conn.execute(f"UPDATE archive_file SET copy_of=NULL WHERE volume_id=? AND dest_path IN {_OWN}", (mvid,))
    t = Transfer(ctx, mir, writer, keep_share=MARGIN_SHARE)
    stats: Counter = Counter()
    done: list[tuple[dict, str]] = []
    try:
        for dest in ready:
            mark = fingerprint(conn, dest["volume_id"])
            _sync(ctx, mir, writer, t, dest, stats)
            done.append((dest, mark))
        t.flush()
    finally:
        t.close()
    for dest, mark in done:
        _follow(conn, dest["volume_id"], mvid)
        mark_synced(conn, dest["volume_id"], mark)
    _own_files(ctx, mir, writer)

    waiting = [d for d in mine if d not in ready]
    left = left_b = 0
    for dest, _ in done:
        a, b = behind(conn, dest["volume_id"], mvid)
        left, left_b = left + a, left_b + b
    of = " and ".join(disks.name(d) for d, _ in done)
    text = (f"{who[0].upper()}{who[1:]} is up to date with {of}: copied {t.files:,} file{'s' if t.files != 1 else ''} "
            f"({human_bytes(t.bytes)}), each read back and checked.")
    if stats["moved"]:
        text += f" Moved {stats['moved']:,} aside, as on the archive disk."
    if stats["aside"]:
        text += f" {stats['aside']:,} that no longer matched the archive disk were moved aside, not deleted."
    if stats["adopted"]:
        text += f" {stats['adopted']:,} were there already."
    if swept:
        text += f" Removed {swept} unfinished partial file{'s' if swept != 1 else ''}."
    if stats["dest_bad"]:
        text = (f"Copied {t.files:,} files ({human_bytes(t.bytes)}) to {who}. "
                f"{stats['dest_bad']:,} file{'s' if stats['dest_bad'] != 1 else ''} on the archive disk didn't read as "
                "they were copied, so they weren't copied on: see the Archive page to repair them.")
    elif left:
        text += f" {left:,} file{'s' if left != 1 else ''} ({human_bytes(left_b)}) couldn't be copied."
    if waiting:
        text += " Connect " + " and ".join(disks.name(d) for d in waiting) + " to bring the rest of its copy up to date."
    ctx.notify("archive", f"{mir['label']}: second copy updated", text)
    return text


def _sync(ctx: JobContext, mir: dict, writer, t: Transfer, dest: dict, stats: Counter) -> None:
    """Bring the copy of one archive disk up to date on the second-copy disk ``mir``."""
    conn = ctx.conn
    droot = os.path.realpath(dest["mount_path"])
    ddev = os.stat(droot).st_dev
    reader = SourceReader([droot])
    dvid, mvid = dest["volume_id"], mir["volume_id"]
    dname = disks.name(dest)

    def dest_gone() -> bool:
        try:
            return os.stat(droot).st_dev != ddev or not os.listdir(droot)
        except OSError:
            return True

    drows = db.fetch_all(conn, "SELECT * FROM archive_file WHERE volume_id=? AND state IN ('ok', 'superseded') "
                               f"AND dest_path NOT IN {_OWN} ORDER BY dest_path", (dvid,))
    mrows = db.fetch_all(conn, "SELECT * FROM archive_file WHERE volume_id=?", (mvid,))
    mine = {d["id"] for d in drows}
    by_copy = {m["copy_of"]: m for m in mrows if m["copy_of"] in mine}
    by_path = {m["dest_path"]: m for m in mrows}

    def taken(path: str) -> bool:
        return path in by_path or os.path.lexists(writer.resolve(path))

    # 1. Files the archive disk moved aside (or that changed there): the same on the second copy.
    ctx.report(force=True, phase=f"Following what moved on {dname}")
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

    # 2. What the second copy is missing, or holds damaged.
    todo = [d for d in drows if d["state"] == "ok" and d["problem"] is None and (
        d["id"] not in by_copy or d["id"] in redo or by_copy[d["id"]]["problem"] is not None)]
    total_bytes = sum(d["size"] for d in todo)
    ctx.report(force=True, phase="Copying", files_total=len(todo), bytes_total=total_bytes, files_done=0, bytes_done=0)
    done_bytes = 0
    bad_before = stats["dest_bad"]

    def record_new(d: dict):
        def on_done(p: Piece, where: str) -> None:
            now = now_iso()
            conn.execute(
                "INSERT INTO archive_file (volume_id, dest_path, content_id, blake3, size, kind, source_file_id, plan_id, "
                "copied_at, verified_at, checked_at, state, copy_of, tags) VALUES (?,?,?,?,?,?,?,?,?,?,?,'ok',?,?) "
                "ON CONFLICT(volume_id, dest_path) DO UPDATE SET content_id=excluded.content_id, blake3=excluded.blake3, "
                "size=excluded.size, kind=excluded.kind, source_file_id=excluded.source_file_id, plan_id=excluded.plan_id, "
                "copied_at=excluded.copied_at, verified_at=excluded.verified_at, checked_at=excluded.checked_at, "
                "state='ok', problem=NULL, found=NULL, copy_of=excluded.copy_of, tags=excluded.tags",
                (mvid, where, d["content_id"], d["blake3"], d["size"], d["kind"], d["source_file_id"], d["plan_id"],
                 now, now, now, d["id"], d.get("tags")))
            if d["id"] in aside_of:         # its old version, moved aside, was replaced by this
                conn.execute("UPDATE archive_file SET superseded_by=(SELECT id FROM archive_file WHERE volume_id=? "
                             "AND dest_path=?) WHERE id=?", (mvid, where, aside_of[d["id"]]))
        return on_done

    def record_again(m: dict, d: dict):
        def on_done(p: Piece, where: str) -> None:
            now = now_iso()
            conn.execute("UPDATE archive_file SET dest_path=?, content_id=?, blake3=?, size=?, kind=?, source_file_id=?, "
                         "plan_id=?, copied_at=?, verified_at=?, checked_at=?, state='ok', problem=NULL, found=NULL, "
                         "copy_of=?, tags=? WHERE id=?", (where, d["content_id"], d["blake3"], d["size"], d["kind"],
                                                          d["source_file_id"], d["plan_id"], now, now, now, d["id"],
                                                          d.get("tags"), m["id"]))
        return on_done

    def damaged_aside(m: dict):
        def before(p: Piece) -> None:
            if os.path.lexists(writer.resolve(m["dest_path"])):
                supersede.move_aside(conn, mvid, writer, m, "damaged", m["id"], blake=m["found"])
        return before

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
            # A file the second copy's ledger doesn't know is at that place: if it's these bytes, keep it.
            if _same(writer, d["dest_path"], piece.expect, d["size"]):
                now = now_iso()
                conn.execute("INSERT INTO archive_file (volume_id, dest_path, content_id, blake3, size, kind, "
                             "source_file_id, plan_id, copied_at, verified_at, checked_at, state, copy_of, tags) "
                             "VALUES (?,?,?,?,?,?,?,?,?,?,?,'ok',?,?)",
                             (mvid, d["dest_path"], d["content_id"], d["blake3"], d["size"], d["kind"],
                              d["source_file_id"], d["plan_id"], now, now, now, d["id"], d.get("tags")))
                stats["adopted"] += 1
                done_bytes += d["size"]
                continue
        try:
            t.write(piece)
        except NotSame as e:
            # The archive disk's copy isn't what was copied there: never copy it on.
            conn.execute("UPDATE archive_file SET problem='mismatch', found=?, checked_at=? WHERE id=?",
                         (e.digest, now_iso(), d["id"]))
            stats["dest_bad"] += 1
        except ReadFailed as e:
            if dest_gone():
                raise JobStopped("destination_disconnected", f"{dname[0].upper()}{dname[1:]} was disconnected.") from None
            problem = "missing" if isinstance(e.exc, (FileNotFoundError, NotADirectoryError)) else "unreadable"
            conn.execute("UPDATE archive_file SET problem=?, checked_at=? WHERE id=?", (problem, now_iso(), d["id"]))
            stats["dest_bad"] += 1
        done_bytes += d["size"]
        ctx.report(files_done=i + 1, bytes_done=done_bytes, copied=t.files,
                   mbps=round(t.read_bytes / t.read_seconds / 1e6, 1) if t.read_seconds else None)
    t.flush()
    bad = stats["dest_bad"] - bad_before
    if bad:
        log_event(conn, "error", "archive_problems", f"Making the second copy found {bad:,} damaged or "
                  f"missing file{'s' if bad != 1 else ''} on {dname}.", volume_id=dvid, job_id=ctx.job_id)


def _follow(conn, dvid: int, mvid: int) -> None:
    """What each file is (kept, or moved aside and why) follows its archive disk's ledger."""
    drows = db.fetch_all(conn, "SELECT * FROM archive_file WHERE volume_id=? AND state IN ('ok', 'superseded') "
                               f"AND dest_path NOT IN {_OWN}", (dvid,))
    mine = {d["id"] for d in drows}
    by_copy = {m["copy_of"]: m for m in db.fetch_all(conn, "SELECT * FROM archive_file WHERE volume_id=? AND "
                                                           "copy_of IS NOT NULL", (mvid,)) if m["copy_of"] in mine}
    with db.tx(conn):
        for d in drows:
            m = by_copy.get(d["id"])
            if m is None or bytes(m["blake3"]) != bytes(d["blake3"]):
                continue
            by = by_copy.get(d["superseded_by"]) if d["superseded_by"] is not None else None
            if by is None and d["superseded_by"] is not None:
                # Replaced by a file on another archive disk: its copy is on whichever disk holds that one's copy.
                by = db.fetch_one(conn, "SELECT id FROM archive_file WHERE copy_of=? AND volume_id IN "
                                        "(SELECT id FROM volume WHERE role='mirror') ORDER BY id DESC LIMIT 1",
                                  (d["superseded_by"],))
            want = {"state": d["state"], "reason": d["reason"], "superseded_at": d["superseded_at"],
                    "superseded_by": by["id"] if by else None}
            if any(m[k] != v for k, v in want.items()):
                conn.execute("UPDATE archive_file SET state=?, reason=?, superseded_at=?, superseded_by=? WHERE id=?",
                             (want["state"], want["reason"], want["superseded_at"], want["superseded_by"], m["id"]))


def _own_files(ctx: JobContext, mir: dict, writer) -> None:
    """The second-copy disk's README, and the whole archive's manifest (which says which archive
    disk holds each file)."""
    from archivist.copy import finish     # finish queues this job: imported here, not at the top

    conn = ctx.conn
    out = finish.Out(ctx, mir, writer)
    mirrors = disks.of_role(conn, "mirror")
    held = dests_of(conn, mir["volume_id"])
    no = mir.get("set_no") or 1
    of = len(mirrors)
    names = ", ".join(disks.name(d) for d in held[:-1]) + (" and " if len(held) > 1 else "") + (
        disks.name(held[-1]) if held else "")
    lines = [
        f"{mir['label']}: the second copy of your archive",
        "",
        (f"This is second-copy disk {no} of {of}. " if of > 1 else "This is the second copy of your archive. ")
        + (f"It holds a copy of {names}, every file at the same place as there." if held else
           "It holds no archive disk's copy yet."),
        "",
        "Nothing on it is ever deleted. A file that no longer matches the archive is moved aside, into",
        "_Archivist/superseded/, the same as on the archive disks.",
        "",
        "_Archivist/manifest.csv.gz lists every file in the whole archive, which archive disk it is on and",
        "its BLAKE3 hash, so you can find a file and check it without Archivist.",
        "",
        f"Written {now_iso()[:10]} by Archivist.",
    ]
    out.put("README.txt", ("\n".join(lines) + "\n").encode())
    out.put("_Archivist/manifest.csv.gz", finish.manifest_bytes(conn))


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
