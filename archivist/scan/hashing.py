"""Hashing: BLAKE3 of every file's content, so identical files can be recognised
wherever they are and whatever they're called.

Two modes (a setting):

* **full** (default): every file is read once, start to end. Any unreadable sector
  shows up now, while you can still image the drive.
* **smart**: size first, then a partial hash (size + first and last 64 KiB), then a
  full hash only for files that might be duplicates. Small files and media are always
  hashed in full. A possible match against a drive that isn't plugged in is marked
  ``pending_reconnect`` and is never treated as a duplicate until confirmed.

Files are read in inode order, which on most filesystems roughly follows their
position on the disk, so a spinning drive seeks less.
"""

from __future__ import annotations

import os
import time

from blake3 import blake3

from archivist import db, settings
from archivist.catalog import NOT_HASHED, Flags
from archivist.jobs.context import JobContext
from archivist.safety.io import NotRegularFileError, SourceReader
from archivist.scan import stats
from archivist.util import CHUNK, PARTIAL_SPAN, human_bytes, now_iso, partial_hash

SMALL_FILE = 1 << 20
MEDIA_KINDS = ("photo", "raw", "image", "video", "audio")
COMMIT_SECONDS = 1.5


class Meter:
    """Read throughput (exponentially weighted) and the time spent waiting on the drive."""

    def __init__(self):
        self.rate = 0.0
        self._t = time.monotonic()
        self._bytes = 0
        self.read_seconds = 0.0
        self.read_bytes = 0

    def add(self, n: int) -> None:
        self._bytes += n
        now = time.monotonic()
        dt = now - self._t
        if dt >= 1.0:
            inst = self._bytes / dt
            self.rate = inst if self.rate == 0 else 0.7 * self.rate + 0.3 * inst
            self._t = now
            self._bytes = 0


def full_hash(reader: SourceReader, path: bytes, size: int, meter: Meter) -> tuple[bytes, bytes, int]:
    """(blake3 digest, partial hash, bytes read), reading the file exactly once."""
    h = blake3()
    head = bytearray()
    tail = bytearray()
    total = 0
    t0 = time.monotonic()
    for chunk in reader.read_chunks(path, CHUNK, on_read=meter.add):
        h.update(chunk)
        total += len(chunk)
        if len(head) < PARTIAL_SPAN:
            need = PARTIAL_SPAN - len(head)
            head += chunk[:need]
            chunk = chunk[need:]
        if chunk:
            tail += chunk
            if len(tail) > PARTIAL_SPAN:
                del tail[:len(tail) - PARTIAL_SPAN]
    meter.read_seconds += time.monotonic() - t0
    meter.read_bytes += total
    return h.digest(), partial_hash(total, bytes(head), bytes(tail)), total


def _content_id(conn, digest: bytes, size: int) -> int:
    row = conn.execute("SELECT id FROM content WHERE blake3=?", (digest,)).fetchone()
    if row:
        return row[0]
    return conn.execute("INSERT INTO content (blake3, size) VALUES (?, ?)", (digest, size)).lastrowid


def _targets(conn, volume_id: int, mode: str, retry_errors: bool) -> list[dict]:
    states = ["none", "partial", "pending_reconnect"] + (["error"] if retry_errors else [])
    marks = ",".join("?" * len(states))
    rows = db.fetch_all(conn,
        f"SELECT f.id, f.size, f.kind, f.inode, f.nlink, f.partial_hash, f.hash_state, f.name_raw, d.path_raw, d.path "
        f"FROM file f JOIN dir d ON d.id=f.dir_id WHERE f.volume_id=? AND (f.flags & ?)=0 AND f.hash_state IN ({marks}) "
        f"ORDER BY f.inode, f.id", (volume_id, int(NOT_HASHED), *states))
    if mode == "full":
        return [dict(r, want="full") for r in rows]
    out = []
    for r in rows:
        if r["size"] <= SMALL_FILE or r["kind"] in MEDIA_KINDS or r["hash_state"] == "pending_reconnect":
            out.append(dict(r, want="full"))
        elif r["hash_state"] != "partial":
            out.append(dict(r, want="partial"))
    return out


def _collisions(conn, volume_id: int) -> list[dict]:
    """Smart mode: this volume's partially hashed files that may have a twin elsewhere."""
    return db.fetch_all(conn,
        "SELECT DISTINCT f.id, f.size, f.kind, f.inode, f.nlink, f.partial_hash, f.hash_state, f.name_raw, d.path_raw, d.path "
        "FROM file f JOIN dir d ON d.id=f.dir_id JOIN file o ON o.size=f.size AND o.partial_hash=f.partial_hash AND o.id<>f.id "
        "WHERE f.volume_id=? AND f.hash_state='partial' AND (o.flags & ?)=0 ORDER BY f.inode",
        (volume_id, int(NOT_HASHED)))


def _mark_pending_elsewhere(conn, volume_id: int) -> int:
    """Files on other, unplugged drives that need a full hash to confirm a match."""
    return conn.execute(
        "UPDATE file SET hash_state='pending_reconnect' WHERE hash_state='partial' AND volume_id<>? AND id IN ("
        "  SELECT o.id FROM file f JOIN file o ON o.size=f.size AND o.partial_hash=f.partial_hash AND o.id<>f.id "
        "  WHERE f.volume_id=? AND f.partial_hash IS NOT NULL)", (volume_id, volume_id)).rowcount


def run_hash(ctx: JobContext) -> str:
    conn = ctx.conn
    vol = ctx.volume()
    m = ctx.mount()
    mount_b = os.fsencode(m["mount_path"])
    reader = SourceReader([m["mount_path"]])
    mode = ctx.params.get("mode") or settings.get(conn, "hash_mode")
    retry = bool(ctx.params.get("retry_errors"))
    conn.execute("UPDATE volume SET scan_state='hashing' WHERE id=?", (vol["id"],))

    targets = _targets(conn, vol["id"], mode, retry)
    total_bytes = sum(t["size"] if t["want"] == "full" else min(t["size"], 2 * PARTIAL_SPAN) for t in targets)
    done_bytes = 0
    done_files = 0
    meter = Meter()
    ctx.report(force=True, phase="Hashing", files_total=len(targets), bytes_total=total_bytes,
               files_done=0, bytes_done=0, mode=mode)

    def process(batch: list[dict]) -> None:
        nonlocal done_bytes, done_files
        pending_writes: list[tuple] = []
        last_commit = time.monotonic()

        def flush():
            nonlocal pending_writes, last_commit
            if not pending_writes:
                return
            with db.tx(conn):
                for kind, *args in pending_writes:
                    if kind == "full":
                        fid, digest, ph, size, inode, nlink = args
                        cid = _content_id(conn, digest, size)
                        conn.execute("UPDATE file SET content_id=?, partial_hash=?, hash_state='full', read_error=NULL "
                                     "WHERE id=?", (cid, ph, fid))
                        if nlink and nlink > 1:
                            conn.execute("UPDATE file SET content_id=?, partial_hash=? WHERE volume_id=? AND inode=? "
                                         "AND (flags & ?)<>0", (cid, ph, vol["id"], inode, int(Flags.HARDLINK_DUP)))
                    elif kind == "partial":
                        fid, ph = args
                        conn.execute("UPDATE file SET partial_hash=?, hash_state='partial' WHERE id=?", (ph, fid))
                    elif kind == "error":
                        fid, msg = args
                        conn.execute("UPDATE file SET hash_state='error', read_error=? WHERE id=?", (msg, fid))
            pending_writes = []
            last_commit = time.monotonic()

        try:
            for t in batch:
                ctx.check_stop()
                path = mount_b + b"/" + t["path_raw"] + b"/" + t["name_raw"] if t["path_raw"] else mount_b + b"/" + t["name_raw"]
                shown = f"{t['path']}/{os.fsdecode(t['name_raw'])}" if t["path"] else os.fsdecode(t["name_raw"])
                try:
                    if t["want"] == "full":
                        digest, ph, n = full_hash(reader, path, t["size"], meter)
                        pending_writes.append(("full", t["id"], digest, ph, n, t["inode"], t["nlink"]))
                        done_bytes += t["size"]
                    else:
                        head, tail = reader.read_head_tail(path, t["size"])
                        meter.add(len(head) + len(tail))
                        pending_writes.append(("partial", t["id"], partial_hash(t["size"], head, tail)))
                        done_bytes += min(t["size"], 2 * PARTIAL_SPAN)
                except NotRegularFileError:
                    pending_writes.append(("error", t["id"], "not a regular file any more"))
                except OSError as e:
                    flush()
                    ctx.io_error(e, "read", path=shown, file_id=t["id"])   # raises if the drive is gone or failing
                    conn.execute("UPDATE file SET hash_state='error', read_error=? WHERE id=?",
                                 (e.strerror or str(e), t["id"]))
                done_files += 1
                rate = meter.rate
                eta = int((total_bytes - done_bytes) / rate) if rate > 0 else None
                ctx.report(files_done=done_files, bytes_done=done_bytes, rate_bps=int(rate), eta_seconds=eta,
                           current=shown, limited_by="drive speed")
                if time.monotonic() - last_commit > COMMIT_SECONDS or len(pending_writes) >= 500:
                    flush()
        finally:
            flush()

    process(targets)
    if mode == "smart":
        second = _collisions(conn, vol["id"])
        for t in second:
            t["want"] = "full"
        if second:
            total_bytes += sum(t["size"] for t in second)
            ctx.report(force=True, phase="Confirming possible duplicates", bytes_total=total_bytes,
                       files_total=len(targets) + len(second))
            process(second)
        with db.tx(conn):
            pending = _mark_pending_elsewhere(conn, vol["id"])
    else:
        pending = 0

    ctx.report(force=True, phase="Totting up")
    with db.tx(conn):
        left = conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND (flags & ?)=0 AND hash_state NOT IN ('full', 'error')"
                            " AND NOT (hash_state='partial' AND ?='smart')", (vol["id"], int(NOT_HASHED), mode)).fetchone()[0]
        state = "scanned" if left == 0 else "hashing"
        conn.execute("UPDATE volume SET scan_state=?, last_deep_at=? WHERE id=?", (state, now_iso(), vol["id"]))
        if meter.read_seconds > 2 and meter.read_bytes > 0 and m.get("connection_id"):
            conn.execute("UPDATE connection SET measured_read_mbps=? WHERE id=?",
                         (round(meter.read_bytes / meter.read_seconds / 1e6, 1), m["connection_id"]))
        stats.refresh_volumes(conn, [vol["id"], *stats.volumes_sharing_content(conn, vol["id"])])
        db.bump_catalog_rev(conn)
    errors = conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND hash_state='error'", (vol["id"],)).fetchone()[0]
    parts = [f"Hashed {done_files:,} files ({human_bytes(done_bytes)})"]
    if errors:
        parts.append(f"{errors} couldn't be read")
    if pending:
        parts.append(f"{pending} possible duplicates on other drives need those drives reconnected to confirm")
    return "; ".join(parts) + "."
