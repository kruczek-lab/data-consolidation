"""The archive disks: the destination and, once you register one, the mirror (a second
copy of the archive, best kept somewhere else).

Both are written only through a :class:`DestWriter` that refuses every source drive's
folder (and, for the mirror, the destination's), and only while dry run is off.
"""

from __future__ import annotations

import errno
import os

from archivist import db, settings
from archivist.catalog import log_event
from archivist.helper.service import HelperError
from archivist.jobs.context import RECHECK_DELAY, JobContext, JobStopped
from archivist.safety.io import DestWriter

ROLES = ("destination", "mirror")
SUPERSEDED = "_Archivist/superseded"
# Archivist's own folders that aren't part of the archive's ledger: rotated catalog backups.
OWN_UNLISTED = ("_Archivist/catalog-backups/", "_Archivist/logs/")
# Folders filesystems and operating systems keep at the top of a disk.
SYSTEM_DIRS = {"System Volume Information", "$RECYCLE.BIN", "RECYCLER", "lost+found", ".Trashes", ".Spotlight-V100",
               ".fseventsd", ".TemporaryItems", "$Extend"}
GONE = {errno.ENOENT, errno.ENOTCONN, errno.ENODEV, errno.ENXIO, errno.ESHUTDOWN, errno.EIO}

_COLS = ("SELECT v.id AS volume_id, v.label, v.role, v.size_bytes, v.fs_type, a.kname, a.dev_path, a.mount_path "
         "FROM volume v LEFT JOIN attached_device a ON a.volume_id=v.id AND a.match_state=v.role ")


def disk(conn, role: str) -> dict | None:
    """The registered disk with this role, and where it's mounted if it's connected."""
    return db.fetch_one(conn, _COLS + "WHERE v.role=? ORDER BY v.id LIMIT 1", (role,))


def by_volume(conn, vid: int) -> dict | None:
    return db.fetch_one(conn, _COLS + "WHERE v.id=? AND v.role IN ('destination', 'mirror')", (vid,))


def all_disks(conn) -> list[dict]:
    return [d for d in (disk(conn, r) for r in ROLES) if d]


def connected(d: dict | None) -> bool:
    return bool(d and d.get("mount_path") and os.path.isdir(d["mount_path"]))


def name(d: dict) -> str:
    """“Archive”, or “Archive copy” (the second copy)."""
    return f"“{d['label']}”" if d["role"] == "destination" else f"the second copy “{d['label']}”"


def source_areas(conn, cfg) -> list[str]:
    paths = [str(cfg.source_root)]
    paths += [r[0] for r in conn.execute("SELECT mount_path FROM attached_device WHERE match_state='matched' "
                                         "AND mount_path IS NOT NULL")]
    return paths


def writer_for(ctx: JobContext, d: dict) -> DestWriter:
    """A writer for this archive disk that can't touch a source drive, nor the other archive disk."""
    if not connected(d):
        raise JobStopped("archive_disconnected", f"{name(d)[0].upper()}{name(d)[1:]} isn't connected.")
    forbidden = source_areas(ctx.conn, ctx.cfg)
    for other in all_disks(ctx.conn):
        if other["volume_id"] != d["volume_id"] and other.get("mount_path"):
            forbidden.append(other["mount_path"])
    return DestWriter(d["mount_path"], forbidden=forbidden)


def still_there(conn, d: dict, writer: DestWriter) -> bool:
    now = by_volume(conn, d["volume_id"])
    if not connected(now) or os.path.realpath(now["mount_path"]) != writer.root:
        return False
    try:
        writer.check_mounted()
        os.listdir(writer.root)
    except OSError:
        return False
    return True


def failure(ctx: JobContext, d: dict, writer: DestWriter, e: OSError, what: str) -> JobStopped:
    """What a write or read error on an archive disk means for the job."""
    who = name(d)
    if e.errno == errno.ENOSPC:
        return JobStopped("archive_full", f"{who[0].upper()}{who[1:]} is full.")
    if e.errno in GONE:
        ctx.sleep(RECHECK_DELAY)
        if not still_there(ctx.conn, d, writer):
            return JobStopped("archive_disconnected", f"{who[0].upper()}{who[1:]} was disconnected.")
    if e.errno == errno.EROFS:
        return JobStopped("archive_errors", f"{who[0].upper()}{who[1:]} switched to read-only, which usually means "
                          "its filesystem needs checking (chkdsk in Windows).")
    return JobStopped("archive_errors", f"{what} on {who} failed: {e.strerror or e}.")


def flush(ctx: JobContext, d: dict) -> None:
    """Drop the disk's cached blocks, so what's read next comes from the disk itself."""
    if ctx.helper is None or not hasattr(ctx.helper, "flush_destination") or not d.get("dev_path"):
        return
    try:
        ctx.helper.flush_destination(d["dev_path"])
    except HelperError as e:
        log_event(ctx.conn, "warn", "flush_failed", f"Couldn't empty the cache of {name(d)} before reading it back "
                  f"({e}). Files are still read back, but some reads may come from memory.", job_id=ctx.job_id,
                  dedup_key=f"flush:{ctx.job_id}")


def need_writing_allowed(conn) -> None:
    if settings.get(conn, "dry_run"):
        raise JobStopped("dry_run", "Dry run is on, so nothing is written to the archive disks. Start copying on the "
                                    "Plan page switches it off.")


def listed(path: str) -> bool:
    """A path Archivist keeps track of (anything but its rotated backups and logs)."""
    return not path.startswith(OWN_UNLISTED)
