"""``archivist diagnose``: what Archivist knows about the copying, in plain text to paste or
save: the approved plan by archive disk and state, why files couldn't be copied, the archive
disks with the room measured on them, the drives, the latest jobs and events, and what's
mounted under /srv/archivist. It only reads (the catalog is opened read-only)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path

from archivist import __version__, db, settings
from archivist.devices import mounts
from archivist.util import human_bytes

LOGS = """To save the full logs of the last two days to a file in your home folder:
  journalctl -u archivist-worker -u archivist-web -u archivist-helper --since "2 days ago" --no-pager > ~/archivist-logs.txt
(add -o short-precise for exact times). To see what a running job is doing right now:
  sudo systemctl kill -s USR1 --kill-whom=main archivist-worker; journalctl -u archivist-worker -n 80 --no-pager"""


def _git(where: Path) -> str:
    try:
        out = subprocess.run(["git", "-C", str(where), "log", "-1", "--format=%h %cd", "--date=short"],
                             capture_output=True, text=True, timeout=5)
        return out.stdout.strip() if out.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _table(rows: list[list], head: list[str]) -> list[str]:
    cells = [head] + [["" if c is None else str(c) for c in r] for r in rows]
    width = [max(len(r[i]) for r in cells) for i in range(len(head))]
    out = []
    for n, r in enumerate(cells):
        out.append("  " + "  ".join(c.ljust(width[i]) for i, c in enumerate(r)).rstrip())
        if n == 0:
            out.append("  " + "  ".join("-" * w for w in width))
    return out


def _nb(n, b) -> str:
    return f"{n or 0:,} ({human_bytes(b or 0)})" if n else "-"


def _meta(conn, key: str):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def report(conn: sqlite3.Connection, *, events: int = 80, jobs: int = 30) -> str:
    out: list[str] = []
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    src = _git(Path(__file__).resolve().parent.parent)
    out.append(f"Archivist diagnose · version {__version__}{' · code ' + src if src else ''} · {now}")
    out.append(f"Catalog schema {db.schema_version(conn)}")
    keys = ("dry_run", "auto_resume", "archive_disk_gb", "dest_margin_percent", "dest_margin_gb", "stall_seconds")
    out.append("Settings: " + ", ".join(f"{k}={settings.get(conn, k)}" for k in keys))
    out.append("")

    plan = db.fetch_one(conn, "SELECT id, created_at, approved_at, summary FROM plan WHERE state='approved' "
                              "ORDER BY id DESC LIMIT 1")
    out.append("== Plan ==")
    if not plan:
        out.append("  No approved plan.")
    else:
        pid = plan["id"]
        out.append(f"  Approved plan {pid}: made {plan['created_at']}, approved {plan['approved_at']}")
        marks = ("copy_plan_id", "copy_started_at", "copy_disk", "packed_disk", "packed_for", "reclaim_key")
        out.append("  " + ", ".join(f"{k}={_meta(conn, k)}" for k in marks))
        rows = []
        for r in conn.execute(
                "SELECT disk_no, "
                "sum(pinned=0 AND copy_state IS NULL), sum(CASE WHEN pinned=0 AND copy_state IS NULL THEN size END), "
                "sum(copy_state='done'), sum(CASE WHEN copy_state='done' THEN size END), "
                "sum(copy_state='failed'), sum(CASE WHEN copy_state='failed' THEN size END), "
                "sum(copy_state='quarantined'), sum(CASE WHEN copy_state='quarantined' THEN size END), "
                "sum(pinned=1), sum(CASE WHEN pinned=1 THEN size END) "
                "FROM plan_item WHERE plan_id=? GROUP BY disk_no ORDER BY disk_no IS NULL, disk_no", (pid,)):
            rows.append(["none" if r[0] is None else r[0], _nb(r[1], r[2]), _nb(r[3], r[4]), _nb(r[5], r[6]),
                         _nb(r[7], r[8]), _nb(r[9], r[10])])
        out.append("  Files by archive disk:")
        out += _table(rows, ["disk", "to copy", "copied", "couldn't be copied", "quarantined", "already there"])
        fails = conn.execute(
            "SELECT coalesce(error, '(no reason recorded)'), count(*), sum(size), min(dest_path), "
            "group_concat(DISTINCT coalesce(disk_no, 'none')) FROM plan_item WHERE plan_id=? AND copy_state='failed' "
            "GROUP BY 1 ORDER BY 2 DESC LIMIT 15", (pid,)).fetchall()
        if fails:
            out.append("  Why files couldn't be copied (most common first):")
            for why, n, size, example, disks in fails:
                out.append(f"    {n:,} files ({human_bytes(size or 0)}), disk {disks}: {why}")
                out.append(f"        e.g. {example}")
        tried = conn.execute("SELECT count(*) FROM plan_item WHERE plan_id=? AND tried IS NOT NULL", (pid,)).fetchone()[0]
        out.append(f"  Files a drive couldn't give (tried elsewhere): {tried:,}")
        if tried:
            per: dict[int, list[int]] = {}
            for marks, attempts in conn.execute("SELECT tried, attempts FROM plan_item WHERE plan_id=? AND "
                                                "tried IS NOT NULL", (pid,)):
                for v in {int(x) for x in marks.split(",") if x.strip().isdigit()}:
                    n = per.setdefault(v, [0, 0])
                    n[0] += 1
                    n[1] += attempts == 0
            labels = dict(conn.execute("SELECT id, label FROM volume"))
            for v, (n, never) in sorted(per.items(), key=lambda kv: -kv[1][0]):
                out.append(f"    drives/{v} “{labels.get(v, '?')}”: {n:,} files, {never:,} of them with no failed "
                           "read recorded")
        checked = conn.execute("SELECT value FROM meta WHERE key='tries_checked'").fetchone()
        out.append(f"  Marks from drives never asked, checked: {checked[0][:19] if checked else 'not yet'}")
        need = conn.execute(
            "SELECT p.source_volume_id, v.label, count(*), sum(p.size) FROM plan_item p LEFT JOIN volume v "
            "ON v.id=p.source_volume_id WHERE p.plan_id=? AND p.pinned=0 AND p.copy_state IS NULL "
            "AND p.source_volume_id IS NOT NULL GROUP BY 1 ORDER BY 4 DESC", (pid,)).fetchall()
        if need:
            out.append("  Drives the disk being filled is waiting for:")
            for vid, label, n, size in need:
                out.append(f"    drives/{vid} “{label}”: {n:,} files ({human_bytes(size or 0)})")
    out.append("")

    out.append("== Archive disks ==")
    rows = []
    for r in db.fetch_all(conn,
                          "SELECT v.id, v.role, v.set_no, v.label, v.size_bytes, v.fs_bytes, v.free_bytes, "
                          "v.free_checked_at, a.kname, a.mount_path, a.mount_dev, a.match_state FROM volume v "
                          "LEFT JOIN attached_device a ON a.volume_id=v.id WHERE v.role IN ('destination','mirror') "
                          "ORDER BY v.role, v.set_no"):
        live = mounts.live(r) if r["mount_path"] else None
        here = mounts.device_of(r["mount_path"]) if r["mount_path"] else None
        rows.append([f"drives/{r['id']}", f"{r['role']} {r['set_no']}", r["label"],
                     human_bytes(r["size_bytes"] or 0), human_bytes(r["fs_bytes"] or 0) if r["fs_bytes"] else "-",
                     human_bytes(r["free_bytes"] or 0) if r["free_bytes"] is not None else "-",
                     (r["free_checked_at"] or "-")[:19],
                     f"{r['kname']} at {r['mount_path']}" if r["mount_path"] else (r["match_state"] or "not connected"),
                     "-" if live is None else ("yes" if live else f"NO (device {here}, mounted as {r['mount_dev']})")])
    out += _table(rows, ["id", "role", "label", "partition", "filesystem", "free", "measured", "connected",
                         "mount ok"]) if rows else ["  None registered."]
    out.append("")

    out.append("== Drives ==")
    rows = []
    for r in db.fetch_all(conn,
                          "SELECT v.id, v.label, v.scan_state, v.size_bytes, a.kname, a.mount_path, a.mount_dev, "
                          "a.match_state FROM volume v LEFT JOIN attached_device a ON a.volume_id=v.id "
                          "WHERE v.role='source' ORDER BY v.id"):
        live = mounts.live(r) if r["mount_path"] else None
        rows.append([f"drives/{r['id']}", r["label"], r["scan_state"], human_bytes(r["size_bytes"] or 0),
                     f"{r['kname']} at {r['mount_path']}" if r["mount_path"] else (r["match_state"] or "not connected"),
                     "-" if live is None else ("yes" if live else "NO")])
    out += _table(rows, ["id", "label", "scan", "size", "connected", "mount ok"]) if rows else ["  None."]
    out.append("")

    out.append(f"== Jobs (latest {jobs}) ==")
    for j in db.fetch_all(conn, "SELECT j.*, v.label FROM job j LEFT JOIN volume v ON v.id=j.volume_id "
                                "ORDER BY j.id DESC LIMIT ?", (jobs,)):
        what = f" “{j['label']}”" if j["label"] else ""
        why = f" ({j['pause_reason']})" if j["pause_reason"] else ""
        out.append(f"  #{j['id']} {j['kind']}{what}: {j['state']}{why} · made {(j['created_at'] or '')[:19]}"
                   f" · started {(j['started_at'] or '-')[:19]} · ended {(j['finished_at'] or '-')[:19]}")
        try:
            prog = json.loads(j["progress"] or "{}")
        except ValueError:
            prog = {}
        if j["state"] in ("running", "paused", "waiting_for_drive") and prog:
            keep = {k: prog[k] for k in ("phase", "files_done", "files_total", "bytes_done", "bytes_total",
                                          "updated_at", "stop_message") if prog.get(k) is not None}
            out.append(f"      progress {json.dumps(keep)}")
        for k in ("summary", "error"):
            if j[k]:
                out.append(f"      {k}: {j[k]}")
    out.append("")

    out.append(f"== Events (latest {events}, newest first) ==")
    for e in db.fetch_all(conn, "SELECT * FROM event ORDER BY id DESC LIMIT ?", (events,)):
        times = f" ×{e['count']} (first {e['first_ts'][:19]})" if e["count"] > 1 else ""
        out.append(f"  {e['last_ts'][:19]} {e['level']:5} {e['code']}{times}: {e['message']}")
    out.append("")

    out.append("== Mounted under /srv/archivist ==")
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="replace") as fh:
            lines = [ln.split() for ln in fh]
        found = False
        for f in lines:
            if len(f) > 4 and f[4].startswith("/srv/archivist"):
                dash = f.index("-") if "-" in f else len(f) - 3
                fs, dev = (f[dash + 1], f[dash + 2]) if dash + 2 < len(f) else ("?", "?")
                opts = f[5]
                out.append(f"  {f[4]}  {fs} from {dev}  ({opts})")
                found = True
        if not found:
            out.append("  Nothing.")
    except OSError as e:
        out.append(f"  Couldn't read the mount table: {e}")
    try:
        root = os.statvfs("/")
        out.append(f"  (the system disk: {human_bytes(root.f_bavail * root.f_frsize)} free of "
                   f"{human_bytes(root.f_blocks * root.f_frsize)})")
    except OSError:
        pass
    out.append("")
    out.append(LOGS)
    return "\n".join(out) + "\n"
