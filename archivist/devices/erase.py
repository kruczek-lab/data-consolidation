"""Whether a new drive holds nothing of yours, so it may be erased to become an archive disk.

New drives often come with the maker's software on them (WD Discovery, Seagate's
Start_Here, LaCie Setup Assistant, ...), or formatted in a way an archive disk can't be.
Such a drive can be erased from the Drives page and formatted as NTFS. Only when
everything on it is known: the whole listing was read, every top-level name is one a
maker puts there (or what formatting leaves), nothing inside those is a photo, song,
video or document, trash folders and lost+found are empty, little space is used, and
the disk has no other part holding anything. A folder named for backups never counts
as the maker's. Anything else is never offered: the card says what's on it instead.

The same check runs three times: for the card, in the worker just before asking, and in
the root helper, on a listing it makes itself, before it erases anything.
"""

from __future__ import annotations

import os
import re

from archivist.devices.identity import NOT_YOURS

USED_MAX = 2 * 1024 ** 3          # a maker's software takes far less; a drive with more on it isn't new
SIDE_MAX = 1024 ** 3              # EFI and Microsoft reserved partitions next to it
SIDE_TYPES = {"c12a7328-f81f-11d2-ba4b-00a0c93ec93b", "e3c9e316-0b5c-4db8-817d-f92df00215ae", "0xef"}
TRASH = {"$recycle.bin", "recycler", ".trashes", "lost+found"}
TRASH_LITTER = {"desktop.ini", ".ds_store"}
EXTENSIONS = {"exe", "msi", "app", "dmg", "pkg", "mpkg", "zip", "pdf", "txt", "htm", "html", "rtf", "url", "inf",
              "ico", "icns", "png", "bmp", "ini", "xml", "plist"}

INSTALLERS = {"exe", "msi", "app", "dmg", "pkg", "mpkg", "zip"}
# What people keep: never part of a maker's software, wherever it is on the drive.
PERSONAL = {"jpg", "jpeg", "heic", "heif", "cr2", "cr3", "nef", "arw", "orf", "rw2", "raf", "dng", "mp3", "flac",
            "m4a", "aac", "ogg", "wav", "wma", "aif", "aiff", "mov", "mp4", "m4v", "avi", "mkv", "wmv", "mts", "3gp",
            "doc", "docx", "xls", "xlsx", "ppt", "pptx", "odt", "ods", "pages", "numbers", "key", "pst", "psd"}

_P = r"( (for )?(win|windows|pc|mac|macos|macintosh|osx|android))?( v?\d[\d.]*)?"
# A maker's name with a word that says it's their software: "Install Western Digital Software
# for Mac", "SeagateToolkit", "Toshiba Storage Utilities". A name alone ("Seagate") isn't enough.
_BRAND = (r"(wd|western digital|seagate|lacie|toshiba|samsung|sandisk|crucial|lexar|kingston|maxtor|hgst|"
          r"g ?technology|g ?drive|buffalo|transcend|adata|pny|verbatim|intenso|freecom)")
_SOFT = (r"(software|apps?|tools?|toolkit|utilit(y|ies)|discovery|dashboard|assistant|manager|setup|installer|"
         r"drivers?)")
MAKER = [re.compile(f"^(?:{p})$") for p in (
    r"((install|setup|get) )?" + _BRAND + r"( [a-z0-9]+){0,2} ?" + _SOFT + r"( (setup|installer))?" + _P,
    r"(install )?paragon ntfs( (driver|for mac(os)?))?( (setup|installer))?( v?\d[\d.]*)?",
    r"autorun",
    r"start here" + _P,
    r"(install )?wd discovery" + _P + r"( (setup|installer))?",
    r"wd apps?( (setup|installer))?" + _P,
    r"wd (smartware|backup|security|drive utilities|unlocker|quick view|sync)( (setup|installer))?" + _P,
    r"seagate (dashboard|toolkit|backup plus|manager|sync|setup)( (setup|installer))?" + _P,
    r"toolkit (setup|installer)" + _P,
    r"lacie (setup assistant|toolkit|desktop manager|private public)" + _P,
    r"(toshiba )?storage (diagnostic tool|utilities|security software|backup software)" + _P,
    r"toshiba (canvio backup|password utility|backup utility)" + _P,
    r"samsung ?portable ?ssd( software)?( (setup|installer))?" + _P,
    r"samsung magician( (setup|installer))?" + _P,
    r"sandisk ?secure ?access(v\d+)?( (setup|installer|manual|user manual))?" + _P,
    r"sandisk memory zone( (setup|installer))?" + _P,
    r"crucial (storage executive|portable ssd)( (setup|installer))?" + _P,
    r"(user|owners?|quick start|quick install|installation|product) (manual|guide)s?",
    r"(limited )?warranty( (information|statement|card|policy))?",
    r"(end user )?licen[cs]e( agreement)?|eula",
    r"read ?me( first)?",
    r"(register( your)?( (drive|product|device))?|(product )?registration)( online)?",
    r"safety (information|instructions)|getting started",
)]


def _norm(name: str) -> str:
    """Lower case, separators as single spaces, without a known extension: 'Start_Here_Win.exe' → 'start here win'."""
    base, dot, ext = name.rpartition(".")
    if dot and base and ext.lower() in EXTENSIONS:
        name = base
    return re.sub(r"[\s_\-]+", " ", name.lower()).strip()


def is_makers(name: str, is_dir: bool = False) -> bool:
    """A top-level name a drive maker (or formatting) puts on a new drive."""
    if name.startswith("._"):                      # macOS's shadow file for another name
        name = name[2:]
    if name.lower() in NOT_YOURS:
        return True
    if not is_dir and name.lower().endswith(".url"):
        return True                                # a link to the maker's site
    n = _norm(name)
    if "backup" in n and _ext(name) not in INSTALLERS:
        return False                               # "WD Backup" is where backup software keeps your files
    return any(p.match(n) for p in MAKER)


def _ext(name: str) -> str:
    base, dot, ext = name.rpartition(".")
    return ext.lower() if dot and base else ""


def _entries(names: list[str]) -> list[tuple[list[str], str]]:
    """Listing entries as (path parts, kind): kind is dir, file or unreadable."""
    out = []
    for n in names:
        if n.endswith("/"):
            out.append((n[:-1].split("/"), "dir"))
        elif n.endswith("?"):
            out.append((n[:-1].split("/"), "unreadable"))
        else:
            out.append((n.rpartition(":")[0].split("/"), "file"))
    return out


def _is_trash(top: str) -> bool:
    t = top.lower()
    return t in TRASH or t.startswith(".trash-")


def used_bytes(mount_path: str | None) -> int | None:
    """Space used on a mounted filesystem, or None if it can't be told."""
    if not mount_path:
        return None
    try:
        st = os.statvfs(mount_path)
    except OSError:
        return None
    return max(0, (st.f_blocks - st.f_bfree) * st.f_frsize)


def name_list(items: list[str], limit: int = 3) -> str:
    shown = ", ".join(items[:limit])
    return shown + (f" and {len(items) - limit} more" if len(items) > limit else "")


def check(fp: dict, used: int | None, siblings: list[dict] = ()) -> dict:
    """Can this drive be erased? fp: its fingerprint (listing_hash, listing_names, listing_count).
    used: bytes used on it. siblings: the disk's other partitions, as {kname, parttype, size}.

    Returns {"ok", "found": what's at the top (for the card), "why": why not, if not}, and
    "theirs": the names that aren't a maker's, when that's why.
    """
    from archivist.util import human_bytes
    names = fp.get("listing_names") or []
    if not fp.get("listing_hash"):
        return {"ok": False, "found": [], "why": "Archivist couldn't look inside it, so it can't tell what's on it."}
    entries = _entries(names)
    found: list[str] = []
    theirs: list[str] = []
    tops = [(parts[0], kind) for parts, kind in entries if len(parts) == 1]
    tops.sort(key=lambda t: (t[1] != "dir", t[0].casefold()))         # folders first, as the card shows them
    for name, kind in tops:
        top = name + ("/" if kind == "dir" else "")
        if name.lower() not in NOT_YOURS and not _is_trash(name) and top not in found:
            found.append(top)
        if kind != "unreadable" and not _is_trash(name) and not is_makers(name, kind == "dir") and top not in theirs:
            theirs.append(top)
    for parts, kind in entries:                    # a photo or a document inside the maker's folder is yours
        if (len(parts) > 1 and kind == "file" and not _is_trash(parts[0])
                and parts[0].lower() not in NOT_YOURS and parts[0] + "/" not in theirs
                and _ext(parts[-1]) in PERSONAL):
            theirs.append("/".join(parts))
    for name, kind in tops:
        if kind == "unreadable":
            return {"ok": False, "found": found, "why": f"Part of it couldn't be read ({name})."}
    if (fp.get("listing_count") or 0) > len(names):
        return {"ok": False, "found": found, "why": "It has more on it than a new drive comes with."}
    if theirs:
        return {"ok": False, "found": found, "theirs": theirs, "why": f"It has files of its own: {name_list(theirs)}."}
    for parts, kind in entries:
        if len(parts) > 1 and _is_trash(parts[0]):
            empty = parts[0].lower() != "lost+found" and (
                (kind == "dir" and len(parts) == 2) or (kind == "file" and parts[-1].lower() in TRASH_LITTER))
            if not empty:
                where = "lost+found" if parts[0].lower() == "lost+found" else "trash"
                return {"ok": False, "found": found, "why": f"Its {where} has files in it."}
        elif kind == "unreadable":
            return {"ok": False, "found": found, "why": f"Part of it couldn't be read ({'/'.join(parts)})."}
    if used is None:
        return {"ok": False, "found": found, "why": "Archivist couldn't tell how much is on it."}
    if used > USED_MAX:
        return {"ok": False, "found": found,
                "why": f"It has {human_bytes(used)} on it, more than a maker's software takes."}
    for s in siblings:
        if (s.get("parttype") or "").lower() not in SIDE_TYPES or (s.get("size") or 0) > SIDE_MAX:
            return {"ok": False, "found": found,
                    "why": f"The disk has another part ({s.get('label') or s.get('kname')}), which erasing would delete too."}
    return {"ok": True, "found": found, "why": ""}


def registered_on_disk(conn, info: dict) -> str | None:
    """The name of a drive you've registered that's on this disk (by its partition table's ID or
    its serial number), or None. Such a disk is never erased."""
    row = conn.execute(
        "SELECT v.label FROM volume v JOIN disk d ON d.id=v.disk_id WHERE (d.ptuuid <> '' AND d.ptuuid=? "
        "AND d.size_bytes=?) OR (d.serial_trusted=1 AND d.serial=? AND d.model=? AND d.size_bytes=?) LIMIT 1",
        (info.get("ptuuid") or "", info.get("disk_size") or 0, info.get("serial") or "", info.get("model") or "",
         info.get("disk_size") or 0)).fetchone()
    if row is None and info.get("uuid"):
        row = conn.execute("SELECT label FROM volume WHERE fs_uuid=? LIMIT 1", (info["uuid"],)).fetchone()
    return row[0] if row else None


def fs_label(label: str) -> str:
    """The disk's name as an NTFS volume label: plain characters, at most 32."""
    return re.sub(r"[^\w .-]", "", label, flags=re.ASCII).strip()[:32] or "Archive"
