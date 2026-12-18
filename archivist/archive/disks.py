"""The archive disks: the archive's own (one or several, filled in order), and the disks of
its second copy (the mirror), once you register them, best kept somewhere else.

Each archive disk's second copy sits whole on one second-copy disk (volume.copy_on). Every
archive disk is written only through a :class:`DestWriter` that refuses every source drive's
folder and every other archive disk's, and only while dry run is off.
"""

from __future__ import annotations

import errno
import os

from archivist import db, settings
from archivist.catalog import log_event
from archivist.devices import mounts
from archivist.helper.service import HelperError
from archivist.jobs.context import RECHECK_DELAY, JobContext, JobStopped
from archivist.safety import io as safety_io
from archivist.safety.io import PARTIAL_PREFIX, DestWriter
from archivist.util import now_iso

ROLES = ("destination", "mirror")
SUPERSEDED = "_Archivist/superseded"
# The files each archive disk writes about itself (and the whole archive): one of each on every
# disk, so they're not copied from disk to disk; each disk writes its own.
OWN_FILES = ("README.txt", "_Archivist/manifest.csv.gz", "_Archivist/every-file.csv.gz", "_Archivist/report.html",
             "_Quarantine/QUARANTINE.html")
# Archivist's own folders that aren't part of the archive's ledger: rotated catalog backups.
OWN_UNLISTED = ("_Archivist/catalog-backups/", "_Archivist/logs/")
# Folders filesystems and operating systems keep at the top of a disk.
SYSTEM_DIRS = {"System Volume Information", "$RECYCLE.BIN", "RECYCLER", "lost+found", ".Trashes", ".Spotlight-V100",
               ".fseventsd", ".TemporaryItems", "$Extend"}
GONE = {errno.ENOENT, errno.ENOTCONN, errno.ENODEV, errno.ENXIO, errno.ESHUTDOWN, errno.EIO}
DENIED = {errno.EACCES, errno.EPERM}     # not allowed to write there: not damage to the disk

_COLS = ("SELECT v.id AS volume_id, v.label, v.role, v.size_bytes, v.fs_type, coalesce(v.set_no, 1) AS set_no, "
         "v.copy_on, v.free_bytes, v.fs_bytes, a.kname, a.dev_path, a.mount_path, a.mount_dev, "
         "(SELECT count(*) FROM volume s WHERE s.role=v.role) AS in_set "
         "FROM volume v LEFT JOIN attached_device a ON a.volume_id=v.id AND a.match_state=v.role ")
_ORDER = " ORDER BY CASE v.role WHEN 'destination' THEN 0 ELSE 1 END, coalesce(v.set_no, 1), v.id"


def disk(conn, role: str) -> dict | None:
    """The first registered disk with this role, and where it's mounted if it's connected."""
    return db.fetch_one(conn, _COLS + "WHERE v.role=?" + _ORDER + " LIMIT 1", (role,))


def of_role(conn, role: str) -> list[dict]:
    """The archive's disks (destination), or the second copy's (mirror), in order."""
    return db.fetch_all(conn, _COLS + "WHERE v.role=?" + _ORDER, (role,))


def by_volume(conn, vid: int) -> dict | None:
    return db.fetch_one(conn, _COLS + "WHERE v.id=? AND v.role IN ('destination', 'mirror')", (vid,))


def all_disks(conn) -> list[dict]:
    return db.fetch_all(conn, _COLS + "WHERE v.role IN ('destination', 'mirror')" + _ORDER)


def connected(d: dict | None) -> bool:
    """Connected, and still mounted as it was mounted (see devices/mounts.py)."""
    return mounts.live(d)


def name(d: dict) -> str:
    """“Archive” or “archive disk 2 “Archive 2””; “the second copy “Archive copy”” or
    “second-copy disk 2 “Archive copy 2””: numbered once its set has more than one disk."""
    several = (d.get("in_set") or 1) > 1 or (d.get("set_no") or 1) > 1
    if d["role"] == "destination":
        return f"archive disk {d.get('set_no') or 1} “{d['label']}”" if several else f"“{d['label']}”"
    return f"second-copy disk {d.get('set_no') or 1} “{d['label']}”" if several else f"the second copy “{d['label']}”"


def source_areas(conn, cfg) -> list[str]:
    paths = [str(cfg.source_root)]
    paths += [r[0] for r in conn.execute("SELECT mount_path FROM attached_device WHERE match_state='matched' "
                                         "AND mount_path IS NOT NULL")]
    return paths


def writer_for(ctx: JobContext, d: dict) -> DestWriter:
    """A writer for this archive disk that can't touch a source drive, nor the other archive disk."""
    gone = JobStopped("archive_disconnected", f"{name(d)[0].upper()}{name(d)[1:]} isn't connected.")
    if not connected(d):
        raise gone
    forbidden = source_areas(ctx.conn, ctx.cfg)
    for other in all_disks(ctx.conn):
        if other["volume_id"] != d["volume_id"] and other.get("mount_path"):
            forbidden.append(other["mount_path"])
    try:
        return DestWriter(d["mount_path"], forbidden=forbidden, dev=d.get("mount_dev"))
    except OSError:
        raise gone from None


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
    if e.errno in GONE or e.errno in DENIED:
        if e.errno in GONE:
            ctx.sleep(RECHECK_DELAY)
        if not still_there(ctx.conn, d, writer):     # (refused: the empty folder a mount that went away left)
            return JobStopped("archive_disconnected", f"{who[0].upper()}{who[1:]} was disconnected.")
    if e.errno in DENIED:
        return JobStopped("archive_denied", f"{what} on {who} was refused{denied_where(writer, e)}: {e.strerror or e}.")
    if e.errno == errno.EROFS:
        return JobStopped("archive_errors", f"{who[0].upper()}{who[1:]} switched to read-only, which usually means "
                          "its filesystem needs checking (chkdsk in Windows).")
    return JobStopped("archive_errors", f"{what} on {who} failed: {e.strerror or e}.")


def denied_where(writer: DestWriter, e: OSError) -> str:
    """ “ in “Documents/Taxes”” : the folder on the disk where writing was refused, if known."""
    if not e.filename:
        return ""
    rel = os.path.relpath(os.fsdecode(e.filename), writer.root)
    if rel == ".." or rel.startswith(".." + os.sep):
        return ""
    if os.path.basename(rel).startswith(PARTIAL_PREFIX):
        rel = os.path.dirname(rel)
    return f" in “{rel}”" if rel and rel != "." else " in its top folder"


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


def note_free(conn, vid: int, mount_path: str | None, dev: int | None = None) -> tuple[int, int] | None:
    """Remember how much room the disk has, for working out plans while it's unplugged.
    ``dev``: the disk's device when it was mounted. A folder whose mount went away is left on
    the system disk, and its free space is the system disk's: that's never taken for the
    archive disk's (copying once planned a 4 TB disk as if it held what the system disk had free)."""
    if not mount_path:
        return None
    if dev is not None and mounts.device_of(mount_path) != dev:
        return None
    try:
        free, total = safety_io.fs_space(mount_path)
    except OSError:
        return None
    conn.execute("UPDATE volume SET free_bytes=?, fs_bytes=?, free_checked_at=? WHERE id=?",
                 (free, total, now_iso(), vid))
    return free, total


def need_writing_allowed(conn) -> None:
    if settings.get(conn, "dry_run"):
        raise JobStopped("dry_run", "Dry run is on, so nothing is written to the archive disks. Start copying on the "
                                    "Plan page switches it off.")


def listed(path: str) -> bool:
    """A path Archivist keeps track of (anything but its rotated backups and logs)."""
    return not path.startswith(OWN_UNLISTED)
