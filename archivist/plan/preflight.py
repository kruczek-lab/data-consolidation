"""Pre-flight checks: what to know, or fix, before the plan is approved.

Each check has a level: ``error`` stops the plan from being approved, ``warn`` is worth a look, ``info`` is for the record. Every one says in plain
words what it means and what to do.
"""

from __future__ import annotations

import sqlite3

from archivist import settings
from archivist.catalog import NOT_CONTENT
from archivist.safety import io as safety_io
from archivist.util import human_bytes

NC = int(NOT_CONTENT)
LEVELS = {"error": 0, "warn": 1, "info": 2, "ok": 3}


def _n(n: int, one: str, many: str | None = None) -> str:
    return f"{n:,} {one if n == 1 else (many or one + 's')}"


def free_space(path: str) -> tuple[int, int] | None:
    """(free bytes, size in bytes) of the filesystem at ``path``."""
    try:
        return safety_io.fs_space(path)
    except OSError:
        return None


def margin(conn: sqlite3.Connection, size: int) -> int:
    pct = float(settings.get(conn, "dest_margin_percent"))
    gb = float(settings.get(conn, "dest_margin_gb"))
    return int(size * pct / 100 + gb * 1e9)


def space(conn: sqlite3.Connection, summary: dict) -> dict:
    """How many archive disks the plan needs, against the ones registered."""
    from archivist.archive import pack
    from archivist.plan.build import destinations
    need = max((d["no"] for d in summary.get("disks") or []), default=0)
    have = destinations(conn)
    adds = summary.get("new_bytes", 0)
    size = human_bytes(pack.new_disk_bytes(conn))
    if not have:
        return {"key": "space", "level": "warn", "title": "No archive disk yet",
                "text": f"This plan adds {human_bytes(adds)}: about {_n(max(need, 1), 'archive disk')} of {size}. "
                        "Register a blank disk on the Drives page (a newly connected drive, then Use for the archive). "
                        "The plan can be approved now; copying asks for each disk when it needs it."}
    names = ", ".join(f"“{d['label']}”" for d in have[:need]) if need else f"“{have[0]['label']}”"
    if need <= len(have):
        return {"key": "space", "level": "ok", "title": "Fits on your archive disks",
                "text": f"This plan adds {human_bytes(adds)}, on {names}."}
    more = need - len(have)
    return {"key": "space", "level": "info", "title": f"{_n(more, 'more archive disk')} needed",
            "text": f"This plan adds {human_bytes(adds)}, across {_n(need, 'archive disk')} (disks still to add are "
                    f"taken to be {size}, like the last one or as Settings says). You have {len(have)}. Copying asks "
                    "for a blank disk when it needs the next one. Register a disk of another size, or change the size "
                    "in Settings, and the plan is laid out on the disks again, even once it's approved."}


def too_big(summary: dict) -> dict | None:
    n = summary.get("too_big", 0)
    if not n:
        return None
    return {"key": "too_big", "level": "warn", "title": f"{_n(n, 'file')} bigger than a whole archive disk",
            "text": f"Files are never split between disks, so these can't be copied to disks this size (the biggest is "
                    f"{human_bytes(summary.get('too_big_bytes', 0))}). They stay on the old drives and the report lists "
                    "them as not copied. If your archive disks are larger, set their size in Settings (Archive disks) "
                    "and the plan is made again.",
            "count": n, "examples": summary.get("too_big_examples", [])}


def checks(conn: sqlite3.Connection, b, summary: dict) -> list[dict]:
    out = [space(conn, summary)]
    big = too_big(summary)
    if big:
        out.append(big)
    lo, lob = summary["left_out"], summary["left_out_bytes"]

    rows = conn.execute(
        "SELECT v.label, count(*), coalesce(sum(f.size), 0) FROM file f JOIN volume v ON v.id=f.volume_id "
        "WHERE v.role='source' AND (f.flags & ?)=0 AND f.hash_state='none' AND f.content_id IS NULL "
        "GROUP BY v.id ORDER BY v.label", (NC,)).fetchall()
    if rows:
        out.append({"key": "not_hashed", "level": "warn", "title": "Some files aren't scanned yet",
                    "text": "These files are listed but haven't been read yet, so they aren't in this plan. "
                            "Finish the scan of each drive, and the plan is rebuilt with them.",
                    "count": sum(r[1] for r in rows),
                    "examples": [f"{r[0]}: {_n(r[1], 'file')} ({human_bytes(r[2])})" for r in rows]})
    n_review = conn.execute("SELECT count(*) FROM dgroup WHERE status='review'").fetchone()[0]
    if n_review:
        out.append({"key": "review", "level": "info", "title": f"{_n(n_review, 'suggestion')} not decided",
                    "text": "Until you decide, both copies are kept, so nothing is lost. Deciding in Review "
                            "can save space, and the plan follows your decisions."})
    if summary["long_paths"]:
        out.append({"key": "long_paths", "level": "warn",
                    "title": f"{_n(summary['long_paths'], 'path')} longer than 250 characters",
                    "text": "Windows Explorer may not open these without long-path support. They're copied as they "
                            "are; shortening a folder's name on the old drive's side isn't possible (it's read-only), "
                            "so rename them in the archive later if needed.",
                    "count": summary["long_paths"], "examples": summary["long_examples"]})
    ren = summary["renamed"]
    words = {"windows": "names Windows doesn't allow (: ? * \" < > | and others) got a _ instead",
             "long": "names too long for NTFS were shortened, keeping the extension",
             "clash": "names that clashed with another (ignoring capitals) got a number, like (2)"}
    titles = {"windows": "{} renamed for Windows", "long": "{} with names shortened",
              "clash": "{} numbered, so no two share a name"}
    for why in ("windows", "long", "clash"):
        if ren.get(why):
            out.append({"key": f"renamed_{why}", "level": "info", "title": titles[why].format(_n(ren[why], 'file')),
                        "text": "In the archive, " + words[why] + ". The manifest lists every original name.",
                        "count": ren[why],
                        "examples": [f"{e['from']} → {e['to']}" for e in summary["renamed_examples"].get(why, [])]})
    if summary["quarantine"]:
        out.append({"key": "quarantine", "level": "info",
                    "title": f"{_n(summary['quarantine'], 'damaged file')} to quarantine",
                    "text": "They have no copy known to be good, so they go to _Quarantine with their original "
                            "path, and QUARANTINE.html there says what's wrong with each."})
    if summary["flagged"]:
        out.append({"key": "flagged", "level": "info", "title": f"{_n(summary['flagged'], 'file')} flagged",
                    "text": "Possibly damaged, with no better copy: they're archived in their usual place and "
                            "listed in the report."})
    if summary["photo_estimated"] or summary["photo_undated"]:
        out.append({"key": "photo_dates", "level": "info", "title": "Photo folders without a clear year",
                    "text": (f"{_n(summary['photo_estimated'], 'folder')} got a year from the files' dates, which "
                             f"can be the date they were copied rather than taken. "
                             f"{_n(summary['photo_undated'], 'folder')} had no date at all and go to "
                             "Photos/_Undated."),
                    "count": summary["photo_estimated"] + summary["photo_undated"]})
    unreadable = lo.get("unreadable", 0) + lo.get("unreadable_format", 0) + lo.get("placeholder", 0)
    if unreadable:
        out.append({"key": "unreadable", "level": "info", "title": f"{_n(unreadable, 'file')} can't be copied",
                    "text": "Unreadable sectors, Windows-encrypted (EFS) or macOS-compressed files, and cloud "
                            "placeholders whose content was never on the drive. The final report lists each one."})
    if lo.get("duplicate"):
        out.append({"key": "duplicates", "level": "info",
                    "title": f"{_n(lo['duplicate'], 'file')} left out as worse copies",
                    "text": f"Each has a better copy that's archived ({human_bytes(lob.get('duplicate', 0))}). "
                            "Identical copies aren't counted here: they're simply archived once."})
    skipped = sum(lo.get(k, 0) for k in ("junk", "system", "trash", "shortcut", "special", "player"))
    if skipped:
        parts = []
        for k, w in (("junk", "system clutter"), ("system", "OS and program files"), ("trash", "in the trash"),
                     ("shortcut", "shortcuts"), ("player", "old music players' files"), ("special", "special files")):
            if lo.get(k):
                parts.append(f"{w}: {lo[k]:,}")
        out.append({"key": "skipped", "level": "info", "title": f"{_n(skipped, 'file')} not archived on purpose",
                    "text": "; ".join(parts) + ". Settings can include trash and old player files."})
    pinned = sum(1 for c in b.cands if c.pinned)
    if pinned:
        out.append({"key": "pinned", "level": "info", "title": f"{_n(pinned, 'file')} already in the archive",
                    "text": "They stay exactly where they are; only what's new is copied."})
    out.sort(key=lambda c: LEVELS[c["level"]])
    return out
