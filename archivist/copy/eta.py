"""How long copying will take, learnt from the copying itself.

Each batch the copier writes and reads back (up to 400 files or 2 GB) is a measurement.
Its time is split in two:

* reading the old drive, timed on its own: each drive reads at its own speed (USB 2 or 3,
  an old laptop disk or a new one). For a drive not copied from yet, the speed seen while
  scanning it stands in;
* everything else (creating each file, writing it to the archive disk, reading it back to
  check it): taken to be a cost per file plus a cost per MB, fitted by least squares over
  the batches. Older batches count less (half as much after 30 minutes of copying), so the
  estimate follows the archive disk as it is now. A guess that weighs as much as one
  batch of small files and one of big ones starts it off, so the first estimate is
  sensible before there's much to go on, and it soon gives way to what's measured.

Drive swaps aren't counted: that's up to you.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass

KEY = "copy_pace"
HALF_LIFE = 1800.0              # seconds of copying after which a batch counts half
PRIOR_FILE_S = 0.01             # the starting guess: 10 ms a file...
PRIOR_MB_S = 1 / 70             # ...and 70 MB/s writing and reading back
PRIOR_BATCHES = 1               # how much the guess weighs: one batch of 400 files, and one of 2 GB
PRIOR_FILES = 400.0
PRIOR_MB = 2000.0
DEFAULT_READ_BPS = 80e6         # a drive never measured
MB = 1e6

_SUMS = ("ff", "fm", "mm", "fy", "my", "read_bytes", "read_s")


@dataclass
class Pace:
    per_file: float             # seconds per file, besides reading the old drive
    per_mb: float               # seconds per MB, besides reading the old drive
    read_bps: float             # the old drives' read speed seen while copying, on average

    def seconds(self, files: int, nbytes: int, read_bps: float | None = None) -> float:
        bps = read_bps or self.read_bps or DEFAULT_READ_BPS
        return max(0, files) * self.per_file + max(0, nbytes) / MB * self.per_mb + max(0, nbytes) / bps


def _load(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (KEY,)).fetchone()
    try:
        sums = json.loads(row[0]) if row else {}
    except ValueError:
        sums = {}
    return {k: float(sums.get(k, 0.0)) for k in _SUMS}


def fit(sums: dict) -> Pace:
    """Least squares for time = per_file * files + per_mb * MB, with the starting guess as a few
    extra batches (all files, or all MB) that never fade."""
    ff = sums["ff"] + PRIOR_BATCHES * PRIOR_FILES ** 2
    mm = sums["mm"] + PRIOR_BATCHES * PRIOR_MB ** 2
    fm = sums["fm"]
    fy = sums["fy"] + PRIOR_BATCHES * PRIOR_FILES ** 2 * PRIOR_FILE_S
    my = sums["my"] + PRIOR_BATCHES * PRIOR_MB ** 2 * PRIOR_MB_S
    det = ff * mm - fm * fm
    per_file = (fy * mm - my * fm) / det if det > 0 else PRIOR_FILE_S
    per_mb = (my * ff - fy * fm) / det if det > 0 else PRIOR_MB_S
    if per_file < 0:                # all the time is in the bytes
        per_file, per_mb = 0.0, my / mm
    elif per_mb < 0:                # all the time is in the files
        per_file, per_mb = fy / ff, 0.0
    read = sums["read_bytes"] / sums["read_s"] if sums["read_s"] > 1 else DEFAULT_READ_BPS
    return Pace(per_file, per_mb, read)


def pace(conn: sqlite3.Connection) -> Pace:
    return fit(_load(conn))


def record(conn: sqlite3.Connection, files: int, nbytes: int, seconds: float, read_seconds: float,
           read_bytes: int) -> Pace:
    """One batch measured: ``files`` and ``nbytes`` written and checked in ``seconds``, of
    which ``read_seconds`` went on reading ``read_bytes`` from the old drive."""
    sums = _load(conn)
    if files <= 0 or seconds <= 0:
        return fit(sums)
    fade = 0.5 ** (seconds / HALF_LIFE)
    for k in _SUMS:
        sums[k] *= fade
    f, m, y = float(files), nbytes / MB, max(0.0, seconds - read_seconds)
    sums["ff"] += f * f
    sums["fm"] += f * m
    sums["mm"] += m * m
    sums["fy"] += f * y
    sums["my"] += m * y
    sums["read_bytes"] += read_bytes
    sums["read_s"] += read_seconds
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (KEY, json.dumps(sums)))
    return fit(sums)


def read_speed(conn: sqlite3.Connection, volume_id: int | None) -> float | None:
    """How fast this drive read when last measured (while copying from it, or scanning it)."""
    if volume_id is None:
        return None
    row = conn.execute("SELECT measured_read_mbps FROM connection WHERE volume_id=? AND measured_read_mbps > 0 "
                       "ORDER BY id DESC LIMIT 1", (volume_id,)).fetchone()
    return row[0] * MB if row else None


def drive_seconds(conn: sqlite3.Connection, p: Pace, volume_id: int | None, files: int, nbytes: int) -> int:
    return round(p.seconds(files, nbytes, read_speed(conn, volume_id)))
