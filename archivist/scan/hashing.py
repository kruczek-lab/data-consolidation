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

The same read feeds the integrity checks (:mod:`archivist.integrity`): a photo's bytes
go from the hashing loop straight to a decoder, so nothing is read twice. Each distinct
content is checked once, however many copies exist. Files hashed before checks existed,
or by an older checker version, are re-read and checked at the end; their hash is
verified on the way.

Playlists, cue sheets and old music players' library files are copied into the catalog
as they're hashed (:mod:`archivist.music.capture`), so playlists can be rebuilt without
the drive. Ones hashed before that existed are read again at the end.
"""

from __future__ import annotations

import os
import time

from blake3 import blake3

from archivist import db, settings
from archivist.catalog import NOT_HASHED, Flags, log_event
from archivist.integrity.generic import DECODED_FAMILIES, check_basic, family_for
from archivist.integrity.grades import CHECKER_VERSION, CORRUPT, UNCHECKED, Result
from archivist.integrity.runner import BUFFER_LIMIT, CheckRunner, Item, busy
from archivist.integrity.store import store_result
from archivist.jobs.context import JobContext, JobStopped
from archivist.music import capture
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


_ZERO = bytes(CHUNK)


class Read:
    """What one full read of a file produced."""
    __slots__ = ("digest", "partial", "size", "head", "tail", "all_zero", "data")

    def __init__(self, digest, partial, size, head, tail, all_zero, data):
        self.digest, self.partial, self.size = digest, partial, size
        self.head, self.tail, self.all_zero, self.data = head, tail, all_zero, data


def full_read(reader: SourceReader, path: bytes, size: int, meter: Meter, keep: bool = False, tee=None) -> Read:
    """Hash a file, reading it exactly once. ``keep`` returns its bytes; ``tee`` gets a copy."""
    h = blake3()
    head = bytearray()
    tail = bytearray()
    data = bytearray() if keep else None
    total = 0
    zero = True
    t0 = time.monotonic()
    for chunk in reader.read_chunks(path, CHUNK, on_read=meter.add):
        h.update(chunk)
        total += len(chunk)
        if zero:
            zero = chunk == (_ZERO if len(chunk) == CHUNK else bytes(len(chunk)))
        if data is not None:
            data += chunk
        if tee is not None:
            tee.write(chunk)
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
    return Read(h.digest(), partial_hash(total, bytes(head), bytes(tail)), total, bytes(head), bytes(tail),
                zero and total > 0, data)


def full_hash(reader: SourceReader, path: bytes, size: int, meter: Meter) -> tuple[bytes, bytes, int]:
    """(blake3 digest, partial hash, bytes read), reading the file exactly once."""
    r = full_read(reader, path, size, meter)
    return r.digest, r.partial, r.size


def _content_id(conn, digest: bytes, size: int) -> int:
    row = conn.execute("SELECT id FROM content WHERE blake3=?", (digest,)).fetchone()
    if row:
        return row[0]
    return conn.execute("INSERT INTO content (blake3, size) VALUES (?, ?)", (digest, size)).lastrowid


def _targets(conn, volume_id: int, mode: str, retry_errors: bool) -> list[dict]:
    states = ["none", "partial", "pending_reconnect"] + (["error"] if retry_errors else [])
    marks = ",".join("?" * len(states))
    rows = db.fetch_all(conn,
        f"SELECT f.id, f.size, f.kind, f.ext, f.inode, f.nlink, f.partial_hash, f.hash_state, f.name_raw, f.name, d.path_raw, "
        f"d.path FROM file f JOIN dir d ON d.id=f.dir_id WHERE f.volume_id=? AND (f.flags & ?)=0 AND f.hash_state IN ({marks}) "
        f"ORDER BY f.inode, f.id", (volume_id, int(NOT_HASHED), *states))
    if mode == "full":
        return [dict(r, want="full") for r in rows]
    out = []
    for r in rows:
        if (r["size"] <= SMALL_FILE or r["kind"] in MEDIA_KINDS or r["hash_state"] == "pending_reconnect"
                or capture.kind_for(r["name"], r["ext"], r["size"])):
            out.append(dict(r, want="full"))
        elif r["hash_state"] != "partial":
            out.append(dict(r, want="partial"))
    return out


def _collisions(conn, volume_id: int) -> list[dict]:
    """Smart mode: this volume's partially hashed files that may have a twin elsewhere."""
    return db.fetch_all(conn,
        "SELECT DISTINCT f.id, f.size, f.kind, f.ext, f.inode, f.nlink, f.partial_hash, f.hash_state, f.name_raw, f.name, "
        "d.path_raw, d.path "
        "FROM file f JOIN dir d ON d.id=f.dir_id JOIN file o ON o.size=f.size AND o.partial_hash=f.partial_hash AND o.id<>f.id "
        "WHERE f.volume_id=? AND f.hash_state='partial' AND (o.flags & ?)=0 ORDER BY f.inode",
        (volume_id, int(NOT_HASHED)))


def _mark_pending_elsewhere(conn, volume_id: int) -> int:
    """Files on other, unplugged drives that need a full hash to confirm a match."""
    return conn.execute(
        "UPDATE file SET hash_state='pending_reconnect' WHERE hash_state='partial' AND volume_id<>? AND id IN ("
        "  SELECT o.id FROM file f JOIN file o ON o.size=f.size AND o.partial_hash=f.partial_hash AND o.id<>f.id "
        "  WHERE f.volume_id=? AND f.partial_hash IS NOT NULL)", (volume_id, volume_id)).rowcount


def _capture_targets(conn, volume_id: int) -> list[dict]:
    """Files on this volume to keep a copy of whose content isn't kept yet (hashed earlier)."""
    where, params = capture.sql_candidates("f")
    rows = db.fetch_all(conn,
        "SELECT min(f.id) AS id, f.size, f.kind, f.ext, f.inode, f.name_raw, f.name, d.path_raw, d.path, "
        "c.blake3 AS digest FROM file f JOIN dir d ON d.id=f.dir_id JOIN content c ON c.id=f.content_id "
        f"WHERE f.volume_id=? AND f.hash_state='full' AND (f.flags & ?)=0 AND {where} "
        "AND NOT EXISTS (SELECT 1 FROM captured k WHERE k.content_id=c.id) GROUP BY c.id ORDER BY f.inode",
        (volume_id, int(NOT_HASHED), *params))
    return [r for r in rows if capture.kind_for(r["name"], r["ext"], r["size"])]


def _check_opts(conn) -> dict | None:
    if not settings.get(conn, "health_checks"):
        return None
    return {"video_full_decode": bool(settings.get(conn, "video_full_decode")),
            "audio_clips": bool(settings.get(conn, "audio_clips")), "previews": True,
            "check_workers": int(settings.get(conn, "check_workers") or 0)}


def _check_targets(conn, volume_id: int) -> list[dict]:
    """One file on this volume for each content that hasn't been checked by this checker version."""
    return db.fetch_all(conn,
        "SELECT min(f.id) AS id, f.size, f.kind, f.ext, f.inode, f.name_raw, f.name, d.path_raw, d.path, "
        "c.blake3 AS digest "
        "FROM file f JOIN dir d ON d.id=f.dir_id JOIN content c ON c.id=f.content_id "
        "WHERE f.volume_id=? AND f.hash_state='full' AND (f.flags & ?)=0 "
        "AND (c.checker_version IS NULL OR c.checker_version < ?) GROUP BY c.id ORDER BY f.inode",
        (volume_id, int(NOT_HASHED), CHECKER_VERSION))


def run_hash(ctx: JobContext) -> str:
    conn = ctx.conn
    vol = ctx.volume()
    m = ctx.mount()
    mount_b = os.fsencode(m["mount_path"])
    reader = SourceReader([m["mount_path"]])
    mode = ctx.params.get("mode") or settings.get(conn, "hash_mode")
    retry = bool(ctx.params.get("retry_errors"))
    opts = _check_opts(conn)
    runner = CheckRunner(ctx.cfg, ctx.job_id, opts) if opts else None
    conn.execute("UPDATE volume SET scan_state='hashing' WHERE id=?", (vol["id"],))

    targets = _targets(conn, vol["id"], mode, retry)
    total_bytes = sum(t["size"] if t["want"] == "full" else min(t["size"], 2 * PARTIAL_SPAN) for t in targets)
    # Picked up after a restart, the scan counts the files it had already done (they're saved
    # as it goes and not read again), so its progress doesn't start from zero again.
    if "targets" not in ctx.checkpoint:
        ctx.save_checkpoint(targets=len(targets), target_bytes=total_bytes)
    done_files = max(0, int(ctx.checkpoint["targets"]) - len(targets))
    done_bytes = max(0, int(ctx.checkpoint.get("target_bytes", total_bytes)) - total_bytes)
    total_bytes += done_bytes
    meter = Meter()
    found = {"corrupt": 0, "suspect": 0, "checked": 0}
    checked_now: set[bytes] = set()          # digests whose result is saved or pending in this job
    captured_now: set[bytes] = set()         # digests whose copy is saved or pending in this job
    pending_writes: list[tuple] = []
    last_commit = time.monotonic()
    ctx.report(force=True, phase="Hashing", files_total=done_files + len(targets), bytes_total=total_bytes,
               files_done=done_files, bytes_done=done_bytes, mode=mode, checks=opts is not None, checks_done=0, checks_waiting=0,
               found_corrupt=0, found_suspect=0)

    def flush():
        nonlocal pending_writes, last_commit
        if not pending_writes:
            return
        with db.tx(conn):
            # Hashes first (they create the content rows), then the check results for them.
            for kind, *args in sorted(pending_writes, key=lambda w: w[0] in ("check", "capture")):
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
                elif kind == "check":
                    digest, result, flags = args
                    store_result(conn, digest, result, flags)
                elif kind == "capture":
                    digest, what, data = args
                    row = conn.execute("SELECT id FROM content WHERE blake3=?", (digest,)).fetchone()
                    if row:
                        capture.store(conn, row[0], what, data)
        pending_writes = []
        last_commit = time.monotonic()

    def record(digest: bytes, result: Result, flags: dict | None = None) -> None:
        checked_now.add(digest)
        pending_writes.append(("check", digest, result, flags or {}))
        found["checked"] += 1
        if result.grade in found:
            found[result.grade] += 1

    def drain(timeout: float = 0.0) -> None:
        if runner:
            for digest, result, flags in runner.collect(timeout):
                record(digest, result, flags)
        ctx.report(checks_done=found["checked"], checks_waiting=len(runner.pending) if runner else 0,
                   found_corrupt=found["corrupt"], found_suspect=found["suspect"])

    def waiting() -> None:
        ctx.check_stop()
        drain()
        ctx.report(limited_by="checking")
        if time.monotonic() - last_commit > COMMIT_SECONDS:
            flush()

    def needs_check(digest: bytes) -> bool:
        if digest in checked_now or busy(digest):
            return False
        row = conn.execute("SELECT checker_version FROM content WHERE blake3=?", (digest,)).fetchone()
        return not row or row[0] is None or row[0] < CHECKER_VERSION

    def read_and_check(t: dict, path: bytes, expect: bytes | None = None) -> Read:
        """Hash the file, handing its bytes to the checks as they're read."""
        fam = family_for(t["kind"], t["ext"])
        keep_as = capture.kind_for(t["name"], t["ext"], t["size"])
        reserved, stage = 0, None
        if runner and fam in DECODED_FAMILIES:
            if t["size"] <= BUFFER_LIMIT:
                reserved = runner.reserve(t["size"], on_wait=waiting)
            stage = runner.stage_for(fam, t["size"], on_wait=waiting)
        try:
            rd = full_read(reader, path, t["size"], meter, tee=stage,
                           keep=bool(keep_as) or (runner is not None and runner.wants_bytes(fam, t["size"])))
        except BaseException:
            if runner:
                runner.release(reserved)
            if stage:
                stage.abort()
            raise
        if keep_as and rd.data is not None and (expect is None or rd.digest == expect):
            if rd.digest not in captured_now and not conn.execute(
                    "SELECT 1 FROM captured k JOIN content c ON c.id=k.content_id WHERE c.blake3=?", (rd.digest,)).fetchone():
                captured_now.add(rd.digest)
                pending_writes.append(("capture", rd.digest, keep_as, rd.data))
        if not runner:
            rd.data = None
            return rd
        item = Item(rd.digest, fam, t["ext"], rd.size, data=rd.data if fam in DECODED_FAMILIES else None,
                    reserved=reserved)
        if stage:
            item.path, item.writer = stage.finish(), stage.writer
        submitted = False
        try:
            if expect is not None and rd.digest != expect:
                log_event(conn, "warn", "read_mismatch",
                          f"{t['path']}/{os.fsdecode(t['name_raw'])} read differently from when it was hashed. "
                          "The drive may be unreliable: consider copying it soon.", job_id=ctx.job_id,
                          volume_id=vol["id"], dedup_key=f"mismatch:{ctx.job_id}")
            elif needs_check(rd.digest):
                basic = check_basic(fam, rd.size, rd.head, rd.tail, rd.all_zero)
                if fam not in DECODED_FAMILIES or basic.grade in (CORRUPT, UNCHECKED):
                    record(rd.digest, basic)
                elif fam in ("jpeg", "image", "raw") and rd.data is None:
                    record(rd.digest, Result(fam, level="basic").add(
                        "TOO_BIG", "Over 512 MB, so only basic checks were done.", UNCHECKED))
                elif fam in ("video", "audio") and item.path is None:
                    pass        # no room to stage it now: it stays unchecked and is tried next time
                elif runner.claim(rd.digest):
                    runner.submit(item)
                    submitted = True
        finally:
            if not submitted:
                runner._cleanup(item)
        rd.data = None
        return rd

    def path_of(t: dict) -> tuple[bytes, str]:
        path = mount_b + b"/" + t["path_raw"] + b"/" + t["name_raw"] if t["path_raw"] else mount_b + b"/" + t["name_raw"]
        shown = f"{t['path']}/{os.fsdecode(t['name_raw'])}" if t["path"] else os.fsdecode(t["name_raw"])
        return path, shown

    def process(batch: list[dict]) -> None:
        nonlocal done_bytes, done_files
        for t in batch:
            ctx.check_stop()
            path, shown = path_of(t)
            try:
                if t["want"] == "full":
                    rd = read_and_check(t, path)
                    pending_writes.append(("full", t["id"], rd.digest, rd.partial, rd.size, t["inode"], t["nlink"]))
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
            drain()
            rate = meter.rate
            eta = int((total_bytes - done_bytes) / rate) if rate > 0 else None
            ctx.report(files_done=done_files, bytes_done=done_bytes, rate_bps=int(rate), eta_seconds=eta,
                       current=shown, limited_by="drive speed")
            if (time.monotonic() - last_commit > COMMIT_SECONDS or len(pending_writes) >= 500
                    or (t["want"] == "full" and t["size"] > 8 << 20 and capture.kind_for(t["name"], t["ext"], t["size"]))):
                flush()

    def capture_earlier(batch: list[dict]) -> None:
        """Playlists and library files hashed before copies were kept: read again, verify, keep."""
        nonlocal total_bytes, done_bytes
        total_bytes += sum(t["size"] for t in batch)
        ctx.report(force=True, phase="Copying playlists hashed earlier", bytes_total=total_bytes)
        for t in batch:
            ctx.check_stop()
            path, shown = path_of(t)
            try:
                rd = read_and_check(t, path, expect=t["digest"])
                if rd.digest != t["digest"]:
                    log_event(conn, "warn", "read_mismatch",
                              f"{shown} read differently from when it was hashed. "
                              "The drive may be unreliable: consider copying it soon.", job_id=ctx.job_id,
                              volume_id=vol["id"], dedup_key=f"mismatch:{ctx.job_id}")
                done_bytes += t["size"]
            except NotRegularFileError:
                pass
            except OSError as e:
                flush()
                ctx.io_error(e, "read", path=shown, file_id=t["id"])
            drain()
            ctx.report(bytes_done=done_bytes, rate_bps=int(meter.rate), current=shown, limited_by="drive speed")
            flush()

    def check_earlier(batch: list[dict]) -> None:
        """Files hashed before (by Phase 1, or an older checker): read again, verify, check."""
        nonlocal total_bytes, done_bytes
        batch = [t for t in batch if t["digest"] not in checked_now and not busy(t["digest"])]
        decode = [t for t in batch if family_for(t["kind"], t["ext"]) in DECODED_FAMILIES]
        total_bytes += sum(t["size"] for t in decode)
        ctx.report(force=True, phase="Checking files hashed earlier", bytes_total=total_bytes)
        for t in batch:
            ctx.check_stop()
            path, shown = path_of(t)
            fam = family_for(t["kind"], t["ext"])
            try:
                if fam in DECODED_FAMILIES:
                    read_and_check(t, path, expect=t["digest"])
                    done_bytes += t["size"]
                elif needs_check(t["digest"]):
                    head, tail = reader.read_head_tail(path, t["size"])
                    meter.add(len(head) + len(tail))
                    record(t["digest"], check_basic(fam, t["size"], head, tail, None))
            except NotRegularFileError:
                pass
            except OSError as e:
                flush()
                ctx.io_error(e, "read", path=shown, file_id=t["id"])
            drain()
            ctx.report(bytes_done=done_bytes, rate_bps=int(meter.rate), current=shown, limited_by="drive speed")
            if time.monotonic() - last_commit > COMMIT_SECONDS or len(pending_writes) >= 500:
                flush()

    try:
        process(targets)
        flush()
        if mode == "smart":
            second = _collisions(conn, vol["id"])
            for t in second:
                t["want"] = "full"
            if second:
                total_bytes += sum(t["size"] for t in second)
                ctx.report(force=True, phase="Confirming possible duplicates", bytes_total=total_bytes,
                           files_total=done_files + len(second))
                process(second)
            flush()
            with db.tx(conn):
                pending = _mark_pending_elsewhere(conn, vol["id"])
        else:
            pending = 0
        flush()
        earlier_copies = _capture_targets(conn, vol["id"])
        if earlier_copies:
            capture_earlier(earlier_copies)
        if runner:
            flush()
            earlier = _check_targets(conn, vol["id"])
            if earlier:
                check_earlier(earlier)
            ctx.report(force=True, phase="Finishing checks", current="")
            for digest, result, flags in runner.finish(on_wait=waiting):
                record(digest, result, flags)
            drain()
    except JobStopped:
        if runner:
            # Checks of files already read don't need the drive: give them a moment to finish.
            for digest, result, flags in runner.finish(deadline=time.monotonic() + 20):
                record(digest, result, flags)
        raise
    finally:
        try:
            flush()
        finally:
            if runner:
                runner.close()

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
    if runner:
        try:
            with db.tx(conn):
                runner.cache.enforce_cap(conn, int(float(settings.get(conn, "preview_cache_gb")) * 1e9))
        except OSError as e:
            log_event(conn, "warn", "cache", f"Couldn't tidy the preview cache: {e}")
    errors = conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND hash_state='error'", (vol["id"],)).fetchone()[0]
    parts = [f"Hashed {done_files:,} files ({human_bytes(done_bytes)})"]
    if runner:
        health = dict(conn.execute(
            "SELECT c.health, count(DISTINCT c.id) FROM file f JOIN content c ON c.id=f.content_id "
            "WHERE f.volume_id=? AND (f.flags & ?)=0 AND c.health IN ('corrupt','suspect') GROUP BY c.health",
            (vol["id"], int(NOT_HASHED))).fetchall())
        if health.get("corrupt"):
            parts.append(f"{health['corrupt']:,} damaged")
        if health.get("suspect"):
            parts.append(f"{health['suspect']:,} worth a look")
    if errors:
        parts.append(f"{errors} couldn't be read")
    if pending:
        parts.append(f"{pending} possible duplicates on other drives need those drives reconnected to confirm")
    return "; ".join(parts) + "."
