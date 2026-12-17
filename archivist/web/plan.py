"""The Plan screen: where every file will go, what's left out and why, and approving it.

A plan changes nothing by itself. Approving it says "copy exactly this"; copying also
needs dry run switched off.
"""

from __future__ import annotations

import csv
import html
import io
import json
import sqlite3

from archivist import db, settings
from archivist.archive import pack
from archivist.catalog import log_event
from archivist.copy import control as copy_control
from archivist.plan import build, preflight
from archivist.plan import diff
from archivist.util import human_bytes, now_iso
from archivist.web.views import job_view

SECTIONS = {"music": "Music", "photos": "Photos", "files": "Files", "quarantine": "Quarantine"}
LEFT_OUT_WORDS = {
    "duplicate": "Worse copies of something archived (smaller, re-saved, cut short)",
    "identical_item": "Libraries and apps identical to one archived",
    "player": "Old music players' databases and artwork caches",
    "junk": "System clutter (thumbnail caches, .DS_Store, ...)",
    "system": "Operating system and program files",
    "trash": "Files in the trash",
    "shortcut": "Shortcuts and links (they point at files, not hold them)",
    "placeholder": "Cloud placeholders whose content was never on the drive",
    "unreadable_format": "Encrypted (EFS) or macOS-compressed files that can't be read here",
    "special": "Devices, pipes and sockets (not files)",
    "unreadable": "Unreadable: the drive returned errors",
    "not_hashed": "Not scanned yet",
}
RENAMED_WORDS = {"windows": "Windows doesn't allow its name", "long": "Name too long", "clash": "Name taken"}


class PlanError(Exception):
    pass


# ── overview ───────────────────────────────────────────────────────────────────
def _card(conn, p: dict, cur_basis: dict, latest_id: int) -> dict:
    summary = json.loads(p["summary"] or "{}")
    pre = json.loads(p["preflight"] or "[]")
    stale = build.is_stale(json.loads(p["basis"]), cur_basis, approved=p["state"] == "approved")
    why = None
    if p["state"] in ("ready", "approved"):
        # The archive disks are looked at now, not when the plan was made: one may have been
        # registered since.
        if p["state"] == "approved" or not stale:
            summary["disks"] = _disk_cards(conn, p["id"], summary.get("disks") or [])
        live, big = preflight.space(conn, summary), preflight.too_big(summary)
        pre = [live if c["key"] == "space" else c for c in pre if c["key"] != "too_big"] + ([big] if big else [])
        pre = sorted(pre, key=lambda c: preflight.LEVELS[c["level"]])
    if p["state"] == "ready":
        if p["id"] != latest_id:
            why = "A newer plan has been made."
        elif stale and conn.execute("SELECT 1 FROM job WHERE kind IN ('copy','finish') AND state='running'").fetchone():
            why = "Files have been copied since this plan was made. It's made again once copying pauses or finishes."
        elif stale:
            why = "The scans or decisions changed since this plan was made. It's being made again."
        elif any(c["level"] == "error" for c in pre):
            why = next(c["title"] for c in pre if c["level"] == "error") + "."
    return {"id": p["id"], "state": p["state"], "created_at": p["created_at"], "approved_at": p["approved_at"],
            "stale": stale, "summary": summary, "preflight": pre, "settings": json.loads(p["settings"] or "{}"),
            "can_approve": p["state"] == "ready" and why is None, "why_not": why,
            "left_out": [{"key": k, "text": LEFT_OUT_WORDS.get(k, k), "files": n,
                          "bytes": summary.get("left_out_bytes", {}).get(k, 0)}
                         for k, n in sorted(summary.get("left_out", {}).items(), key=lambda kv: -kv[1])],
            "compared_with": p["compared_with"], "changes": summary.get("changes")}


def _disk_cards(conn, pid: int, planned: list[dict]) -> list[dict]:
    """The plan's disks, with each one's registered name and how far copying to it has got."""
    regs = {d["set_no"]: d for d in build.destinations(conn)}
    done = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT disk_no, count(*), coalesce(sum(size), 0) FROM plan_item WHERE plan_id=? AND pinned=0 AND copy_state "
        "IS NOT NULL GROUP BY disk_no", (pid,))}
    out = []
    for d in planned:
        r = regs.get(d["no"])
        out.append({**d, "label": r["label"] if r else None, "registered": bool(r),
                    "connected": bool(r and r.get("mount_path")),
                    "done_files": done.get(d["no"], (0, 0))[0], "done_bytes": done.get(d["no"], (0, 0))[1]})
    return out


def overview(conn: sqlite3.Connection) -> dict:
    why = build.ready(conn)
    cur = build.basis(conn)
    latest = db.fetch_one(conn, "SELECT * FROM plan ORDER BY id DESC LIMIT 1")
    approved = db.fetch_one(conn, "SELECT * FROM plan WHERE state='approved' ORDER BY id DESC LIMIT 1")
    job = db.fetch_one(conn, "SELECT j.*, NULL AS label FROM job j WHERE kind='plan' ORDER BY id DESC LIMIT 1")
    disks = []
    for d in build.destinations(conn):
        mount = d.get("mount_path")
        fs = preflight.free_space(mount) if mount else None
        free = fs[0] if fs else d["free_bytes"]
        size = fs[1] if fs else (d["fs_bytes"] or d["size_bytes"])
        disks.append({"no": d["set_no"], "label": d["label"], "fs_type": d["fs_type"], "connected": bool(fs),
                      "free": free, "size": size, "margin": preflight.margin(conn, size) if size else None})
    latest_id = latest["id"] if latest else 0
    return {
        "can_build": why is None, "why_not": why,
        "job": job_view(job) if job else None,
        "building": bool(job and job["state"] in ("queued", "running")),
        "plan": _card(conn, latest, cur, latest_id) if latest else None,
        "approved": _card(conn, approved, cur, latest_id) if approved and approved["id"] != latest_id else None,
        "dry_run": bool(settings.get(conn, "dry_run")),
        "copy": copy_control.status(conn) if approved else None,
        "destination": disks[0] if disks else None,
        "archive_disks": disks,
        "new_disk_bytes": pack.new_disk_bytes(conn),
        "photo_layout": settings.get(conn, "photo_layout"),
        "sections": SECTIONS,
    }


def request_build(conn: sqlite3.Connection) -> int:
    from archivist.jobs.queue import queue_job
    why = build.ready(conn)
    if why:
        raise PlanError(why)
    row = conn.execute("SELECT id FROM job WHERE kind='plan' AND state IN ('queued', 'running')").fetchone()
    return row[0] if row else queue_job(conn, "plan")


# ── browsing ───────────────────────────────────────────────────────────────────
def _plan(conn, pid: int) -> dict:
    p = db.fetch_one(conn, "SELECT * FROM plan WHERE id=?", (pid,))
    if not p or p["state"] == "replaced":
        raise LookupError("That plan has been replaced by a newer one. Reload the page.")
    return p


ITEM_SQL = ("SELECT p.id, p.dest_path, p.size, p.section, p.flagged, p.renamed, p.pinned, p.content_id, "
            "c.blake3, c.has_thumb, c.health, f.name AS src_name, d.path AS src_dir, v.label AS drive "
            "FROM plan_item p JOIN file f ON f.id=p.file_id JOIN dir d ON d.id=f.dir_id "
            "JOIN volume v ON v.id=f.volume_id LEFT JOIN content c ON c.id=p.content_id ")


def _item(r: dict) -> dict:
    src = f"{r['src_dir']}/{r['src_name']}" if r["src_dir"] else r["src_name"]
    return {"id": r["id"], "path": r["dest_path"], "name": r["dest_path"].rsplit("/", 1)[-1], "size": r["size"],
            "section": r["section"], "flagged": bool(r["flagged"]), "renamed": r["renamed"],
            "renamed_text": RENAMED_WORDS.get(r["renamed"]) if r["renamed"] else None,
            "pinned": bool(r["pinned"]), "from_drive": r["drive"], "from_path": src,
            "hex": r["blake3"].hex() if r["blake3"] else None, "thumb": bool(r["has_thumb"]), "health": r["health"]}


def browse(conn: sqlite3.Connection, pid: int, path: str = "", offset: int = 0, limit: int = 200) -> dict:
    _plan(conn, pid)
    path = path.strip("/")
    here = db.fetch_one(conn, "SELECT * FROM plan_folder WHERE plan_id=? AND path=?", (pid, path))
    if not here:
        raise LookupError("That folder isn't in this plan.")
    folders = db.fetch_all(conn, "SELECT path, files, bytes, new_files, new_bytes FROM plan_folder WHERE plan_id=? "
                                 "AND parent=? ORDER BY path COLLATE NOCASE", (pid, path))
    n_files = conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND dest_dir=?", (pid, path)).fetchone()[0]
    files = db.fetch_all(conn, ITEM_SQL + "WHERE p.plan_id=? AND p.dest_dir=? ORDER BY p.dest_path COLLATE NOCASE "
                                          "LIMIT ? OFFSET ?", (pid, path, limit, offset))
    crumbs, acc = [{"name": "Archive", "path": ""}], []
    for seg in [s for s in path.split("/") if s]:
        acc.append(seg)
        crumbs.append({"name": seg, "path": "/".join(acc)})
    return {"path": path, "crumbs": crumbs,
            "folder": {k: here[k] for k in ("files", "bytes", "new_files", "new_bytes")},
            "folders": [{**f, "name": f["path"].rsplit("/", 1)[-1]} for f in folders],
            "files": [_item(r) for r in files], "files_total": n_files, "offset": offset}


def search(conn: sqlite3.Connection, pid: int, q: str, limit: int = 200) -> dict:
    _plan(conn, pid)
    q = q.strip()
    if len(q) < 2:
        return {"q": q, "items": [], "more": False}
    like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = db.fetch_all(conn, ITEM_SQL + "WHERE p.plan_id=? AND (p.dest_path LIKE ? ESCAPE '\\' OR f.name LIKE ? "
                                         "ESCAPE '\\') ORDER BY p.dest_path COLLATE NOCASE LIMIT ?",
                        (pid, like, like, limit + 1))
    return {"q": q, "items": [_item(r) for r in rows[:limit]], "more": len(rows) > limit}


def special(conn: sqlite3.Connection, pid: int, kind: str, offset: int = 0, limit: int = 200) -> dict:
    """Lists worth a look: renamed, flagged, quarantined, too-long paths, already archived."""
    _plan(conn, pid)
    where = {"renamed": "p.renamed IS NOT NULL AND p.pinned=0", "flagged": "p.flagged=1",
             "quarantine": "p.section='quarantine'", "pinned": "p.pinned=1",
             "long": f"length(p.dest_path) > {build.LONG_PATH}"}.get(kind)
    if not where:
        raise LookupError("No such list.")
    total = conn.execute(f"SELECT count(*) FROM plan_item p WHERE p.plan_id=? AND {where}", (pid,)).fetchone()[0]
    rows = db.fetch_all(conn, ITEM_SQL + f"WHERE p.plan_id=? AND {where} ORDER BY p.dest_path COLLATE NOCASE "
                                         "LIMIT ? OFFSET ?", (pid, limit, offset))
    return {"kind": kind, "total": total, "offset": offset, "items": [_item(r) for r in rows]}


# ── changes since the approved plan ────────────────────────────────────────────
def changes(conn: sqlite3.Connection, pid: int, kind: str, offset: int = 0, limit: int = 200) -> dict:
    p = _plan(conn, pid)
    old = p["compared_with"]
    if not old or not conn.execute("SELECT 1 FROM plan WHERE id=? AND state='approved'", (old,)).fetchone():
        return {"kind": kind, "items": [], "total": 0, "offset": offset}
    plan, cond = diff.condition(kind, "p")
    args = {"new": pid, "old": old}
    counted = (json.loads(p["summary"] or "{}").get("changes") or {}).get(kind)
    total = counted if counted is not None else conn.execute(
        f"SELECT count(*) FROM plan_item p WHERE p.plan_id={plan} AND {cond}", args).fetchone()[0]
    # In path order through the plan's index, stopping after one page.
    rows = db.fetch_all(conn, ITEM_SQL + f"WHERE p.plan_id={plan} AND {cond} ORDER BY p.dest_path "
                                         "LIMIT :limit OFFSET :offset", {**args, "limit": limit, "offset": offset})
    items = [_item(r) for r in rows]
    if kind == "moved":
        for it in items:
            it["was"] = diff.was(conn, it["id"], old)
    return {"kind": kind, "items": items, "total": total, "offset": offset}


# ── approving ──────────────────────────────────────────────────────────────────
def approve(conn: sqlite3.Connection, pid: int) -> dict:
    with db.tx(conn):
        p = db.fetch_one(conn, "SELECT * FROM plan WHERE id=?", (pid,))
        latest = conn.execute("SELECT max(id) FROM plan").fetchone()[0]
        if not p or p["state"] == "replaced":
            raise PlanError("That plan has been replaced by a newer one. Reload the page.")
        if p["state"] == "approved":
            raise PlanError("This plan is already approved.")
        if conn.execute("SELECT 1 FROM job WHERE kind IN ('copy','finish') AND state='running'").fetchone():
            raise PlanError("Copying is under way. Pause it first, then approve the new plan.")
        card = _card(conn, p, build.basis(conn), latest)
        if not card["can_approve"]:
            raise PlanError(card["why_not"] or "This plan can't be approved.")
        for (old,) in conn.execute("SELECT id FROM plan WHERE state='approved'").fetchall():
            conn.execute("DELETE FROM plan_item WHERE plan_id=?", (old,))
            conn.execute("DELETE FROM plan_folder WHERE plan_id=?", (old,))
            conn.execute("UPDATE plan SET state='replaced' WHERE id=?", (old,))
        conn.execute("UPDATE plan SET state='approved', approved_at=? WHERE id=?", (now_iso(), pid))
        copy_control.stop_for_new_plan(conn)       # copying goes on once you start it for this plan
        s = card["summary"]
        log_event(conn, "info", "plan_approved",
                  f"Plan approved: {s.get('files', 0):,} files ({human_bytes(s.get('bytes', 0))}) in the archive, "
                  f"{s.get('new_files', 0):,} to copy ({human_bytes(s.get('new_bytes', 0))}).")
    return overview(conn)


# ── exports ────────────────────────────────────────────────────────────────────
CSV_COLUMNS = ["archive_path", "section", "size", "from_drive", "from_path", "renamed", "flagged", "already_archived",
               "blake3"]


def export_csv(conn: sqlite3.Connection, pid: int):
    """Every file in the plan, one per line (a generator of text chunks)."""
    _plan(conn, pid)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    yield "﻿" + buf.getvalue()      # a BOM, so Excel reads the names as UTF-8
    rows = conn.execute(
        "SELECT p.dest_path, p.section, p.size, v.label, d.path, f.name, p.renamed, p.flagged, p.pinned, c.blake3 "
        "FROM plan_item p JOIN file f ON f.id=p.file_id JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id "
        "LEFT JOIN content c ON c.id=p.content_id WHERE p.plan_id=? ORDER BY p.dest_path", (pid,))
    while True:
        chunk = rows.fetchmany(2000)
        if not chunk:
            break
        buf.seek(0)
        buf.truncate()
        for path, section, size, drive, d, name, renamed, flagged, pinned, digest in chunk:
            w.writerow([path, section, size, drive, f"{d}/{name}" if d else name, renamed or "",
                        "yes" if flagged else "", "yes" if pinned else "", digest.hex() if digest else ""])
        yield buf.getvalue()


def export_html(conn: sqlite3.Connection, pid: int) -> str:
    """A one-page report of the plan, to keep or print."""
    p = _plan(conn, pid)
    s = json.loads(p["summary"] or "{}")
    pre = json.loads(p["preflight"] or "[]")
    e = html.escape
    out = [f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' "
           f"content='width=device-width, initial-scale=1'><title>Archivist plan {p['id']}</title><style>"
           "body{font:15px/1.5 system-ui,sans-serif;max-width:900px;margin:2em auto;padding:0 16px;color:#222}"
           "h1{font-size:1.5em}h2{font-size:1.15em;margin-top:2em}table{border-collapse:collapse;width:100%}"
           "td,th{text-align:left;padding:4px 8px;border-bottom:1px solid #ddd;vertical-align:top}"
           "td.n{text-align:right;white-space:nowrap}.error{color:#a00}.warn{color:#a60}small{color:#666}"
           "</style></head><body>",
           f"<h1>Archivist copy plan</h1><p>Made {e(p['created_at'][:16].replace('T', ' '))} UTC. "
           f"State: <b>{e(p['state'])}</b>"
           + (f", approved {e(p['approved_at'][:16].replace('T', ' '))} UTC" if p["approved_at"] else "") + ".</p>",
           f"<p><b>{s.get('files', 0):,} files ({e(human_bytes(s.get('bytes', 0)))})</b> in the archive; "
           f"{s.get('new_files', 0):,} to copy ({e(human_bytes(s.get('new_bytes', 0)))}).</p>",
           "<h2>By section</h2><table><tr><th>Folder</th><th class=n>Files</th><th class=n>Size</th></tr>"]
    for key, sec in s.get("sections", {}).items():
        if sec["files"]:
            out.append(f"<tr><td>{e(build.TOP[key])}</td><td class=n>{sec['files']:,}</td>"
                       f"<td class=n>{e(human_bytes(sec['bytes']))}</td></tr>")
    out.append("</table><h2>Before copying</h2><table>")
    for c in pre:
        out.append(f"<tr><td class='{e(c['level'])}'>{e(c['level'])}</td><td><b>{e(c['title'])}</b><br>{e(c['text'])}")
        if c.get("examples"):
            out.append("<br><small>" + "<br>".join(e(str(x)) for x in c["examples"]) + "</small>")
        out.append("</td></tr>")
    out.append("</table><h2>Left out, and why</h2><table><tr><th>Why</th><th class=n>Files</th><th class=n>Size</th></tr>")
    for k, n in sorted(s.get("left_out", {}).items(), key=lambda kv: -kv[1]):
        out.append(f"<tr><td>{e(LEFT_OUT_WORDS.get(k, k))}</td><td class=n>{n:,}</td>"
                   f"<td class=n>{e(human_bytes(s.get('left_out_bytes', {}).get(k, 0)))}</td></tr>")
    out.append("</table><h2>Folders</h2><table><tr><th>Folder</th><th class=n>Files</th><th class=n>Size</th></tr>")
    for f in db.fetch_all(conn, "SELECT path, files, bytes FROM plan_folder WHERE plan_id=? AND path<>'' AND "
                                "length(path) - length(replace(path, '/', '')) < 2 ORDER BY path COLLATE NOCASE", (pid,)):
        depth = f["path"].count("/")
        out.append(f"<tr><td style='padding-left:{8 + 20 * depth}px'>{e(f['path'].rsplit('/', 1)[-1])}</td>"
                   f"<td class=n>{f['files']:,}</td><td class=n>{e(human_bytes(f['bytes']))}</td></tr>")
    out.append("</table>")
    for kind, title in (("quarantine", "Damaged files going to _Quarantine"), ("flagged", "Flagged as possibly damaged"),
                        ("renamed", "Renamed in the archive")):
        lst = special(conn, pid, kind, limit=2000)
        if not lst["total"]:
            continue
        out.append(f"<h2>{e(title)} ({lst['total']:,})</h2><table>")
        for it in lst["items"]:
            out.append(f"<tr><td>{e(it['path'])}<br><small>from {e(it['from_drive'])}: {e(it['from_path'])}"
                       + (f" — {e(it['renamed_text'])}" if kind == "renamed" and it["renamed_text"] else "")
                       + "</small></td></tr>")
        if lst["total"] > len(lst["items"]):
            out.append(f"<tr><td><small>… and {lst['total'] - len(lst['items']):,} more (see the CSV)</small></td></tr>")
        out.append("</table>")
    out.append("</body></html>")
    return "".join(out)
