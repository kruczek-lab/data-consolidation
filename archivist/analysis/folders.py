"""Duplicate folders.

Every folder gets three summaries over the files that count (no junk, system or trash
files), computed bottom-up in one pass per drive:

* ``tree_hash``: names and contents of the whole subtree. Equal means an exact copy.
* ``content_hash``: contents only, ignoring names and layout. Equal means the same
  files, renamed or rearranged.
* a MinHash signature: similar signatures mean many files in common, for finding
  near-identical folders without comparing every pair.

A folder whose subtree isn't fully fingerprinted yet has no tree or content hash, but
can still be matched as near-identical. Only the largest matching folder is reported:
once two folders match, their parents are tried, and so on up.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from functools import lru_cache

import numpy as np
from blake3 import blake3

from archivist import db, settings
from archivist.catalog import NOT_CONTENT
from archivist.util import human_bytes, now_iso

NC = int(NOT_CONTENT)
PERMS = 64
BANDS = 32                      # 32 bands of 2 values: folders sharing half their files are likely candidates
MAX_BUCKET = 100
_rng = np.random.default_rng(20261210)
_A = (_rng.integers(1, 2 ** 63, PERMS, dtype=np.uint64) << np.uint64(1)) | np.uint64(1)
_B = _rng.integers(0, 2 ** 63, PERMS, dtype=np.uint64)
_MASK128 = (1 << 128) - 1
EMPTY_MIN = np.full(PERMS, np.iinfo(np.uint32).max, dtype=np.uint32)

NEAR_JACCARD = 0.7              # bytes in common / bytes in either
CONTAINED = 0.95                # ... or nearly all of the smaller one is in the larger,
CONTAINED_JACCARD = 0.5         #     and they're of comparable size
DEBUG = False
COUNT_JACCARD = 0.5             # and, either way, at least half the files in common: one big
                                # file shared by two folders doesn't make them copies


@dataclass
class Dir:
    id: int
    volume_id: int
    parent_id: int | None
    name: str
    path: str
    depth: int
    atomic: bool
    children: list[int] = field(default_factory=list)
    files: list[tuple[str, bytes | None, int, bool]] = field(default_factory=list)   # (name, key, size, exact)
    tree: bytes | None = None
    content: bytes | None = None
    sum_files: int = 0
    sum_bytes: int = 0
    minhash: np.ndarray | None = None


def _key(blake: bytes | None, partial: bytes | None) -> tuple[bytes | None, bool]:
    """A file's identity: its full fingerprint, or failing that its partial one."""
    if blake:
        return bytes(blake), True
    if partial:
        return b"p" + bytes(partial), False
    return None, False


def _minhashes(keys: list[bytes]) -> np.ndarray:
    if not keys:
        return np.empty((0, PERMS), dtype=np.uint32)
    x = np.frombuffer(b"".join(blake3(k).digest(8) for k in keys), dtype=np.uint64)
    out = np.empty((len(keys), PERMS), dtype=np.uint32)
    for i in range(0, len(x), 50_000):
        chunk = x[i:i + 50_000, None]
        out[i:i + len(chunk)] = ((chunk * _A[None, :] + _B[None, :]) >> np.uint64(32)).astype(np.uint32)
    return out


class Catalog:
    """Every source drive's folders and the files that count, in memory."""

    def __init__(self, conn: sqlite3.Connection):
        self.dirs: dict[int, Dir] = {}
        for r in conn.execute("SELECT d.id, d.volume_id, d.parent_id, d.name, d.path, d.depth, d.atomic_item_id "
                              "FROM dir d JOIN volume v ON v.id=d.volume_id WHERE v.role='source'"):
            self.dirs[r[0]] = Dir(r[0], r[1], r[2], r[3], r[4], r[5], r[6] is not None)
        for d in self.dirs.values():
            if d.parent_id in self.dirs:
                self.dirs[d.parent_id].children.append(d.id)
        self.exact: dict[int, bool] = {}
        for dir_id, name, size, blake, partial in conn.execute(
                "SELECT f.dir_id, f.name, f.size, c.blake3, f.partial_hash FROM file f "
                "LEFT JOIN content c ON c.id=f.content_id JOIN volume v ON v.id=f.volume_id "
                "WHERE v.role='source' AND (f.flags & ?)=0", (NC,)):
            d = self.dirs.get(dir_id)
            if d is not None:
                key, exact = _key(blake, partial)
                d.files.append((name, key, size or 0, exact))
        self.volumes = {r[0]: r[1] for r in conn.execute("SELECT id, label FROM volume")}

    # ── summaries ──────────────────────────────────────────────────────────────
    def summarise(self, progress=None) -> None:
        order = sorted(self.dirs.values(), key=lambda d: -d.depth)
        keys = [k for d in order for _, k, _, _ in d.files if k is not None]
        mh = _minhashes(keys)
        pos = 0
        for n, d in enumerate(order):
            entries: list[bytes] = []
            complete = True
            total = 0
            dmin = EMPTY_MIN.copy()
            count = len(d.files)
            size = 0
            for name, key, fsize, exact in d.files:
                size += fsize
                if not exact:                   # not fully fingerprinted yet: no exact summary
                    complete = False
                if key is None:
                    continue
                dmin = np.minimum(dmin, mh[pos])
                pos += 1
                if complete:
                    entries.append(b"F" + name.encode("utf-8", "surrogateescape") + b"\0" + key)
                    total = (total + int.from_bytes(key[:16], "big")) & _MASK128
            for cid in d.children:
                c = self.dirs[cid]
                count += c.sum_files
                size += c.sum_bytes
                if c.minhash is not None:
                    dmin = np.minimum(dmin, c.minhash)
                if c.tree is None:
                    complete = False
                elif complete:
                    entries.append(b"D" + c.name.encode("utf-8", "surrogateescape") + b"\0" + c.tree)
                    total = (total + int.from_bytes(c.content[:16], "big")) & _MASK128
            d.sum_files, d.sum_bytes, d.minhash = count, size, dmin
            if complete:
                h = blake3()
                for e in sorted(entries):
                    h.update(len(e).to_bytes(4, "big") + e)
                d.tree = h.digest()
                d.content = total.to_bytes(16, "big") + count.to_bytes(8, "big")
            if progress and n % 2000 == 0:
                progress(n, len(order))

    def save(self, conn: sqlite3.Connection, min_files: int) -> None:
        conn.executemany(
            "UPDATE dir SET tree_hash=?, content_hash=?, minhash=?, sum_files=?, sum_bytes=? WHERE id=?",
            [(d.tree, d.content, d.minhash.tobytes() if d.sum_files >= min_files and d.minhash is not None else None,
              d.sum_files, d.sum_bytes, d.id) for d in self.dirs.values()])

    # ── helpers ────────────────────────────────────────────────────────────────
    def related(self, a: Dir, b: Dir) -> bool:
        """Is one inside the other (or the same folder)?"""
        if a.volume_id != b.volume_id:
            return False
        if a.id == b.id:
            return True
        pa, pb = a.path + "/", b.path + "/"
        return a.path == "" or b.path == "" or pb.startswith(pa) or pa.startswith(pb)

    @lru_cache(maxsize=4096)
    def subtree(self, dir_id: int) -> dict[bytes, int]:
        out: dict[bytes, int] = {}
        stack = [dir_id]
        while stack:
            d = self.dirs[stack.pop()]
            for _, key, size, _ in d.files:
                if key is not None:
                    out[key] = size
            stack.extend(d.children)
        return out

    def common(self, a: Dir, b: Dir) -> int:
        ka, kb = self.subtree(a.id), self.subtree(b.id)
        if len(ka) > len(kb):
            ka, kb = kb, ka
        return sum(size for k, size in ka.items() if k in kb)

    def settle(self, a: Dir, b: Dir) -> tuple[Dir, Dir]:
        """Move down into a subfolder while it holds nearly everything the two have in common.

        A whole drive "matches" a folder on another drive when that folder makes up most
        of the drive; the match really is between the folder and its counterpart inside.
        """
        while True:
            total = self.common(a, b)
            if not total:
                return a, b
            moved = False
            for side in (0, 1):
                x, y = (a, b) if side == 0 else (b, a)
                for cid in x.children:
                    c = self.dirs[cid]
                    if not c.atomic and self.common(c, y) >= 0.95 * total:
                        a, b = (c, b) if side == 0 else (a, c)
                        moved = True
                        break
                if moved:
                    break
            if not moved:
                return a, b

    def display_name(self, d: Dir) -> str:
        """A folder's name; for a folder that only wraps one other folder, the inner one's."""
        while len(d.children) == 1 and not d.files:
            d = self.dirs[d.children[0]]
        return d.name if d.path else self.volumes.get(d.volume_id, "the whole drive")

    def compare(self, a: Dir, b: Dir) -> tuple[float, float, float]:
        """(bytes in common / bytes in either, share of the smaller one found in the other,
        files in common / files in either)."""
        ka, kb = self.subtree(a.id), self.subtree(b.id)
        if len(ka) > len(kb):
            ka, kb = kb, ka
        shared = [k for k in ka if k in kb]
        common = sum(ka[k] for k in shared)
        n_union = len(ka) + len(kb) - len(shared)
        by_count = len(shared) / n_union if n_union else 0.0
        size_a, size_b = sum(ka.values()), sum(kb.values())
        union = size_a + size_b - common
        if union == 0:
            return by_count, (len(shared) / len(ka) if ka else 0.0), by_count
        return common / union, (common / min(size_a, size_b) if min(size_a, size_b) else 0.0), by_count


def _pair_kind(cat: Catalog, a: Dir, b: Dir, memo: dict, min_files: int = 1, min_bytes: int = 0) -> str | None:
    key = (min(a.id, b.id), max(a.id, b.id))
    if key in memo:
        return memo[key]
    kind = None
    if a.atomic or b.atomic or cat.related(a, b):
        kind = None
    elif min(a.sum_files, b.sum_files) < min_files or min(a.sum_bytes, b.sum_bytes) < min_bytes:
        kind = None
    elif a.tree is not None and a.tree == b.tree:
        kind = "identical"                      # the same structure: always at matching levels
    else:
        if a.content is not None and a.content == b.content:
            kind = "renamed"
        elif a.sum_files and b.sum_files:
            jac, contained, by_count = cat.compare(a, b)
            if by_count >= COUNT_JACCARD and (jac >= NEAR_JACCARD or (contained >= CONTAINED and jac >= CONTAINED_JACCARD)):
                kind = "near"
        # Only at matching levels: if one subfolder holds nearly everything they share, the
        # match is really with that subfolder (and is found there).
        if kind and cat.settle(a, b) != (a, b):
            kind = None
    memo[key] = kind
    return kind


def find_groups(conn: sqlite3.Connection, cat: Catalog, check=None) -> int:
    min_files = int(settings.get(conn, "dup_folder_min_files") or 3)
    min_bytes = int(settings.get(conn, "dup_folder_min_bytes") or 0)
    eligible = [d for d in cat.dirs.values()
                if not d.atomic and d.sum_files >= min_files and d.sum_bytes >= min_bytes and d.minhash is not None]
    pairs: set[tuple[int, int]] = set()

    def add(a: Dir, b: Dir) -> None:
        if a.id != b.id:
            pairs.add((min(a.id, b.id), max(a.id, b.id)))

    for attr in ("tree", "content"):
        same: dict[bytes, list[Dir]] = defaultdict(list)
        for d in eligible:
            v = getattr(d, attr)
            if v is not None:
                same[v].append(d)
        for members in same.values():
            for i, a in enumerate(members):
                for b in members[i + 1:i + 8]:
                    add(a, b)
    buckets: dict[bytes, list[Dir]] = defaultdict(list)
    for d in eligible:
        sig = d.minhash.reshape(BANDS, PERMS // BANDS)
        for band in range(BANDS):
            buckets[bytes([band]) + sig[band].tobytes()].append(d)
    for members in buckets.values():
        if 1 < len(members) <= MAX_BUCKET:
            for i, a in enumerate(members):
                for b in members[i + 1:]:
                    add(a, b)
    if check:
        check()

    memo: dict = {}
    tops: dict[tuple[int, int], str] = {}
    for n, (ia, ib) in enumerate(sorted(pairs)):
        a, b = cat.dirs[ia], cat.dirs[ib]
        if a.atomic or b.atomic or cat.related(a, b):
            continue
        if not (a.tree is not None and a.tree == b.tree):
            a, b = cat.settle(a, b)             # down to the folders that actually correspond
        kind = _pair_kind(cat, a, b, memo, min_files, min_bytes)
        if not kind:
            continue
        # Climb while the parents match too: only the largest matching folders are reported.
        while a.parent_id in cat.dirs and b.parent_id in cat.dirs:
            pa, pb = cat.dirs[a.parent_id], cat.dirs[b.parent_id]
            if pa.id == pb.id:
                break
            up = _pair_kind(cat, pa, pb, memo, min_files, min_bytes)
            if not up:
                break
            a, b, kind = pa, pb, up
        tops[(min(a.id, b.id), max(a.id, b.id))] = kind
        if DEBUG:
            print("top", kind, cat.volumes[a.volume_id], a.path, "|", cat.volumes[b.volume_id], b.path, "from",
                  cat.dirs[ia].path, "|", cat.dirs[ib].path)
        if check and n % 500 == 0:
            check()

    # A match inside a bigger match (part of one folder against the whole of its copy)
    # is covered by the bigger one.
    def ancestors(d: Dir) -> list[int]:
        out = [d.id]
        while d.parent_id in cat.dirs:
            d = cat.dirs[d.parent_id]
            out.append(d.id)
        return out

    covered = set()
    for (ia, ib) in tops:
        ua, ub = ancestors(cat.dirs[ia]), ancestors(cat.dirs[ib])
        for x in ua:
            for y in ub:
                if (x, y) != (ia, ib) and ((min(x, y), max(x, y)) in tops) and (x, y) != (ib, ia):
                    covered.add((ia, ib))
                    break
            if (ia, ib) in covered:
                break
    tops = {k: v for k, v in tops.items() if k not in covered}

    # Folders that match each other, directly or through a third copy, form one group.
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b in tops:
        parent[find(a)] = find(b)
    groups: dict[int, list[int]] = defaultdict(list)
    for x in list(parent):
        groups[find(x)].append(x)

    now = now_iso()
    rows: list[tuple[tuple, list[tuple]]] = []      # written at the end, in one short transaction
    ordered = [sorted((cat.dirs[i] for i in members), key=lambda d: (-d.sum_bytes, cat.volumes.get(d.volume_id, ""), d.path))
               for members in groups.values()]
    # Titles: the folder's name, or with its parent's when several groups would share it ("2009/Photos").
    names = [cat.display_name(dirs[0]) for dirs in ordered]
    clash = {n for n in names if names.count(n) > 1}
    for i, dirs in enumerate(ordered):
        lead = dirs[0]
        if names[i] in clash and lead.path and lead.parent_id in cat.dirs and cat.dirs[lead.parent_id].path:
            names[i] = f"{cat.dirs[lead.parent_id].name}/{names[i]}"
    for dirs, name in zip(ordered, names):
        kinds = {tops.get((min(a.id, b.id), max(a.id, b.id))) for a in dirs for b in dirs if a.id < b.id} - {None}
        label = "near" if "near" in kinds else "renamed" if "renamed" in kinds else "identical"
        sets = {d.id: cat.subtree(d.id) for d in dirs}
        union: dict[bytes, int] = {}
        for s in sets.values():
            union.update(s)
        union_bytes = sum(union.values())
        details_by: dict[int, dict] = {}
        for d in dirs:
            others: set[bytes] = set()
            for e in dirs:
                if e.id != d.id:
                    others.update(sets[e.id])
            mine = sets[d.id]
            only = [k for k in mine if k not in others]
            missing = [k for k in union if k not in mine]
            details_by[d.id] = {
                "files": d.sum_files, "bytes": d.sum_bytes,
                "only_here": {"files": len(only), "bytes": sum(mine[k] for k in only)},
                "missing": {"files": len(missing), "bytes": sum(union[k] for k in missing)},
            }
        # One copy holds everything the others have, plus more: an older or partial copy.
        holder = None
        if label == "near":
            full = [d for d in dirs if not details_by[d.id]["missing"]["files"]]
            if len(full) == 1 and all(not details_by[d.id]["only_here"]["files"] for d in dirs if d is not full[0]):
                holder = full[0]
                label = "contained"
                dirs = [holder] + [d for d in dirs if d is not holder]
        savings = sum(d.sum_bytes for d in dirs) - union_bytes
        lead = dirs[0]
        drives = {d.volume_id for d in dirs}
        where = (f"on {len(drives)} drives" if len(drives) == len(dirs)
                 else f"in {len(dirs)} places" + (f" on {len(drives)} drives" if len(drives) > 1 else ""))

        def place(d: Dir, title: str | None = None) -> tuple[str, str]:
            label_ = cat.volumes.get(d.volume_id, "?")
            return ("on", f"drive “{label_}”") if not d.path else ("in", f"“{title or cat.display_name(d)}” on “{label_}”")

        if label == "identical":
            text = f"“{name}” ({human_bytes(lead.sum_bytes)}, {lead.sum_files:,} files) is {where}, identical in every copy."
        elif label == "renamed":
            text = (f"“{name}” ({human_bytes(lead.sum_bytes)}) is {where}: the same files in every copy, "
                    "but some are named or arranged differently.")
        elif label == "contained":
            extra = details_by[lead.id]["only_here"]
            rest = dirs[1:]
            if len(rest) == 1:
                prep, what = place(rest[0])
                subject = f"Everything {prep} {what} ({human_bytes(rest[0].sum_bytes)})"
            else:
                subject = f"Everything in the other {len(rest)} copies"
            prep, what = place(lead, name)
            text = (f"{subject} is also {prep} {what}, which has {extra['files']:,} more "
                    f"file{'s' if extra['files'] != 1 else ''} ({human_bytes(extra['bytes'])}).")
        else:
            notes = []
            for d in dirs:
                det = details_by[d.id]
                where_d = cat.volumes.get(d.volume_id, "?")
                if det["only_here"]["files"]:
                    notes.append(f"the copy on “{where_d}” has {det['only_here']['files']:,} "
                                 f"file{'s' if det['only_here']['files'] != 1 else ''} the others lack")
            text = f"“{name}” ({human_bytes(lead.sum_bytes)}) is {where}, nearly identical"
            text += (": " + "; ".join(notes) + ".") if notes else "."
        key = "|".join(sorted(f"{d.volume_id}:{d.path}" for d in dirs))
        rows.append(((key, label, len(dirs), lead.sum_bytes, savings, "medium" if label == "near" else "high", text,
                      json.dumps({"name": name, "union_files": len(union), "union_bytes": union_bytes}), now),
                     [(d.id, "largest" if i == 0 else "copy", json.dumps(details_by[d.id])) for i, d in enumerate(dirs)]))
    with db.tx(conn):
        conn.execute("DELETE FROM dgroup_member WHERE group_id IN (SELECT id FROM dgroup WHERE kind='folder')")
        conn.execute("DELETE FROM dgroup WHERE kind='folder'")
        for group, members in rows:
            gid = conn.execute(
                "INSERT INTO dgroup (kind, key, label, n_members, size_bytes, savings_bytes, confidence, explanation, "
                "details, updated_at) VALUES ('folder',?,?,?,?,?,?,?,?,?)", group).lastrowid
            conn.executemany("INSERT INTO dgroup_member (group_id, ref_type, ref_id, role, details) "
                             "VALUES (?, 'dir', ?, ?, ?)", [(gid, *m) for m in members])
    return len(rows)


def atomic_groups(conn: sqlite3.Connection) -> int:
    """Libraries (and other atomic items) that are exact copies of each other."""
    conn.execute("UPDATE atomic_item SET tree_hash=(SELECT tree_hash FROM dir WHERE dir.id=atomic_item.root_dir_id)")
    conn.execute("DELETE FROM dgroup_member WHERE group_id IN (SELECT id FROM dgroup WHERE kind='atomic')")
    conn.execute("DELETE FROM dgroup WHERE kind='atomic'")
    same: dict[bytes, list[dict]] = defaultdict(list)
    for r in db.fetch_all(conn, "SELECT a.*, v.label FROM atomic_item a JOIN volume v ON v.id=a.volume_id "
                                "WHERE a.tree_hash IS NOT NULL ORDER BY a.id"):
        same[r["tree_hash"]].append(r)
    now = now_iso()
    made = 0
    for items in same.values():
        if len(items) < 2:
            continue
        lead = items[0]
        text = (f"“{lead['name']}” ({human_bytes(lead['n_bytes'] or 0)}) is in {len(items)} places, "
                "identical in every copy.")
        gid = conn.execute(
            "INSERT INTO dgroup (kind, key, label, n_members, size_bytes, savings_bytes, confidence, explanation, "
            "updated_at) VALUES ('atomic',?,?,?,?,?,?,?,?)",
            ("|".join(sorted(str(i["root_dir_id"]) for i in items)), "identical", len(items), lead["n_bytes"],
             (lead["n_bytes"] or 0) * (len(items) - 1), "high", text, now)).lastrowid
        conn.executemany("INSERT INTO dgroup_member (group_id, ref_type, ref_id, role) VALUES (?, 'atomic', ?, ?)",
                         [(gid, i["id"], "copy") for i in items])
        made += 1
    return made
