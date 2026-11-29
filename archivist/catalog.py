"""Catalog vocabulary shared by the scanner, the worker and the web API."""

from __future__ import annotations

import sqlite3
from enum import IntFlag

from archivist.util import now_iso


class Flags(IntFlag):
    JUNK = 1            # system/app clutter (.DS_Store, Thumbs.db, ...)
    SYSTEM = 2          # inside an OS or program folder of a system drive
    TRASH = 4           # inside a trash/recycle bin folder
    SYMLINK = 8
    PLACEHOLDER = 16    # cloud placeholder: the content is not on this drive
    EFS = 32            # NTFS per-file encryption: unreadable on Linux
    DECMPFS = 64        # macOS-compressed file on HFS+: Linux can't decompress it
    HARDLINK_DUP = 128  # another name for a file already cataloged on this volume
    SPECIAL = 256       # fifo, socket or device node


# Files with any of these flags are never read for hashing.
NOT_HASHED = (Flags.JUNK | Flags.SYSTEM | Flags.TRASH | Flags.SYMLINK | Flags.PLACEHOLDER
              | Flags.EFS | Flags.DECMPFS | Flags.HARDLINK_DUP | Flags.SPECIAL)
# Files with any of these flags don't count towards a drive's content totals.
NOT_CONTENT = NOT_HASHED & ~Flags.HARDLINK_DUP

FLAG_LABELS = {
    Flags.JUNK: "System clutter",
    Flags.SYSTEM: "OS or program file",
    Flags.TRASH: "In the trash",
    Flags.SYMLINK: "Shortcut (symbolic link)",
    Flags.PLACEHOLDER: "Cloud placeholder: the content isn't on this drive",
    Flags.EFS: "Encrypted by Windows (EFS): can't be read on Linux",
    Flags.DECMPFS: "macOS-compressed: Linux can't read it correctly",
    Flags.HARDLINK_DUP: "Another name for a file already counted",
    Flags.SPECIAL: "Special file (not a regular file)",
}


def flag_labels(value: int) -> list[str]:
    return [label for flag, label in FLAG_LABELS.items() if value & flag]


def log_event(conn: sqlite3.Connection, level: str, code: str, message: str, *,
              job_id: int | None = None, volume_id: int | None = None,
              dedup_key: str | None = None, window_minutes: int = 60) -> int:
    """Record an event. A repeat of the same ``dedup_key`` within the window is
    counted on the existing row instead of adding thousands of rows."""
    now = now_iso()
    if dedup_key:
        row = conn.execute(
            "SELECT id FROM event WHERE dedup_key = ? AND last_ts >= datetime('now', ?) "
            "ORDER BY id DESC LIMIT 1",
            (dedup_key, f"-{window_minutes} minutes"),
        ).fetchone()
        if row:
            conn.execute("UPDATE event SET count = count + 1, last_ts = ?, message = ?, level = ? WHERE id = ?",
                         (now, message, level, row[0]))
            return row[0]
    cur = conn.execute(
        "INSERT INTO event (first_ts, last_ts, level, code, message, job_id, volume_id, dedup_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (now, now, level, code, message, job_id, volume_id, dedup_key),
    )
    return cur.lastrowid
