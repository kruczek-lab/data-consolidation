"""Creating and controlling jobs. Used by the web API, the worker and the device manager."""

from __future__ import annotations

import json
import sqlite3

from archivist import db
from archivist.util import now_iso

KINDS = {
    "inventory": "Inventory",
    "hash": "Deep scan (hashing)",
    "backup": "Catalog backup",
    "analyze": "Finding duplicates",
    "resolve": "Deciding what to keep",
    "plan": "Making the copy plan",
    "copy": "Copying",
    "finish": "Writing the archive's README, manifest and report",
    "verify": "Checking the archive",
    "mirror": "Updating the second copy",
    "repair": "Repairing the archive",
    "purge": "Removing replaced files",
}
ACTIVE = ("queued", "running", "paused", "waiting_for_drive")


def queue_job(conn: sqlite3.Connection, kind: str, volume_id: int | None = None, *,
              params: dict | None = None, then_kind: str | None = None) -> int:
    """Queue a job unless an equivalent one is already active; returns its id."""
    if kind not in KINDS:
        raise ValueError(f"unknown job kind {kind!r}")
    existing = db.fetch_one(conn, f"SELECT id FROM job WHERE kind=? AND volume_id IS ? AND state IN ({','.join('?' * len(ACTIVE))})",
                            (kind, volume_id, *ACTIVE))
    if existing:
        if then_kind:
            conn.execute("UPDATE job SET then_kind=? WHERE id=?", (then_kind, existing["id"]))
        return existing["id"]
    cur = conn.execute("INSERT INTO job (kind, volume_id, state, params, then_kind, created_at) VALUES (?,?,?,?,?,?)",
                       (kind, volume_id, "queued", json.dumps(params or {}), then_kind, now_iso()))
    return cur.lastrowid


def request(conn: sqlite3.Connection, job_id: int, action: str) -> dict:
    """pause, resume or cancel. Running jobs stop at their next checkpoint (within a second)."""
    job = db.fetch_one(conn, "SELECT * FROM job WHERE id=?", (job_id,))
    if not job:
        raise KeyError(job_id)
    state = job["state"]
    if action == "pause":
        if state == "running":
            conn.execute("UPDATE job SET requested='pause' WHERE id=?", (job_id,))
        elif state in ("queued", "waiting_for_drive"):
            conn.execute("UPDATE job SET state='paused', pause_reason='user' WHERE id=?", (job_id,))
    elif action == "resume":
        if state in ("paused", "failed", "waiting_for_drive"):
            conn.execute("UPDATE job SET state='queued', pause_reason=NULL, requested=NULL, error=NULL WHERE id=?", (job_id,))
    elif action == "cancel":
        if state == "running":
            conn.execute("UPDATE job SET requested='cancel' WHERE id=?", (job_id,))
        elif state in ("queued", "paused", "waiting_for_drive", "failed"):
            conn.execute("UPDATE job SET state='cancelled', finished_at=? WHERE id=?", (now_iso(), job_id))
    else:
        raise ValueError(action)
    return db.fetch_one(conn, "SELECT * FROM job WHERE id=?", (job_id,))
