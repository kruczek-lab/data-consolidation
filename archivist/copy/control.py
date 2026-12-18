"""Starting, pausing and following the copying of the approved plan.

The archive disks are filled one at a time, in order (pack.py decides what goes on each).
For the disk being filled, copying is a chain of jobs: one 'copy' job per source drive, in
the order the drive-swap planner gives (cover.py). After each drive, that disk's remaining
items are given to drives again: a file that couldn't be read goes to the next drive that
has it, and a drive that's no longer needed is dropped from the list. Once nothing more can
be copied to the disk, a 'finish' job writes the disk's own files (its README, the manifest,
the reports and, on the disk with the music, the playlists) and copying moves on to the next
disk, asking for it (a blank disk, when it's a new one).

When a disk turns out to have less room than planned, what's left for it moves on to the
next disk; when it has more, it takes more (pack.repack).
"""

from __future__ import annotations

import json
import sqlite3

from archivist import db, settings
from archivist.archive import pack
from archivist.catalog import log_event
from archivist.copy import cover, eta
from archivist.jobs.queue import queue_job, request
from archivist.plan import build
from archivist.util import human_bytes, now_iso

COPY_KINDS = ("copy", "finish")
ACTIVE = ("queued", "running", "paused", "waiting_for_drive")


class CopyError(Exception):
    pass


def active_jobs(conn: sqlite3.Connection, states=ACTIVE) -> list[dict]:
    marks = ",".join("?" * len(states))
    return db.fetch_all(conn, f"SELECT * FROM job WHERE kind IN ('copy','finish') AND state IN ({marks}) ORDER BY id",
                        tuple(states))


def copying_plan(conn: sqlite3.Connection) -> int | None:
    row = conn.execute("SELECT value FROM meta WHERE key='copy_plan_id'").fetchone()
    return int(row[0]) if row and row[0] else None


def _set_meta(conn, key: str, value) -> None:
    if value is None:
        conn.execute("DELETE FROM meta WHERE key=?", (key,))
        return
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))


TOO_BIG = pack.TOO_BIG
WITH_ADVICE = ("destination_full", "destination_errors", "destination_denied")


def _meta(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def disk_volume(conn, no: int | None) -> dict | None:
    """The registered archive disk with that number."""
    if no is None:
        return None
    return db.fetch_one(conn, "SELECT id, label, set_no FROM volume WHERE role='destination' AND set_no=?", (no,))


def fit_disk(conn: sqlite3.Connection, plan_id: int, no: int, vid: int) -> dict | None:
    """The first time copying reaches archive disk ``no``, work out again what goes on it (and
    after it) from the room it really has."""
    mark = f"{plan_id}:{no}:{vid}"
    if _meta(conn, "packed_disk") == mark:
        return None
    out = pack.repack(conn, plan_id, no)
    _set_meta(conn, "packed_disk", mark)
    return out


def refit(conn: sqlite3.Connection) -> dict | None:
    """Place an approved plan's files still to copy on the archive disks again once the disks
    have changed since it was made (or last placed): one registered, a different size than
    assumed, or Settings changing their size or the room kept free. Copying does this anyway
    as it reaches each disk, but the Plan page should show it as soon as the disk is known.
    The caller makes sure no copy is running (it places files itself)."""
    row = conn.execute("SELECT id, basis FROM plan WHERE state='approved' ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    pid, now = row[0], build.disks_key(conn)
    mark = _meta(conn, "packed_for") or ""
    plan_of, _, was = mark.partition("|")
    if plan_of != str(pid):
        was = json.loads(row[1] or "{}").get("disks")
    if was == now:
        return None
    no = cover.current_disk(conn, pid)
    if no is None and conn.execute(f"SELECT 1 FROM plan_item p WHERE {cover.TODO} LIMIT 1", (pid,)).fetchone():
        # Nothing still to copy has a disk (none could take it): from the last disk copying reached.
        no = conn.execute("SELECT max(disk_no) FROM plan_item WHERE plan_id=? AND pinned=0 AND copy_state IS NOT NULL",
                          (pid,)).fetchone()[0] or 1
    if no is not None and ((_meta(conn, "packed_disk") or "").startswith(f"{pid}:{no}:") or conn.execute(
            "SELECT 1 FROM plan_item WHERE plan_id=? AND disk_no=? AND pinned=0 AND copy_state IS NOT NULL LIMIT 1",
            (pid, no)).fetchone()):
        no += 1         # copying has reached that disk: it knows best what still fits there (it may be full)
    # Files no disk can take are left without one, not failed: Settings may change again.
    out = pack.repack(conn, pid, no, fail_too_big=False) if no is not None else None
    _set_meta(conn, "packed_for", f"{pid}|{now}")
    if out and out["moved"] and copying_plan(conn) == pid:
        # Copying has started: the drives the disk being filled needs may have changed too.
        with db.tx(conn):
            if settings.get(conn, "dry_run") or active_jobs(conn, ("paused",)):
                cover.assign(conn, pid)     # resuming queues the rest, after the first drive
            else:
                _next(conn, pid)
    if out and (out["moved"] or out["too_big"]):
        n = conn.execute("SELECT count(DISTINCT disk_no) FROM plan_item WHERE plan_id=? AND disk_no IS NOT NULL",
                         (pid,)).fetchone()[0]
        log_event(conn, "info", "plan_refit", f"The archive disks changed, so the approved plan was laid out on them "
                  f"again: it now needs {n} archive disk{'' if n == 1 else 's'}.", dedup_key=f"refit:{pid}:{now}")
    return out


def _queue_finish(conn, vid: int) -> None:
    queue_job(conn, "finish", vid)


def _queue_copy(conn, vid: int, running: set[int]) -> None:
    if vid in running:
        # Its job is ending now, but the next disk needs this drive too: a job of its own, after this one.
        if conn.execute("SELECT 1 FROM job WHERE kind='copy' AND volume_id=? AND state IN ('queued','paused',"
                        "'waiting_for_drive')", (vid,)).fetchone():
            return
        conn.execute("INSERT INTO job (kind, volume_id, state, params, created_at) VALUES ('copy', ?, 'queued', '{}', ?)",
                     (vid, now_iso()))
    else:
        queue_job(conn, "copy", vid)


def _next(conn: sqlite3.Connection, plan_id: int, running: set[int] = frozenset()) -> dict:
    """Queue what comes next: a copy job for each drive the disk being filled still needs.
    When nothing more can be copied to that disk, its finish job, and on to the next disk."""
    conn.execute(f"UPDATE plan_item SET copy_state='failed', error=coalesce(error, ?) WHERE id IN "
                 f"(SELECT p.id FROM plan_item p WHERE {cover.TODO} AND p.disk_no IS NULL)", (TOO_BIG, plan_id))
    while True:
        no = cover.current_disk(conn, plan_id)
        prev = _meta(conn, "copy_disk")
        if prev is not None and (no is None or int(prev) != no):
            v = disk_volume(conn, int(prev))
            if v:
                _queue_finish(conn, v["id"])
        _set_meta(conn, "copy_disk", no)
        out = cover.assign(conn, plan_id, no)
        wanted = [d["volume_id"] for d in out["drives"]]
        for j in active_jobs(conn, ("queued", "paused", "waiting_for_drive")):
            if j["kind"] == "copy" and j["volume_id"] not in wanted:
                conn.execute("UPDATE job SET state='cancelled', finished_at=? WHERE id=?", (now_iso(), j["id"]))
        if out["uncovered"]["files"]:
            conn.execute(f"UPDATE plan_item SET copy_state='failed', error=coalesce(error, ?) WHERE id IN "
                         f"(SELECT p.id FROM plan_item p WHERE {cover.TODO}{cover.ON_DISK} AND p.source_volume_id IS NULL)",
                         ("No drive has a readable copy of it.", plan_id, no))
        if no is None:
            _finish_the_rest(conn, prev)
            return out
        if wanted:
            for vid in wanted:
                _queue_copy(conn, vid, running)
            return out
        # Nothing on this disk can be copied any more: on to the next one.


def _finish_the_rest(conn, prev: str | None) -> None:
    """Everything is copied: the disks that are connected get their own files written again
    too (the others when they're next connected)."""
    queued = {r[0] for r in conn.execute("SELECT volume_id FROM job WHERE kind='finish' AND state IN "
                                         "('queued','running','paused','waiting_for_drive')")}
    for (vid,) in conn.execute("SELECT v.id FROM volume v JOIN attached_device a ON a.volume_id=v.id AND "
                               "a.match_state='destination' WHERE v.role='destination' AND a.mount_path IS NOT NULL "
                               "ORDER BY v.set_no").fetchall():
        if vid not in queued:
            _queue_finish(conn, vid)
            queued.add(vid)
    if not queued:
        first = conn.execute("SELECT id FROM volume WHERE role='destination' ORDER BY set_no, id LIMIT 1").fetchone()
        if first:
            _queue_finish(conn, first[0])


def why_not_start(conn: sqlite3.Connection) -> str | None:
    """Why copying can't start now, or None."""
    plan = db.fetch_one(conn, "SELECT * FROM plan WHERE state='approved' ORDER BY id DESC LIMIT 1")
    if not plan:
        return "Approve a plan first."
    if build.is_stale(json.loads(plan["basis"]), build.basis(conn), approved=True):
        return ("The scans or decisions changed since this plan was approved. Look over the new plan and approve it, "
                "then start copying.")
    if not build.destination(conn):
        return ("Register an archive disk first (Drives page: a newly connected blank disk, then Use for the "
                "archive).")
    if any(j["state"] == "running" for j in active_jobs(conn)):
        return "Copying is already under way."
    return None


def start(conn: sqlite3.Connection) -> dict:
    """Switch dry run off and queue the copy jobs for the approved plan."""
    why = why_not_start(conn)
    if why:
        raise CopyError(why)
    plan = db.fetch_one(conn, "SELECT * FROM plan WHERE state='approved' ORDER BY id DESC LIMIT 1")
    with db.tx(conn):
        for j in active_jobs(conn):
            conn.execute("UPDATE job SET state='cancelled', finished_at=? WHERE id=?", (now_iso(), j["id"]))
        settings.put(conn, "dry_run", False)
        if copying_plan(conn) != plan["id"]:
            _set_meta(conn, "copy_plan_id", plan["id"])
            _set_meta(conn, "copy_started_at", now_iso())
        _set_meta(conn, "copy_disk", None)
        out = queue_drives(conn, plan["id"])
        todo = conn.execute(f"SELECT count(*), coalesce(sum(size), 0) FROM plan_item p WHERE {cover.TODO}",
                            (plan["id"],)).fetchone()
        disks = conn.execute(f"SELECT count(DISTINCT p.disk_no) FROM plan_item p WHERE {cover.TODO}",
                             (plan["id"],)).fetchone()[0]
        on = f" onto {disks} archive disks" if disks > 1 else ""
        log_event(conn, "info", "copy_started",
                  f"Copying started: {todo[0]:,} files ({human_bytes(todo[1])}){on}. Dry run is off.")
    return out


def queue_drives(conn: sqlite3.Connection, plan_id: int) -> dict:
    """Give the remaining items of the disk being filled to drives and queue a copy job for
    each drive, in order. With nothing left to copy, queue the finish jobs instead."""
    return _next(conn, plan_id)


def after_drive(conn: sqlite3.Connection, plan_id: int, vid: int | None = None) -> None:
    """Called at the end of each copy job (``vid``: the drive it copied from)."""
    if copying_plan(conn) != plan_id:
        return
    with db.tx(conn):
        out = cover.assign(conn, plan_id)
        if vid is not None and out["disk"] is not None and vid in [d["volume_id"] for d in out["drives"]]:
            # The drive's job went through everything it could give, so whatever is still given
            # to it wasn't readable there after all: the next drive with a copy gets it.
            conn.execute(f"UPDATE plan_item SET tried=coalesce(tried, ',') || ? || ',' WHERE id IN "
                         f"(SELECT p.id FROM plan_item p WHERE {cover.TODO}{cover.ON_DISK} AND p.source_volume_id=?)",
                         (vid, plan_id, out["disk"], vid))
        running = {j["volume_id"] for j in active_jobs(conn, ("running",)) if j["kind"] == "copy"}
        _next(conn, plan_id, running)


def pause(conn: sqlite3.Connection) -> int:
    n = 0
    for j in active_jobs(conn, ("queued", "running", "waiting_for_drive")):
        request(conn, j["id"], "pause")
        n += 1
    return n


def resume(conn: sqlite3.Connection) -> int:
    if settings.get(conn, "dry_run"):
        raise CopyError("Dry run is on. Start copying again from the Plan page.")
    n = 0
    for j in active_jobs(conn, ("paused",)):
        request(conn, j["id"], "resume")
        n += 1
    return n


def stop_for_new_plan(conn: sqlite3.Connection) -> None:
    """A newer plan was approved: what's queued belongs to the old one."""
    for j in active_jobs(conn, ("queued", "paused", "waiting_for_drive")):
        conn.execute("UPDATE job SET state='cancelled', finished_at=? WHERE id=?", (now_iso(), j["id"]))
    _set_meta(conn, "copy_plan_id", None)


def status(conn: sqlite3.Connection) -> dict:
    """How far copying of the approved plan has got."""
    plan = db.fetch_one(conn, "SELECT id FROM plan WHERE state='approved' ORDER BY id DESC LIMIT 1")
    jobs = active_jobs(conn)
    dry = bool(settings.get(conn, "dry_run"))
    out = {"started": False, "dry_run": dry, "can_start": why_not_start(conn) is None, "why_not": why_not_start(conn),
           "running": any(j["state"] == "running" for j in jobs),
           "paused": not any(j["state"] == "running" for j in jobs) and any(j["state"] == "paused" for j in jobs),
           "jobs": len(jobs)}
    if not plan:
        return out
    pid = plan["id"]
    started = copying_plan(conn) == pid
    out["started"] = started
    row = conn.execute(
        "SELECT count(*), coalesce(sum(size),0), "
        "sum(CASE WHEN pinned=1 OR copy_state='done' THEN 1 ELSE 0 END), "
        "coalesce(sum(CASE WHEN pinned=1 OR copy_state='done' THEN size ELSE 0 END),0), "
        "sum(CASE WHEN copy_state='failed' THEN 1 ELSE 0 END), "
        "coalesce(sum(CASE WHEN copy_state='failed' THEN size ELSE 0 END),0), "
        "sum(CASE WHEN copy_state='quarantined' THEN 1 ELSE 0 END), "
        "sum(CASE WHEN pinned=1 THEN 1 ELSE 0 END) "
        "FROM plan_item WHERE plan_id=?", (pid,)).fetchone()
    total, total_b, done, done_b, failed, failed_b, quar, pinned = (x or 0 for x in row)
    out.update({"plan_id": pid, "files": total, "bytes": total_b, "done_files": done, "done_bytes": done_b,
                "failed_files": failed, "failed_bytes": failed_b, "quarantined_files": quar,
                "already": pinned, "left_files": total - done - failed - quar,
                "left_bytes": total_b - done_b - failed_b - conn.execute(
                    "SELECT coalesce(sum(size),0) FROM plan_item WHERE plan_id=? AND copy_state='quarantined'",
                    (pid,)).fetchone()[0]})
    out["drives"] = cover.needed(conn, pid) if started else []
    no = cover.current_disk(conn, pid) if started else None
    out["seconds_left"] = None
    if started:
        # How long each drive will take to copy, at the pace copying has gone so far, and the files
        # for archive disks not reached yet (their drives are worked out when copying gets there).
        pace = eta.pace(conn)
        for d in out["drives"]:
            d["seconds"] = eta.drive_seconds(conn, pace, d["volume_id"], d["files"], d["bytes"])
        later = conn.execute(f"SELECT count(*), coalesce(sum(p.size), 0) FROM plan_item p WHERE {cover.TODO} "
                             "AND p.source_volume_id IS NULL AND p.disk_no>?", (pid, no or 0)).fetchone()
        out["later_seconds"] = round(pace.seconds(later[0], later[1])) if later[0] else 0
        out["seconds_left"] = sum(d["seconds"] for d in out["drives"]) + out["later_seconds"]
    out["disk"] = None
    if no is not None:
        v = disk_volume(conn, no)
        plugged = bool(v and conn.execute("SELECT 1 FROM attached_device WHERE volume_id=? AND match_state='destination' "
                                          "AND mount_path IS NOT NULL", (v["id"],)).fetchone())
        out["disk"] = {"no": no, "label": v["label"] if v else None, "registered": bool(v), "connected": plugged}
    planned = conn.execute("SELECT coalesce(max(disk_no), 0) FROM plan_item WHERE plan_id=?", (pid,)).fetchone()[0]
    have = conn.execute("SELECT count(*) FROM volume WHERE role='destination'").fetchone()[0]
    out["disks_total"] = max(planned, have)
    run = next((j for j in jobs if j["state"] == "running"), None)
    out["current"] = None
    if run:
        prog = json.loads(run["progress"] or "{}")
        label = None
        if run["volume_id"]:
            v = conn.execute("SELECT label FROM volume WHERE id=?", (run["volume_id"],)).fetchone()
            label = v[0] if v else None
        out["current"] = {"job_id": run["id"], "kind": run["kind"], "drive": label, "progress": prog}
    waiting = [j for j in jobs if j["state"] == "waiting_for_drive"]
    out["waiting_for_destination"] = any(j["pause_reason"] == "destination" for j in waiting)
    fin = db.fetch_one(conn, "SELECT state, summary, finished_at FROM job WHERE kind='finish' ORDER BY id DESC LIMIT 1")
    out["finished"] = bool(started and fin and fin["state"] == "done" and not jobs and out["left_files"] == 0)
    out["finished_at"] = fin["finished_at"] if out["finished"] else None
    paused = next((j for j in jobs if j["state"] == "paused" and j["pause_reason"] not in (None, "user")), None)
    out["paused_reason"] = paused["pause_reason"] if paused else None
    out["paused_text"] = None
    if paused:
        said = json.loads(paused["progress"] or "{}").get("stop_message")
        # The worker's whole message, with what to do, for the stops it writes one for.
        full = paused["error"] if paused["pause_reason"] in WITH_ADVICE else None
        out["paused_text"] = full or said or paused["error"]
    return out


def problems(conn: sqlite3.Connection, plan_id: int, offset: int = 0, limit: int = 200) -> dict:
    rows = db.fetch_all(conn,
        "SELECT p.id, p.dest_path, p.copied_path, p.size, p.copy_state, p.error, v.label AS drive, d.path AS src_dir, "
        "f.name AS src_name FROM plan_item p JOIN file f ON f.id=p.file_id JOIN dir d ON d.id=f.dir_id "
        "JOIN volume v ON v.id=f.volume_id WHERE p.plan_id=? AND p.copy_state IN ('failed','quarantined') "
        "ORDER BY p.copy_state, p.dest_path LIMIT ? OFFSET ?", (plan_id, limit, offset))
    total = conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND copy_state IN ('failed','quarantined')",
                         (plan_id,)).fetchone()[0]
    items = [{"id": r["id"], "path": r["copied_path"] or r["dest_path"], "planned": r["dest_path"], "size": r["size"],
              "state": r["copy_state"], "error": r["error"], "from_drive": r["drive"],
              "from_path": f"{r['src_dir']}/{r['src_name']}" if r["src_dir"] else r["src_name"]} for r in rows]
    return {"total": total, "items": items, "offset": offset}
