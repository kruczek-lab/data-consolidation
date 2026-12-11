"""What the Health screens show: how many files are damaged, which, and why."""

from __future__ import annotations

import json
import time

from archivist import db
from archivist.catalog import NOT_CONTENT

NC = int(NOT_CONTENT)

GRADES = {
    "corrupt": {"word": "Damaged", "tone": "bad",
                "text": "Can't be opened, or part of it is missing. If no healthy copy turns up, it's kept in quarantine."},
    "suspect": {"word": "Worth a look", "tone": "warn",
                "text": "Opens, but something about it suggests damage. You'll decide in the review."},
    "healthy": {"word": "Healthy", "tone": "good", "text": "Checked and fine."},
    "unchecked": {"word": "Couldn't check", "tone": "neutral",
                  "text": "Empty, copy-protected, or a format the checker doesn't know. Kept as they are."},
    "pending": {"word": "Not checked yet", "tone": "neutral", "text": "Checked during the drive's next deep scan."},
}
GROUPS = {"photos": ("jpeg", "image", "raw"), "videos": ("video",), "music": ("audio",),
          "documents": ("pdf", "zip"), "other": ("generic",)}
GROUP_OF = {f: g for g, fams in GROUPS.items() for f in fams}
LEVELS = {"decoded": "fully decoded", "structure": "structure checked", "basic": "basic checks"}

_cache: dict[tuple, tuple[str, float, object]] = {}
TTL = 20.0


def _rev(conn) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key='catalog_rev'").fetchone()
    dec = conn.execute("SELECT value FROM meta WHERE key='decisions_rev'").fetchone()
    jobs = conn.execute("SELECT count(*) FROM job WHERE state='running'").fetchone()[0]
    return f"{row[0] if row else 0}:{dec[0] if dec else 0}:{jobs}"


def _cached(conn, key: tuple, fn):
    """Counting every file is slow on a big catalog; recount only when it may have changed."""
    rev = _rev(conn)
    key = (conn.execute("PRAGMA database_list").fetchone()[2], *key)
    hit = _cache.get(key)
    now = time.monotonic()
    if hit and hit[0] == rev and now - hit[1] < TTL:
        return hit[2]
    value = fn()
    _cache[key] = (rev, now, value)
    return value


def _grade_of(health: str, checked_at) -> str:
    return "pending" if checked_at is None else health


def counts(conn, volume_id: int | None = None) -> dict:
    def compute():
        vol = " AND f.volume_id=?" if volume_id else ""
        rows = conn.execute(
            f"SELECT c.health, c.checked_at IS NULL, c.family, count(*), coalesce(sum(c.size), 0) FROM content c "
            f"WHERE EXISTS (SELECT 1 FROM file f WHERE f.content_id=c.id AND (f.flags & ?)=0{vol}) "
            f"GROUP BY 1, 2, 3", (NC, *((volume_id,) if volume_id else ()))).fetchall()
        by_grade = {g: {"files": 0, "bytes": 0} for g in GRADES}
        by_group = {g: {k: 0 for k in GRADES} for g in GROUPS}
        for health, pending, family, n, size in rows:
            grade = "pending" if pending else health
            by_grade[grade]["files"] += n
            by_grade[grade]["bytes"] += size
            if family in GROUP_OF:
                by_group[GROUP_OF[family]][grade] += n
        total = sum(v["files"] for v in by_grade.values())
        return {"by_grade": by_grade, "by_group": by_group, "total": total,
                "checked": total - by_grade["pending"]["files"]}
    return _cached(conn, ("counts", volume_id), compute)


def _meta(conn, cid: int, family: str | None) -> dict:
    if family in ("jpeg", "image", "raw"):
        m = db.fetch_one(conn, "SELECT * FROM image_meta WHERE content_id=?", (cid,))
    elif family == "video":
        m = db.fetch_one(conn, "SELECT * FROM video_meta WHERE content_id=?", (cid,))
    elif family == "audio":
        m = db.fetch_one(conn, "SELECT * FROM audio_meta WHERE content_id=?", (cid,))
    else:
        m = None
    if m:
        m.pop("content_id", None)
        return {k: v for k, v in m.items() if v not in (None, "")}
    return {}


def content_health(conn, cid: int) -> dict | None:
    c = db.fetch_one(conn, "SELECT * FROM content WHERE id=?", (cid,))
    if not c:
        return None
    reasons = json.loads(c["health_reasons"] or "[]")
    grade = _grade_of(c["health"], c["checked_at"])
    bad = [r for r in reasons if r.get("grade") in ("corrupt", "suspect", "unchecked")]
    return {
        "grade": grade, "word": GRADES[grade]["word"], "tone": GRADES[grade]["tone"],
        "summary": (bad or reasons or [{"text": GRADES[grade]["text"]}])[0]["text"],
        "reasons": reasons, "family": c["family"], "group": GROUP_OF.get(c["family"] or "", None),
        "level": c["check_level"], "level_label": LEVELS.get(c["check_level"] or "", ""),
        "checked_at": c["checked_at"], "hex": c["blake3"].hex(),
        "thumb": bool(c["has_thumb"]), "preview": bool(c["has_preview"]), "clip": bool(c["has_clip"]),
        "meta": _meta(conn, cid, c["family"]),
    }


def items(conn, grade: str = "corrupt", group: str | None = None, volume_id: int | None = None,
          offset: int = 0, limit: int = 60) -> dict:
    """One entry per distinct content (all its copies are the same bytes, so the same grade)."""
    where = ["EXISTS (SELECT 1 FROM file f WHERE f.content_id=c.id AND (f.flags & ?)=0"
             + (" AND f.volume_id=?" if volume_id else "") + ")"]
    args: list = [NC, *((volume_id,) if volume_id else ())]
    if grade == "pending":
        where.append("c.checked_at IS NULL")
    else:
        where.append("c.health=? AND c.checked_at IS NOT NULL")
        args.append(grade)
    if group in GROUPS:
        fams = GROUPS[group]
        where.append(f"c.family IN ({','.join('?' * len(fams))})")
        args += list(fams)
    sql = " AND ".join(where)
    total = conn.execute(f"SELECT count(*) FROM content c WHERE {sql}", args).fetchone()[0]
    order = ("CASE c.family WHEN 'jpeg' THEN 0 WHEN 'image' THEN 0 WHEN 'raw' THEN 0 WHEN 'video' THEN 1 "
             "WHEN 'audio' THEN 2 WHEN 'pdf' THEN 3 WHEN 'zip' THEN 3 ELSE 4 END, c.id")
    rows = db.fetch_all(conn, f"SELECT c.id FROM content c WHERE {sql} ORDER BY {order} LIMIT ? OFFSET ?",
                        (*args, limit, offset))
    attached = {r[0] for r in conn.execute("SELECT volume_id FROM attached_device WHERE match_state='matched'")}
    out = []
    for r in rows:
        h = content_health(conn, r["id"])
        places = db.fetch_all(conn,
            "SELECT f.id AS file_id, f.name, f.size, f.mtime_ns, f.dir_id, d.path AS dir_path, v.id AS volume_id, v.label "
            "FROM file f JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id "
            "WHERE f.content_id=? AND (f.flags & ?)=0 ORDER BY (f.volume_id=?) DESC, v.label, d.path LIMIT 20",
            (r["id"], NC, volume_id or 0))
        for p in places:
            p["path"] = f"{p['dir_path']}/{p['name']}" if p["dir_path"] else p["name"]
            p["connected"] = p["volume_id"] in attached
        first = places[0] if places else {}
        out.append({**h, "content_id": r["id"], "name": first.get("name"), "path": first.get("path"),
                    "label": first.get("label"), "volume_id": first.get("volume_id"), "file_id": first.get("file_id"),
                    "dir_id": first.get("dir_id"), "size": first.get("size"), "copies": places})
    return {"grade": grade, "group": group, "volume_id": volume_id, "total": total, "offset": offset, "limit": limit,
            "items": out}


def page(conn, grade: str, group: str | None, volume_id: int | None, offset: int, limit: int) -> dict:
    if grade not in GRADES:
        grade = "corrupt"
    return {"counts": counts(conn, volume_id), "grades": GRADES, **items(conn, grade, group, volume_id, offset, limit)}


def volume_counts(conn) -> dict[int, dict]:
    """Damaged and doubtful files per drive, for the drive cards."""
    def compute():
        out: dict[int, dict] = {}
        for vid, health, pending, n in conn.execute(
                "SELECT f.volume_id, c.health, c.checked_at IS NULL, count(DISTINCT c.id) FROM file f "
                "JOIN content c ON c.id=f.content_id WHERE (f.flags & ?)=0 GROUP BY 1, 2, 3", (NC,)):
            d = out.setdefault(vid, {"corrupt": 0, "suspect": 0, "healthy": 0, "unchecked": 0, "pending": 0})
            d["pending" if pending else health] += n
        return out
    return _cached(conn, ("volumes",), compute)
