"""What a running job can do: report progress, save checkpoints, notice stop requests,
and tell an unplugged drive apart from a damaged file."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import time
from collections import deque
from typing import Callable

from archivist import db, settings
from archivist.catalog import log_event
from archivist.config import Config
from archivist.devices import mounts
from archivist.devices.manager import DeviceManager
from archivist.util import now_iso

# errno values that mean the device itself went away, not just one file.
GONE_ERRNOS = {errno.ENODEV, errno.ENXIO, errno.ESHUTDOWN, errno.ENOTCONN}
MAX_ERROR_ROWS = 5000
RECHECK_DELAY = 1.5   # seconds to wait before blaming a read error on the file


class JobStopped(Exception):
    """Raised inside a job to stop it cleanly. ``reason`` decides the job's next state."""

    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason       # pause | cancel | drive_disconnected | io_errors
        self.message = message


class JobContext:
    def __init__(self, conn: sqlite3.Connection, job: dict, cfg: Config, probe,
                 notify: Callable[[str, str, str], None] | None = None, helper=None):
        self.conn = conn
        self.helper = helper
        self.job = job
        self.job_id = job["id"]
        self.volume_id = job.get("volume_id")
        self.cfg = cfg
        self.probe = probe
        self.notify = notify or (lambda kind, title, msg: None)
        self.params = json.loads(job.get("params") or "{}")
        self.checkpoint = json.loads(job.get("checkpoint") or "{}")
        self.progress: dict = json.loads(job.get("progress") or "{}")
        self._last_report = 0.0
        self._last_stop_check = 0.0
        self._errors: deque[float] = deque()
        self.error_count = int(self.progress.get("errors") or 0)
        self.threshold = int(settings.get(conn, "io_error_pause_threshold"))
        self._mount: dict | None = None
        self.sleep = time.sleep

    # ── volume ──────────────────────────────────────────────────────────────────
    def volume(self) -> dict:
        return db.fetch_one(self.conn, "SELECT * FROM volume WHERE id=?", (self.volume_id,))

    def mount(self) -> dict:
        m = DeviceManager.mount_of(self.conn, self.volume_id)
        if not mounts.live(m):
            raise JobStopped("drive_disconnected", "The drive isn't connected.")
        self._mount = m
        return m

    def drive_present(self) -> bool:
        m = self._mount or DeviceManager.mount_of(self.conn, self.volume_id)
        if not m:
            return False
        if not self.probe.present(m["kname"]):
            return False
        # Still mounted as it was: a folder left behind by a mount that went away is empty, and
        # every file would look missing from the drive.
        if not mounts.live(m):
            return False
        try:
            os.listdir(m["mount_path"])
        except OSError:
            return False
        return True

    # ── progress and checkpoints ────────────────────────────────────────────────
    def save_checkpoint(self, **values) -> None:
        self.checkpoint.update(values)
        self.conn.execute("UPDATE job SET checkpoint=? WHERE id=?", (json.dumps(self.checkpoint), self.job_id))

    def report(self, force: bool = False, **values) -> None:
        self.progress.update(values)
        now = time.monotonic()
        if not force and now - self._last_report < 1.0:
            return
        self._last_report = now
        self.progress["errors"] = self.error_count
        self.progress["updated_at"] = now_iso()
        self.conn.execute("UPDATE job SET progress=?, heartbeat_at=? WHERE id=?",
                          (json.dumps(self.progress), now_iso(), self.job_id))

    def check_stop(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._last_stop_check < 0.5:
            return
        self._last_stop_check = now
        row = self.conn.execute("SELECT requested FROM job WHERE id=?", (self.job_id,)).fetchone()
        if row and row[0] in ("pause", "cancel"):
            raise JobStopped(row[0])

    # ── errors ──────────────────────────────────────────────────────────────────
    def io_error(self, exc: OSError, op: str, *, path: str = "", file_id: int | None = None,
                 dir_id: int | None = None) -> None:
        """Record a read error. Raises JobStopped if the drive is gone or failing.

        An unplugged USB drive usually shows up first as an I/O error, a moment before
        the kernel removes the device, so the drive is checked twice before the error
        is blamed on the file.
        """
        if exc.errno in GONE_ERRNOS or not self.drive_present():
            raise JobStopped("drive_disconnected", "The drive was disconnected.")
        self.sleep(RECHECK_DELAY)
        if not self.drive_present():
            raise JobStopped("drive_disconnected", "The drive was disconnected.")
        self.error_count += 1
        if self.error_count <= MAX_ERROR_ROWS:
            self.conn.execute(
                "INSERT INTO io_error (volume_id, file_id, dir_id, job_id, ts, op, errno, message) VALUES (?,?,?,?,?,?,?,?)",
                (self.volume_id, file_id, dir_id, self.job_id, now_iso(), op, exc.errno, f"{path}: {exc.strerror or exc}"))
        log_event(self.conn, "warn", "read_error", f"Couldn't read some files ({self.error_count} so far). "
                  f"Latest: {path or '?'}: {exc.strerror or exc}", job_id=self.job_id, volume_id=self.volume_id,
                  dedup_key=f"ioerr:{self.job_id}")
        now = time.monotonic()
        self._errors.append(now)
        while self._errors and now - self._errors[0] > 60:
            self._errors.popleft()
        if len(self._errors) >= self.threshold:
            raise JobStopped("io_errors", f"{len(self._errors)} read errors within a minute. The drive may be failing.")
