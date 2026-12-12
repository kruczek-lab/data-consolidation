"""Recognising a volume you've registered before, without writing anything to it.

Evidence, from strongest to weakest: the filesystem's own ID (strong for NTFS, ext4,
HFS+; weak for FAT/exFAT, which only have 8 hex digits), the GPT partition ID, the
disk's serial number (when the USB bridge reports a real one), size and position,
the label, and a fingerprint of the top-level folder listing. When the evidence is
weak or points at more than one registered volume, you're asked to confirm.
"""

from __future__ import annotations

import hashlib
import os
import re

from archivist.util import decode_name

MAX_NAMES = 300
BOGUS_SERIALS = {"0", "00000000", "000000000000", "0000000000000000", "123456789", "1234567890",
                 "123456789abc", "aaaaaaaaaaaa", "ffffffffffff", "none", "unknown", "default string"}


def serial_trusted(serial: str | None) -> bool:
    s = (serial or "").strip().lower()
    if len(s) < 6 or s in BOGUS_SERIALS:
        return False
    if len(set(s)) <= 2:          # 000000000001, 111111111111, ...
        return False
    return True


def strong_fs_uuid(fstype: str, uuid: str) -> bool:
    if not uuid:
        return False
    if (fstype or "").lower() in ("vfat", "msdos", "exfat"):
        return False
    return len(re.sub(r"[^0-9a-fA-F]", "", uuid)) >= 16


def root_listing(mount_path: str, max_depth: int = 3, cap: int = 400) -> dict:
    """Names (and sizes for files) in the first few folder levels, as a hash and a sample.

    Going a few levels down matters for camera cards: two cards with the same 8-digit
    serial both have DCIM/ and MISC/ at the top, but different photos inside.
    """
    entries: list[str] = []
    queue: list[tuple[bytes, str, int]] = [(os.fsencode(mount_path), "", 1)]
    while queue and len(entries) < cap:
        base, prefix, depth = queue.pop(0)
        try:
            with os.scandir(base) as it:
                items = sorted(it, key=lambda e: e.name)
        except OSError:
            if depth == 1:
                return {"hash": "", "names": [], "count": 0}
            continue
        for e in items:
            if len(entries) >= cap:
                break
            name = prefix + decode_name(e.name)
            try:
                if e.is_dir(follow_symlinks=False):
                    entries.append(name + "/")
                    if depth < max_depth:
                        queue.append((e.path, name + "/", depth + 1))
                else:
                    entries.append(f"{name}:{e.stat(follow_symlinks=False).st_size}")
            except OSError:
                entries.append(name + "?")
    entries.sort()
    h = hashlib.sha256("\n".join(entries).encode()).hexdigest()[:32]
    return {"hash": h, "names": entries[:MAX_NAMES], "count": len(entries)}


# What a freshly formatted disk can hold without anything of yours on it: what Windows,
# macOS and mkfs put there, and the litter a file manager leaves behind.
NOT_YOURS = {n.lower() for n in ("System Volume Information", "$RECYCLE.BIN", "RECYCLER", "lost+found", ".Trashes",
                                 ".Spotlight-V100", ".fseventsd", ".TemporaryItems", "$Extend", ".DS_Store",
                                 "desktop.ini", "Thumbs.db")}


def contents(fp: dict) -> list[str] | None:
    """What's at the top of a new drive besides system folders, from its listing.

    [] for a blank disk; None if the drive couldn't be listed, so blank can't be told.
    """
    if not fp.get("listing_hash"):
        return None
    names = fp.get("listing_names") or []
    out: list[str] = []
    for n in names:
        top, sep, _ = n.partition("/")
        name = top + "/" if sep else top[:-1] if top.endswith("?") else top.rsplit(":", 1)[0]
        bare = name.rstrip("/")
        if bare.lower() in NOT_YOURS or bare.startswith(".Trash-") or name in out:
            continue
        out.append(name)
    if (fp.get("listing_count") or 0) > len(names):
        out.append("…")     # the sample stops early: a blank disk never has that much in its system folders
    return out


def not_blank(fp: dict, what: str) -> str:
    """Why a new drive can't become ``what`` (an archive or second-copy disk), or '' if it's blank."""
    found = contents(fp)
    if found is None:
        return (f"Archivist couldn't look inside this drive, so it can't tell whether it's blank. Only a blank disk "
                f"can become {what}: format it (section 8 of the setup guide), then unplug it and plug it back in.")
    if not found:
        return ""
    items = [f for f in found if f != "…"]
    if not items:
        shown = "more on it than a newly formatted disk has"
    elif "…" in found:
        shown = ", ".join(items[:3]) + " and more"
    else:
        shown = ", ".join(items[:3]) + (f" and {len(items) - 3} more" if len(items) > 3 else "")
    return (f"This drive isn't blank: it has {shown}. Only a blank disk can become {what}, so nothing on it is "
            f"mixed into the archive or written over. If nothing on it matters, format it (section 8 of the "
            f"setup guide), then unplug it and plug it back in. If it holds old files, register it as a source.")


def fingerprint(info, listing: dict) -> dict:
    return {
        "fstype": info.fstype, "fs_uuid": info.uuid, "part_uuid": info.partuuid, "fs_label": info.label,
        "size": info.size, "part_offset": info.part_offset, "part_number": info.part_number,
        "disk_serial": info.serial, "disk_model": info.model, "disk_size": info.disk_size, "ptuuid": info.ptuuid,
        "listing_hash": listing.get("hash", ""), "listing_names": listing.get("names", []),
        "listing_count": listing.get("count", 0),
    }


def _jaccard(a: list[str], b: list[str]) -> float:
    sa, sb = set(a), set(b)
    if not sa and not sb:
        return 1.0
    return len(sa & sb) / max(1, len(sa | sb))


def score(new: dict, old: dict) -> tuple[int, list[str], list[str]]:
    """(score, reasons for, reasons against)."""
    s = 0
    pro: list[str] = []
    con: list[str] = []
    fstype = new.get("fstype") or old.get("fstype")
    if new.get("fs_uuid") and new.get("fs_uuid") == old.get("fs_uuid"):
        if strong_fs_uuid(fstype, new["fs_uuid"]):
            s += 50
            pro.append("same filesystem ID")
        else:
            s += 20
            pro.append("same 8-digit volume serial (these can repeat)")
    elif new.get("fs_uuid") and old.get("fs_uuid"):
        s -= 40
        con.append("different filesystem ID")
    if new.get("part_uuid") and new.get("part_uuid") == old.get("part_uuid"):
        s += 20
        pro.append("same partition ID")
    if new.get("size") and new.get("size") == old.get("size"):
        s += 10
        pro.append("same size")
    elif new.get("size") and old.get("size"):
        s -= 30
        con.append("different size")
    if new.get("fstype") and old.get("fstype") and new["fstype"] != old["fstype"]:
        s -= 30
        con.append("different filesystem type")
    if new.get("part_offset") is not None and new.get("part_offset") == old.get("part_offset"):
        s += 5
    if new.get("fs_label") and new.get("fs_label") == old.get("fs_label"):
        s += 5
    if serial_trusted(new.get("disk_serial")) and new.get("disk_serial") == old.get("disk_serial"):
        s += 20
        pro.append("same disk serial number")
    if new.get("listing_hash") and new.get("listing_hash") == old.get("listing_hash"):
        s += 40 if (new.get("listing_count") or 0) >= 10 else 20
        pro.append("identical folders and files at the top of the drive")
    else:
        j = _jaccard(new.get("listing_names", []), old.get("listing_names", []))
        if j >= 0.8:
            s += 15
            pro.append(f"top-level folders {int(j * 100)}% the same")
        elif j < 0.3 and (new.get("listing_names") or old.get("listing_names")):
            s -= 20
            con.append("different top-level folders")
    return s, pro, con


MATCH = 80        # confident: attach automatically
ASK = 35          # plausible: ask the user


def match(new: dict, candidates: list[dict]) -> dict:
    """candidates: [{"volume_id", "label", "fingerprint"}]. Returns state + ranked list.

    state is "matched" (one confident candidate), "ambiguous" (ask) or "new".
    """
    ranked = []
    for c in candidates:
        sc, pro, con = score(new, c["fingerprint"])
        ranked.append({"volume_id": c["volume_id"], "label": c["label"], "score": sc, "reasons": pro, "against": con})
    ranked.sort(key=lambda r: -r["score"])
    def same_id_and_size(c):
        fp = c["fingerprint"]
        return bool(new.get("fs_uuid")) and fp.get("fs_uuid") == new.get("fs_uuid") and fp.get("size") == new.get("size")

    forced = {c["volume_id"] for c in candidates if same_id_and_size(c)}
    # The same volume ID and size is never treated as a stranger: ask rather than guess.
    plausible = [r for r in ranked if r["score"] >= ASK or r["volume_id"] in forced]
    if plausible and plausible[0]["score"] >= MATCH and (len(plausible) == 1 or plausible[1]["score"] < ASK):
        return {"state": "matched", "volume_id": plausible[0]["volume_id"], "candidates": plausible}
    if plausible:
        return {"state": "ambiguous", "volume_id": None, "candidates": plausible[:5]}
    return {"state": "new", "volume_id": None, "candidates": []}
