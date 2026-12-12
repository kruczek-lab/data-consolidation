"""Structure: folders kept whole (atomic items), photo units, and file categories.

All of it comes from names and the metadata already in the catalog, so it runs without
any drive connected.

* **Atomic items** are folders that only make sense whole: photo libraries, Lightroom
  catalogs, app bundles, git repositories, virtual machines, Time Machine backups. Their
  insides are never deduplicated or reorganised; the outermost one wins.
* **Units** are a photo and its companions in the same folder: RAW+JPEG, sidecars
  (.xmp, .aae, .thm), the short video of a Live Photo, and an iPhone edit (IMG_E1234).
* **Categories** decide what the archive reorganises later: photo, camera_video, music,
  or files (everything else keeps its folder structure).
"""

from __future__ import annotations

import re
import sqlite3
from collections import defaultdict

from archivist import db
from archivist.catalog import NOT_CONTENT
from archivist.util import EXT_KIND

NC = int(NOT_CONTENT)
CHUNK = 5000          # rows written per transaction

ATOMIC_SUFFIXES = {
    ".photoslibrary": "photos_library", ".photolibrary": "photos_library", ".aplibrary": "photos_library",
    ".migratedphotolibrary": "photos_library",
    ".app": "app",
    ".vmwarevm": "vm", ".pvm": "vm", ".utm": "vm",
    ".sparsebundle": "bundle", ".fcpbundle": "bundle", ".imovielibrary": "bundle", ".logicx": "bundle",
    ".band": "bundle", ".tvlibrary": "bundle",
}
ATOMIC_NAMES = {"backups.backupdb": "time_machine"}
KIND_LABELS = {
    "photos_library": "Photo library", "lightroom": "Lightroom catalog", "app": "App", "git": "Git repository",
    "vm": "Virtual machine", "bundle": "Mac bundle", "time_machine": "Time Machine backup",
}

RAW_EXTS = {e for e, k in EXT_KIND.items() if k == "raw"}
STILL_EXTS = {"jpg", "jpeg", "jpe", "heic", "heif", "hif"}
SIDECAR_EXTS = {"xmp", "aae", "thm"}
LIVE_VIDEO_EXTS = {"mov", "mp4"}
LIVE_MAX_SECONDS = 4.0
CAMCORDER_EXTS = {"mts", "m2ts", "mod", "tod"}

# Folder names cameras and phones write to (DCF: 100CANON, 101MSDCF, 100APPLE, ...).
_DCF = re.compile(r"^\d{3}[a-z0-9_]{5}$")
CAMERA_DIRS = {"dcim", "camera", "camera roll", "camera uploads", "mp_root", "avchd", "private"}
MUSIC_DIRS = {"itunes music", "itunes media", "my music", "music", "musik", "musique", "mp3", "mp3s"}
NOT_MUSIC_DIRS = {"voice memos", "recordings", "audiobooks", "podcasts", "sounds"}
EDITED = re.compile(r"^(img|dsc|dscn|p|pic)_?e(\d{3,})$", re.I)


def _camera_path(parts: list[str]) -> bool:
    return any(p in CAMERA_DIRS or _DCF.match(p) for p in parts)


def _stem_ext(name: str) -> tuple[str, str]:
    if "." in name[1:]:
        stem, ext = name.rsplit(".", 1)
        return stem, ext.lower()
    return name, ""


# ── atomic items ───────────────────────────────────────────────────────────────
def _atomic_kind(d: dict, child_dirs: set[str], file_names: set[str]) -> str | None:
    name = d["name"].lower()
    for suffix, kind in ATOMIC_SUFFIXES.items():
        if name.endswith(suffix) and len(name) > len(suffix):
            return kind
    if name in ATOMIC_NAMES:
        return ATOMIC_NAMES[name]
    if ".git" in child_dirs:
        return "git"
    if {"objects", "refs"} <= child_dirs and "head" in file_names and name.endswith(".git"):
        return "git"                                          # a bare repository
    if any(f.endswith(".lrcat") for f in file_names):
        return "lightroom"
    if any(f.endswith(".vmx") for f in file_names) and any(f.endswith(".vmdk") for f in file_names):
        return "vm"
    return None


def find_atomic_items(conn: sqlite3.Connection, volume_id: int) -> int:
    dirs = db.fetch_all(conn, "SELECT id, parent_id, name, path, depth FROM dir WHERE volume_id=? ORDER BY depth, id",
                        (volume_id,))
    children: dict[int, list[dict]] = defaultdict(list)
    for d in dirs:
        if d["parent_id"] is not None:
            children[d["parent_id"]].append(d)
    files_in: dict[int, set[str]] = defaultdict(set)
    for dir_id, name in conn.execute("SELECT dir_id, name FROM file WHERE volume_id=?", (volume_id,)):
        files_in[dir_id].add(name.lower())

    # Worked out first, then written in one short transaction: on a big drive the working out
    # takes a while, and the catalog stays free meanwhile.
    inside: dict[int, int] = {}                 # dir id -> the item's root dir id
    roots: list[tuple[dict, str]] = []
    for d in dirs:                              # top-down: the outermost item wins
        if d["parent_id"] in inside:
            inside[d["id"]] = inside[d["parent_id"]]
            continue
        kind = _atomic_kind(d, {c["name"].lower() for c in children[d["id"]]}, files_in[d["id"]])
        if kind and d["parent_id"] is not None:
            inside[d["id"]] = d["id"]
            roots.append((d, kind))
    by_root: dict[int, list[int]] = defaultdict(list)
    for dir_id, root in inside.items():
        by_root[root].append(dir_id)
    with db.tx(conn):
        conn.execute("UPDATE file SET atomic_item_id=NULL WHERE volume_id=? AND atomic_item_id IS NOT NULL", (volume_id,))
        conn.execute("UPDATE dir SET atomic_item_id=NULL WHERE volume_id=? AND atomic_item_id IS NOT NULL", (volume_id,))
        conn.execute("DELETE FROM atomic_item WHERE volume_id=?", (volume_id,))
        for d, kind in roots:
            aid = conn.execute("INSERT INTO atomic_item (volume_id, root_dir_id, kind, name) VALUES (?,?,?,?)",
                               (volume_id, d["id"], kind, d["name"])).lastrowid
            dir_ids = by_root[d["id"]]
            for i in range(0, len(dir_ids), 500):
                chunk = dir_ids[i:i + 500]
                marks = ",".join("?" * len(chunk))
                conn.execute(f"UPDATE dir SET atomic_item_id=? WHERE id IN ({marks})", (aid, *chunk))
                conn.execute(f"UPDATE file SET atomic_item_id=? WHERE dir_id IN ({marks})", (aid, *chunk))
            n, size = conn.execute("SELECT count(*), coalesce(sum(size), 0) FROM file WHERE atomic_item_id=? "
                                   "AND (flags & ?)=0", (aid, NC)).fetchone()
            conn.execute("UPDATE atomic_item SET n_files=?, n_bytes=? WHERE id=?", (n, size, aid))
    return len(roots)


# ── units ──────────────────────────────────────────────────────────────────────
def find_units(conn: sqlite3.Connection, volume_id: int) -> int:
    rows = db.fetch_all(conn,
        "SELECT f.id, f.dir_id, f.name, f.ext, f.content_id, vm.duration_s, vm.live_photo_id FROM file f "
        "LEFT JOIN video_meta vm ON vm.content_id=f.content_id "
        "WHERE f.volume_id=? AND (f.flags & ?)=0 AND f.atomic_item_id IS NULL", (volume_id, NC))
    groups: dict[tuple[int, str], list[tuple[dict, str]]] = defaultdict(list)
    for r in rows:
        stem, ext = _stem_ext(r["name"])
        if ext in SIDECAR_EXTS and "." in stem[1:]:
            stem = _stem_ext(stem)[0]                       # IMG_1234.CR2.xmp belongs to IMG_1234
        m = EDITED.match(stem)
        if m and ext in STILL_EXTS:                         # IMG_E1234 is the edit of IMG_1234
            groups[(r["dir_id"], (m.group(1) + "_" + m.group(2)).lower())].append((r, "edited"))
            groups[(r["dir_id"], (m.group(1) + m.group(2)).lower())].append((r, "edited"))
            continue
        groups[(r["dir_id"], stem.lower())].append((r, ext))
    units: list[tuple[int, str, str, list[tuple[dict, str]]]] = []
    seen: set[int] = set()
    for (dir_id, stem), members in groups.items():
        exts = [e for _, e in members]
        stills = [m for m, e in members if e in STILL_EXTS]
        raws = [m for m, e in members if e in RAW_EXTS]
        sidecars = [m for m, e in members if e in SIDECAR_EXTS]
        edits = [m for m, e in members if e == "edited"]
        videos = [m for m, e in members if e in LIVE_VIDEO_EXTS | CAMCORDER_EXTS]
        live = [v for v in videos if (v["duration_s"] is not None and v["duration_s"] <= LIVE_MAX_SECONDS)
                or v["live_photo_id"]] if stills or raws else []
        roles: list[tuple[dict, str]] = []
        if raws and stills:
            kind = "raw_jpeg"
            roles += [(m, "raw") for m in raws] + [(m, "jpeg") for m in stills]
        elif (stills or raws) and live:
            kind = "live_photo"
            roles += [(m, "primary") for m in stills + raws]
        elif (stills or raws) and (sidecars or edits):
            kind = "sidecar" if sidecars else "edited"
            roles += [(m, "primary") for m in stills + raws]
        elif videos and any(m["name"].lower().endswith(".thm") for m in sidecars):
            kind = "sidecar"
            roles += [(m, "primary") for m in videos]
        else:
            continue
        roles += [(m, "live_video") for m in live]
        roles += [(m, "sidecar") for m in sidecars] + [(m, "edited") for m in edits]
        roles = [(m, role) for m, role in roles if m["id"] not in seen]
        if len(roles) < 2 or len(exts) < 2:
            continue
        seen.update(m["id"] for m, _ in roles)
        units.append((dir_id, kind, stem, roles))
    with db.tx(conn):
        conn.execute("UPDATE file SET unit_id=NULL WHERE volume_id=? AND unit_id IS NOT NULL", (volume_id,))
        conn.execute("DELETE FROM unit_member WHERE unit_id IN (SELECT id FROM unit WHERE volume_id=?)", (volume_id,))
        conn.execute("DELETE FROM unit WHERE volume_id=?", (volume_id,))
        for dir_id, kind, stem, roles in units:
            uid = conn.execute("INSERT INTO unit (volume_id, dir_id, kind, stem) VALUES (?,?,?,?)",
                               (volume_id, dir_id, kind, stem)).lastrowid
            conn.executemany("INSERT OR IGNORE INTO unit_member (unit_id, file_id, role) VALUES (?,?,?)",
                             [(uid, m["id"], role) for m, role in roles])
            conn.executemany("UPDATE file SET unit_id=? WHERE id=?", [(uid, m["id"]) for m, _ in roles])
    return len(units)


# ── categories ─────────────────────────────────────────────────────────────────
def categorise(conn: sqlite3.Connection, volume_id: int) -> dict[str, int]:
    rows = conn.execute(
        "SELECT f.id, f.kind, f.ext, f.unit_id, f.atomic_item_id, d.path, f.category, "
        "im.make, im.model, im.taken_at_source, vm.make, vm.model, vm.live_photo_id, "
        "am.artist, am.album, am.title, am.album_artist "
        "FROM file f JOIN dir d ON d.id=f.dir_id "
        "LEFT JOIN image_meta im ON im.content_id=f.content_id "
        "LEFT JOIN video_meta vm ON vm.content_id=f.content_id "
        "LEFT JOIN audio_meta am ON am.content_id=f.content_id "
        "WHERE f.volume_id=? AND (f.flags & ?)=0", (volume_id, NC)).fetchall()
    unit_kinds = dict(conn.execute("SELECT id, kind FROM unit WHERE volume_id=?", (volume_id,)).fetchall())
    updates: list[tuple[str, int]] = []
    counts: dict[str, int] = defaultdict(int)
    for (fid, kind, ext, unit_id, atomic, path, before, imake, imodel, isrc, vmake, vmodel, live_id,
         artist, album, title, album_artist) in rows:
        parts = [p.lower() for p in (path or "").split("/") if p]
        cat = "files"
        if atomic is None:
            if kind == "raw":
                cat = "photo"
            elif kind == "photo" and (imake or imodel or isrc == "exif" or unit_id or _camera_path(parts)):
                cat = "photo"
            elif kind == "video" and (vmake or vmodel or live_id or ext in CAMCORDER_EXTS or _camera_path(parts)
                                      or unit_kinds.get(unit_id) in ("live_photo", "sidecar")):
                cat = "camera_video"
            elif kind == "audio" and ext not in ("mid", "midi", "amr") and not any(p in NOT_MUSIC_DIRS for p in parts) \
                    and (artist or album or title or album_artist or any(p in MUSIC_DIRS for p in parts)):
                cat = "music"
        counts[cat] += 1
        if cat != before:
            updates.append((cat, fid))
    # Only what changed, a few thousand at a time, so a first run on a big drive doesn't hold
    # the catalog for long.
    for i in range(0, len(updates), CHUNK):
        with db.tx(conn):
            conn.executemany("UPDATE file SET category=? WHERE id=?", updates[i:i + CHUNK])
    return dict(counts)
