"""The copy plan: where every file that's kept goes in the archive.

It's built from what the earlier phases decided, and changes nothing by itself:

* **Which copy.** Identical files are archived once, at the place of the copy the
  rules chose (Phase 4). Files in a folder that duplicates another go into the kept
  folder; libraries, apps and other items kept whole are copied whole.
* **Where.** Songs go where the Music screen shows them (Phase 5). Photos and camera
  videos go under ``Photos/`` by folder and year (:mod:`archivist.plan.photos`).
  Everything else keeps its folders under ``Files/<drive>/``. Damaged files with no
  good copy go to ``_Quarantine/<drive>/`` with their original path.
* **Names** are made safe for NTFS and Windows, and unique ignoring capitals
  (:mod:`archivist.plan.names`).
* **Files already in the archive stay where they are**: a later plan never moves them,
  and new files never take their names.

Nothing is left out silently: duplicates, junk, system files, unreadable files and old
player databases are counted in the plan's summary, and listed in the final report.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass

from archivist import db, settings
from archivist.catalog import NOT_CONTENT, Flags
from archivist.music import layout as music_layout, retag
from archivist.plan import photos as P
from archivist.plan.names import Namer, safe_name, stem_key, units
from archivist.util import now_iso

NC = int(NOT_CONTENT)
RULES = 2                      # raise when the plan's rules change, so older plans count as stale
TOP = {"music": "Music", "photos": "Photos", "files": "Files", "quarantine": "_Quarantine"}
ORDER = {"music": 0, "photos": 1, "files": 2, "quarantine": 3}
RESERVED = ["README.txt", "_Archivist/manifest.csv.gz", "_Quarantine/QUARANTINE.html"]
LONG_PATH = 250
EXAMPLES = 12
CAMERA_DIRS = {"dcim", "camera", "camera roll", "camera uploads", "mp_root", "avchd", "private"}


@dataclass(slots=True)
class Cand:
    file_id: int
    content_id: int | None
    size: int
    mtime: int | None
    section: str
    vol: int
    src_dir: int
    parts: list            # folders under the archive's root (photos: filled in later)
    name: str
    original: str          # the drive and path it comes from, for the list of renamed files
    single: bool = True    # the one place this content goes (not a library's own copy, a cover, ...)
    flagged: bool = False
    renamed: str | None = None
    unit: int | None = None
    dest: str = ""
    pinned: bool = False
    disk: int | None = None    # the archive disk it goes on
    tags: str | None = None    # songs: the tags its copy gets (JSON), with "write missing tags" on


def plan_settings(conn: sqlite3.Connection) -> dict:
    out = {"photo_layout": settings.get(conn, "photo_layout"),
           "keep_player_files": bool(settings.get(conn, "music_keep_player_files"))}
    if settings.get(conn, "music_write_tags"):
        out["write_tags"] = True        # only when on, so plans made before the setting existed stay as they are
    return out


def labels(conn: sqlite3.Connection) -> dict[int, str]:
    """Each source drive's folder name in the archive: its name, made safe and unique."""
    out, used = {}, set()
    for vid, label in conn.execute("SELECT id, label FROM volume WHERE role='source' ORDER BY id"):
        base = safe_name(label or f"Drive {vid}", 80)[0]
        name, k = base, 1
        while name.casefold() in used:
            k += 1
            name = f"{base} ({k})"
        used.add(name.casefold())
        out[vid] = name
    return out


def basis(conn: sqlite3.Connection) -> dict:
    """What a plan depends on. When any of it changes, a plan built earlier is stale."""
    meta = dict(conn.execute("SELECT key, value FROM meta WHERE key IN "
                             "('catalog_rev', 'analyzed_rev', 'resolved_rev', 'decisions_rev')").fetchall())
    lab = json.dumps(labels(conn), sort_keys=True)
    arch = conn.execute("SELECT count(*), coalesce(max(id), 0) FROM archive_file").fetchone()
    return {"rules": RULES, "catalog": str(meta.get("catalog_rev", "0")), "analyzed": meta.get("analyzed_rev"),
            "decisions": meta.get("decisions_rev"), "music": music_layout.state_key(conn),
            "settings": plan_settings(conn), "labels": hashlib.sha1(lab.encode()).hexdigest()[:12],
            "archive": f"{arch[0]}:{arch[1]}", "disks": disks_key(conn)}


def disks_key(conn: sqlite3.Connection) -> str:
    """The archive disks registered, their sizes, and the sizes Settings give: what decides
    which disk each file goes on."""
    disks = [f"{r[0]}:{r[1]}:{r[2] or 0}" for r in conn.execute(
        "SELECT id, coalesce(set_no, 1), coalesce(fs_bytes, size_bytes) FROM volume WHERE role='destination' ORDER BY id")]
    sizes = [settings.get(conn, k) for k in ("dest_margin_percent", "dest_margin_gb", "archive_disk_gb")]
    return ",".join(disks) + "|" + ",".join(map(str, sizes))


def is_stale(stored: dict, current: dict, *, approved: bool = False) -> bool:
    """Was the plan built from something that has changed since?

    What's already in the archive, and the archive disks and their sizes, count only for a
    plan still to be approved (they decide which files stay where they are, and which disk
    each goes on): copying an approved plan, or adding a disk to it, doesn't make it stale.
    """
    if approved:
        stored = {k: v for k, v in stored.items() if k not in ("archive", "disks")}
        current = {k: v for k, v in current.items() if k not in ("archive", "disks")}
    return stored != current


def ready(conn: sqlite3.Connection) -> str | None:
    """Why a plan can't be built yet, or None."""
    meta = dict(conn.execute("SELECT key, value FROM meta WHERE key IN "
                             "('catalog_rev', 'analyzed_rev', 'resolved_rev')").fetchall())
    if not conn.execute("SELECT 1 FROM file f JOIN volume v ON v.id=f.volume_id WHERE v.role='source' "
                        "AND f.content_id IS NOT NULL LIMIT 1").fetchone():
        return "Scan a drive first: there's nothing to copy yet."
    if meta.get("analyzed_rev") is None or str(meta.get("analyzed_rev")) != str(meta.get("catalog_rev", "0")):
        return "Archivist is still looking for duplicates in the latest scans (see Jobs)."
    if str(meta.get("resolved_rev")) != str(meta.get("analyzed_rev")):
        return "Archivist is still deciding what to keep (see Jobs)."
    return None


def destinations(conn: sqlite3.Connection) -> list[dict]:
    """The registered archive disks in order, and where each is mounted if it's connected."""
    return db.fetch_all(conn, "SELECT v.id, v.label, v.fs_type, v.size_bytes, v.set_no, v.free_bytes, v.fs_bytes, "
                              "a.mount_path FROM volume v LEFT JOIN attached_device a ON a.volume_id=v.id "
                              "AND a.match_state='destination' WHERE v.role='destination' "
                              "ORDER BY coalesce(v.set_no, 0), v.id")


def destination(conn: sqlite3.Connection) -> dict | None:
    """The first archive disk, and where it's mounted if it's connected."""
    got = destinations(conn)
    return got[0] if got else None


class Builder:
    def __init__(self, conn: sqlite3.Connection, check=None):
        self.conn = conn
        self.check = check or (lambda: None)
        self.settings = plan_settings(conn)
        self.labels = labels(conn)
        self.cands: list[Cand] = []
        self.skipped: Counter = Counter()
        self.skipped_bytes: Counter = Counter()
        self.photo_groups: list[P.Group] = []
        self._parent: dict[int, int | None] = {}
        self._dvol: dict[int, int] = {}
        self._dpath: dict[int, str] = {}
        self._nd: dict[int, int | None] = {}
        self._place: dict[int, tuple] = {}
        self.on_disk: dict[str, int] = {}   # archive path -> the archive disk that holds it
        self.too_big: list[Cand] = []

    # ── folders ────────────────────────────────────────────────────────────────
    def _load_dirs(self) -> None:
        for i, p, v, path in self.conn.execute(
                "SELECT d.id, d.parent_id, d.volume_id, d.path FROM dir d JOIN volume v ON v.id=d.volume_id "
                "WHERE v.role='source'"):
            self._parent[i], self._dvol[i], self._dpath[i] = p, v, path or ""
        # A folder that duplicates another: its files go into the kept copy.
        self.merged = {}
        for ref, into in self.conn.execute(
                "SELECT m.ref_id, m.merge_into FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
                "WHERE g.kind='folder' AND m.decision='drop' AND m.merge_into IS NOT NULL"):
            self.merged[ref] = into

    def _nearest_merged(self, d: int) -> int | None:
        chain, x, res = [], d, None
        while x is not None:
            if x in self._nd:
                res = self._nd[x]
                break
            if x in self.merged:
                res = x
                break
            chain.append(x)
            x = self._parent.get(x)
        for y in chain:
            self._nd[y] = res
        return res

    def place(self, d: int, depth: int = 0) -> tuple[int, str]:
        """(drive, path) a folder's files are filed under, after folder merges."""
        if d in self._place:
            return self._place[d]
        r = self._nearest_merged(d)
        if r is None or depth > 30 or self.merged[r] not in self._dpath:
            res = (self._dvol[d], self._dpath[d])
        else:
            kv, kp = self.place(self.merged[r], depth + 1)
            rest = self._dpath[d][len(self._dpath[r]):].strip("/")
            res = (kv, f"{kp}/{rest}".strip("/") if rest else kp)
        self._place[d] = res
        return res

    def _parts(self, top: str, vol: int, path: str, name: str) -> tuple[list, str, str | None]:
        reason = None
        out = [top, self.labels.get(vol, f"Drive {vol}")]
        for seg in [s for s in path.split("/") if s]:
            s, why = safe_name(seg)
            out.append(s)
            reason = reason or why
        fname, why = safe_name(name)
        return out, fname, reason or why

    def _original(self, vol: int, d: int, name: str) -> str:
        p = self._dpath.get(d, "")
        return f"{self.labels.get(vol, vol)}: {p + '/' if p else ''}{name}"

    def _tags_to_write(self, bad: dict) -> dict[int, str]:
        """Songs whose copies get the tags the layout took from elsewhere: only healthy files
        whose sound was measured when they were scanned, so each copy's sound can be checked."""
        if not retag.available():
            return {}
        out = {}
        for cid, borrowed, lossless, packets, pcm in self.conn.execute(
                "SELECT m.content_id, m.borrowed, am.lossless, aa.audio_md5, aa.pcm_md5 FROM music_place m "
                "JOIN audio_meta am ON am.content_id=m.content_id JOIN audio_analysis aa ON aa.content_id=m.content_id "
                "WHERE m.borrowed IS NOT NULL"):
            tags = retag.tags_to_write(borrowed)
            if tags and cid not in bad and (pcm if lossless else packets):
                out[cid] = json.dumps(tags, sort_keys=True)
        return out

    # ── what's kept ────────────────────────────────────────────────────────────
    def run(self) -> "Builder":
        conn = self.conn
        self._load_dirs()
        self.check()
        outcome = {c: a for c, a in conn.execute("SELECT content_id, action FROM outcome")}
        keeper: dict[int, dict[int, int]] = defaultdict(dict)
        for c, f, main in conn.execute("SELECT content_id, file_id, main FROM keeper"):
            keeper[c][f] = main
        music = {c: (folder, name, f) for c, folder, name, f in
                 conn.execute("SELECT content_id, folder, name, file_id FROM music_place")}
        extras = db.fetch_all(conn, "SELECT content_id, file_id, role, folder, name FROM music_extra")
        extra_cids = {e["content_id"] for e in extras if e["role"] in ("cover", "cue") and e["folder"]
                      and outcome.get(e["content_id"]) != "quarantine"}
        # Old players' databases and artwork caches are left out (a setting keeps them), unless the same
        # bytes are also somewhere else: then they're archived like any other file.
        self.player_only: set[int] = set()
        if not self.settings["keep_player_files"]:
            self.player_only = {r[0] for r in conn.execute(
                "SELECT f.content_id FROM file f JOIN volume v ON v.id=f.volume_id WHERE v.role='source' "
                "AND (f.flags & ?)=0 AND f.content_id IN (SELECT content_id FROM music_extra WHERE role IN "
                "('player_db', 'player_art')) GROUP BY f.content_id HAVING count(*) = sum(EXISTS (SELECT 1 FROM "
                "music_extra e WHERE e.content_id=f.content_id AND e.file_id=f.id AND e.role IN "
                "('player_db', 'player_art')))", (NC,))}
        oldest = dict(conn.execute("SELECT content_id, min(mtime_ns) FROM file WHERE content_id IS NOT NULL "
                                   "AND (flags & ?)=0 AND mtime_ns > 0 GROUP BY content_id", (NC,)).fetchall())
        bad = dict(conn.execute("SELECT id, health FROM content WHERE health IN ('corrupt', 'suspect')").fetchall())
        self.check()

        # Songs, as filed by the music layout.
        info = {}
        if music:
            for row in conn.execute(
                    "SELECT f.id, f.volume_id, f.dir_id, f.name, f.size, f.mtime_ns FROM file f "
                    "JOIN music_place m ON m.file_id=f.id"):
                info[row[0]] = row
        tagging = self._tags_to_write(bad) if self.settings.get("write_tags") else {}
        for cid, (folder, name, fid) in music.items():
            r = info.get(fid)
            if not r:
                continue
            self.cands.append(Cand(fid, cid, r[4], oldest.get(cid, r[5]), "music", r[1], r[2],
                                   ["Music", *[safe_name(s)[0] for s in folder.split("/") if s]], safe_name(name)[0],
                                   self._original(r[1], r[2], r[3]), flagged=outcome.get(cid) == "keep_flagged",
                                   tags=tagging.get(cid) if retag.can_tag(name.rpartition(".")[2], r[4]) else None))
        # Cover pictures and cue sheets go with their album.
        for e in extras:
            if e["content_id"] not in extra_cids or not e["folder"]:
                continue
            r = conn.execute("SELECT volume_id, dir_id, name, size, mtime_ns FROM file WHERE id=?",
                             (e["file_id"],)).fetchone()
            if not r:
                continue
            self.cands.append(Cand(e["file_id"], e["content_id"], r[3], oldest.get(e["content_id"], r[4]), "music",
                                   r[0], r[1], ["Music", *[safe_name(s)[0] for s in e["folder"].split("/") if s]],
                                   safe_name(e["name"] or r[2])[0], self._original(r[0], r[1], r[2]), single=False))
        self.check()

        # Libraries, apps and other items kept whole: every file, as it is.
        kept_items = {r[0] for r in conn.execute(
            "SELECT a.id FROM atomic_item a JOIN volume v ON v.id=a.volume_id WHERE v.role='source' AND NOT EXISTS "
            "(SELECT 1 FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id WHERE g.kind='atomic' "
            "AND m.ref_type='atomic' AND m.ref_id=a.id AND m.decision='drop')")}
        for fid, vol, did, name, size, mtime, cid, item in conn.execute(
                "SELECT f.id, f.volume_id, f.dir_id, f.name, f.size, f.mtime_ns, f.content_id, f.atomic_item_id "
                "FROM file f JOIN volume v ON v.id=f.volume_id WHERE v.role='source' AND f.atomic_item_id IS NOT NULL "
                "AND (f.flags & ?)=0 AND (f.content_id IS NOT NULL OR f.hash_state IN ('partial', 'pending_reconnect')) "
                "ORDER BY f.volume_id, f.dir_id, f.id", (NC,)):
            if item not in kept_items:
                self.skipped["identical_item"] += 1
                self.skipped_bytes["identical_item"] += size
                continue
            pv, pp = self.place(did)
            parts, fname, why = self._parts("Files", pv, pp, name)
            self.cands.append(Cand(fid, cid, size, oldest.get(cid, mtime) if cid else mtime, "files", vol, did,
                                   parts, fname, self._original(vol, did, name), single=False,
                                   flagged=cid in bad if cid else False, renamed=why))
        self.check()

        # Everything else, loose: one copy of each content.
        photo_entries: list[P.Entry] = []
        dates = self._photo_dates()
        # A photo's companions (its .xmp, a live photo's clip, the camera's .THM) go with it.
        photo_units = {r[0] for r in conn.execute(
            "SELECT DISTINCT f.unit_id FROM file f JOIN volume v ON v.id=f.volume_id WHERE v.role='source' "
            "AND f.unit_id IS NOT NULL AND f.category IN ('photo', 'camera_video')")}
        def put(row, single):
            self._put_loose(row, single, outcome, oldest, photo_units, dates, photo_entries)

        n = 0
        left: dict[int, list[tuple]] = defaultdict(list)     # left out as a copy of a better one: kept aside
        for row in conn.execute(
                "SELECT f.id, f.volume_id, f.dir_id, f.name, f.size, f.mtime_ns, f.content_id, f.category, f.unit_id "
                "FROM file f JOIN volume v ON v.id=f.volume_id WHERE v.role='source' AND f.atomic_item_id IS NULL "
                "AND (f.flags & ?)=0 AND (f.content_id IS NOT NULL OR f.hash_state IN ('partial', 'pending_reconnect')) "
                "ORDER BY f.volume_id, f.dir_id, f.id", (NC,)):
            fid, vol, did, name, size, mtime, cid, cat, unit = row
            n += 1
            if n % 20000 == 0:
                self.check()
            single = True
            if cid is not None:
                if cid in music or cid in extra_cids:
                    continue
                if cid in self.player_only:
                    self.skipped["player"] += 1
                    self.skipped_bytes["player"] += size
                    continue
                if cid in keeper:
                    if fid not in keeper[cid]:
                        continue                     # another copy of something archived once
                    single = keeper[cid][fid] == 1
                elif size == 0:
                    single = False                   # empty files: each keeps its place
                action = outcome.get(cid)
                if action == "drop":
                    left[cid].append((row, single))
                    continue
                if action == "quarantine":
                    parts, fname, why = self._parts("_Quarantine", vol, self._dpath.get(did, ""), name)
                    self.cands.append(Cand(fid, cid, size, oldest.get(cid, mtime), "quarantine", vol, did, parts,
                                           fname, self._original(vol, did, name), single=single, renamed=why))
                    continue
            put(row, single)
        # A copy left out for a better one is archived after all if that better one isn't in the plan
        # (a safety net: the decisions shouldn't allow it). The copies nearest the better end go first.
        self.rescued: list[str] = []
        if left:
            better = dict(conn.execute("SELECT content_id, better_id FROM outcome WHERE action='drop'").fetchall())
            placed = {c.content_id for c in self.cands if c.content_id is not None}
            while True:
                chains = {cid: _chain(cid, better) for cid in left}
                lost = {cid for cid, ch in chains.items() if not placed.intersection(ch)}
                if not lost:
                    break
                first = [cid for cid in lost if not lost.intersection(chains[cid])] or sorted(lost)[:1]
                for cid in first:
                    rows = left.pop(cid)
                    for row, single in rows:
                        put(row, single)
                    placed.add(cid)
                    r = rows[0][0]
                    self.rescued.append(self._original(r[1], r[2], r[3]))
            for rows in left.values():
                for (row, single) in rows:
                    if single:
                        self.skipped["duplicate"] += 1
                        self.skipped_bytes["duplicate"] += row[4]
        self.check()
        _unit_dates(photo_entries, self._still_dated)
        self._count_left_out()
        self._name(photo_entries)
        self._disks()
        return self

    def _put_loose(self, row: tuple, single: bool, outcome: dict, oldest: dict, photo_units: set,
                   dates: dict, photo_entries: list) -> None:
        """A loose file that's archived: into Photos (sorted by date, unless you chose otherwise) or Files."""
        fid, vol, did, name, size, mtime, cid, cat, unit = row
        flagged = cid is not None and outcome.get(cid) == "keep_flagged"
        when = oldest.get(cid, mtime) if cid else mtime
        pv, pp = self.place(did)
        is_photo = cat in ("photo", "camera_video") or (unit is not None and unit in photo_units)
        if is_photo and self.settings["photo_layout"] != "origin":
            c = Cand(fid, cid, size, when, "photos", vol, did, [], safe_name(name)[0],
                     self._original(vol, did, name), single=single, flagged=flagged, unit=unit)
            c.renamed = safe_name(name)[1]
            key = len(self.cands)
            self.cands.append(c)
            low = [s.casefold() for s in pp.split("/") if s]
            photo_entries.append(P.Entry(
                key, pv, self.labels.get(pv, str(pv)), [s for s in pp.split("/") if s],
                dates.get(cid) or P.file_date(name), P.mtime_date(when),
                camera=any(s in CAMERA_DIRS or P._DCF.match(s) for s in low), unit=unit, cid=cid))
            return
        section = "photos" if is_photo else "files"
        parts, fname, why = self._parts(TOP[section], pv, pp, name)
        self.cands.append(Cand(fid, cid, size, when, section, vol, did, parts, fname,
                               self._original(vol, did, name), single=single, flagged=flagged, renamed=why))

    # ── which archive disk ─────────────────────────────────────────────────────
    def _disks(self) -> None:
        """Files already archived stay on their disk; the rest fill the disks in order (pack.py)."""
        from archivist.archive import pack
        n = len(self.cands)
        room = pack.spaces(self.conn, n)
        new_room = pack.usable(self.conn, pack.new_disk_bytes(self.conn), n)
        todo = []
        for i, c in enumerate(self.cands):
            if c.pinned:
                c.disk = self.on_disk.get(c.dest, 1)
            else:
                todo.append((i, c.dest, c.size))
        placed, too_big = pack.pack(todo, room, new_room)
        for i, no in placed.items():
            self.cands[i].disk = no
        self.too_big = [self.cands[i] for i in too_big]
        self.check()

    def _photo_dates(self) -> dict[int, tuple]:
        out = {}
        self._still_dated: set[int] = set()
        for cid, taken in self.conn.execute(
                "SELECT im.content_id, im.taken_at FROM image_meta im WHERE im.taken_at IS NOT NULL"):
            d = P.stamp_date(taken)
            if d:
                out[cid] = d
                self._still_dated.add(cid)
        for cid, made in self.conn.execute(
                "SELECT vm.content_id, vm.creation_time FROM video_meta vm WHERE vm.creation_time IS NOT NULL"):
            d = P.stamp_date(made)
            if d and cid not in out:
                out[cid] = d
        return out

    def _count_left_out(self) -> None:
        conn = self.conn
        for flag, key in ((Flags.JUNK, "junk"), (Flags.SYSTEM, "system"), (Flags.TRASH, "trash"),
                          (Flags.SYMLINK, "shortcut"), (Flags.PLACEHOLDER, "placeholder"),
                          (Flags.EFS | Flags.DECMPFS, "unreadable_format"), (Flags.SPECIAL, "special")):
            n, b = conn.execute("SELECT count(*), coalesce(sum(f.size), 0) FROM file f JOIN volume v ON "
                                "v.id=f.volume_id WHERE v.role='source' AND (f.flags & ?)<>0", (int(flag),)).fetchone()
            if n:
                self.skipped[key] += n
                self.skipped_bytes[key] += b
        for state, key in (("error", "unreadable"), ("none", "not_hashed")):
            n, b = conn.execute("SELECT count(*), coalesce(sum(f.size), 0) FROM file f JOIN volume v ON "
                                "v.id=f.volume_id WHERE v.role='source' AND (f.flags & ?)=0 AND f.hash_state=? "
                                "AND f.content_id IS NULL", (NC, state)).fetchone()
            if n:
                self.skipped[key] += n
                self.skipped_bytes[key] += b

    # ── names ──────────────────────────────────────────────────────────────────
    def _name(self, photo_entries: list[P.Entry]) -> None:
        ledger: dict[int, list[str]] = defaultdict(list)
        by_file: dict[int, str] = {}        # files copied before they were fully hashed: by the file they came from
        every: list[str] = []
        # The archive's paths are one tree across all its disks: each path is on one disk.
        for cid, path, src, kind, no in self.conn.execute(
                "SELECT a.content_id, a.dest_path, a.source_file_id, a.kind, coalesce(v.set_no, 1) FROM archive_file a "
                "JOIN volume v ON v.id=a.volume_id WHERE v.role='destination' AND a.state='ok' "
                "ORDER BY coalesce(v.set_no, 1), a.id"):
            if path in self.on_disk:
                continue
            self.on_disk[path] = no
            every.append(path)
            if cid is not None:
                ledger[cid].append(path)
            elif kind == "copy" and src is not None and not path.startswith("_Quarantine/"):
                by_file.setdefault(src, path)
        claimed: set[str] = set()

        def pin(c: Cand, path: str) -> None:
            c.dest, c.pinned = path, True
            claimed.add(path)

        def free(cid) -> list[str]:
            return [p for p in ledger.get(cid, ()) if p not in claimed]

        # Copies that must sit at a particular place keep it if it's there already...
        for c in self.cands:
            if not c.single and c.content_id in ledger and c.section != "photos":
                want = "/".join(c.parts + [c.name]).casefold()
                hit = next((p for p in free(c.content_id) if p.casefold() == want), None)
                if hit:
                    pin(c, hit)
        # ...and anything archived once already stays where it is.
        for c in self.cands:
            if c.content_id is None and c.file_id in by_file and by_file[c.file_id] not in claimed:
                pin(c, by_file[c.file_id])
        for c in self.cands:
            if c.single and not c.pinned and c.content_id is not None:
                same = [p for p in free(c.content_id) if p.split("/", 1)[0] == TOP[c.section]]
                got = same or free(c.content_id)
                if got:
                    pin(c, got[0])
        # Photos: by folder, joining the folders already in the archive.
        layout = self.settings["photo_layout"]
        if photo_entries:
            if layout == "date":
                folders = P.by_date(photo_entries)
            else:
                pinned_dirs = {e.key: self.cands[e.key].dest.split("/")[:-1]
                               for e in photo_entries if self.cands[e.key].pinned}
                taken = {"/".join(p.split("/")[:3]).casefold() for p in every if p.startswith("Photos/")}
                folders, self.photo_groups = P.by_folder(photo_entries, self._group_pins(photo_entries, pinned_dirs),
                                                         taken)
            for e in photo_entries:
                self.cands[e.key].parts = folders[e.key]
        self.check()

        namer = Namer()
        for path in RESERVED:
            namer.register(path)
        for path in every:
            namer.register(path)
        rest = [c for c in self.cands if not c.pinned]
        rest.sort(key=lambda c: (ORDER[c.section], [p.casefold() for p in c.parts], c.src_dir, c.name.casefold(),
                                 c.file_id))
        i = 0
        while i < len(rest):
            # A photo and its companions (same folder, same name before the dot) share a number.
            c0 = rest[i]
            key = ([p.casefold() for p in c0.parts], c0.src_dir, stem_key(c0.name))
            j = i + 1
            while j < len(rest) and ([p.casefold() for p in rest[j].parts], rest[j].src_dir,
                                     stem_key(rest[j].name)) == key:
                j += 1
            group = rest[i:j]
            parts, node = namer.folder(c0.parts)
            names = namer.claim(node, [c.name for c in group])
            for c, nm in zip(group, names):
                if nm != c.name:
                    c.renamed = "clash"
                c.dest = "/".join(parts + [nm])
            i = j
            if i % 20000 < len(group):
                self.check()

    def _group_pins(self, entries: list[P.Entry], pinned_dirs: dict[int, list[str]]) -> dict[int, list[str]]:
        """For entries already in the archive, the folder their photo group was given there."""
        if not pinned_dirs:
            return {}
        roots = P._choose_roots(entries)
        out = {}
        for e in entries:
            d = pinned_dirs.get(e.key)
            if not d:
                continue
            _, root, named = roots[e.key]
            below = [P._seg(p) for p in e.parts[len(root):]] if named else []
            if not below:
                out[e.key] = d
            elif len(d) > len(below) and [x.casefold() for x in d[-len(below):]] == [x.casefold() for x in below]:
                out[e.key] = d[:-len(below)]
        return out


def _unit_dates(entries: list[P.Entry], still_dated: set[int]) -> None:
    """A photo and its companions (raw, edit, live clip, sidecar) share one date: the still
    picture's camera time when there is one (a clip's own time is often the time it was
    re-encoded, or in UTC), else the earliest."""
    best: dict[int, tuple[bool, tuple]] = {}
    for e in entries:
        if e.unit is None or not e.date:
            continue
        rank = (e.cid not in still_dated, e.date)
        if e.unit not in best or rank < best[e.unit]:
            best[e.unit] = rank
    for e in entries:
        if e.unit in best:
            e.date = best[e.unit][1]


# ── saving ─────────────────────────────────────────────────────────────────────
def build_plan(conn: sqlite3.Connection, check=None) -> int:
    """Work out the plan and save it, replacing any earlier one that wasn't approved."""
    why = ready(conn)
    if why:
        raise RuntimeError(why)
    base = basis(conn)                 # before reading: a scan finishing meanwhile makes this plan stale
    music_layout.ensure(conn)          # the Music folder as it is now (it's worked out again on demand)
    b = Builder(conn, check).run()
    dest = destination(conn)
    summary = summarise(b)
    from archivist.plan.preflight import checks
    pre = checks(conn, b, summary)
    lost = unaccounted(conn, b)
    if lost:
        # Never expected: it would be a bug. The plan can't be approved, and says so.
        pre.insert(0, {"key": "unaccounted", "level": "error", "title": f"{len(lost):,} files missing from the plan",
                       "text": "Archivist's own check found files that are neither in the plan nor left out for a "
                               "reason. This is a bug, not something you did: the plan can't be approved. Please "
                               "report it, with these examples.",
                       "count": len(lost), "examples": lost[:EXAMPLES]})
        summary["unaccounted"] = len(lost)
    if b.rescued:
        pre.append({"key": "rescued", "level": "info", "title": f"{len(b.rescued):,} left-out copies archived after all",
                    "text": "These were decided to be copies of a better version, but that version isn't in the "
                            "plan (an old media player's file you chose not to keep, for example). So they're "
                            "archived, to lose nothing.",
                    "count": len(b.rescued), "examples": b.rescued[:EXAMPLES]})
    approved = conn.execute("SELECT id FROM plan WHERE state='approved' ORDER BY id DESC LIMIT 1").fetchone()
    with db.tx(conn):
        old = [r[0] for r in conn.execute("SELECT id FROM plan WHERE state='ready'")]
        for pid in old:
            drop_plan(conn, pid)
        pid = conn.execute(
            "INSERT INTO plan (created_at, state, basis, settings, dest_volume_id, summary, preflight, compared_with) "
            "VALUES (?, 'ready', ?, ?, ?, ?, ?, ?)",
            (now_iso(), json.dumps(base, sort_keys=True), json.dumps(b.settings), dest["id"] if dest else None,
             json.dumps(summary), json.dumps(pre), approved[0] if approved else None)).lastrowid
        rows = ((pid, c.dest, c.dest.rpartition("/")[0], c.content_id, c.file_id, c.size, c.mtime, c.section,
                 int(c.flagged), c.renamed, int(c.pinned), c.disk, None if c.pinned else c.tags) for c in b.cands)
        conn.executemany("INSERT INTO plan_item (plan_id, dest_path, dest_dir, content_id, file_id, size, mtime_ns, "
                         "section, flagged, renamed, pinned, disk_no, tags) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        conn.executemany("INSERT INTO plan_folder (plan_id, path, parent, files, bytes, new_files, new_bytes) "
                         "VALUES (?,?,?,?,?,?,?)", [(pid, *row) for row in folder_sums(b.cands)])
        if approved:
            from archivist.plan.diff import change_counts
            summary["changes"] = change_counts(conn, pid, approved[0])
            conn.execute("UPDATE plan SET summary=? WHERE id=?", (json.dumps(summary), pid))
    return pid


def _chain(cid: int, better: dict[int, int]) -> list[int]:
    """The copies a left-out content was left out for: its better one, that one's better one, and so on."""
    out, x = [], better.get(cid)
    while x is not None and x not in out and len(out) < 50:
        out.append(x)
        x = better.get(x)
    return out


def unaccounted(conn: sqlite3.Connection, b: Builder) -> list[str]:
    """The no-loss check: every content found on a source drive is in the plan (maybe
    flagged or quarantined), or left out only because a better copy of it is in the plan,
    or is an old player's file. Returns where each one that isn't was found."""
    placed = {c.content_id for c in b.cands if c.content_id is not None}
    placed_files = {c.file_id for c in b.cands}
    better = dict(conn.execute("SELECT content_id, better_id FROM outcome WHERE action='drop'").fetchall())
    out = []
    for cid, fid, vol, did, name in conn.execute(
            "SELECT f.content_id, min(f.id), f.volume_id, f.dir_id, f.name FROM file f JOIN volume v ON "
            "v.id=f.volume_id WHERE v.role='source' AND (f.flags & ?)=0 AND f.content_id IS NOT NULL "
            "GROUP BY f.content_id", (NC,)):
        if cid in placed or cid in b.player_only:
            continue
        if not placed.intersection(_chain(cid, better)):
            out.append(b._original(vol, did, name))
    for fid, vol, did, name in conn.execute(
            "SELECT f.id, f.volume_id, f.dir_id, f.name FROM file f JOIN volume v ON v.id=f.volume_id "
            "WHERE v.role='source' AND (f.flags & ?)=0 AND f.content_id IS NULL "
            "AND f.hash_state IN ('partial', 'pending_reconnect')", (NC,)):
        if fid not in placed_files:
            out.append(b._original(vol, did, name))
    return out


def folder_sums(cands) -> list[tuple]:
    """(path, parent, files, bytes, new files, new bytes) for every folder, subfolders included."""
    sums: dict[str, list[int]] = {}
    for c in cands:
        d = c.dest.rpartition("/")[0]
        new = 0 if c.pinned else 1
        while True:
            s = sums.get(d)
            if s is None:
                s = sums[d] = [0, 0, 0, 0]
            s[0] += 1
            s[1] += c.size
            s[2] += new
            s[3] += c.size * new
            if not d:
                break
            d = d.rpartition("/")[0]
    return [(path, None if path == "" else path.rpartition("/")[0], *s) for path, s in sums.items()]


def drop_plan(conn: sqlite3.Connection, pid: int) -> None:
    conn.execute("DELETE FROM plan_item WHERE plan_id=?", (pid,))
    conn.execute("DELETE FROM plan_folder WHERE plan_id=?", (pid,))
    conn.execute("DELETE FROM plan WHERE id=?", (pid,))


def summarise(b: Builder) -> dict:
    sections = {s: {"files": 0, "bytes": 0, "new_files": 0, "new_bytes": 0} for s in TOP}
    renamed = Counter()
    examples = defaultdict(list)
    long_paths, long_examples = 0, []
    for c in b.cands:
        s = sections[c.section]
        s["files"] += 1
        s["bytes"] += c.size
        if not c.pinned:
            s["new_files"] += 1
            s["new_bytes"] += c.size
        if c.renamed and not c.pinned:
            renamed[c.renamed] += 1
            if len(examples[c.renamed]) < EXAMPLES:
                examples[c.renamed].append({"from": c.original, "to": c.dest})
        if units(c.dest) > LONG_PATH:
            long_paths += 1
            if len(long_examples) < EXAMPLES:
                long_examples.append(c.dest)
    groups = b.photo_groups
    from archivist.archive.pack import describe
    return {
        "disks": describe((c.disk, c.dest, c.size, c.pinned) for c in b.cands),
        "too_big": len(b.too_big),
        "too_big_examples": [f"{c.original} ({c.size:,} bytes)" for c in
                             sorted(b.too_big, key=lambda c: -c.size)[:EXAMPLES]],
        "too_big_bytes": max((c.size for c in b.too_big), default=0),
        "sections": sections,
        "files": sum(s["files"] for s in sections.values()),
        "bytes": sum(s["bytes"] for s in sections.values()),
        "new_files": sum(s["new_files"] for s in sections.values()),
        "new_bytes": sum(s["new_bytes"] for s in sections.values()),
        "flagged": sum(1 for c in b.cands if c.flagged),
        "quarantine": sections["quarantine"]["files"],
        "left_out": dict(b.skipped), "left_out_bytes": dict(b.skipped_bytes),
        "renamed": dict(renamed), "renamed_examples": dict(examples),
        "long_paths": long_paths, "long_examples": long_examples,
        "photo_folders": len(groups),
        "photo_estimated": sum(1 for g in groups if g.estimated and not g.pinned),
        "photo_undated": sum(1 for g in groups if g.folder[1] == P.UNDATED),
        "photo_layout": b.settings["photo_layout"],
        "tagged_songs": sum(1 for c in b.cands if c.tags and not c.pinned),
    }
