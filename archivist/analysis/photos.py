"""Similar photos (and re-encoded videos).

1. **Perceptual hashes.** pHash and dHash of every picture, computed from its cached
   thumbnail (already turned the right way up), so no drive needs reconnecting. Video
   poster frames get a pHash too.
2. **Candidates** without comparing every pair: the 64-bit pHash is split into four
   16-bit bands, and each band is looked up along with its 16 one-bit neighbours. Two
   hashes that differ in 7 bits or fewer are always found. Pictures with the same camera
   and time, taken within 2 seconds of each other, or with the same file name are added.
3. **Classifying each pair** by comparing the thumbnails (structure and colour) and the
   metadata: ``resave`` (same size, saved again, often at lower quality), ``downscaled``,
   ``damaged_copy``, ``edit``, ``burst``, ``similar``. A "worse copy" relation is high
   confidence only with a near-exact match plus a corroborating sign: the same name, the
   same folder name, the same camera time, or an export folder such as "for email".
4. **Groups** for the screens: versions of the same photo, bursts, edits.

Nothing here decides anything: edits and bursts are always kept, and deciding which
copy of the same photo to keep is the next phase.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections import OrderedDict, defaultdict
from datetime import datetime

import numpy as np

from archivist import db
from archivist.catalog import NOT_CONTENT
from archivist.integrity.cache import PreviewCache
from archivist.util import human_bytes, now_iso

NC = int(NOT_CONTENT)
RADIUS = 7
MAX_BUCKET = 300
EXPORT_HINTS = ("for email", "email", "e-mail", "resized", "small", "web", "fb", "facebook", "export", "upload",
                "shared", "share", "instagram", "whatsapp", "flickr", "blog", "thumb", "low res", "lowres", "mail")
GENERIC_DIRS = {"", "pictures", "my pictures", "photos", "images", "dcim", "desktop", "documents", "my documents",
                "downloads", "backup", "backups", "camera", "camera roll", "new folder", "misc", "pics"}
EDIT_HINTS = re.compile(r"(^img_e\d)|edit|retouch|crop|copy of|\bcopy\b|_e\d{3,}", re.I)
EDIT_SOFTWARE = re.compile(r"photoshop|gimp|lightroom|picasa|iphoto|photos|aperture|paint|affinity|snapseed|"
                           r"pixelmator|acdsee|irfanview|faststone|photoscape|darktable|capture one|luminar", re.I)

_DCT = np.array([[np.cos(np.pi * k * (2 * n + 1) / 64) for n in range(32)] for k in range(32)])


def _signed(v: int) -> int:
    return v - (1 << 64) if v >= 1 << 63 else v


def _unsigned(v: int) -> int:
    return v + (1 << 64) if v < 0 else v


def phash(img) -> int:
    from PIL import Image
    g = np.asarray(img.convert("L").resize((32, 32), Image.Resampling.LANCZOS), dtype=np.float64)
    low = (_DCT @ g @ _DCT.T)[:8, :8].flatten()
    bits = low > np.median(low)
    return int("".join("1" if b else "0" for b in bits), 2)


def dhash(img) -> int:
    from PIL import Image
    g = np.asarray(img.convert("L").resize((9, 8), Image.Resampling.LANCZOS), dtype=np.int16)
    bits = (g[:, 1:] > g[:, :-1]).flatten()
    return int("".join("1" if b else "0" for b in bits), 2)


def distance(a: int, b: int) -> int:
    return (_unsigned(a) ^ _unsigned(b)).bit_count()


# ── 1. hashes ──────────────────────────────────────────────────────────────────
def compute_hashes(conn: sqlite3.Connection, cache: PreviewCache, check=None) -> int:
    from PIL import Image
    todo = conn.execute(
        "SELECT c.id, c.blake3, CASE WHEN c.family='video' THEN 'video' ELSE 'image' END FROM content c "
        "LEFT JOIN image_meta im ON im.content_id=c.id LEFT JOIN video_meta vm ON vm.content_id=c.id "
        "WHERE c.has_thumb=1 AND ((c.family IN ('jpeg','image','raw') AND im.phash IS NULL) "
        "OR (c.family='video' AND vm.content_id IS NOT NULL AND vm.phash IS NULL))").fetchall()
    done = 0
    batch: list[tuple] = []
    for cid, digest, what in todo:
        path = cache.path(digest.hex(), "thumb")
        try:
            with Image.open(path) as im:
                im.draft("RGB", (64, 64))
                im.load()
                ph, dh = phash(im), dhash(im)
        except OSError:
            continue
        batch.append((what, _signed(ph), _signed(dh), cid))
        done += 1
        if len(batch) >= 500:
            _save_hashes(conn, batch)
            batch = []
            if check:
                check(done, len(todo))
    _save_hashes(conn, batch)
    return done


def _save_hashes(conn: sqlite3.Connection, batch: list[tuple]) -> None:
    """Saved batch by batch (each its own short transaction): the pictures are decoded
    without holding the catalog, and a run cut short keeps what it had done."""
    with db.tx(conn):
        for what, ph, dh, cid in batch:
            if what == "video":
                conn.execute("UPDATE video_meta SET phash=? WHERE content_id=?", (ph, cid))
            elif conn.execute("UPDATE image_meta SET phash=?, dhash=? WHERE content_id=?", (ph, dh, cid)).rowcount == 0:
                conn.execute("INSERT INTO image_meta (content_id, phash, dhash) VALUES (?,?,?)", (cid, ph, dh))


# ── 2. candidates ──────────────────────────────────────────────────────────────
def hash_candidates(hashes: dict[int, int], radius: int = RADIUS) -> set[tuple[int, int]]:
    """Pairs within ``radius`` bits (radius <= 7): four 16-bit bands, each probed with its one-bit neighbours."""
    ids = list(hashes)
    vals = [_unsigned(hashes[i]) for i in ids]
    out: set[tuple[int, int]] = set()
    for band in range(4):
        table: dict[int, list[int]] = defaultdict(list)
        for i, v in zip(ids, vals):
            table[(v >> (16 * band)) & 0xFFFF].append(i)
        for i, v in zip(ids, vals):
            key = (v >> (16 * band)) & 0xFFFF
            for probe in [key] + [key ^ (1 << bit) for bit in range(16)]:
                bucket = table.get(probe)
                if not bucket or len(bucket) > MAX_BUCKET:
                    continue
                for j in bucket:
                    if j > i and distance(hashes[i], hashes[j]) <= radius:
                        out.add((i, j))
    return out


def _time(v: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(v) if v else None
    except ValueError:
        return None


_COPY = re.compile(r"^(copy of |kopie von |copie de )", re.I)
_NUM_SUFFIX = re.compile(r"(\s*\(\d+\)|\s*-\s*copy|\s+copy|_\d)$", re.I)


def norm_stem(name: str) -> str:
    stem = name.rsplit(".", 1)[0] if "." in name[1:] else name
    stem = _COPY.sub("", stem.strip())
    stem = _NUM_SUFFIX.sub("", stem)
    return stem.lower()


class Library:
    """What's known about each picture: metadata, file names and folders, thumbnails."""

    def __init__(self, conn: sqlite3.Connection, cache: PreviewCache):
        self.cache = cache
        self.info: dict[int, dict] = {}
        for r in db.fetch_all(conn,
                "SELECT c.id, c.blake3, c.size, c.health, c.family, c.has_thumb, im.width, im.height, im.orientation, "
                "im.taken_at, im.subsec, im.make, im.model, im.software, im.jpeg_quality, im.has_exif, im.phash "
                "FROM content c JOIN image_meta im ON im.content_id=c.id "
                "WHERE c.family IN ('jpeg','image','raw') AND im.phash IS NOT NULL"):
            w, h = r["width"], r["height"]
            if w and h and (r["orientation"] or 1) in (5, 6, 7, 8):
                w, h = h, w
            r["w"], r["h"] = w, h
            r["names"], r["dirs"], r["paths"] = [], [], []
            self.info[r["id"]] = r
        for cid, name, dname, path, label in conn.execute(
                "SELECT f.content_id, f.name, d.name, d.path, v.label FROM file f JOIN dir d ON d.id=f.dir_id "
                "JOIN volume v ON v.id=f.volume_id WHERE (f.flags & ?)=0 AND f.content_id IS NOT NULL", (NC,)):
            r = self.info.get(cid)
            if r is not None and len(r["names"]) < 20:
                r["names"].append(name)
                r["dirs"].append((dname or "").lower())
                r["paths"].append(f"{label}/{path}/{name}".lower())
        self._thumbs: OrderedDict[int, np.ndarray | None] = OrderedDict()

    def thumb(self, cid: int) -> np.ndarray | None:
        if cid in self._thumbs:
            self._thumbs.move_to_end(cid)
            return self._thumbs[cid]
        from PIL import Image
        arr = None
        try:
            with Image.open(self.cache.path(self.info[cid]["blake3"].hex(), "thumb")) as im:
                arr = np.asarray(im.convert("RGB"), dtype=np.float64)
        except (OSError, KeyError):
            arr = None
        self._thumbs[cid] = arr
        if len(self._thumbs) > 2000:
            self._thumbs.popitem(last=False)
        return arr


# ── 3. classifying a pair ──────────────────────────────────────────────────────
# Measured on real photographs and their variants (re-saved, downscaled to a quarter,
# brightened, warmed, saturated, given more contrast, shifted like a burst) compared
# at 64 px: the same picture has grey-level correlation >= 0.97 and edge correlation
# >= 0.89; different pictures <= 0.62 and <= 0.30; colour and brightness edits keep
# the structure but move the tone score above 0.6, while copies stay below 0.47.
SAME_CORR, SAME_EDGE = 0.97, 0.85
SURE_CORR, SURE_EDGE = 0.985, 0.9
TONE_EDIT, TONE_SURE = 0.5, 0.35


def _small(x: np.ndarray, n: int = 64) -> np.ndarray:
    from PIL import Image
    h, w = x.shape[:2]
    s = n / max(h, w)
    return np.asarray(Image.fromarray(x.astype(np.uint8)).resize((max(1, round(w * s)), max(1, round(h * s))),
                                                                 Image.Resampling.BOX), dtype=np.float64)


def _common(a: np.ndarray, b: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    from PIL import Image
    h, w = min(a.shape[0], b.shape[0]), min(a.shape[1], b.shape[1])

    def fit(x):
        if x.shape[0] == h and x.shape[1] == w:
            return x
        return np.asarray(Image.fromarray(x.astype(np.uint8)).resize((w, h), Image.Resampling.BOX), dtype=np.float64)
    return fit(a), fit(b)


def _grey(x: np.ndarray) -> np.ndarray:
    return x @ np.array([0.299, 0.587, 0.114])


def _corr(a: np.ndarray, b: np.ndarray) -> float:
    a, b = a - a.mean(), b - b.mean()
    d = np.sqrt((a * a).sum() * (b * b).sum())
    return float((a * b).sum() / d) if d else (1.0 if np.allclose(a, b) else 0.0)


def _edges(g: np.ndarray) -> np.ndarray:
    gx, gy = np.zeros_like(g), np.zeros_like(g)
    gx[:, 1:-1] = g[:, 2:] - g[:, :-2]
    gy[1:-1] = g[2:] - g[:-2]
    return np.hypot(gx, gy)


def measures(ta: np.ndarray, tb: np.ndarray, rows: float = 1.0) -> dict:
    """How alike two thumbnails are (optionally only their top ``rows`` fraction)."""
    a, b = _common(_small(ta), _small(tb))
    if rows < 1:
        n = max(4, int(a.shape[0] * rows))
        a, b = a[:n], b[:n]
    ga, gb = _grey(a), _grey(b)
    ma, mb = a.reshape(-1, 3).mean(0), b.reshape(-1, 3).mean(0)
    sa, sb = a.reshape(-1, 3).std(0) + 1, b.reshape(-1, 3).std(0) + 1
    tone = float(max(np.abs(ma - mb).max() / 8, (np.maximum(sa / sb, sb / sa).max() - 1) / 0.15))
    return {"corr": _corr(ga, gb), "edge": _corr(_edges(ga), _edges(gb)), "tone": tone,
            "mad": float(np.abs(ga - gb).mean())}


def _corroboration(x: dict, y: dict, worse: dict | None) -> list[str]:
    signs = []
    stems_x, stems_y = {norm_stem(n) for n in x["names"]}, {norm_stem(n) for n in y["names"]}
    same = stems_x & stems_y
    if same:
        signs.append(f"the same name ({sorted(same)[0]})")
    dirs = ({d for d in x["dirs"] if d not in GENERIC_DIRS} & {d for d in y["dirs"] if d not in GENERIC_DIRS})
    if dirs:
        signs.append(f"the same folder name (“{sorted(dirs)[0]}”)")
    if x["taken_at"] and x["taken_at"] == y["taken_at"] and (x["model"] or "") == (y["model"] or ""):
        signs.append("the same camera time")
    if worse is not None:
        for p in worse["paths"]:
            parts = re.split(r"[/\\]", p)
            hit = next((h for h in EXPORT_HINTS for part in parts[:-1] + [parts[-1].rsplit('.', 1)[0]]
                        if re.search(rf"(^|[\s_\-.]){re.escape(h)}($|[\s_\-.])", part)), None)
            if hit:
                signs.append(f"the lesser copy's name or folder says “{hit}”")
                break
    return signs


def _rank(r: dict) -> tuple:
    return _quality_key({k: r.get(k) for k in ("health", "w", "h", "jpeg_quality", "has_exif", "size")})


def _quality_key(r: dict) -> tuple:
    return (r["health"] not in ("corrupt", "suspect"), (r["w"] or 0) * (r["h"] or 0), r["jpeg_quality"] or 0,
            bool(r["has_exif"]), r["size"] or 0)


def _pct(v: float) -> str:
    return f"{max(0, round(v * 100))}%"


def classify(lib: Library, a: int, b: int) -> dict | None:
    x, y = lib.info[a], lib.info[b]
    ta, tb = lib.thumb(a), lib.thumb(b)
    if ta is None or tb is None:
        return None
    ar_x = (x["w"] / x["h"]) if x["w"] and x["h"] else ta.shape[1] / ta.shape[0]
    ar_y = (y["w"] / y["h"]) if y["w"] and y["h"] else tb.shape[1] / tb.shape[0]
    same_aspect = abs(ar_x / ar_y - 1) <= 0.012
    tx, ty_ = _time(x["taken_at"]), _time(y["taken_at"])
    same_camera = bool(x["model"]) and x["model"] == y["model"]
    dt = abs((tx - ty_).total_seconds()) if tx and ty_ else None
    same_moment = same_camera and dt == 0 and (x["subsec"] or "") == (y["subsec"] or "")
    damaged = [r for r in (x, y) if r["health"] in ("corrupt", "suspect")]
    hd = distance(x["phash"], y["phash"])
    dims = f"{x['w'] or '?'}×{x['h'] or '?'} and {y['w'] or '?'}×{y['h'] or '?'}"

    if not same_aspect:
        if abs(ar_x * ar_y - 1) <= 0.012 and hd <= 24:
            return {"kind": "edit", "better": None, "confidence": "medium", "score": None,
                    "signals": ["one is turned on its side", dims]}
        if hd <= 10:
            return {"kind": "edit", "better": None, "confidence": "low", "score": None,
                    "signals": ["the shape differs: probably cropped", dims]}
        return None

    m = measures(ta, tb)
    same_structure = m["corr"] >= SAME_CORR and m["edge"] >= SAME_EDGE
    alike = f"{_pct(min(m['corr'], m['edge']))} alike"
    # Two camera times that differ mean two shots, however alike: re-saving or shrinking
    # a photo keeps its camera time (or drops it altogether).
    different_shots = tx is not None and ty_ is not None and not (dt == 0 and (x["subsec"] or "") == (y["subsec"] or ""))

    if len(damaged) == 1 and not same_structure:
        top = measures(ta, tb, rows=0.25)
        if (top["corr"] >= 0.95 and top["edge"] >= 0.8) or (same_moment and x["w"] == y["w"] and x["h"] == y["h"]):
            healthy = y if damaged[0] is x else x
            signs = _corroboration(x, y, None)
            conf = "high" if top["corr"] >= 0.97 and signs else "medium"
            return {"kind": "damaged_copy", "better": healthy["id"], "confidence": conf, "score": top["corr"],
                    "signals": ["one copy is damaged; the undamaged part matches the healthy one", *signs]}

    if different_shots and len(damaged) != 1:
        if same_camera and dt is not None and dt <= 2:
            return {"kind": "burst", "better": None, "confidence": "medium", "score": m["corr"],
                    "signals": [f"taken {dt:.1f} s apart with the same camera"]}
        if same_structure:
            return {"kind": "similar", "better": None, "confidence": "low", "score": m["corr"],
                    "signals": ["the same scene, taken at a different time", alike]}
        return None

    if same_structure and m["tone"] > TONE_EDIT:
        return {"kind": "edit", "better": None, "confidence": "medium", "score": m["corr"],
                "signals": ["the same picture with different colours or brightness", alike]}

    if same_structure:
        signals = [alike]
        if x["w"] == y["w"] and x["h"] == y["h"]:
            kind = "resave"
            kx = (x["jpeg_quality"] or 0, bool(x["has_exif"]))
            ky = (y["jpeg_quality"] or 0, bool(y["has_exif"]))
            if kx != ky:
                better = a if kx > ky else b
            elif max(x["size"], y["size"]) > 1.1 * min(x["size"], y["size"]):
                better = a if x["size"] > y["size"] else b
            else:
                better = None                                  # the same pixels; only the file's details differ
            q = [r["jpeg_quality"] for r in (x, y)]
            if q[0] and q[1] and q[0] != q[1]:
                signals.append(f"JPEG quality {q[0]} and {q[1]}")
            if bool(x["has_exif"]) != bool(y["has_exif"]):
                signals.append("only one has camera details")
        else:
            kind = "downscaled"
            better = a if (x["w"] or 0) * (x["h"] or 0) > (y["w"] or 0) * (y["h"] or 0) else b
            signals.append(dims)
        worse = (y if better == a else x) if better else None
        signs = _corroboration(x, y, worse)
        sure = m["corr"] >= SURE_CORR and m["edge"] >= SURE_EDGE and m["tone"] <= TONE_SURE
        conf = "high" if sure and signs else "medium"
        return {"kind": kind, "better": better, "confidence": conf, "score": min(m["corr"], m["edge"]),
                "signals": signals + signs}

    hints = [r for r in (x, y) if any(EDIT_HINTS.search(n) for n in r["names"])
             or (r["software"] and EDIT_SOFTWARE.search(r["software"]))]
    if hints and m["corr"] >= 0.9 and m["edge"] >= 0.6:
        return {"kind": "edit", "better": None, "confidence": "low", "score": m["corr"],
                "signals": ["one looks edited (its name or the program that saved it)", alike]}
    stems = [{norm_stem(n) for n in r["names"]} for r in (x, y)]
    if hd <= 12 and m["corr"] >= 0.75 and m["edge"] >= 0.3 and _consecutive(stems[0], stems[1]):
        return {"kind": "burst", "better": None, "confidence": "low", "score": m["corr"],
                "signals": ["consecutive file numbers, taken moments apart"]}
    if hd <= RADIUS and m["corr"] >= 0.9:
        return {"kind": "similar", "better": None, "confidence": "low", "score": m["corr"], "signals": [alike]}
    return None


_NUM = re.compile(r"^(.*?)(\d+)$")


def _consecutive(a: set[str], b: set[str]) -> bool:
    for x in a:
        mx = _NUM.match(x)
        for y in b:
            my = _NUM.match(y)
            if mx and my and mx.group(1) == my.group(1) and abs(int(mx.group(2)) - int(my.group(2))) <= 2:
                return True
    return False


# ── 4. everything, then groups ─────────────────────────────────────────────────
def find_relations(conn: sqlite3.Connection, cache: PreviewCache, check=None) -> dict[str, int]:
    lib = Library(conn, cache)
    pairs = hash_candidates({cid: r["phash"] for cid, r in lib.info.items()})
    by_time: dict[tuple, list[int]] = defaultdict(list)
    by_camera: dict[str, list[tuple[datetime, int]]] = defaultdict(list)
    by_stem: dict[str, set[int]] = defaultdict(set)
    for cid, r in lib.info.items():
        if r["taken_at"]:
            by_time[(r["taken_at"], r["subsec"], r["model"])].append(cid)
            t = _time(r["taken_at"])
            if t and r["model"]:
                by_camera[r["model"]].append((t, cid))
        for n in r["names"]:
            by_stem[norm_stem(n)].add(cid)
    for group in list(by_time.values()) + [list(s) for s in by_stem.values()]:
        if 1 < len(group) <= 30:
            for i, p in enumerate(group):
                for q in group[i + 1:]:
                    pairs.add((min(p, q), max(p, q)))
    for shots in by_camera.values():
        shots.sort()
        for i, (t, p) in enumerate(shots):
            for t2, q in shots[i + 1:i + 6]:
                if (t2 - t).total_seconds() > 2:
                    break
                pairs.add((min(p, q), max(p, q)))
    if check:
        check(0, len(pairs))

    found: list[tuple] = []
    counts: dict[str, int] = defaultdict(int)
    for n, (a, b) in enumerate(sorted(pairs)):
        rel = classify(lib, a, b)
        if not rel:
            continue
        counts[rel["kind"]] += 1
        found.append((a, b, rel["kind"], rel["better"], rel["confidence"], rel["score"],
                      json.dumps({"signals": rel["signals"]})))
        if check and n % 200 == 0:
            check(n, len(pairs))
    videos = _video_relations(conn)
    # Everything above only reads; the catalog is held just for swapping in the results.
    with db.tx(conn):
        conn.execute("DELETE FROM relation WHERE kind <> 'reencode'")
        conn.executemany("INSERT OR REPLACE INTO relation (a, b, kind, better, confidence, score, details) "
                         "VALUES (?,?,?,?,?,?,?)", found)
        conn.execute("DELETE FROM relation WHERE kind='reencode'")
        conn.executemany("INSERT OR REPLACE INTO relation (a, b, kind, better, confidence, score, details) "
                         "VALUES (?,?,?,?,?,?,?)", videos)
    if videos:
        counts["reencode"] = len(videos)
    return dict(counts)


def _video_relations(conn: sqlite3.Connection) -> list[tuple]:
    """Videos re-encoded or shrunk for sharing: same length, same opening picture."""
    vids = db.fetch_all(conn, "SELECT c.id, c.size, vm.duration_s, vm.width, vm.height, vm.phash FROM content c "
                              "JOIN video_meta vm ON vm.content_id=c.id WHERE vm.phash IS NOT NULL AND vm.duration_s > 1")
    vids.sort(key=lambda v: v["duration_s"])
    found = []
    for i, x in enumerate(vids):
        for y in vids[i + 1:]:
            if y["duration_s"] - x["duration_s"] > 0.5:
                break
            if distance(x["phash"], y["phash"]) > 10:
                continue
            if x["width"] and y["width"] and x["height"] and y["height"] and \
                    abs((x["width"] / x["height"]) / (y["width"] / y["height"]) - 1) > 0.02:
                continue
            better = x["id"] if ((x["width"] or 0) * (x["height"] or 0), x["size"]) >= \
                ((y["width"] or 0) * (y["height"] or 0), y["size"]) else y["id"]
            a, b = min(x["id"], y["id"]), max(x["id"], y["id"])
            found.append((a, b, "reencode", better, "medium", None, json.dumps({"signals": [
                f"both {round(x['duration_s'])} s long with the same opening picture",
                f"{x['width']}×{x['height']} and {y['width']}×{y['height']}"]})))
    return found


SAME_PICTURE = ("resave", "downscaled", "damaged_copy")
GROUP_KINDS = {"near_photo": SAME_PICTURE, "burst": ("burst",), "edit": ("edit",), "near_video": ("reencode",)}


def build_groups(conn: sqlite3.Connection) -> dict[str, int]:
    info = {r["id"]: r for r in db.fetch_all(conn,
        "SELECT c.id, c.size, c.health, coalesce(im.width, vm.width) AS w, coalesce(im.height, vm.height) AS h, "
        "im.jpeg_quality, im.has_exif FROM content c LEFT JOIN image_meta im ON im.content_id=c.id "
        "LEFT JOIN video_meta vm ON vm.content_id=c.id WHERE c.id IN (SELECT a FROM relation UNION SELECT b FROM relation)")}
    rels = db.fetch_all(conn, "SELECT * FROM relation")
    conn.execute(f"DELETE FROM dgroup_member WHERE group_id IN (SELECT id FROM dgroup WHERE kind IN "
                 f"({','.join('?' * len(GROUP_KINDS))}))", tuple(GROUP_KINDS))
    conn.execute(f"DELETE FROM dgroup WHERE kind IN ({','.join('?' * len(GROUP_KINDS))})", tuple(GROUP_KINDS))
    now = now_iso()
    made: dict[str, int] = {}
    for gkind, rel_kinds in GROUP_KINDS.items():
        parent: dict[int, int] = {}

        def find(v: int) -> int:
            while parent.setdefault(v, v) != v:
                parent[v] = parent[parent[v]]
                v = parent[v]
            return v

        mine = [r for r in rels if r["kind"] in rel_kinds]
        for r in mine:
            parent[find(r["a"])] = find(r["b"])
        comps: dict[int, list[int]] = defaultdict(list)
        for v in list(parent):
            comps[find(v)].append(v)
        n = 0
        for members in comps.values():
            if len(members) < 2:
                continue
            ms = set(members)
            edges = [r for r in mine if r["a"] in ms and r["b"] in ms]
            if gkind == "edit":                # the original is the one with the camera's details
                ranked = sorted(members, key=lambda c: (bool(info.get(c, {}).get("has_exif")),
                                                        -(info.get(c, {}).get("size") or 0)), reverse=True)
            else:
                ranked = sorted(members, key=lambda c: _rank(info.get(c, {})), reverse=True)
            best = ranked[0]
            roles = {}
            for c in ranked:
                r = info.get(c, {})
                b = info.get(best, {})
                if gkind in ("burst", "edit"):
                    roles[c] = "burst" if gkind == "burst" else ("original" if c == best else "edited")
                elif c == best:
                    roles[c] = "best"
                elif r.get("health") in ("corrupt", "suspect"):
                    roles[c] = "damaged"
                elif (r.get("w") or 0) * (r.get("h") or 0) < (b.get("w") or 0) * (b.get("h") or 0):
                    roles[c] = "smaller"
                elif (r.get("jpeg_quality") or 0) < (b.get("jpeg_quality") or 0) or not r.get("has_exif") and b.get("has_exif"):
                    roles[c] = "lower_quality"
                else:
                    roles[c] = "copy"
            conf = "high" if edges and all(e["confidence"] == "high" for e in edges) else \
                ("medium" if any(e["confidence"] in ("high", "medium") for e in edges) else "low")
            savings = sum(info.get(c, {}).get("size") or 0 for c in members if c != best) \
                if gkind in ("near_photo", "near_video") else 0
            text = _explain(gkind, ranked, roles, info)
            details = {"relations": [{"a": e["a"], "b": e["b"], "kind": e["kind"], "better": e["better"],
                                      "confidence": e["confidence"], "score": e["score"],
                                      "signals": json.loads(e["details"] or "{}").get("signals", [])} for e in edges]}
            gid = conn.execute(
                "INSERT INTO dgroup (kind, key, label, n_members, size_bytes, savings_bytes, confidence, explanation, "
                "details, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (gkind, "|".join(map(str, sorted(members))), ",".join(sorted({e["kind"] for e in edges})), len(members),
                 max(info.get(c, {}).get("size") or 0 for c in members), savings, conf, text, json.dumps(details),
                 now)).lastrowid
            conn.executemany("INSERT INTO dgroup_member (group_id, ref_type, ref_id, role) VALUES (?, 'content', ?, ?)",
                             [(gid, c, roles[c]) for c in ranked])
            n += 1
        made[gkind] = n
    return made


def _explain(kind: str, ranked: list[int], roles: dict[int, str], info: dict) -> str:
    n = len(ranked)
    best = info.get(ranked[0], {})
    size = f"{best.get('w')}×{best.get('h')}" if best.get("w") else human_bytes(best.get("size") or 0)
    if kind == "burst":
        return f"{n} shots taken moments apart. They're all kept."
    if kind == "edit":
        return f"{n} versions of a picture, at least one of them edited. They're all kept."
    if kind == "near_video":
        return f"{n} versions of the same video; the largest is {size}."
    others = [roles[c] for c in ranked[1:]]
    words = {"smaller": "smaller", "lower_quality": "saved at lower quality", "damaged": "damaged", "copy": "re-saved"}
    kinds = sorted({words[o] for o in others if o in words})
    return (f"{n} versions of the same photo. The best is {size}; the "
            f"{'other is' if n == 2 else 'others are'} {', '.join(kinds) if kinds else 're-saved'}.")
