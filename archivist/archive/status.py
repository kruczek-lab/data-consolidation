"""What the Archive page shows: each archive disk, its last check, what's wrong, what was
moved aside, and whether the second copy is up to date."""

from __future__ import annotations

import json
import os
from datetime import timedelta

from archivist import db, settings
from archivist.archive import disks, mirror
from archivist.archive.repair import good_copies
from archivist.util import parse_iso

ARCHIVE_KINDS = ("verify", "mirror", "repair", "purge")
ACTIVE = ("queued", "running", "paused", "waiting_for_drive")
REASONS = {
    "replaced": "A better copy of it is in the archive.",
    "duplicate": "The same file is in the archive elsewhere.",
    "damaged": "It was damaged on the disk; a good copy took its place.",
    "changed": "It no longer matched the destination.",
}


def _job(conn, vid: int) -> dict | None:
    j = db.fetch_one(conn, f"SELECT id, kind, state, progress, pause_reason, error FROM job WHERE volume_id=? AND kind IN "
                           f"({','.join('?' * len(ARCHIVE_KINDS))}) AND state IN ({','.join('?' * len(ACTIVE))}) "
                           "ORDER BY state='running' DESC, id LIMIT 1", (vid, *ARCHIVE_KINDS, *ACTIVE))
    if not j:
        return None
    prog = json.loads(j["progress"] or "{}")
    return {"id": j["id"], "kind": j["kind"], "state": j["state"], "pause_reason": j["pause_reason"],
            "progress": prog, "message": prog.get("stop_message") or j["error"]}


def last_check(conn, vid: int) -> dict | None:
    r = db.fetch_one(conn, "SELECT * FROM verify_run WHERE volume_id=? ORDER BY id DESC LIMIT 1", (vid,))
    if not r:
        return None
    done = db.fetch_one(conn, "SELECT finished_at FROM verify_run WHERE volume_id=? AND state='done' ORDER BY id DESC "
                              "LIMIT 1", (vid,))
    ex = json.loads(r["examples"] or "{}")
    return {"id": r["id"], "state": r["state"], "scheduled": bool(r["scheduled"]), "started_at": r["started_at"],
            "finished_at": r["finished_at"], "files": r["files"], "bytes": r["bytes"], "ok": r["ok"],
            "missing": r["missing"], "mismatch": r["mismatch"], "unreadable": r["unreadable"],
            "unexpected": r["unexpected"], "unexpected_bytes": r["unexpected_bytes"],
            "partials": ex.get("partials", 0), "last_done_at": done["finished_at"] if done else None}


def next_check(conn, vid: int) -> str | None:
    days = int(settings.get(conn, "scrub_days"))
    if not days:
        return None
    base = due_base(conn, vid)
    if not base:
        return None
    t = parse_iso(base)
    return (t + timedelta(days=days)).isoformat(timespec="seconds") if t else None


def due_base(conn, vid: int) -> str | None:
    """When the disk was last checked (or first written, if never)."""
    r = conn.execute("SELECT max(finished_at) FROM verify_run WHERE volume_id=? AND state='done'", (vid,)).fetchone()
    if r and r[0]:
        return r[0]
    r = conn.execute("SELECT min(copied_at) FROM archive_file WHERE volume_id=?", (vid,)).fetchone()
    return r[0] if r else None


def card(conn, d: dict) -> dict:
    vid = d["volume_id"]
    connected = disks.connected(d)
    free = total = None
    if connected:
        try:
            st = os.statvfs(d["mount_path"])
            free, total = st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
        except OSError:
            pass
    held = conn.execute("SELECT count(*), coalesce(sum(size), 0) FROM archive_file WHERE volume_id=? AND state='ok'",
                        (vid,)).fetchone()
    aside = conn.execute("SELECT count(*), coalesce(sum(size), 0) FROM archive_file WHERE volume_id=? "
                         "AND state='superseded'", (vid,)).fetchone()
    probs = {k: v for k, v in conn.execute("SELECT problem, count(*) FROM archive_file WHERE volume_id=? AND state='ok' "
                                           "AND problem IS NOT NULL GROUP BY problem", (vid,))}
    out = {"volume_id": vid, "label": d["label"], "role": d["role"], "connected": connected, "free": free,
           "total": total or d.get("size_bytes"), "files": held[0], "bytes": held[1],
           "superseded": {"files": aside[0], "bytes": aside[1]},
           "problems": {"missing": probs.get("missing", 0), "mismatch": probs.get("mismatch", 0),
                        "unreadable": probs.get("unreadable", 0), "total": sum(probs.values())},
           "last_check": last_check(conn, vid), "next_check": next_check(conn, vid), "job": _job(conn, vid)}
    if d["role"] == "mirror":
        dest = disks.disk(conn, "destination")
        if dest:
            left, left_b = mirror.behind(conn, dest["volume_id"], vid)
            synced = conn.execute("SELECT value FROM meta WHERE key='mirror_synced_at'").fetchone()
            out["behind"] = {"files": left, "bytes": left_b}
            out["synced_at"] = synced[0] if synced else None
    return out


def overview(conn) -> dict:
    ds = disks.all_disks(conn)
    return {"disks": [card(conn, d) for d in ds], "scrub_days": int(settings.get(conn, "scrub_days")),
            "dry_run": bool(settings.get(conn, "dry_run")),
            "has_destination": any(d["role"] == "destination" for d in ds),
            "has_mirror": any(d["role"] == "mirror" for d in ds),
            "reasons": REASONS}


def problems(conn, vid: int, offset: int = 0, limit: int = 100) -> dict:
    d = disks.by_volume(conn, vid)
    if not d:
        raise KeyError(vid)
    other = disks.disk(conn, "mirror" if d["role"] == "destination" else "destination")
    total = conn.execute("SELECT count(*) FROM archive_file WHERE volume_id=? AND state='ok' AND problem IS NOT NULL",
                         (vid,)).fetchone()[0]
    rows = db.fetch_all(conn, "SELECT * FROM archive_file WHERE volume_id=? AND state='ok' AND problem IS NOT NULL "
                              "ORDER BY dest_path LIMIT ? OFFSET ?", (vid, limit, offset))
    items = []
    for r in rows:
        if r["kind"] == "generated":
            fix = {"now": [], "connect": [], "how": "Written again by the next repair."}
        elif d["role"] == "mirror":
            fix = {"now": [], "connect": [], "how": "Copied again from the destination when the second copy is updated."}
        else:
            now, waiting = good_copies(conn, r, other)
            fix = {"now": sorted({w for w, _p, _f in now}), "connect": sorted(waiting), "how": None}
        items.append({"id": r["id"], "path": r["dest_path"], "size": r["size"], "problem": r["problem"],
                      "kind": r["kind"], "checked_at": r["checked_at"], "verified_at": r["verified_at"], "fix": fix})
    return {"total": total, "offset": offset, "items": items}


def superseded(conn, vid: int, offset: int = 0, limit: int = 100) -> dict:
    total = conn.execute("SELECT count(*) FROM archive_file WHERE volume_id=? AND state='superseded'", (vid,)).fetchone()[0]
    rows = db.fetch_all(conn, "SELECT a.*, b.dest_path AS by_path FROM archive_file a LEFT JOIN archive_file b "
                              "ON b.id=a.superseded_by WHERE a.volume_id=? AND a.state='superseded' "
                              "ORDER BY a.superseded_at DESC, a.dest_path LIMIT ? OFFSET ?", (vid, limit, offset))
    return {"total": total, "offset": offset, "items": [
        {"id": r["id"], "path": r["dest_path"], "was": r["moved_from"], "size": r["size"], "reason": r["reason"],
         "why": REASONS.get(r["reason"] or "", ""), "by": r["by_path"], "at": r["superseded_at"]} for r in rows]}


def unexpected(conn, vid: int) -> dict:
    r = db.fetch_one(conn, "SELECT id, finished_at, unexpected, unexpected_bytes, examples FROM verify_run "
                           "WHERE volume_id=? AND state='done' ORDER BY id DESC LIMIT 1", (vid,))
    if not r:
        return {"total": 0, "bytes": 0, "items": [], "checked_at": None}
    ex = json.loads(r["examples"] or "{}")
    return {"total": r["unexpected"], "bytes": r["unexpected_bytes"], "items": ex.get("unexpected", []),
            "checked_at": r["finished_at"]}
