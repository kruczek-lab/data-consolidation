"""The 'purge' job: deleting the files moved aside to ``_Archivist/superseded/``.

Only ever run because you asked for it, for one disk, after typing its name. It deletes
only what was moved aside before you asked, and only where what replaced the file is still
in the archive and read back right at its last check; anything else is kept.
"""

from __future__ import annotations

from archivist import db
from archivist.archive import disks
from archivist.catalog import log_event
from archivist.jobs.context import JobContext
from archivist.util import human_bytes, now_iso


def run_purge(ctx: JobContext) -> str:
    conn = ctx.conn
    disks.need_writing_allowed(conn)
    d = disks.by_volume(conn, ctx.volume_id)
    if not d:
        return "Nothing to remove: that isn't an archive disk."
    writer = disks.writer_for(ctx, d)
    vid = d["volume_id"]
    before = ctx.params.get("before") or now_iso()
    # What replaced a file may be on another disk of the same set (another archive disk).
    rows = db.fetch_all(conn, "SELECT a.id, a.dest_path, a.size, b.id AS by_id, b.state AS by_state, b.problem AS by_problem "
                              "FROM archive_file a LEFT JOIN archive_file b ON b.id=a.superseded_by AND b.volume_id IN "
                              "(SELECT id FROM volume WHERE role=?) "
                              "WHERE a.volume_id=? AND a.state='superseded' AND a.superseded_at <= ? "
                              "AND substr(a.dest_path, 1, ?) = ? ORDER BY a.dest_path",
                        (d["role"], vid, before, len(disks.SUPERSEDED) + 1, disks.SUPERSEDED + "/"))
    removed = removed_bytes = kept = 0
    ctx.report(force=True, phase="Removing replaced files", files_total=len(rows), files_done=0, disk=d["label"])
    batch: list[int] = []

    def save() -> None:
        if batch:
            with db.tx(conn):
                conn.executemany("DELETE FROM archive_file WHERE id=?", [(i,) for i in batch])
            batch.clear()

    try:
        for i, r in enumerate(rows):
            ctx.check_stop()
            if r["by_id"] is None or r["by_state"] != "ok" or r["by_problem"] is not None:
                kept += 1               # what replaced it isn't there, or isn't healthy: keep this one
                continue
            try:
                writer.check_mounted()
                writer.remove(r["dest_path"])
            except OSError as e:
                raise disks.failure(ctx, d, writer, e, "Removing a replaced file") from None
            batch.append(r["id"])
            removed += 1
            removed_bytes += r["size"]
            if len(batch) >= 500:
                save()
            ctx.report(files_done=i + 1)
    finally:
        save()
    try:
        writer.remove_empty_dirs(disks.SUPERSEDED)     # folders left empty
    except OSError:
        pass
    text = f"Removed {removed:,} replaced file{'s' if removed != 1 else ''} ({human_bytes(removed_bytes)}) from “{d['label']}”."
    if kept:
        text += (f" Kept {kept:,}: what replaced {'them' if kept != 1 else 'it'} isn't in the archive or didn't read "
                 "back right at its last check.")
    log_event(conn, "info", "archive_purged", text, volume_id=vid, job_id=ctx.job_id)
    return text
