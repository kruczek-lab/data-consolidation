"""The 'repair' job: replacing missing or damaged files on an archive disk.

For each file the last check found missing, changed or unreadable, a good copy of the same
bytes is looked for: first on the second copy, then on the other archive disks (a file the
archive kept once can still be there, moved aside), then on any connected source drive that
has them. It's copied the same careful way as every copy (hashed while it's
read, read back from the disk before it gets its name). A damaged file is moved aside to
``_Archivist/superseded/`` only once its good copy is on the disk, never deleted.

Files the archive writes about itself (the README, the manifest, the reports) are written
again by the finish job instead. Repairing the mirror is just bringing it up to date.
"""

from __future__ import annotations

import json
import os
from collections import Counter

from blake3 import blake3

from archivist import db
from archivist.archive import disks, supersede
from archivist.archive.mirror import run_mirror
from archivist.archive.transfer import NotSame, Piece, ReadFailed, Transfer
from archivist.catalog import log_event
from archivist.copy.cover import UNREADABLE
from archivist.jobs.context import JobContext
from archivist.jobs.queue import queue_job
from archivist.music import retag
from archivist.safety.io import SourceReader
from archivist.util import CHUNK, human_bytes, now_iso


def good_copies(conn, row: dict, vid: int) -> tuple[list[tuple[str, bytes, int | None]], set[str]]:
    """Where these bytes can be read now: [(what, path to read, source file id)], and the
    names of drives that have them but aren't connected. Every other disk of the archive
    (the second copy first, then the other archive disks) comes before the source drives."""
    out: list[tuple[str, bytes, int | None]] = []
    waiting: set[str] = set()
    expect = bytes(row["blake3"])
    others = sorted((d for d in disks.all_disks(conn) if d["volume_id"] != vid),
                    key=lambda d: (d["role"] != "mirror", d.get("set_no") or 1))
    for other in others:
        paths = [p for (p,) in conn.execute(
            "SELECT dest_path FROM archive_file WHERE volume_id=? AND blake3=? AND problem IS NULL "
            "AND state IN ('ok', 'superseded') ORDER BY state, id", (other["volume_id"], expect))]
        if not paths:
            continue
        if disks.connected(other):
            who = disks.name(other)
            for path in paths:
                out.append((who, os.fsencode(os.path.join(other["mount_path"], path)), None))
        else:
            waiting.add(other["label"])
    if row.get("tags") and row.get("content_id"):
        # A song with tags written in: its original, from a source drive, is tagged again.
        c = conn.execute("SELECT blake3 FROM content WHERE id=?", (row["content_id"],)).fetchone()
        if c:
            expect = bytes(c[0])
    seen: set[int] = set()
    for fid, vid, label, path_raw, name_raw, mount, state in conn.execute(
            "SELECT f.id, f.volume_id, v.label, d.path_raw, f.name_raw, a.mount_path, a.match_state FROM file f "
            "JOIN content c ON c.id=f.content_id JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id "
            "LEFT JOIN attached_device a ON a.volume_id=f.volume_id AND a.match_state='matched' "
            "WHERE c.blake3=? AND v.role='source' AND (f.flags & ?)=0 ORDER BY a.mount_path IS NULL, f.read_error IS NOT NULL, f.id",
            (expect, UNREADABLE)):
        seen.add(fid)
        if mount and os.path.isdir(mount):
            rel = (path_raw + b"/" + name_raw) if path_raw else name_raw
            out.append((f"“{label}”", os.fsencode(mount) + b"/" + rel, fid))
        else:
            waiting.add(label)
    if row["source_file_id"] is not None and row["source_file_id"] not in seen:
        # Copied before it was fully hashed: the file it came from may still hold the same bytes.
        f = conn.execute("SELECT f.id, v.label, d.path_raw, f.name_raw, a.mount_path FROM file f JOIN dir d ON d.id=f.dir_id "
                         "JOIN volume v ON v.id=f.volume_id LEFT JOIN attached_device a ON a.volume_id=f.volume_id "
                         "AND a.match_state='matched' WHERE f.id=? AND v.role='source' AND (f.flags & ?)=0",
                         (row["source_file_id"], UNREADABLE)).fetchone()
        if f:
            if f[4] and os.path.isdir(f[4]):
                rel = (f[2] + b"/" + f[3]) if f[2] else f[3]
                out.append((f"“{f[1]}”", os.fsencode(f[4]) + b"/" + rel, f[0]))
            else:
                waiting.add(f[1])
    return out, waiting


def run_repair(ctx: JobContext) -> str:
    conn = ctx.conn
    d = disks.by_volume(conn, ctx.volume_id)
    if not d:
        return "Nothing to repair: that isn't an archive disk."
    if d["role"] == "mirror":
        return run_mirror(ctx)
    disks.need_writing_allowed(conn)
    writer = disks.writer_for(ctx, d)
    vid = d["volume_id"]
    rows = db.fetch_all(conn, "SELECT * FROM archive_file WHERE volume_id=? AND state='ok' AND problem IS NOT NULL "
                              "ORDER BY dest_path", (vid,))
    generated = [r for r in rows if r["kind"] == "generated"]
    copies = [r for r in rows if r["kind"] == "copy"]
    t = Transfer(ctx, d, writer)
    need: Counter = Counter()
    nowhere: list[str] = []
    ctx.report(force=True, phase="Repairing", files_total=len(copies), bytes_total=sum(r["size"] for r in copies),
               files_done=0, bytes_done=0, disk=d["label"])

    def on_done_for(row: dict, fid_box: dict):
        def on_done(p: Piece, where: str) -> None:
            now = now_iso()
            conn.execute("UPDATE archive_file SET dest_path=?, problem=NULL, found=NULL, copied_at=?, verified_at=?, "
                         "checked_at=?, source_file_id=coalesce(?, source_file_id) WHERE id=?",
                         (where, now, now, now, fid_box.get("fid"), row["id"]))
        return on_done

    def move_damaged(row: dict):
        def before(p: Piece) -> None:
            if os.path.lexists(writer.resolve(row["dest_path"])):
                supersede.move_aside(conn, vid, writer, row, "damaged", row["id"], blake=row["found"])
        return before

    done_bytes = 0
    try:
        for i, row in enumerate(copies):
            ctx.check_stop()
            ctx.report(current=row["dest_path"])
            sources, waiting = good_copies(conn, row, vid)
            fixed = False
            for what, path, fid in sources:
                root = os.path.dirname(path)
                reader = SourceReader([root])
                box = {"fid": fid}
                piece = Piece(target=row["dest_path"], size=row["size"], expect=bytes(row["blake3"]), mtime_ns=_mtime(path),
                              read=lambda path=path, reader=reader: reader.read_chunks(path), shown=row["dest_path"],
                              on_done=on_done_for(row, box),
                              before_place=move_damaged(row) if row["problem"] != "missing" else None)
                if row.get("tags") and fid is not None:
                    piece = _tagged_again(conn, ctx, row, reader, path, piece)
                    if piece is None:
                        continue        # that drive's copy isn't the original either: the next one
                try:
                    t.write(piece)
                    fixed = True
                    break
                except (NotSame, ReadFailed):
                    continue            # that copy isn't good either: the next one
            if not fixed:
                if waiting:
                    for label in waiting:
                        need[label] += 1
                else:
                    nowhere.append(row["dest_path"])
            done_bytes += row["size"]
            ctx.report(files_done=i + 1, bytes_done=done_bytes)
        t.flush()
    finally:
        t.close()

    text = f"Repaired {t.files:,} file{'s' if t.files != 1 else ''} ({human_bytes(t.bytes)}) on {disks.name(d)}."
    if generated:
        from archivist.copy import control as copy_control
        plan = conn.execute("SELECT id FROM plan WHERE state='approved' ORDER BY id DESC LIMIT 1").fetchone()
        n = len(generated)
        if plan and copy_control.copying_plan(conn) == plan[0] and not copy_control.active_jobs(conn):
            queue_job(conn, "finish", vid)
            text += f" The archive's own {n} file{'s are' if n != 1 else ' is'} written again next."
        else:
            text += f" The archive's own {n} file{'s are' if n != 1 else ' is'} written again when copying next finishes."
    if need:
        text += " Connect " + ", ".join(f"“{k}” ({v:,})" for k, v in need.most_common()) + " to repair the rest."
    if nowhere:
        text += (f" No good copy of {len(nowhere):,} file{'s' if len(nowhere) != 1 else ''} is known anywhere: "
                 "they stay as they are, listed on the Archive page.")
        log_event(conn, "error", "repair_impossible", f"{len(nowhere):,} damaged or missing file"
                  f"{'s' if len(nowhere) != 1 else ''} on “{d['label']}” have no good copy anywhere, e.g. {nowhere[0]}.",
                  volume_id=vid, job_id=ctx.job_id)
    ctx.notify("archive", f"{d['label']}: repair finished", text)
    return text


def _tagged_again(conn, ctx: JobContext, row: dict, reader: SourceReader, path: bytes, piece: Piece) -> Piece | None:
    """The tagged copy made again from the original: the same tags written into the same bytes
    give the same bytes, checked against what was archived. If they don't (a newer tag writer),
    the original is put back unchanged instead, and the list says so: its sound is never at risk."""
    c = conn.execute("SELECT blake3, size FROM content WHERE id=?", (row["content_id"],)).fetchone()
    if not c:
        return None
    try:
        data = b"".join(reader.read_chunks(path))
    except OSError:
        return None
    if len(data) != c[1] or blake3(data).digest() != bytes(c[0]):
        return None
    ext = row["dest_path"].rpartition(".")[2].lower()
    try:
        tagged = retag.apply(data, ext, json.loads(row["tags"]))
    except (retag.RetagError, ValueError):
        tagged = None
    if tagged is not None and blake3(tagged).digest() == bytes(row["blake3"]):
        data = tagged
    else:
        done = piece.on_done

        def on_done(p: Piece, where: str) -> None:
            done(p, where)
            conn.execute("UPDATE archive_file SET blake3=?, size=?, tags=NULL WHERE id=?",
                         (bytes(c[0]), c[1], row["id"]))

        piece.on_done = on_done
        piece.expect, piece.size = bytes(c[0]), c[1]
        log_event(conn, "warn", "repaired_untagged", f"{row['dest_path']} was put back as the original, without the "
                  "tags written into it before: they couldn't be written the same way again.", job_id=ctx.job_id,
                  volume_id=row["volume_id"], dedup_key=f"untaggedrepair:{ctx.job_id}")
    piece.size = len(data)
    piece.read = lambda data=data: (data[i:i + CHUNK] for i in range(0, len(data), CHUNK))
    return piece


def _mtime(path: bytes) -> int | None:
    try:
        return os.lstat(path).st_mtime_ns
    except OSError:
        return None
