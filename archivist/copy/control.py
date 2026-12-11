"""Starting, pausing and following the copying of the approved plan.

Copying is a chain of jobs: one 'copy' job per source drive, in the order the drive-swap
planner gives (cover.py), then one 'finish' job that writes the archive's own files (the
README, the manifest, the reports, the playlists). After each drive, the plan's remaining
items are given to drives again: a file that couldn't be read goes to the next drive that
has it, and a drive that's no longer needed is dropped from the list.
"""

from __future__ import annotations

import json
import sqlite3

from archivist import db, settings
from archivist.catalog import log_event
from archivist.copy import cover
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


def why_not_start(conn: sqlite3.Connection) -> str | None:
    """Why copying can't start now, or None."""
    plan = db.fetch_one(conn, "SELECT * FROM plan WHERE state='approved' ORDER BY id DESC LIMIT 1")
    if not plan:
        return "Approve a plan first."
    if build.is_stale(json.loads(plan["basis"]), build.basis(conn), approved=True):
        return ("The scans or decisions changed since this plan was approved. Look over the new plan and approve it, "
                "then start copying.")
    if not build.destination(conn):
        return "Register the destination drive first (Drives page: a new drive, then Use as the destination)."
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
        out = queue_drives(conn, plan["id"])
        todo = conn.execute(f"SELECT count(*), coalesce(sum(size), 0) FROM plan_item p WHERE {cover.TODO}",
                            (plan["id"],)).fetchone()
        log_event(conn, "info", "copy_started",
                  f"Copying started: {todo[0]:,} files ({human_bytes(todo[1])}) from {len(out['drives'])} "
                  f"drive{'s' if len(out['drives']) != 1 else ''}. Dry run is off.")
    return out


def queue_drives(conn: sqlite3.Connection, plan_id: int) -> dict:
    """Give the remaining items to drives and queue a copy job for each drive, in order.
    With nothing left to copy, queue the finish job instead."""
    out = cover.assign(conn, plan_id)
    wanted = [d["volume_id"] for d in out["drives"]]
    for j in active_jobs(conn, ("queued", "paused", "waiting_for_drive")):
        if j["kind"] == "copy" and j["volume_id"] not in wanted:
            conn.execute("UPDATE job SET state='cancelled', finished_at=? WHERE id=?", (now_iso(), j["id"]))
    if out["uncovered"]["files"]:
        conn.execute(f"UPDATE plan_item SET copy_state='failed', error=coalesce(error, ?) WHERE id IN "
                     f"(SELECT p.id FROM plan_item p WHERE {cover.TODO} AND p.source_volume_id IS NULL)",
                     ("No drive has a readable copy of it.", plan_id))
    for vid in wanted:
        queue_job(conn, "copy", vid)
    if not wanted:
        queue_job(conn, "finish")
    return out


def after_drive(conn: sqlite3.Connection, plan_id: int, vid: int | None = None) -> None:
    """Called at the end of each copy job (``vid``: the drive it copied from)."""
    if copying_plan(conn) != plan_id:
        return
    with db.tx(conn):
        out = cover.assign(conn, plan_id)
        wanted = [d["volume_id"] for d in out["drives"]]
        if vid is not None and vid in wanted:
            # The drive's job went through everything it could give, so whatever is still given
            # to it wasn't readable there after all: the next drive with a copy gets it.
            conn.execute(f"UPDATE plan_item SET tried=coalesce(tried, ',') || ? || ',' WHERE id IN "
                         f"(SELECT p.id FROM plan_item p WHERE {cover.TODO} AND p.source_volume_id=?)",
                         (vid, plan_id, vid))
            out = cover.assign(conn, plan_id)
            wanted = [d["volume_id"] for d in out["drives"]]
        mine = {j["volume_id"] for j in active_jobs(conn, ("running",)) if j["kind"] == "copy"}
        for j in active_jobs(conn, ("queued", "paused", "waiting_for_drive")):
            if j["kind"] == "copy" and j["volume_id"] not in wanted:
                conn.execute("UPDATE job SET state='cancelled', finished_at=? WHERE id=?", (now_iso(), j["id"]))
        if out["uncovered"]["files"]:
            conn.execute(f"UPDATE plan_item SET copy_state='failed', error=coalesce(error, ?) WHERE id IN "
                         f"(SELECT p.id FROM plan_item p WHERE {cover.TODO} AND p.source_volume_id IS NULL)",
                         ("No drive has a readable copy of it.", plan_id))
        for vid in wanted:
            if vid not in mine:
                queue_job(conn, "copy", vid)
        others = [j for j in active_jobs(conn) if j["kind"] == "copy" and j["volume_id"] not in mine]
        if not wanted and not others:
            queue_job(conn, "finish")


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
    out["paused_text"] = (json.loads(paused["progress"] or "{}").get("stop_message") or paused["error"]) if paused else None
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
