"""What the screens show, assembled from the catalog. Plain words live here, not in the frontend."""

from __future__ import annotations

import json

from archivist import db, heartbeat, settings
from archivist.catalog import NOT_CONTENT, NOT_HASHED, Flags, flag_labels
from archivist.devices import erase, identity, linkspeed, smart
from archivist.helper import mountopts
from archivist.integrity.grades import CHECKER_VERSION
from archivist.jobs.queue import KINDS
from archivist.util import fs_name, human_bytes, parse_iso
from archivist.web import duplicates as dup_views
from archivist.web import review as review_views
from archivist.web import health as health_views

NC = int(NOT_CONTENT)
NH = int(NOT_HASHED)

STATE_LABELS = {
    "queued": "Queued",
    "running": "Running",
    "paused": "Paused",
    "waiting_for_drive": "Waiting for the drive",
    "done": "Done",
    "failed": "Stopped with an error",
    "cancelled": "Cancelled",
}
PAUSE_LABELS = {
    "user": "Paused by you.",
    "drive_disconnected": "The drive was unplugged. Plug it back in and the scan continues where it left off.",
    "io_errors": "Paused because the drive returned several read errors in a row. It may be failing.",
    "restart": "Resuming after a restart.",
    "shutdown": "Paused while the service was stopping. It resumes on its own.",
    "crashed": "Paused because Archivist stopped unexpectedly several times while doing this, most likely for lack "
               "of memory. Press Resume to try again, and please report it.",
}
COPY_PAUSE_LABELS = {
    "drive_disconnected": "The drive was unplugged. Plug it back in and copying goes on where it left off.",
    "destination": "Waiting for the archive disk it fills. Plug it in and copying goes on by itself.",
    "destination_full": "The archive disk is full. Press Resume on the Plan page: the rest goes on the next disk.",
    "destination_errors": "Copies didn't read back right, or the archive disk gave errors. Check the disk, then resume.",
    "destination_denied": "Writing on the archive disk was refused: a permission problem, not damage. See the setup "
                          "guide, then resume.",
    "dry_run": "Dry run is on. Start copying again from the Plan page.",
    "io_errors": "Paused because the drive returned several read errors in a row. Resuming takes what it can't read "
                 "from another drive.",
}
ARCHIVE_PAUSE_LABELS = {
    "drive_disconnected": "The disk was unplugged. Plug it back in and this goes on where it left off.",
    "destination": "The second copy is made from its archive disks: plug one of them in too.",
    "archive_full": "The disk is full. Make room, or remove replaced files on the Archive page, then resume.",
    "archive_errors": "The disk gave errors, or copies didn't read back right. Check the disk, then resume.",
    "archive_denied": "Writing on the disk was refused: a permission problem, not damage. See the setup guide, "
                      "then resume.",
    "io_errors": "Paused because the disk returned several read errors in a row. It may be failing.",
    "dry_run": "Dry run is on, so nothing is written. Start copying on the Plan page switches it off.",
}
SCAN_LABELS = {"never": "Not scanned yet", "inventory": "Inventory in progress", "inventoried": "Inventory only",
               "hashing": "Deep scan in progress", "scanned": "Deep-scanned"}


def _short_date(iso: str | None) -> str:
    t = parse_iso(iso)
    return t.astimezone().strftime("%-d %b %Y") if t else ""




# ── jobs ───────────────────────────────────────────────────────────────────────
def job_view(j: dict) -> dict:
    prog = json.loads(j.get("progress") or "{}")
    total = prog.get("bytes_total")
    done = prog.get("bytes_done")
    pct = None
    if total:
        pct = round(100 * (done or 0) / total, 1)
    elif j["kind"] == "analyze" and prog.get("steps"):
        part = (prog.get("items_done") or 0) / prog["items_total"] if prog.get("items_total") else 0
        pct = round(100 * ((prog.get("step") or 1) - 1 + min(part, 1)) / prog["steps"], 1)
    elif j["kind"] == "inventory" and prog.get("dirs_done") is not None:
        d, p = prog.get("dirs_done") or 0, prog.get("dirs_pending") or 0
        pct = round(100 * d / (d + p), 1) if d + p else None
    explain = ""
    if j["state"] in ("paused", "waiting_for_drive"):
        reason = j.get("pause_reason") or ""
        if j["kind"] in ("copy", "finish"):
            explain = COPY_PAUSE_LABELS.get(reason)
        elif j["kind"] in ("verify", "mirror", "repair", "purge"):
            explain = ARCHIVE_PAUSE_LABELS.get(reason)
        else:
            explain = None
        explain = explain or PAUSE_LABELS.get(reason, "")
        if j["state"] == "waiting_for_drive" and not explain:
            explain = "Plug the drive in to start."
    return {
        "id": j["id"], "kind": j["kind"], "kind_label": KINDS.get(j["kind"], j["kind"]),
        "volume_id": j.get("volume_id"), "label": j.get("label"),
        "state": j["state"], "state_label": STATE_LABELS.get(j["state"], j["state"]),
        "pause_reason": j.get("pause_reason"), "explanation": explain,
        "requested": j.get("requested"), "progress": prog, "percent": pct,
        "summary": j.get("summary"), "error": j.get("error"),
        "created_at": j["created_at"], "started_at": j.get("started_at"), "finished_at": j.get("finished_at"),
        "then_kind": j.get("then_kind"),
    }


def jobs(conn, *, active_only=False, volume_id=None, limit=50) -> list[dict]:
    where, args = [], []
    if active_only:
        where.append("j.state IN ('queued','running','paused','waiting_for_drive')")
    if volume_id is not None:
        where.append("j.volume_id=?")
        args.append(volume_id)
    sql = ("SELECT j.*, v.label FROM job j LEFT JOIN volume v ON v.id=j.volume_id"
           + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY j.id DESC LIMIT ?")
    return [job_view(j) for j in db.fetch_all(conn, sql, (*args, limit))]


# ── drives ─────────────────────────────────────────────────────────────────────
def _latest_by_volume(conn, table: str) -> dict[int, dict]:
    rows = db.fetch_all(conn, f"SELECT t.* FROM {table} t JOIN (SELECT volume_id, max(id) AS id FROM {table} "
                              f"GROUP BY volume_id) m ON m.id=t.id")
    return {r["volume_id"]: r for r in rows}


RISK = {"at_risk": 0, "caution": 1, "unknown": 2, "good": 3}


def drive_card(v: dict, health: dict | None, conn_row: dict | None, attached: dict | None, job: dict | None,
               disk: dict | None) -> dict:
    connected = bool(attached and attached["match_state"] in ("matched", "destination", "mirror"))
    link = None
    if conn_row:
        link_d = {"bus": conn_row["bus"], "mbps": conn_row["link_mbps"], "driver": conn_row["usb_driver"]}
        link = {"bus": conn_row["bus"], "mbps": conn_row["link_mbps"], "driver": conn_row["usb_driver"],
                "label": linkspeed.describe(link_d), "slow": bool(conn_row["slow_port"]), "slow_reason": conn_row["slow_reason"],
                "measured_mbps": conn_row["measured_read_mbps"], "attached_at": conn_row["attached_at"],
                "detached_at": conn_row["detached_at"]}
    verdict = (health or {}).get("verdict") or "unknown"
    attention = []
    if connected and link and link["slow"]:
        attention.append({"kind": "slow_port", "text": link["slow_reason"]})
    if verdict in ("caution", "at_risk"):
        attention.append({"kind": "health", "text": health["summary"] + (
            ". Image it with ddrescue before a deep scan, so it's read only once." if v["scan_state"] != "scanned" else ".")})
    if job and job["state"] == "paused" and job["pause_reason"] == "io_errors":
        attention.append({"kind": "io_errors", "text": job["explanation"]})
    if v.get("pending_bytes"):
        attention.append({"kind": "pending", "text": f"Connect it to confirm possible duplicates ({human_bytes(v['pending_bytes'])} to read)."})
    scan_label = SCAN_LABELS.get(v["scan_state"], v["scan_state"])
    if v["scan_state"] == "scanned" and v.get("last_deep_at"):
        scan_label = f"Deep-scanned {_short_date(v['last_deep_at'])}"
    elif v["scan_state"] == "inventoried" and v.get("last_inventory_at"):
        scan_label = f"Inventory done {_short_date(v['last_inventory_at'])} · deep scan not started"
    profile = {"windows_system": "Old Windows system drive: your files are kept, the OS and programs only listed.",
               "macos_system": "Old macOS system drive: your files are kept, the OS and apps only listed."}.get(v.get("profile") or "")
    return {
        "id": v["id"], "label": v["label"], "role": v["role"], "set_no": v.get("set_no") or 1,
        "fs_type": v["fs_type"], "fs_label": v["fs_label"],
        "size_bytes": v["size_bytes"], "profile": v.get("profile"), "profile_note": profile,
        "encryption": v.get("encryption"), "codepage": v.get("codepage"), "include_system": bool(v.get("include_system")),
        "disk": {"model": (disk or {}).get("model"), "serial": (disk or {}).get("serial"),
                 "serial_trusted": bool((disk or {}).get("serial_trusted")), "vendor": (disk or {}).get("vendor")},
        "connected": connected, "mount_path": attached["mount_path"] if connected else None,
        "link": link,
        "health": {"verdict": verdict, "summary": (health or {}).get("summary") or "Not checked yet",
                   "available": bool((health or {}).get("available")), "taken_at": (health or {}).get("taken_at")},
        "scan_state": v["scan_state"], "scan_label": scan_label,
        "last_inventory_at": v.get("last_inventory_at"), "last_deep_at": v.get("last_deep_at"),
        "file_count": v.get("file_count"), "total_bytes": v.get("total_bytes"), "skipped_bytes": v.get("skipped_bytes"),
        "unique_bytes": v.get("unique_bytes"), "unique_estimate": bool(v.get("unique_estimate")),
        "pending_bytes": v.get("pending_bytes") or 0,
        "job": job, "attention": attention, "notes": v.get("notes"),
        "risk": (RISK.get(verdict, 2), -(v.get("unique_bytes") or 0), v["scan_state"] == "scanned"),
    }


def _music_to_reread(conn) -> dict[int, tuple[int, int]]:
    """volume id -> (songs, bytes) checked by an older checker, so without music measurements."""
    if not settings.get(conn, "health_checks"):
        return {}
    rows = conn.execute(
        "SELECT volume_id, count(*), sum(size) FROM (SELECT DISTINCT f.volume_id, c.id, c.size FROM content c "
        "JOIN file f ON f.content_id=c.id WHERE c.checker_version < ? AND c.family='audio' AND (f.flags & ?)=0) "
        "GROUP BY volume_id", (CHECKER_VERSION, NH)).fetchall()
    return {r[0]: (r[1], r[2] or 0) for r in rows}


def drives(conn) -> list[dict]:
    health = _latest_by_volume(conn, "smart_snapshot")
    conns = _latest_by_volume(conn, "connection")
    attached = {r["volume_id"]: r for r in db.fetch_all(conn, "SELECT * FROM attached_device WHERE volume_id IS NOT NULL")}
    disks = {d["id"]: d for d in db.fetch_all(conn, "SELECT * FROM disk")}
    active = {}
    for j in jobs(conn, active_only=True, limit=500):
        if j["volume_id"] is not None and (j["volume_id"] not in active or j["state"] == "running"):
            active[j["volume_id"]] = j
    cards = [drive_card(v, health.get(v["id"]), conns.get(v["id"]), attached.get(v["id"]), active.get(v["id"]),
                        disks.get(v["disk_id"])) for v in db.fetch_all(conn, "SELECT * FROM volume ORDER BY id")]
    checks = health_views.volume_counts(conn)
    music = _music_to_reread(conn)
    for c in cards:
        c["checks"] = checks.get(c["id"], {"corrupt": 0, "suspect": 0, "healthy": 0, "unchecked": 0, "pending": 0})
        n, size = music.get(c["id"], (0, 0))
        busy = c["job"] and c["job"]["state"] in ("running", "queued")
        if n and c["role"] == "source" and not busy:
            c["attention"].append({"kind": "music", "text": (
                f"Its music ({n:,} song{'s' if n != 1 else ''}, {human_bytes(size)}) was scanned before music "
                "fingerprints existed. Plug it in and press Scan again: only the music and playlists are read.")})
    cards.sort(key=lambda c: (c["role"] != "source", c["risk"]))
    for c in cards:
        c.pop("risk")
    return cards


def drive_detail(conn, vid: int) -> dict | None:
    v = db.fetch_one(conn, "SELECT * FROM volume WHERE id=?", (vid,))
    if not v:
        return None
    card = next((c for c in drives(conn) if c["id"] == vid), None)
    snaps = db.fetch_all(conn, "SELECT * FROM smart_snapshot WHERE volume_id=? ORDER BY id DESC LIMIT 10", (vid,))
    details = []
    if snaps and snaps[0]["raw_json"]:
        details = smart.assess(json.loads(snaps[0]["raw_json"]))["details"]
    labels = {"reallocated": "Reallocated sectors", "pending": "Pending sectors", "uncorrectable": "Uncorrectable sectors",
              "crc_errors": "Cable errors (CRC)", "power_on_hours": "Powered on", "temp_c": "Temperature",
              "media_errors": "Media errors", "percentage_used": "Endurance used"}
    for d in details:
        d["label"] = labels.get(d["key"], d["key"])
    connections = db.fetch_all(conn, "SELECT * FROM connection WHERE volume_id=? ORDER BY id DESC LIMIT 10", (vid,))
    for c in connections:
        c["label"] = linkspeed.describe({"bus": c["bus"], "mbps": c["link_mbps"], "driver": c["usb_driver"]})
    errors = db.fetch_all(conn, "SELECT op, errno, count(*) AS n, max(ts) AS last, max(message) AS example FROM io_error "
                                "WHERE volume_id=? GROUP BY op, errno ORDER BY n DESC LIMIT 10", (vid,))
    root = db.fetch_one(conn, "SELECT id FROM dir WHERE volume_id=? AND parent_id IS NULL", (vid,))
    top = []
    if root:
        top = db.fetch_all(conn, "SELECT id, name, n_files, n_bytes, flags, scan_state FROM dir WHERE parent_id=? "
                                 "ORDER BY coalesce(n_bytes, 0) DESC LIMIT 12", (root["id"],))
        for t in top:
            t["note"] = ", ".join(flag_labels(t["flags"] & (Flags.SYSTEM | Flags.JUNK | Flags.TRASH)))
    skipped = {
        "junk": conn.execute("SELECT coalesce(sum(size),0), count(*) FROM file WHERE volume_id=? AND (flags & ?)<>0",
                             (vid, int(Flags.JUNK))).fetchone(),
        "system": conn.execute("SELECT coalesce(sum(size),0), count(*) FROM file WHERE volume_id=? AND (flags & ?)<>0",
                               (vid, int(Flags.SYSTEM))).fetchone(),
        "placeholder": conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND (flags & ?)<>0",
                                    (vid, int(Flags.PLACEHOLDER | Flags.EFS | Flags.DECMPFS))).fetchone(),
        "trash_dirs": conn.execute("SELECT count(*) FROM dir WHERE volume_id=? AND scan_state='trash'", (vid,)).fetchone(),
    }
    return {
        **card,
        "smart_details": details,
        "smart_history": [{"taken_at": s["taken_at"], "verdict": s["verdict"], "summary": s["summary"],
                           "reallocated": s["reallocated"]} for s in snaps],
        "connections": connections,
        "jobs": jobs(conn, volume_id=vid, limit=10),
        "errors": errors,
        "top_folders": top,
        "root_dir_id": root["id"] if root else None,
        "set_aside": {
            "junk_bytes": skipped["junk"][0], "junk_files": skipped["junk"][1],
            "system_bytes": skipped["system"][0], "system_files": skipped["system"][1],
            "unreadable_files": skipped["placeholder"][0], "trash_folders": skipped["trash_dirs"][0],
        },
        "hashing": {r[0]: r[1] for r in conn.execute(
            "SELECT hash_state, count(*) FROM file WHERE volume_id=? GROUP BY hash_state", (vid,))},
        "health_counts": health_views.counts(conn, vid),
    }


# ── attached devices that need you ─────────────────────────────────────────────
def _top_level(names: list[str]) -> list[str]:
    """Top-level folders first, then top-level files, without the sizes kept for fingerprinting."""
    dirs = [n for n in names if n.endswith("/") and "/" not in n[:-1]]
    files = [n.rsplit(":", 1)[0] for n in names if not n.endswith("/") and "/" not in n]
    return (dirs + files)[:12]


def unusable_format(info: dict) -> str:
    """Why a blank drive can't be an archive disk as it is formatted."""
    if info.get("fstype") not in mountopts.DEST_FS:
        return f"it's formatted as {fs_name(info.get('fstype')) or 'nothing Archivist knows'}"
    return "it has no partition table"


def archive_options(conn, state: str, info: dict, siblings: list[dict]) -> dict:
    """What a newly connected drive can be for the archive: used as it is (blank, and formatted
    the way an archive disk can be), erased first (nothing of yours on it), or neither, and why."""
    fp = info.get("fingerprint") or {}
    contents = identity.contents(fp)
    blank = contents == []
    usable = blank and info.get("fstype") in mountopts.DEST_FS and bool(info.get("ptuuid"))
    out = {"blank": blank, "usable": usable, "erase": None, "why_not": "", "own_files": False}
    if usable or state != "new":
        return out
    verdict = erase.check(fp, info.get("used_bytes"), siblings)
    known = erase.registered_on_disk(conn, info) if verdict["ok"] else None
    if known:
        verdict = {**verdict, "ok": False, "why": f"It's on the same disk as “{known}”, a drive you've registered."}
    if verdict["ok"]:
        out["erase"] = {"found": verdict["found"], "used": info.get("used_bytes")}
        return out
    advice = ("If nothing on it matters, format it yourself (setup guide, section 8), then unplug it and plug it "
              "back in.")
    if contents is None:
        out["why_not"] = ("Archivist couldn't look inside this drive, so it can't tell whether anything of yours is "
                          f"on it, and it can't be used for the archive. {advice}")
    elif blank:
        out["why_not"] = (f"It's empty, but {unusable_format(info)}, and it can't be erased from here: "
                          f"{verdict['why']} {advice}")
    elif verdict.get("theirs"):
        out["own_files"] = True          # the usual case for a source: said in a line, not a box
        out["why_not"] = (f"Not offered for the archive: it has files of its own ({erase.name_list(verdict['theirs'])}"
                          "), and Archivist only writes to a drive with nothing of yours on it. If nothing on it "
                          "matters, format it first (setup guide, section 8).")
    else:
        shown = verdict["found"] or [n for n in contents if n != "…"]
        out["why_not"] = (f"It isn't blank ({erase.name_list(shown) or 'it has files on it'}), and it can't be erased "
                          f"from here: {verdict['why']} If these are old files, register it as a source to scan "
                          f"them. {advice}")
    return out


def devices(conn) -> list[dict]:
    out = []
    rows = db.fetch_all(conn, "SELECT * FROM attached_device ORDER BY first_seen")
    infos = {r["kname"]: json.loads(r["info"]) for r in rows}
    for r in rows:
        info = infos[r["kname"]]
        fp = info.get("fingerprint") or {}
        siblings = [{"kname": k, "parttype": i.get("parttype"), "label": i.get("label"), "size": i.get("size")}
                    for k, i in infos.items() if k != r["kname"] and i.get("disk_kname") == info.get("disk_kname")]
        out.append({
            "kname": r["kname"], "dev_path": r["dev_path"], "state": r["match_state"], "volume_id": r["volume_id"],
            "fstype": info.get("fstype"), "label": info.get("label"), "size": info.get("size"),
            "model": info.get("model"), "serial": info.get("serial"), "tran": info.get("tran"),
            "link": linkspeed.describe(info.get("link") or {}),
            "encryption": r["encryption"], "explanation": info.get("explanation") or "",
            "error": r["mount_error"], "candidates": json.loads(r["match_candidates"] or "[]"),
            "top_folders": _top_level(fp.get("listing_names") or []),
            "uuid": info.get("uuid"), "listing_hash": fp.get("listing_hash"),
            # Erasing: what it's becoming; erasing that didn't finish, or didn't start.
            "requested_label": info.get("requested_label"), "requested_role": info.get("requested_role"),
            "erase_attempt": info.get("erase_attempt"), "erase_error": info.get("erase_error"),
            **archive_options(conn, r["match_state"], info, siblings),   # only a blank disk can become an archive disk
            "first_seen": r["first_seen"],
        })
    return out


# ── home ───────────────────────────────────────────────────────────────────────
def totals(conn) -> dict:
    vols = db.fetch_all(conn, "SELECT * FROM volume WHERE role='source'")
    found = sum(v["total_bytes"] or 0 for v in vols)
    files = sum(v["file_count"] or 0 for v in vols)
    hashed = conn.execute("SELECT coalesce(sum(c.size),0) FROM content c WHERE EXISTS "
                          "(SELECT 1 FROM file f WHERE f.content_id=c.id AND (f.flags & ?)=0)", (NC,)).fetchone()[0]
    unhashed = conn.execute("SELECT coalesce(sum(size),0) FROM file WHERE content_id IS NULL AND (flags & ?)=0",
                            (NH,)).fetchone()[0]
    distinct = hashed + unhashed
    connected = conn.execute("SELECT count(*) FROM attached_device WHERE match_state='matched'").fetchone()[0]
    return {
        "drives": len(vols), "deep_scanned": sum(1 for v in vols if v["scan_state"] == "scanned"),
        "connected": connected, "files": files, "found_bytes": found,
        "distinct_bytes": distinct, "duplicate_bytes": max(0, found - distinct),
        "only_one_drive_bytes": sum(v["unique_bytes"] or 0 for v in vols),
        "estimate": any(v["unique_estimate"] for v in vols) or unhashed > 0,
    }


def _worker_alert(conn, worker: dict) -> dict | None:
    if not worker["alive"]:
        return {"level": "error", "kind": "worker", "title": "The background worker isn't running",
                "text": "Scans won't start or continue until it is. On the server: sudo systemctl restart archivist-worker. "
                        "If it keeps coming back, send the end of: sudo journalctl -u archivist-worker -n 40"}
    if not worker["stuck"]:
        return None
    err = worker["error"] or ""
    if err and "locked" not in err:
        return {"level": "error", "kind": "worker", "title": "The background worker keeps hitting an error",
                "text": f"It's running, but each round stops at: {err}. Restarting won't help; "
                        "send the end of: sudo journalctl -u archivist-worker -n 40"}
    busy = conn.execute("SELECT kind, progress FROM job WHERE state='running' "
                        "ORDER BY volume_id IS NOT NULL, id LIMIT 1").fetchone()
    what = f"“{KINDS.get(busy[0], busy[0])}”" if busy else "a long step"
    if busy:
        phase = json.loads(busy[1] or "{}").get("phase")
        what += f" ({phase})" if phase else ""
    return {"level": "warn", "kind": "worker", "title": "The background worker is busy",
            "text": f"{what} is using the catalog. Newly plugged-in drives and new scans wait until that step is "
                    "done. There's no need to restart it: that would start the step over."}


def _alerts(conn, cards: list[dict], devs: list[dict], worker: dict) -> list[dict]:
    out = []
    w = _worker_alert(conn, worker)
    if w:
        out.append(w)
    for d in devs:
        name = d["label"] or d["model"] or d["kname"]
        if d["state"] == "new":
            out.append({"level": "action", "kind": "new_drive", "kname": d["kname"], "title": "New drive: give it a name",
                        "text": f"{name} · {fs_name(d['fstype'])} · {human_bytes(d['size'])}, opened read-only."})
        elif d["state"] == "ambiguous":
            best = d["candidates"][0]["label"] if d["candidates"] else "?"
            out.append({"level": "action", "kind": "ambiguous", "kname": d["kname"], "title": "Which drive is this?",
                        "text": f"It looks like “{best}”, but the evidence isn't conclusive. Please confirm."})
        elif d["state"] == "encrypted":
            out.append({"level": "warn", "kind": "locked", "kname": d["kname"], "title": f"{name} is encrypted",
                        "text": d["explanation"]})
        elif d["state"] == "error":
            out.append({"level": "error", "kind": "mount_error", "kname": d["kname"], "title": f"Couldn't open {name}",
                        "text": d["error"]})
    music = []
    for c in cards:
        for a in c["attention"]:
            if a["kind"] == "music":
                music.append((c, a))
                continue
            level = {"slow_port": "warn", "health": "warn", "io_errors": "error", "pending": "info"}[a["kind"]]
            title = {"slow_port": "Slow port", "health": "Drive health", "io_errors": "Read errors",
                     "pending": "Possible duplicates to confirm"}[a["kind"]]
            out.append({"level": level, "kind": a["kind"], "volume_id": c["id"], "title": f"{title}: {c['label']}", "text": a["text"]})
    if len(music) == 1:
        c, a = music[0]
        out.append({"level": "info", "kind": "music", "volume_id": c["id"], "title": f"Music to read again: {c['label']}",
                    "text": a["text"]})
    elif music:
        names = [c["label"] for c, _ in music]
        plugged = [c["label"] for c, _ in music if c["connected"]]
        out.append({"level": "info", "kind": "music", "title": f"Music to read again on {len(music)} drives",
                    "text": (f"{', '.join(names[:-1])} and {names[-1]} were scanned before music fingerprints existed. "
                             "When one is plugged in, press Scan again on its page: only its music and playlists are "
                             "read." + (f" Plugged in now: {', '.join(plugged)}." if plugged else ""))})
    out.extend(_archive_alerts(conn))
    return out


def _archive_alerts(conn) -> list[dict]:
    """Files on an archive disk that the last check found missing, changed or unreadable."""
    out = []
    for vid, label, role, n in conn.execute(
            "SELECT v.id, v.label, v.role, count(a.id) FROM volume v JOIN archive_file a ON a.volume_id=v.id "
            "AND a.state='ok' AND a.problem IS NOT NULL WHERE v.role IN ('destination', 'mirror') GROUP BY v.id"):
        fix = ("Updating the second copy copies them again from their archive disk." if role == "mirror" else
               "Repair puts back a good copy from the second copy, another archive disk or a source drive that has "
               "the same file.")
        out.append({"level": "error", "kind": "archive", "title": f"Archive: {label}",
                    "text": f"The last check found {n:,} file{'s' if n != 1 else ''} that need repair. {fix}",
                    "href": "/archive", "action": "Open the Archive page"})
    return out


def next_step(cards: list[dict], devs: list[dict], active: list[dict], conn=None) -> dict | None:
    sources = [c for c in cards if c["role"] == "source"]
    for d in devs:
        if d["state"] in ("new", "ambiguous"):
            return {"title": "Name the drive you just connected" if d["state"] == "new" else "Confirm which drive you connected",
                    "text": "Archivist has opened it read-only. Once it has a name, you can scan it.",
                    "href": "/drives", "action": "Go to Drives"}
    for c in sources:
        j = c["job"]
        if j and j["state"] == "paused" and j["pause_reason"] == "io_errors":
            if j["kind"] in ("copy", "finish"):
                return {"title": f"“{c['label']}” is returning read errors",
                        "text": "Copying from it is paused. Resuming tries file by file, and takes what it can't read "
                                "from another drive that has it.", "href": "/plan", "action": "Open the plan"}
            return {"title": f"“{c['label']}” is returning read errors",
                    "text": "Its scan is paused. Imaging the drive with ddrescue first is the safest way to get everything off it.",
                    "href": f"/drives/{c['id']}", "action": "Open drive"}
    crashed = next((j for j in active if j["state"] == "paused" and j.get("pause_reason") == "crashed"), None)
    if crashed:
        return {"title": "Archivist kept stopping, so a job is paused",
                "text": PAUSE_LABELS["crashed"], "href": "/jobs", "action": "Open Jobs"}
    running = [j for j in active if j["state"] == "running"]
    waiting = [c for c in sources if c["job"] and c["job"]["state"] == "waiting_for_drive"
               and c["job"]["kind"] not in ("copy", "finish")]     # copying says which drive it wants next
    if waiting and not running:
        c = waiting[0]
        return {"title": f"Plug “{c['label']}” back in",
                "text": "Its scan stopped when it was unplugged and will continue where it left off.",
                "href": f"/drives/{c['id']}", "action": "Open drive"}
    for c in sources:
        if c["connected"] and not c["job"] and c["scan_state"] != "scanned":
            risky = c["health"]["verdict"] in ("caution", "at_risk")
            return {"title": (f"Image “{c['label']}” before scanning it" if risky else f"Scan “{c['label']}”"),
                    "text": (f"{c['health']['summary']}. A ddrescue image reads it once, gently, and every later step uses the image."
                             if risky else "It's connected. A full scan catalogs every file and hashes it, so duplicates can be found."),
                    "href": f"/drives/{c['id']}", "action": "Open drive"}
    if running:
        return None
    todo = [c for c in sources if not c["connected"] and c["scan_state"] != "scanned"]
    if todo:
        c = todo[0]
        why = []
        if c["unique_bytes"]:
            why.append(f"{human_bytes(c['unique_bytes'])} on it exists nowhere else{' (estimate)' if c['unique_estimate'] else ''}")
        if c["health"]["verdict"] in ("caution", "at_risk"):
            why.append(f"its health is a concern ({c['health']['summary'].lower()})")
        if not why:
            why.append("it hasn't been deep-scanned yet")
        return {"title": f"Connect “{c['label']}” next", "text": "; ".join(why).capitalize() + ".",
                "href": f"/drives/{c['id']}", "action": "Open drive"}
    if not sources:
        return {"title": "Plug in your first drive", "text": "Any drive works. It's set read-only and opened read-only; "
                "nothing on it is ever changed. It will appear here within a few seconds.", "href": "/drives", "action": "Go to Drives"}
    damaged = health_views.counts(conn)["by_grade"]["corrupt"]["files"] if conn is not None else 0
    rescued = conn.execute(
        "SELECT count(DISTINCT c.id) FROM content c JOIN relation r ON r.kind='damaged_copy' AND (r.a=c.id OR r.b=c.id) "
        "WHERE c.health='corrupt' AND c.checked_at IS NOT NULL").fetchone()[0] if conn is not None and damaged else 0
    dup = dup_views.summary(conn) if conn is not None else None
    found = dup and (dup["folders"]["groups"] or dup["photos"]["near_photo"]["groups"] or dup["exact"]["groups"]
                     or dup["music"]["groups"])
    text = ""
    if damaged:
        text = f"{damaged:,} damaged file{'s were' if damaged != 1 else ' was'} found"
        text += (f", and a healthy version of {rescued:,} of them turned up on another drive. " if rescued else ". ")
        text += "Nothing is discarded. "
    rv = review_views.summary(conn) if conn is not None and found else None
    if rv and rv["status"]["ever"] and not rv["status"]["running"]:
        if damaged:
            text = text.replace("Nothing is discarded. ", (f"{'Those healthy versions are' if rescued != 1 else 'That healthy version is'} "
                                                          "archived instead; the rest go to quarantine. ") if rescued else
                                "They go to quarantine. ")
        if rv["suggestions"]:
            n = rv["suggestions"]
            return {"title": f"{n:,} suggestion{'s' if n != 1 else ''} to look at" + (" when you like" if n > 3 else ""),
                    "text": text + f"{rv['auto']:,} duplicate decisions were made automatically. "
                            + (f"Accepting the suggestions would save {human_bytes(rv['could_save'])} more. " if rv["could_save"] else "")
                            + "It's optional: whatever you don't look at is kept, and the copy plan (Plan page) "
                              "can be made at any time.",
                    "href": "/review", "action": "Review"}
        step = _plan_step(conn, text + f"All duplicates are decided ({rv['auto'] + rv['user']:,} decisions), with "
                                       "nothing waiting for you. ")
        if step:
            return step
        return {"title": "Every registered drive is scanned",
                "text": text + f"All duplicates are decided ({rv['auto'] + rv['user']:,} decisions), with nothing waiting "
                        "for you. Have a look at the decisions, or spot-check a few.",
                "href": "/review", "action": "See decisions"}
    if found:
        return {"title": "Every registered drive is scanned",
                "text": text + "Have a look at what's stored more than once: folders on several drives and photos in "
                               "several versions.",
                "href": "/duplicates", "action": "See duplicates"}
    if damaged:
        return {"title": "Every registered drive is scanned", "text": text + "Have a look at what's affected.",
                "href": "/health", "action": "See damaged files"}
    return {"title": "Every registered drive is scanned",
            "text": "Plug in any drive you haven't registered yet. Duplicates are looked for once drives have been scanned.",
            "href": "/search", "action": "Search the catalog"}


def _plan_step(conn, text: str) -> dict | None:
    """The next step once everything is scanned and decided: the copy plan."""
    from archivist.plan import build as plan_build
    if conn is None or plan_build.ready(conn):
        return None
    p = db.fetch_one(conn, "SELECT id, state, summary, preflight, approved_at FROM plan ORDER BY id DESC LIMIT 1")
    if not p:
        return {"title": "Make the copy plan",
                "text": text + "The plan shows where every file will go in the archive, and what's left out and why. "
                               "Nothing is copied until you approve it.",
                "href": "/plan", "action": "Go to Plan"}
    s = json.loads(p["summary"] or "{}")
    size = f"{s.get('files', 0):,} files ({human_bytes(s.get('bytes', 0))})"
    if p["state"] == "ready":
        errors = [c for c in json.loads(p["preflight"] or "[]") if c["level"] == "error"]
        if errors:
            return {"title": errors[0]["title"], "text": errors[0]["text"], "href": "/plan", "action": "Open the plan"}
        return {"title": "Look over the plan and approve it",
                "text": text + f"It puts {size} in the archive. Browse it, check what's left out, then approve it. "
                               "Approving copies nothing by itself.",
                "href": "/plan", "action": "Open the plan"}
    return _copy_step(conn, size)


def _copy_step(conn, size: str) -> dict:
    """Once a plan is approved: starting copying, and following it."""
    from archivist.copy import control as copy_control
    st = copy_control.status(conn)
    go = {"href": "/plan", "action": "Open the plan"}
    if not st["started"]:
        if st["why_not"] and not st["running"]:
            return {"title": "The plan is approved", "text": f"{size} in the archive. {st['why_not']}", **go}
        return {"title": "Start copying",
                "text": f"The plan is approved: {size} in the archive. Dry run is on, so nothing has been copied yet. "
                        "Start copying on the Plan page: every file is read back from the archive disk and checked "
                        "before it counts, and your drives are only read.", **go}
    done = f"{st['done_files']:,} of {st['files']:,} files ({human_bytes(st['done_bytes'])} of {human_bytes(st['bytes'])})"
    if st["finished"]:
        text = f"All {st['done_files']:,} files ({human_bytes(st['done_bytes'])}) are in the archive, each read back and checked."
        if st["quarantined_files"]:
            text += f" {st['quarantined_files']:,} damaged on every drive went to _Quarantine."
        if st["failed_files"]:
            text += f" {st['failed_files']:,} couldn't be copied: the Plan page lists them."
        return {"title": "The archive is complete", "text": text + " You can unplug every drive.", **go}
    if st["waiting_for_destination"]:
        disk = st.get("disk") or {}
        no = disk.get("no") or 1
        many = (st.get("disks_total") or 1) > 1
        if disk and not disk.get("registered"):
            return {"title": f"Connect a blank disk for archive disk {no}",
                    "text": (f"Archive disk {no - 1} is done; the rest goes on the next one. " if no > 1 else "")
                            + "Plug in a blank disk and choose Use for the archive on the Drives page; copying goes on by "
                            f"itself. {done} so far.", "href": "/drives", "action": "Go to Drives"}
        name = f"archive disk {no} “{disk['label']}”" if many and disk.get("label") else (
            f"“{disk['label']}”" if disk.get("label") else "the archive disk")
        return {"title": f"Plug in {name}",
                "text": f"Copying is waiting for it; it goes on by itself once it's connected. {done} so far.", **go}
    if st["paused"]:
        why = st["paused_text"] or "Copying is paused."
        return {"title": "Copying is paused", "text": f"{why} {done} so far.", **go}
    drives = st["drives"]
    if not st["running"] and drives and not drives[0]["connected"]:
        more = f" {len(drives)} drives still needed." if len(drives) > 1 else ""
        return {"title": f"Connect “{drives[0]['label']}”",
                "text": f"Copying goes on by itself once it's plugged in.{more} {done} copied so far.", **go}
    return {"title": "Copying", "text": f"{done} copied and checked.", **go}


def status(conn, cfg) -> dict:
    worker = heartbeat.read(cfg)
    cards = drives(conn)
    devs = devices(conn)
    active = jobs(conn, active_only=True, limit=50)
    events = db.fetch_all(conn, "SELECT id, last_ts, level, code, message, count FROM event ORDER BY last_ts DESC, id DESC LIMIT 12")
    return {
        "dry_run": bool(settings.get(conn, "dry_run")),
        "worker": worker,
        "dev_mode": cfg.fake_devices is not None,
        "totals": totals(conn),
        "health": health_views.counts(conn),
        "duplicates": dup_views.summary(conn),
        "review": review_views.summary(conn),
        "music": _music(conn),
        "next_step": next_step(cards, devs, active, conn),
        "alerts": _alerts(conn, cards, devs, worker),
        "active_jobs": active,
        "devices": [d for d in devs if d["state"] not in ("matched", "destination", "mirror", "ignored")],
        "activity": events,
    }


# ── search and browse ──────────────────────────────────────────────────────────
_HEALTH_COLS = ("c.health AS c_health, c.checked_at AS c_checked, c.has_thumb AS c_thumb, lower(hex(c.blake3)) AS hex, "
                "(SELECT json_extract(value, '$.text') FROM json_each(c.health_reasons) "
                " WHERE json_extract(value, '$.grade') IN ('corrupt', 'suspect') LIMIT 1) AS c_why")


def _health_fields(r: dict) -> None:
    health, checked, thumb, why = r.pop("c_health"), r.pop("c_checked"), r.pop("c_thumb"), r.pop("c_why")
    r["health"] = None if health is None else ("pending" if checked is None else health)
    r["health_why"] = why
    r["thumb"] = bool(thumb)
    if not r["hex"]:
        r.pop("hex")


def _fts_phrase(q: str) -> str:
    return '"' + q.replace('"', '""') + '"'


def _copies_expr() -> str:
    return ("(SELECT count(DISTINCT f2.volume_id) FROM file f2 WHERE f2.content_id=f.content_id AND f2.volume_id<>f.volume_id "
            f"AND (f2.flags & {NC})=0)")


def search(conn, q: str, kind: str = "files", volume_id: int | None = None, limit: int = 50) -> dict:
    q = q.strip()
    out = {"query": q, "files": [], "folders": []}
    if not q:
        return out
    vol_clause = " AND f.volume_id=?" if volume_id else ""
    vargs = (volume_id,) if volume_id else ()
    if kind in ("files", "all"):
        if len(q) >= 3:
            ids = "SELECT rowid FROM file_fts WHERE file_fts MATCH ?"
            arg = _fts_phrase(q)
        else:
            ids = "SELECT id FROM file WHERE name LIKE ? ESCAPE '\\'"
            arg = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = db.fetch_all(conn,
            f"SELECT f.id, f.name, f.size, f.mtime_ns, f.kind, f.flags, f.hash_state, f.content_id, d.path AS dir_path, "
            f"d.id AS dir_id, v.id AS volume_id, v.label, {_copies_expr()} AS other_drives, {_HEALTH_COLS} "
            f"FROM file f JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id LEFT JOIN content c ON c.id=f.content_id "
            f"WHERE f.id IN ({ids}){vol_clause} ORDER BY f.name, v.label LIMIT ?", (arg, *vargs, limit))
        for r in rows:
            r["flag_labels"] = flag_labels(r.pop("flags"))
            r["path"] = f"{r['dir_path']}/{r['name']}" if r["dir_path"] else r["name"]
            _health_fields(r)
        out["files"] = rows
    if kind in ("folders", "all"):
        if len(q) >= 3:
            ids, arg = "SELECT rowid FROM dir_fts WHERE dir_fts MATCH ?", _fts_phrase(q)
        else:
            ids = "SELECT id FROM dir WHERE name LIKE ? ESCAPE '\\'"
            arg = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        rows = db.fetch_all(conn,
            f"SELECT d.id, d.name, d.path, d.n_files, d.n_bytes, d.flags, d.scan_state, v.id AS volume_id, v.label "
            f"FROM dir d JOIN volume v ON v.id=d.volume_id WHERE d.id IN ({ids})"
            + (" AND d.volume_id=?" if volume_id else "") + " ORDER BY d.name, v.label LIMIT ?", (arg, *vargs, limit))
        for r in rows:
            r["flag_labels"] = flag_labels(r.pop("flags"))
        out["folders"] = rows
    return out


def file_detail(conn, fid: int) -> dict | None:
    f = db.fetch_one(conn, "SELECT f.*, d.path AS dir_path, v.label, c.blake3 FROM file f JOIN dir d ON d.id=f.dir_id "
                           "JOIN volume v ON v.id=f.volume_id LEFT JOIN content c ON c.id=f.content_id WHERE f.id=?", (fid,))
    if not f:
        return None
    attached = {r["volume_id"] for r in db.fetch_all(conn, "SELECT volume_id FROM attached_device WHERE match_state='matched'")}

    def place(r):
        return {"file_id": r["id"], "volume_id": r["volume_id"], "label": r["label"], "connected": r["volume_id"] in attached,
                "path": f"{r['dir_path']}/{r['name']}" if r["dir_path"] else r["name"], "dir_id": r["dir_id"],
                "flag_labels": flag_labels(r["flags"])}

    copies, possible = [], []
    if f["content_id"]:
        copies = [place(r) for r in db.fetch_all(conn,
            "SELECT f.id, f.volume_id, f.name, f.flags, f.dir_id, d.path AS dir_path, v.label FROM file f JOIN dir d ON d.id=f.dir_id "
            "JOIN volume v ON v.id=f.volume_id WHERE f.content_id=? AND f.id<>? ORDER BY v.label, d.path", (f["content_id"], fid))]
    elif f["size"] > 0 and not f["flags"] & NH:
        possible = [place(r) for r in db.fetch_all(conn,
            "SELECT f.id, f.volume_id, f.name, f.flags, f.dir_id, d.path AS dir_path, v.label FROM file f JOIN dir d ON d.id=f.dir_id "
            "JOIN volume v ON v.id=f.volume_id WHERE f.size=? AND f.id<>? AND (f.partial_hash IS ? OR ? IS NULL OR f.partial_hash IS NULL) "
            "AND (f.flags & ?)=0 LIMIT 50", (f["size"], fid, f["partial_hash"], f["partial_hash"], NC))]
    return {
        "id": f["id"], "name": f["name"], "size": f["size"], "kind": f["kind"], "ext": f["ext"],
        "mtime_ns": f["mtime_ns"], "volume_id": f["volume_id"], "label": f["label"], "dir_id": f["dir_id"],
        "path": f"{f['dir_path']}/{f['name']}" if f["dir_path"] else f["name"],
        "hash_state": f["hash_state"], "blake3": f["blake3"].hex() if f["blake3"] else None,
        "read_error": f["read_error"], "flag_labels": flag_labels(f["flags"]), "symlink_target": f["symlink_target"],
        "raw_name_differs": f["name_raw"] != f["name"].encode(),
        "copies": copies, "possible_copies": possible,
        "health": health_views.content_health(conn, f["content_id"]) if f["content_id"] else None,
        **dup_views.file_extras(conn, f["id"], f["content_id"]),
        "decision": review_views.file_decision(conn, f["id"], f["content_id"]),
    }


def browse(conn, volume_id: int, dir_id: int | None, offset: int = 0, limit: int = 500) -> dict | None:
    if dir_id is None:
        d = db.fetch_one(conn, "SELECT * FROM dir WHERE volume_id=? AND parent_id IS NULL", (volume_id,))
    else:
        d = db.fetch_one(conn, "SELECT * FROM dir WHERE id=? AND volume_id=?", (dir_id, volume_id))
    if not d:
        return None
    crumbs = []
    cur = d
    while cur:
        crumbs.append({"id": cur["id"], "name": cur["name"] or "/"})
        cur = db.fetch_one(conn, "SELECT id, name, parent_id FROM dir WHERE id=?", (cur["parent_id"],)) if cur["parent_id"] else None
    subdirs = db.fetch_all(conn, "SELECT id, name, n_files, n_bytes, flags, scan_state, error FROM dir WHERE parent_id=? ORDER BY name",
                           (d["id"],))
    groups = dup_views.dir_groups(conn, [s["id"] for s in subdirs] + [d["id"]])
    for s in subdirs:
        s["flag_labels"] = flag_labels(s.pop("flags"))
        s["duplicate"] = groups.get(s["id"])
    files = db.fetch_all(conn,
        f"SELECT f.id, f.name, f.size, f.mtime_ns, f.kind, f.flags, f.hash_state, f.read_error, {_copies_expr()} AS other_drives, "
        f"{_HEALTH_COLS} FROM file f LEFT JOIN content c ON c.id=f.content_id WHERE f.dir_id=? ORDER BY f.name LIMIT ? OFFSET ?",
        (d["id"], limit, offset))
    for f in files:
        f["flag_labels"] = flag_labels(f.pop("flags"))
        _health_fields(f)
    total_files = conn.execute("SELECT count(*) FROM file WHERE dir_id=?", (d["id"],)).fetchone()[0]
    vol = db.fetch_one(conn, "SELECT id, label FROM volume WHERE id=?", (volume_id,))
    return {"volume": vol, "dir": {"id": d["id"], "name": d["name"] or "/", "path": d["path"], "n_files": d["n_files"],
                                   "n_bytes": d["n_bytes"], "scan_state": d["scan_state"], "duplicate": groups.get(d["id"])},
            "breadcrumbs": list(reversed(crumbs)), "folders": subdirs, "files": files, "total_files": total_files,
            "offset": offset, "limit": limit}


def _music(conn) -> dict | None:
    """The Music folder's numbers as last worked out (the Music screen works them out again
    when something has changed; Home doesn't wait for that)."""
    row = conn.execute("SELECT value FROM meta WHERE key='music_layout'").fetchone()
    if not row:
        return None
    try:
        s = json.loads(row[0])["summary"]
    except (ValueError, KeyError, TypeError):
        return None
    return s if s.get("songs") else None
