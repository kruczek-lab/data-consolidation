"""Copying files onto an archive disk the same way the copy job does: each one is written
to a partial file and synced, then a batch at a time the disk's caches are dropped and every
partial file is read back from the disk and hashed. Only a file that reads back as expected
gets its real name, and is recorded once its folder is synced.

Used for the second copy (from the destination to the mirror) and for repairing damaged
files (from the mirror or a source drive). The bytes must hash to what the archive recorded
while they're read, so a damaged file is never copied on.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from blake3 import blake3

from archivist import db
from archivist.archive import disks
from archivist.catalog import log_event
from archivist.jobs.context import JobContext, JobStopped
from archivist.plan import preflight
from archivist.plan.names import with_number
from archivist.safety.io import DestWriter
from archivist.util import human_bytes

BATCH_FILES = 400
BATCH_BYTES = 2 << 30          # read back at least every 2 GB
MAX_VERIFY_FAILURES = 3        # files that didn't read back right, in one job, before it stops
SPACE_CHECK_BYTES = 256 << 20


class ReadFailed(Exception):
    """Reading the bytes from where they come from failed."""

    def __init__(self, exc: OSError):
        super().__init__(str(exc))
        self.exc = exc


class NotSame(Exception):
    """The bytes read weren't the ones the archive recorded."""

    def __init__(self, digest: bytes, size: int):
        super().__init__("not the recorded bytes")
        self.digest = digest
        self.size = size


@dataclass
class Piece:
    target: str                                  # where it goes on the disk
    size: int
    expect: bytes                                # its BLAKE3
    mtime_ns: int | None
    read: Callable[[], Iterator[bytes]]          # its bytes, from wherever they come from
    shown: str                                   # how messages name it
    on_done: Callable[["Piece", str], None]      # records it (inside a transaction) once checked and named
    before_place: Callable[["Piece"], None] | None = None   # e.g. move a damaged file out of the way
    replace: bool = False                        # may replace what's at target (the archive's own files only)
    tag: str = ""
    tmp: Path | None = None
    bad_readbacks: int = 0
    extra: dict = field(default_factory=dict)


class Transfer:
    def __init__(self, ctx: JobContext, disk: dict, writer: DestWriter, keep_share: float = 1.0):
        self.ctx = ctx
        self.keep_share = keep_share        # the share of the safety margin kept free
        self.conn = ctx.conn
        self.disk = disk
        self.writer = writer
        self.pending: list[Piece] = []
        self.pending_bytes = 0
        self.keep = 0
        self.since_space = SPACE_CHECK_BYTES
        self.verify_failures = 0
        self.files = 0
        self.bytes = 0
        self.read_bytes = 0
        self.read_seconds = 0.0
        self._n = 0

    # ── space ────────────────────────────────────────────────────────────────────
    def _check_space(self, size: int) -> None:
        self.since_space += size
        if self.since_space < SPACE_CHECK_BYTES and size < SPACE_CHECK_BYTES:
            return
        self.since_space = 0
        try:
            free, total = self.writer.free_space()
        except OSError as e:
            raise disks.failure(self.ctx, self.disk, self.writer, e, "Checking free space") from None
        if not self.keep:
            self.keep = int(preflight.margin(self.conn, total) * self.keep_share)
        if free - size < self.keep:
            who = disks.name(self.disk)
            raise JobStopped("archive_full", f"{who[0].upper()}{who[1:]} has {human_bytes(free)} free, and Archivist "
                             f"keeps {human_bytes(self.keep)} free so the disk never fills to the brim.")

    # ── writing ─────────────────────────────────────────────────────────────────
    def write(self, p: Piece) -> None:
        """Copy one file to a partial file on the disk. Raises ReadFailed or NotSame (nothing
        is left behind), or JobStopped when the disk itself fails."""
        self._check_space(p.size)
        self._n += 1
        p.tag = p.tag or f"a{self.ctx.job_id}-{self._n}"
        fd = tmp = None
        try:
            try:
                fd, tmp = self.writer.open_partial(p.target, p.tag)
            except OSError as e:
                raise disks.failure(self.ctx, self.disk, self.writer, e, "Writing") from None
            h = blake3()
            total = 0
            t0 = time.monotonic()
            chunks = p.read()
            while True:
                try:
                    chunk = next(chunks)
                except StopIteration:
                    break
                except OSError as e:
                    raise ReadFailed(e) from None
                h.update(chunk)
                total += len(chunk)
                try:
                    self.writer.write(fd, chunk)
                except OSError as e:
                    raise disks.failure(self.ctx, self.disk, self.writer, e, "Writing") from None
                self.ctx.check_stop()
            self.read_seconds += time.monotonic() - t0
            self.read_bytes += total
            digest = h.digest()
            if digest != p.expect or total != p.size:
                raise NotSame(digest, total)
            try:
                self.writer.seal(fd, p.mtime_ns)
            except OSError as e:
                fd = None
                raise disks.failure(self.ctx, self.disk, self.writer, e, "Writing") from None
            fd = None
            p.tmp, tmp = tmp, None
        except BaseException:
            self.writer.abort(fd, tmp)
            raise
        self.pending.append(p)
        self.pending_bytes += p.size
        if len(self.pending) >= BATCH_FILES or self.pending_bytes >= BATCH_BYTES:
            self.flush()

    # ── reading back ────────────────────────────────────────────────────────────
    def flush(self) -> None:
        """Read back every file written since the last flush, and name the ones that match."""
        batch, self.pending, self.pending_bytes = self.pending, [], 0
        if not batch:
            return
        try:
            for p in batch:
                self.writer.evict(p.tmp)
        except OSError as e:
            self._abort(batch)
            raise disks.failure(self.ctx, self.disk, self.writer, e, "Reading back") from None
        disks.flush(self.ctx, self.disk)
        good: list[Piece] = []
        again: list[Piece] = []
        try:
            for p in batch:
                self.ctx.check_stop()
                try:
                    h = blake3()
                    n = 0
                    for chunk in self.writer.read_chunks(p.tmp):
                        h.update(chunk)
                        n += len(chunk)
                    ok = h.digest() == p.expect and n == p.size
                except FileNotFoundError as e:
                    # Gone because the disk was unplugged (its mount folder empties) isn't a bad copy.
                    if not disks.still_there(self.conn, self.disk, self.writer):
                        raise disks.failure(self.ctx, self.disk, self.writer, e, "Reading back") from None
                    ok = False
                except OSError as e:
                    raise disks.failure(self.ctx, self.disk, self.writer, e, "Reading back") from None
                if ok:
                    good.append(p)
                    continue
                self.writer.abort(None, p.tmp)
                p.tmp = None
                self.verify_failures += 1
                log_event(self.conn, "error", "verify_failed", f"{p.target} didn't read back from {disks.name(self.disk)} "
                          "the same as it was written. It's copied again; if this keeps happening the disk may be failing.",
                          job_id=self.ctx.job_id, dedup_key=f"verify:{self.ctx.job_id}")
                if self.verify_failures >= MAX_VERIFY_FAILURES:
                    who = disks.name(self.disk)
                    raise JobStopped("archive_errors", f"{self.verify_failures} files didn't read back from {who} the "
                                     "same as they were written. The disk may be failing: check it before going on.")
                p.bad_readbacks += 1
                again.append(p)
        except BaseException:
            self._abort([p for p in batch if p not in good])
            self._name(good)
            raise
        self._name(good)
        for p in again:
            # Once more; a second bad read-back counts towards stopping the job. If its bytes can't
            # be read right now, it waits for the next run: the error is about this file, not the
            # one whose write started this read-back, so it mustn't reach that caller.
            try:
                self.write(p)
            except (ReadFailed, NotSame) as e:
                why = "couldn't be read" if isinstance(e, ReadFailed) else "no longer reads as recorded"
                log_event(self.conn, "warn", "copy_again_failed", f"{p.shown} didn't read back from "
                          f"{disks.name(self.disk)} the same as it was written, and copying it again failed: "
                          f"where it comes from {why}. It's tried again next time.", job_id=self.ctx.job_id)

    def _name(self, good: list[Piece]) -> None:
        named: list[tuple[Piece, str]] = []
        dirs: set[str] = set()
        err: OSError | None = None
        for p in good:
            target = p.target
            try:
                if p.before_place:
                    p.before_place(p)
                if p.replace:
                    self.writer.replace_with(p.tmp, target)
                else:
                    n = 2
                    while True:
                        try:
                            self.writer.place(p.tmp, target)
                            break
                        except FileExistsError:
                            folder, _, nm = p.target.rpartition("/")
                            target = f"{folder}/{with_number(nm, n)}" if folder else with_number(nm, n)
                            n += 1
            except OSError as e:
                err = e
                break
            p.tmp = None
            dirs.add(str(self.writer.resolve(target).parent))
            named.append((p, target))
        if dirs:
            try:
                self.writer.sync_dirs(dirs)
            except OSError as e:
                err = err or e
                named = []          # their names may not be on the disk yet: they're checked again next time
        if named:
            with db.tx(self.conn):
                for p, where in named:
                    p.on_done(p, where)
                    self.files += 1
                    self.bytes += p.size
        if err is not None:
            self._abort([p for p in good if p.tmp is not None])
            raise disks.failure(self.ctx, self.disk, self.writer, err, "Naming the copies")

    def _abort(self, pieces: list[Piece]) -> None:
        for p in pieces:
            if p.tmp is not None:
                self.writer.abort(None, p.tmp)
                p.tmp = None

    def close(self) -> None:
        """Throw away whatever was written but not checked (the job is stopping)."""
        self._abort(self.pending)
        self.pending = []
