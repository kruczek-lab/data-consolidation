"""What the Archive page can ask for: a check, a repair, updating the second copy, and
removing replaced files. Each queues a job; the worker does the work."""

from __future__ import annotations

from archivist import settings
from archivist.archive import disks
from archivist.jobs.queue import queue_job
from archivist.util import now_iso


class ArchiveError(Exception):
    pass


def _disk(conn, vid: int) -> dict:
    d = disks.by_volume(conn, vid)
    if not d:
        raise KeyError(vid)
    return d


def _no_dry_run(conn, what: str) -> None:
    if settings.get(conn, "dry_run"):
        raise ArchiveError(f"Dry run is on, so nothing is written to the archive disks: {what} has to wait. Start "
                           "copying on the Plan page switches dry run off.")


def check(conn, vid: int) -> int:
    """Read every file on the disk back (only reads: allowed in dry run)."""
    _disk(conn, vid)
    return queue_job(conn, "verify", vid)


def repair(conn, vid: int) -> int:
    d = _disk(conn, vid)
    _no_dry_run(conn, "repairing")
    if d["role"] == "mirror":
        return queue_job(conn, "mirror", vid)
    if not conn.execute("SELECT 1 FROM archive_file WHERE volume_id=? AND state='ok' AND problem IS NOT NULL LIMIT 1",
                        (vid,)).fetchone():
        raise ArchiveError("The last check found nothing to repair on that disk.")
    return queue_job(conn, "repair", vid)


def update_mirror(conn, vid: int | None = None) -> list[int]:
    """Update one second-copy disk, or every one that holds an archive disk's copy."""
    from archivist.archive import mirror

    if vid is not None:
        m = _disk(conn, vid)
        if m["role"] != "mirror":
            raise ArchiveError("That disk isn't part of the second copy.")
        mirrors = [m]
    else:
        mirrors = disks.of_role(conn, "mirror")
    if not mirrors:
        raise ArchiveError("Register a second-copy disk first (Drives page: a newly connected blank drive, then Use for "
                           "the second copy).")
    _no_dry_run(conn, "updating the second copy")
    mirror.assign(conn)
    if vid is None:
        mirrors = [m for m in mirrors if mirror.dests_of(conn, m["volume_id"])]
        if not mirrors:
            raise ArchiveError("No second-copy disk has room for an archive disk's copy yet: each holds whole archive "
                               "disks, so it needs to be at least as big as one.")
    return [queue_job(conn, "mirror", m["volume_id"]) for m in mirrors]


def purge(conn, vid: int, confirm: str) -> int:
    d = _disk(conn, vid)
    _no_dry_run(conn, "removing files")
    if (confirm or "").strip() != d["label"]:
        raise ArchiveError(f"Type the disk's name, {d['label']}, exactly to confirm. The files are deleted for good.")
    if not conn.execute("SELECT 1 FROM archive_file WHERE volume_id=? AND state='superseded' LIMIT 1", (vid,)).fetchone():
        raise ArchiveError("There are no replaced files on that disk.")
    return queue_job(conn, "purge", vid, params={"before": now_iso()})
