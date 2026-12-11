"""What the Duplicates screens show. Read-only: nothing here is a decision."""

from __future__ import annotations

import json

from archivist import db
from archivist.analysis.structure import KIND_LABELS
from archivist.catalog import NOT_CONTENT
from archivist.util import human_bytes
from archivist.web import health as health_views

NC = int(NOT_CONTENT)
PHOTO_KINDS = ("near_photo", "burst", "edit", "near_video", "music")
ROLE_WORDS = {"best": "Best", "copy": "Re-saved copy", "smaller": "Smaller copy", "lower_quality": "Lower quality",
              "damaged": "Damaged", "burst": "Burst shot", "original": "Original", "edited": "Edited",
              "largest": "Largest copy", "same_sound": "Same sound", "fake_lossless": "Lossless made from lossy"}
LABEL_WORDS = {"identical": "Identical", "renamed": "Same files, renamed or rearranged", "near": "Nearly identical",
               "contained": "One copy has it all"}

_EXACT_SQL = (
    "SELECT c.id, c.size, c.blake3, c.has_thumb, c.health, c.checked_at, count(*) AS n, "
    "count(DISTINCT f.volume_id) AS drives FROM file f JOIN content c ON c.id=f.content_id "
    "WHERE (f.flags & ?)=0 AND f.atomic_item_id IS NULL AND c.size > 0 {vol} GROUP BY c.id HAVING n > 1")


def status(conn) -> dict:
    rev = conn.execute("SELECT value FROM meta WHERE key='catalog_rev'").fetchone()
    done = conn.execute("SELECT value FROM meta WHERE key='analyzed_rev'").fetchone()
    job = db.fetch_one(conn, "SELECT id, state, progress, finished_at, summary, error FROM job WHERE kind='analyze' "
                             "ORDER BY id DESC LIMIT 1")
    running = bool(job and job["state"] in ("queued", "running"))
    return {
        "running": running, "phase": json.loads(job["progress"] or "{}").get("phase") if running else None,
        "up_to_date": bool(done and rev and str(rev[0]) == done[0]), "ever": done is not None,
        "finished_at": job["finished_at"] if job else None, "summary": job["summary"] if job else None,
        "failed": bool(job and job["state"] == "failed"), "error": job["error"] if job and job["state"] == "failed" else None,
    }


def summary(conn) -> dict:
    def compute():
        ex = conn.execute(f"SELECT count(*), coalesce(sum(n - 1), 0), coalesce(sum((n - 1) * size), 0) "
                          f"FROM ({_EXACT_SQL.format(vol='')})", (NC,)).fetchone()
        groups = {}
        for kind, n, members, savings, high in conn.execute(
                "SELECT kind, count(*), coalesce(sum(n_members), 0), coalesce(sum(savings_bytes), 0), "
                "sum(confidence='high') FROM dgroup GROUP BY kind"):
            groups[kind] = {"groups": n, "members": members, "savings_bytes": savings, "high": high or 0}
        libraries = conn.execute("SELECT count(*), coalesce(sum(n_bytes), 0) FROM atomic_item").fetchone()
        return {
            "exact": {"groups": ex[0], "extra_copies": ex[1], "extra_bytes": ex[2]},
            "folders": groups.get("folder", {"groups": 0, "members": 0, "savings_bytes": 0, "high": 0}),
            "photos": {k: groups.get(k, {"groups": 0, "members": 0, "savings_bytes": 0, "high": 0}) for k in PHOTO_KINDS},
            "music": groups.get("music", {"groups": 0, "members": 0, "savings_bytes": 0, "high": 0}),
            "libraries": {"items": libraries[0], "bytes": libraries[1],
                          "duplicated": groups.get("atomic", {}).get("groups", 0)},
        }
    return {**health_views._cached(conn, ("duplicates",), compute), "status": status(conn)}


def _first_place(conn, content_id: int, volume_id: int | None = None) -> dict:
    return db.fetch_one(conn,
        "SELECT f.id AS file_id, f.name, f.dir_id, d.path AS dir_path, v.id AS volume_id, v.label FROM file f "
        "JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id WHERE f.content_id=? AND (f.flags & ?)=0 "
        "ORDER BY (f.volume_id=?) DESC, f.atomic_item_id IS NOT NULL, v.label, d.path LIMIT 1",
        (content_id, NC, volume_id or 0)) or {}


def exact(conn, volume_id: int | None, offset: int, limit: int) -> dict:
    vol = " AND c.id IN (SELECT content_id FROM file WHERE volume_id=?)" if volume_id else ""
    args = (NC, volume_id) if volume_id else (NC,)
    total = conn.execute(f"SELECT count(*) FROM ({_EXACT_SQL.format(vol=vol)})", args).fetchone()[0]
    rows = db.fetch_all(conn, f"SELECT * FROM ({_EXACT_SQL.format(vol=vol)}) ORDER BY (n - 1) * size DESC, id "
                              f"LIMIT ? OFFSET ?", (*args, limit, offset))
    items = []
    for r in rows:
        place = _first_place(conn, r["id"], volume_id)
        labels = [x[0] for x in conn.execute(
            "SELECT DISTINCT v.label FROM file f JOIN volume v ON v.id=f.volume_id WHERE f.content_id=? AND (f.flags & ?)=0 "
            "ORDER BY v.label", (r["id"], NC))]
        items.append({"content_id": r["id"], "hex": r["blake3"].hex(), "thumb": bool(r["has_thumb"]), "size": r["size"],
                      "copies": r["n"], "drives": labels, "extra_bytes": (r["n"] - 1) * r["size"],
                      "health": None if r["checked_at"] is None else r["health"], **place,
                      "path": f"{place.get('dir_path')}/{place.get('name')}" if place.get("dir_path") else place.get("name")})
    return {"total": total, "offset": offset, "limit": limit, "items": items}


def _dir_place(conn, dir_id: int) -> dict:
    d = db.fetch_one(conn, "SELECT d.id AS dir_id, d.name, d.path, d.sum_files, d.sum_bytes, v.id AS volume_id, v.label "
                           "FROM dir d JOIN volume v ON v.id=d.volume_id WHERE d.id=?", (dir_id,)) or {}
    attached = conn.execute("SELECT 1 FROM attached_device WHERE volume_id=? AND match_state='matched'",
                            (d.get("volume_id"),)).fetchone()
    d["connected"] = bool(attached)
    d["display_path"] = d.get("path") or "(the whole drive)"
    return d


def folder_groups(conn, offset: int, limit: int, volume_id: int | None = None) -> dict:
    where, args = "kind='folder'", []
    if volume_id:
        where += " AND id IN (SELECT m.group_id FROM dgroup_member m JOIN dir d ON d.id=m.ref_id WHERE m.ref_type='dir' AND d.volume_id=?)"
        args.append(volume_id)
    total = conn.execute(f"SELECT count(*) FROM dgroup WHERE {where}", args).fetchone()[0]
    out = []
    for g in db.fetch_all(conn, f"SELECT * FROM dgroup WHERE {where} ORDER BY size_bytes DESC, id LIMIT ? OFFSET ?",
                          (*args, limit, offset)):
        out.append(_folder_group(conn, g))
    return {"total": total, "offset": offset, "limit": limit, "items": out}


def _folder_group(conn, g: dict) -> dict:
    members = []
    for m in db.fetch_all(conn, "SELECT * FROM dgroup_member WHERE group_id=? ORDER BY rowid", (g["id"],)):
        members.append({**_dir_place(conn, m["ref_id"]), "role": m["role"], **json.loads(m["details"] or "{}"),
                        "decision": m.get("decision")})
    return {"id": g["id"], "label": g["label"], "label_text": LABEL_WORDS.get(g["label"], g["label"]),
            "explanation": g["explanation"], "size_bytes": g["size_bytes"], "savings_bytes": g["savings_bytes"],
            "confidence": g["confidence"], "members": members, **json.loads(g["details"] or "{}"),
            "status": g.get("status"), "decision": g.get("decision")}


def _subtree_files(conn, dir_id: int) -> list[dict]:
    d = db.fetch_one(conn, "SELECT volume_id, path FROM dir WHERE id=?", (dir_id,))
    if not d:
        return []
    prefix = d["path"]
    rows = db.fetch_all(conn,
        "SELECT f.id AS file_id, f.name, f.size, dd.path AS dir_path, c.blake3, f.partial_hash, c.has_thumb "
        "FROM file f JOIN dir dd ON dd.id=f.dir_id LEFT JOIN content c ON c.id=f.content_id "
        "WHERE f.volume_id=? AND (f.flags & ?)=0 AND (? = '' OR dd.path = ? OR dd.path LIKE ? ESCAPE '\\')",
        (d["volume_id"], NC, prefix, prefix, prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "/%"))
    for r in rows:
        rel = r["dir_path"][len(prefix):].lstrip("/") if prefix else r["dir_path"]
        r["rel"] = f"{rel}/{r['name']}" if rel else r["name"]
        r["key"] = ((b"f", r["blake3"]) if r["blake3"] else (b"p", r["partial_hash"]) if r["partial_hash"] else None)
    return rows


def folder_compare(conn, gid: int, cap: int = 500) -> dict | None:
    g = db.fetch_one(conn, "SELECT * FROM dgroup WHERE id=? AND kind='folder'", (gid,))
    if not g:
        return None
    group = _folder_group(conn, g)
    files = {m["dir_id"]: _subtree_files(conn, m["dir_id"]) for m in group["members"]}
    by_key: dict[tuple, dict] = {}
    for idx, m in enumerate(group["members"]):
        for f in files[m["dir_id"]]:
            if f["key"] is None:
                continue
            e = by_key.setdefault(f["key"], {"size": f["size"], "where": {}, "hex": f["blake3"].hex() if f["blake3"] else None,
                                             "thumb": bool(f["has_thumb"]), "file_id": f["file_id"]})
            e["where"].setdefault(idx, f["rel"])
    n = len(group["members"])
    differ, renamed = [], []
    same_files = same_bytes = 0
    for e in by_key.values():
        names = set(e["where"].values())
        row = {"size": e["size"], "hex": e["hex"], "thumb": e["thumb"], "file_id": e["file_id"],
               "in": [e["where"].get(i) for i in range(n)]}
        if len(e["where"]) < n:
            differ.append(row)
        else:
            same_files += 1
            same_bytes += e["size"]
            if len(names) > 1:
                renamed.append(row)
    renamed.sort(key=lambda r: next(x for x in r["in"] if x).lower())
    rows = _roll_up(conn, group["members"], differ)
    return {**group, "same": {"files": same_files, "bytes": same_bytes},
            "differences": rows[:cap], "differences_total": len(differ), "difference_rows": len(rows),
            "renamed": renamed[:cap], "renamed_total": len(renamed)}


def _roll_up(conn, members: list[dict], differ: list[dict]) -> list[dict]:
    """Files that only some copies have, with whole folders shown as one row when every
    file under them is in the same copies (a folder only one drive has, say)."""
    root: dict = {"files": 0, "bytes": 0, "patterns": set(), "kids": {}, "rows": []}
    for r in differ:
        first = next(x for x in r["in"] if x)
        pattern = tuple(x is not None for x in r["in"])
        node = root
        for part in first.split("/")[:-1]:
            node["files"] += 1
            node["bytes"] += r["size"]
            node["patterns"].add(pattern)
            node = node["kids"].setdefault(part, {"files": 0, "bytes": 0, "patterns": set(), "kids": {}, "rows": []})
        node["files"] += 1
        node["bytes"] += r["size"]
        node["patterns"].add(pattern)
        node["rows"].append(r)
    out: list[dict] = []

    def emit(node: dict, path: str) -> None:
        if path and len(node["patterns"]) == 1 and node["files"] > 1:
            pattern = next(iter(node["patterns"]))
            holder = members[pattern.index(True)]
            prefix = holder["path"]
            full = f"{prefix}/{path}" if prefix else path
            d = conn.execute("SELECT id FROM dir WHERE volume_id=? AND path=?", (holder["volume_id"], full)).fetchone()
            out.append({"folder": path, "files": node["files"], "size": node["bytes"],
                        "in": [path if x else None for x in pattern], "volume_id": holder["volume_id"],
                        "dir_id": d[0] if d else None})
            return
        for r in sorted(node["rows"], key=lambda r: next(x for x in r["in"] if x).lower()):
            out.append(r)
        for name in sorted(node["kids"], key=str.lower):
            emit(node["kids"][name], f"{path}/{name}" if path else name)

    emit(root, "")
    return out


def _content_card(conn, cid: int, role: str | None) -> dict:
    c = db.fetch_one(conn,
        "SELECT c.id, c.blake3, c.size, c.health, c.checked_at, c.has_thumb, c.has_preview, c.family, "
        "coalesce(im.width, vm.width) AS w, coalesce(im.height, vm.height) AS h, im.orientation, im.jpeg_quality, "
        "im.make, im.model, im.taken_at, im.has_exif, coalesce(vm.duration_s, am.duration_s) AS duration_s, "
        "c.has_clip FROM content c LEFT JOIN audio_meta am ON am.content_id=c.id "
        "LEFT JOIN image_meta im ON im.content_id=c.id LEFT JOIN video_meta vm ON vm.content_id=c.id WHERE c.id=?", (cid,))
    if not c:
        return {}
    w, h = c["w"], c["h"]
    if w and h and (c["orientation"] or 1) in (5, 6, 7, 8):
        w, h = h, w
    places = db.fetch_all(conn,
        "SELECT f.id AS file_id, f.name, f.dir_id, d.path AS dir_path, v.label, v.id AS volume_id FROM file f "
        "JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id WHERE f.content_id=? AND (f.flags & ?)=0 ORDER BY v.label, d.path LIMIT 10",
        (cid, NC))
    for p in places:
        p["path"] = f"{p['dir_path']}/{p['name']}" if p["dir_path"] else p["name"]
    camera = " ".join(x for x in (c["make"], c["model"] if not (c["model"] or "").startswith(c["make"] or "~") else
                                  (c["model"] or "")[len(c["make"] or ""):].strip()) if x) or None
    return {"content_id": cid, "hex": c["blake3"].hex(), "thumb": bool(c["has_thumb"]), "preview": bool(c["has_preview"]),
            "size": c["size"], "health": None if c["checked_at"] is None else c["health"], "width": w, "height": h,
            "jpeg_quality": c["jpeg_quality"], "camera": camera, "taken_at": c["taken_at"], "has_exif": bool(c["has_exif"]),
            "duration_s": c["duration_s"], "family": c["family"], "role": role, "role_text": ROLE_WORDS.get(role or "", role),
            "clip": bool(c["has_clip"]), "audio": _audio_facts(conn, cid) if c["family"] == "audio" else None,
            "places": places, "copies": conn.execute("SELECT count(*) FROM file WHERE content_id=? AND (flags & ?)=0",
                                                    (cid, NC)).fetchone()[0]}


def _audio_facts(conn, cid: int) -> dict | None:
    """A song's sound quality and tags, as the music matching sees them."""
    from archivist.analysis import music as AM
    t = AM.load_tracks(conn, [cid], with_fp=False).get(cid)
    if not t:
        m = db.fetch_one(conn, "SELECT title, artist, album, track, date FROM audio_meta WHERE content_id=?", (cid,))
        return {"quality": None, **(m or {})} if m else None
    return {"quality": t.quality_words(), "lossless": t.lossless and not t.fake_lossless, "fake_lossless": t.fake_lossless,
            "kbps": t.kbps or None, "level_db": round(t.level, 1) if t.level is not None else None,
            "cutoff_hz": t.cutoff, "channels": t.channels, "title": t.tag("title") or None,
            "artist": t.tag("artist") or None, "album": t.tag("album") or None, "track": t.tag("track") or None,
            "date": t.tag("date") or None, "tags": t.tag_score(), "art": t.has_art}


def photo_groups(conn, kind: str, offset: int, limit: int) -> dict:
    kind = kind if kind in PHOTO_KINDS else "near_photo"
    total = conn.execute("SELECT count(*) FROM dgroup WHERE kind=?", (kind,)).fetchone()[0]
    out = []
    for g in db.fetch_all(conn, "SELECT * FROM dgroup WHERE kind=? ORDER BY confidence='high' DESC, savings_bytes DESC, id "
                                "LIMIT ? OFFSET ?", (kind, limit, offset)):
        members = [{**_content_card(conn, m["ref_id"], m["role"]), "decision": m.get("decision"),
                    "suggested": m.get("suggested")} for m in
                   db.fetch_all(conn, "SELECT * FROM dgroup_member WHERE group_id=? ORDER BY rowid", (g["id"],))]
        details = json.loads(g["details"] or "{}")
        out.append({"id": g["id"], "kind": g["kind"], "explanation": g["explanation"], "confidence": g["confidence"],
                    "savings_bytes": g["savings_bytes"], "members": members, "relations": details.get("relations", []),
                    "status": g.get("status"), "decision": g.get("decision")})
    return {"kind": kind, "total": total, "offset": offset, "limit": limit, "items": out}


def libraries(conn) -> dict:
    items = db.fetch_all(conn,
        "SELECT a.*, d.path, v.label, v.id AS volume_id FROM atomic_item a JOIN dir d ON d.id=a.root_dir_id "
        "JOIN volume v ON v.id=a.volume_id ORDER BY a.n_bytes DESC, a.id")
    dup = {}
    for m in db.fetch_all(conn, "SELECT m.ref_id, m.group_id FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
                                "WHERE g.kind='atomic'"):
        dup.setdefault(m["group_id"], []).append(m["ref_id"])
    copies_of = {aid: [x for x in ids if x != aid] for ids in dup.values() for aid in ids}
    by_id = {i["id"]: i for i in items}
    out = []
    for i in items:
        overlap = conn.execute(
            "SELECT count(DISTINCT f.content_id), coalesce(sum(DISTINCT c.size), 0) FROM file f JOIN content c ON c.id=f.content_id "
            "WHERE f.atomic_item_id=? AND (f.flags & ?)=0 AND EXISTS (SELECT 1 FROM file o WHERE o.content_id=f.content_id "
            "AND o.atomic_item_id IS NULL AND (o.flags & ?)=0)", (i["id"], NC, NC)).fetchone()
        out.append({"id": i["id"], "kind": i["kind"], "kind_text": KIND_LABELS.get(i["kind"], i["kind"]), "name": i["name"],
                    "label": i["label"], "volume_id": i["volume_id"], "path": i["path"], "dir_id": i["root_dir_id"],
                    "files": i["n_files"], "bytes": i["n_bytes"],
                    "identical_copies": [{"label": by_id[x]["label"], "path": by_id[x]["path"]} for x in copies_of.get(i["id"], [])
                                         if x in by_id],
                    "also_outside": {"files": overlap[0], "bytes": overlap[1]}})
    return {"items": out}


def file_extras(conn, file_id: int, content_id: int | None) -> dict:
    """Unit, similar versions and library for a file's sheet."""
    out: dict = {"unit": None, "similar": [], "library": None}
    f = db.fetch_one(conn, "SELECT unit_id, atomic_item_id, category FROM file WHERE id=?", (file_id,))
    if not f:
        return out
    out["category"] = f["category"]
    if f["unit_id"]:
        u = db.fetch_one(conn, "SELECT * FROM unit WHERE id=?", (f["unit_id"],))
        members = db.fetch_all(conn, "SELECT f.id AS file_id, f.name, m.role FROM unit_member m JOIN file f ON f.id=m.file_id "
                                     "WHERE m.unit_id=? ORDER BY f.name", (f["unit_id"],))
        kinds = {"raw_jpeg": "RAW + JPEG", "live_photo": "Live Photo", "sidecar": "Photo with sidecar", "edited": "Photo and its edit"}
        out["unit"] = {"kind": u["kind"], "kind_text": kinds.get(u["kind"], u["kind"]), "members": members}
    if f["atomic_item_id"]:
        a = db.fetch_one(conn, "SELECT a.kind, a.name, d.path FROM atomic_item a JOIN dir d ON d.id=a.root_dir_id WHERE a.id=?",
                         (f["atomic_item_id"],))
        if a:
            out["library"] = {"kind_text": KIND_LABELS.get(a["kind"], a["kind"]), "name": a["name"], "path": a["path"]}
    if content_id:
        words = {"resave": "the same picture, saved again", "downscaled": "the same picture at another size",
                 "damaged_copy": "the same picture, one copy damaged", "edit": "an edited version", "burst": "a burst shot",
                 "similar": "a similar picture", "reencode": "the same video, re-encoded"}
        for r in db.fetch_all(conn, "SELECT * FROM relation WHERE a=? OR b=? ORDER BY kind", (content_id, content_id)):
            other = r["b"] if r["a"] == content_id else r["a"]
            place = _first_place(conn, other)
            if not place:
                continue
            better = "this" if r["better"] == content_id else "other" if r["better"] == other else None
            out["similar"].append({"kind": r["kind"], "text": words.get(r["kind"], r["kind"]), "better": better,
                                   "confidence": r["confidence"], "signals": json.loads(r["details"] or "{}").get("signals", []),
                                   "file_id": place.get("file_id"), "label": place.get("label"),
                                   "volume_id": place.get("volume_id"), "dir_id": place.get("dir_id"),
                                   "path": f"{place['dir_path']}/{place['name']}" if place.get("dir_path") else place.get("name")})
    return out


def dir_groups(conn, dir_ids: list[int]) -> dict[int, dict]:
    """For Browse: which of these folders are in a duplicate-folder group."""
    if not dir_ids:
        return {}
    out = {}
    marks = ",".join("?" * len(dir_ids))
    for r in db.fetch_all(conn, f"SELECT m.ref_id, g.id, g.label, g.n_members FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
                                f"WHERE g.kind='folder' AND m.ref_type='dir' AND m.ref_id IN ({marks})", dir_ids):
        out[r["ref_id"]] = {"group_id": r["id"], "label": r["label"], "others": r["n_members"] - 1}
    return out


def explain_bytes(n: int) -> str:
    return human_bytes(n)
