"""Where photos and camera videos go in the archive.

**By folder** (the default): your photos carry little metadata, so folders are what
organise them, and a folder always stays together, with its subfolders.

* The folder keeps its most meaningful name: drive roots, user folders, ``My
  Documents``, ``My Pictures``, ``DCIM``, ``100CANON``, ``New Folder``, years and plain
  numbers are noise. A folder that only holds other folders spanning several years
  (``Holidays/Italy 2014``, ``Holidays/Spain 2015``) is split into those folders.
* Its year comes from its own name ("Christmas 2009"), else a parent folder's name
  ("2009/"), else most of its photos' dates (camera time, or a date in the file name such
  as ``IMG_20140712_…``), else the oldest file date of any copy (marked *estimated*),
  else ``_Undated``.
* A folder with no meaningful name (``DCIM/100MSDCF``) becomes ``2009-12 camera
  import``, or ``_Undated/<drive> 100MSDCF`` when nothing dates it.
* Two different folders that would get the same name are told apart by their drive's
  name: ``Christmas 2009 (Old laptop)``.

**By date** puts every photo in ``<year>/<year>-<month>``; **by origin** keeps the
drive and the path, like other files.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from archivist.plan.names import safe_name

LAYOUTS = ("folder", "date", "origin")
UNDATED = "_Undated"

NOISE = {
    "users", "documents and settings", "home", "my documents", "documents", "my pictures", "pictures",
    "my photos", "photos", "images", "my images", "picture", "fotos", "bilder", "photographs", "my pics", "pics",
    "backup", "backups", "old backup", "dcim", "camera", "camera roll", "camera uploads", "mp_root", "avchd",
    "private", "bdmv", "stream", "new folder", "untitled folder", "neuer ordner", "nouveau dossier",
    "desktop", "downloads", "onedrive", "dropbox", "google drive", "icloud photos", "icloud drive", "misc",
    "temp", "tmp", "stuff", "import", "imports", "imported", "sd card", "memory card", "video", "videos",
    "movies", "my videos", "my movies", "100media", "originals", "masters", "media", "files", "data",
}
USER_PARENTS = {"users", "documents and settings", "home"}
_DCF = re.compile(r"^\d{3}[a-z0-9_]{5}$", re.I)
_YEAR_ONLY = re.compile(r"^(19[89]\d|20\d\d)$")
_NUMBERS = re.compile(r"^[\d\s._()-]+$")
_NEW_FOLDER = re.compile(r"^(new folder|untitled folder)( \(\d+\)| \d+)?$", re.I)
_COPY_OF = re.compile(r"^(copy of|copy \(\d+\) of|kopie von|copie de)\s+", re.I)
_COPY_SUFFIX = re.compile(r"(\s+-\s+copy(\s*\(\d+\))?|\s+copy|\s+\(\d+\))$", re.I)
YEAR_IN = re.compile(r"(?<!\d)(19[89]\d|20\d\d)(?!\d)")
_FILE_DATE = re.compile(r"(?<!\d)(19[89]\d|20\d\d)[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])(?!\d)")
_EXIF = re.compile(r"^\s*(\d{4})[-:/](\d{2})")
_DATE_NAME = re.compile(r"^(19[89]\d|20\d\d)[-_. ](0[1-9]|1[0-2])([-_. ](0[1-9]|[12]\d|3[01]))?\b")
MIN_YEAR = 1985


def max_year() -> int:
    from datetime import date
    return date.today().year + 1


def file_date(name: str) -> tuple[int, int] | None:
    """A date in a file name: IMG_20140712_134510, 2014-07-12 13.45.10, IMG-20140712-WA0001."""
    m = _FILE_DATE.search(name)
    if not m:
        return None
    y, mo = int(m.group(1)), int(m.group(2))
    return (y, mo) if MIN_YEAR <= y <= max_year() else None


def stamp_date(text: str | None) -> tuple[int, int] | None:
    """A camera or container timestamp: '2009:12:25 10:00:00' or '2009-12-25T10:00:00'."""
    if not text:
        return None
    m = _EXIF.match(str(text))
    if not m:
        return None
    y, mo = int(m.group(1)), int(m.group(2))
    if not (MIN_YEAR <= y <= max_year() and 1 <= mo <= 12):
        return None
    return y, mo


def mtime_date(ns: int | None) -> tuple[int, int] | None:
    if not ns or ns <= 0:
        return None
    from datetime import datetime, timezone
    try:
        d = datetime.fromtimestamp(ns / 1e9, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return (d.year, d.month) if MIN_YEAR <= d.year <= max_year() else None


def is_noise(seg: str, prev: str | None = None) -> bool:
    s = seg.strip().casefold()
    if _DATE_NAME.match(s):
        return False                  # '2009-12-25', '2009-12': a dated folder is a name
    if not s or s in NOISE or _DCF.match(s) or _YEAR_ONLY.match(s) or _NUMBERS.match(s) or _NEW_FOLDER.match(s):
        return True
    return prev is not None and prev.strip().casefold() in USER_PARENTS     # Users/<name>


def tidy(seg: str) -> str:
    """'Copy of Christmas 2009 - Copy (2)' -> 'Christmas 2009'"""
    s = _COPY_OF.sub("", seg.strip())
    prev = None
    while prev != s:
        prev, s = s, _COPY_SUFFIX.sub("", s).strip()
    return s or seg.strip()


@dataclass(slots=True)
class Entry:
    """One photo or camera video to place."""
    key: int                      # the caller's id
    vol: int
    label: str                    # the drive's folder name in the archive
    parts: list[str]              # its folder, after merges, relative to the drive's root
    date: tuple[int, int] | None  # camera time or a date in its name
    mdate: tuple[int, int] | None  # the oldest file date of any copy
    camera: bool = False
    unit: int | None = None       # photos with companions share one
    cid: int | None = None        # its content


@dataclass
class Group:
    vol: int
    root: tuple                   # the folder's path that names it ('' parts: no meaningful name)
    named: bool
    entries: list = field(default_factory=list)
    year: str = ""
    estimated: bool = False
    folder: list = field(default_factory=list)   # e.g. ['Photos', '2009', 'Christmas 2009']
    pinned: bool = False


def _choose_roots(entries: list[Entry]) -> dict[int, tuple]:
    """For each entry, the folder that names it: (vol, path parts up to it, named?)."""
    flags = {}
    years: dict[tuple, Counter] = defaultdict(Counter)
    direct: set[tuple] = set()
    for e in entries:
        f = [not is_noise(p, e.parts[i - 1] if i else None) for i, p in enumerate(e.parts)]
        flags[e.key] = f
        mi = [i for i, ok in enumerate(f) if ok]
        if mi:
            direct.add((e.vol, tuple(e.parts[:mi[-1] + 1])))
        for i in mi:
            if e.date:
                years[(e.vol, tuple(e.parts[:i + 1]))][e.date[0]] += 1

    def spans(p: tuple) -> bool:
        c = years.get(p)
        if not c:
            return False
        total = sum(c.values())
        return sum(1 for n in c.values() if n >= max(2, 0.1 * total)) > 1

    out = {}
    for e in entries:
        mi = [i for i, ok in enumerate(flags[e.key]) if ok]
        if not mi:
            out[e.key] = (e.vol, tuple(e.parts), False)
            continue
        chosen = mi[-1]
        for i in mi:
            p = (e.vol, tuple(e.parts[:i + 1]))
            if YEAR_IN.search(e.parts[i]) or p in direct or i == mi[-1] or not spans(p):
                chosen = i
                break
        out[e.key] = (e.vol, tuple(e.parts[:chosen + 1]), True)
    return out


def _majority(dates: list[tuple[int, int]]) -> tuple[int, int] | None:
    if not dates:
        return None
    y = Counter(d[0] for d in dates).most_common(1)[0][0]
    m = Counter(d[1] for d in dates if d[0] == y).most_common(1)[0][0]
    return y, m


def _seg(s: str) -> str:
    return safe_name(s, 120)[0]


def by_folder(entries: list[Entry], pinned: dict[int, list[str]] | None = None,
              taken: set[str] | None = None) -> tuple[dict[int, list[str]], list[Group]]:
    """Folder parts (under the archive's root) for each entry, and the groups made.

    ``pinned`` gives, for entries already in the archive, the folder their group is in
    there (so new photos join it); ``taken`` holds other photo folders already in the
    archive (casefold), which new groups must not take over."""
    pinned = pinned or {}
    roots = _choose_roots(entries)
    groups: dict[tuple, Group] = {}
    for e in entries:
        vol, root, named = roots[e.key]
        g = groups.get((vol, root))
        if g is None:
            g = groups[(vol, root)] = Group(vol, root, named)
        g.entries.append(e)
    for g in groups.values():
        dated = [e.date for e in g.entries if e.date]
        label = g.entries[0].label
        if g.named:
            name = _seg(tidy(g.root[-1]))
            y = YEAR_IN.findall(g.root[-1])
            if not y:
                for seg in reversed(g.root[:-1]):
                    y = YEAR_IN.findall(seg)
                    if y:
                        break
            if y:
                g.year = y[-1]
            elif dated:
                g.year = str(_majority(dated)[0])
            else:
                md = [e.mdate for e in g.entries if e.mdate]
                if md:
                    g.year, g.estimated = str(min(md)[0]), True
            g.folder = ["Photos", g.year or UNDATED, name]
        else:
            when = _majority(dated)
            if not when:
                md = [e.mdate for e in g.entries if e.mdate]
                if md:
                    when, g.estimated = min(md), True
            last = g.root[-1] if g.root else label
            camera = any(e.camera for e in g.entries)
            if when:
                g.year = str(when[0])
                kind = "camera import" if camera else last
                g.folder = ["Photos", g.year, _seg(f"{when[0]}-{when[1]:02} {kind}")]
            else:
                g.folder = ["Photos", UNDATED, _seg(f"{label} {last}" if g.root else label)]
    # Folders already in the archive stay where they are; the rest take their names in order.
    used: dict[str, tuple] = {}
    for t in taken or ():
        used[t] = ("archive",)
    order = sorted(groups.values(), key=lambda g: (not any(e.key in pinned for e in g.entries), g.vol, g.root))
    for g in order:
        votes = Counter(tuple(pinned[e.key]) for e in g.entries if e.key in pinned)
        if votes:
            g.folder, g.pinned = list(votes.most_common(1)[0][0]), True
            used["/".join(g.folder).casefold()] = (g.vol, g.root)
            continue
        base = g.folder[-1]
        label = g.entries[0].label
        cand, k = base, 1
        while used.get("/".join(g.folder[:-1] + [cand]).casefold(), (g.vol, g.root)) != (g.vol, g.root):
            k += 1
            cand = _seg(f"{base} ({label})" if k == 2 else f"{base} ({label} {k - 1})")
        g.folder[-1] = cand
        used["/".join(g.folder).casefold()] = (g.vol, g.root)
    out = {}
    for g in groups.values():
        for e in g.entries:
            below = [_seg(p) for p in e.parts[len(g.root):]] if g.named else []
            out[e.key] = g.folder + below
    return out, list(groups.values())


def by_date(entries: list[Entry]) -> dict[int, list[str]]:
    unit_dates: dict[int, tuple] = {}
    for e in entries:
        if e.unit and e.date:
            unit_dates[e.unit] = min(unit_dates.get(e.unit, e.date), e.date)
    out = {}
    for e in entries:
        d = unit_dates.get(e.unit) if e.unit else None
        d = d or e.date or e.mdate
        if d:
            out[e.key] = ["Photos", str(d[0]), f"{d[0]}-{d[1]:02}"]
        else:
            out[e.key] = ["Photos", UNDATED, e.label] + [_seg(p) for p in e.parts]
    return out


def by_origin(entries: list[Entry]) -> dict[int, list[str]]:
    return {e.key: ["Photos", e.label] + [_seg(p) for p in e.parts] for e in entries}
