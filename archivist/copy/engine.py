"""The 'copy' job: copies the approved plan's files from one source drive onto the archive
disk being filled, and checks every copy by reading it back.

For each file:

1. it's read from the source drive once, and hashed while it's read; the hash has to match
   the catalog's (otherwise the source changed or rotted since it was scanned: another
   copy is tried, and if none is left, what was read goes to quarantine, never silently
   away);
2. it's written to a partial file in its folder on the destination
   (``.archivist-partial-<item>``), dated with the oldest modification time among identical
   copies, and synced to disk;
3. once a batch is written, the destination's caches are dropped and every partial file is
   read back from the disk and hashed again. Only a match is given its real name (which
   never replaces an existing file), the folders are synced, and it's recorded in
   ``archive_file``: the plan item is done.

So a file under its real name on the archive was always read back and checked first; a
job that's cut short leaves only partial files, which are removed later.

A read error gets one more try, then the next drive with a copy is used. A file that
doesn't read back right is removed and copied again once; a second failure stops the job,
since the destination itself may be failing. An unplugged archive disk pauses the job, and
it carries on where it stopped. When the disk has less room than planned, the files that
don't fit move on to the next archive disk (pack.repack), and this job stops copying to it.
"""

from __future__ import annotations

import errno
import logging
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

from blake3 import blake3

from archivist import db, settings
from archivist.archive.disks import DENIED, denied_where
from archivist.catalog import log_event
from archivist.copy import cover, eta
from archivist.devices import mounts
from archivist.helper.service import HelperError
from archivist.integrity import av
from archivist.jobs.context import RECHECK_DELAY, JobContext, JobStopped
from archivist.music import retag
from archivist.plan import preflight
from archivist.plan.build import labels as drive_labels
from archivist.plan.names import safe_name, with_number
from archivist.safety.io import PARTIAL_PREFIX, DestWriter, NotRegularFileError, SourceReader
from archivist.util import CHUNK, PARTIAL_SPAN, human_bytes, now_iso, partial_hash

BATCH_FILES = 400
BATCH_BYTES = 2 << 30          # read back at least every 2 GB, so little is ever unverified
FIRST_BATCH_FILES = 25         # the first batch is small, so the first checked copies show soon
FIRST_BATCH_BYTES = 256 << 20
MAX_VERIFY_FAILURES = 3        # files that didn't read back right, in one job, before it stops
SPACE_CHECK_BYTES = 256 << 20  # look at free space again after this much has been written
log = logging.getLogger("archivist.copy")

DEST_GONE = {errno.ENOENT, errno.ENOTCONN, errno.ENODEV, errno.ENXIO, errno.ESHUTDOWN, errno.EIO}


class SourceError(Exception):
    def __init__(self, exc: OSError):
        super().__init__(str(exc))
        self.exc = exc


class DestError(Exception):
    def __init__(self, exc: OSError):
        super().__init__(str(exc))
        self.exc = exc


class Changed(Exception):
    """The source's bytes aren't what was scanned."""


class MovedOn(Exception):
    """The archive disk is full: this file goes on the next one."""


@dataclass
class Work:
    item: int
    content_id: int | None
    size: int
    mtime_ns: int | None
    target: str                 # where it goes (dest_path, or copied_path after a clash)
    section: str
    fid: int
    path_raw: bytes
    name_raw: bytes
    shown: str
    expect: bytes | None        # the catalog's BLAKE3 (None for a file only partly hashed)
    partial: bytes | None
    bad_readbacks: int = 0      # times this job's copy of it didn't read back right
    written: int = 0            # bytes read from the source and written
    adopt: bool = False         # a file is already at the target: check it instead of copying
    digest: bytes | None = None  # what was read from the source
    quarantined: str | None = None
    tmp: Path | None = None     # the partial file, until it's checked and named
    errors: list = field(default_factory=list)
    tags: str | None = None     # songs: the tags to write into the copy (JSON), or None to copy it as it is
    ext: str = ""
    lossless: bool = False
    sound: str | None = None    # the original's sound checksum, measured when it was scanned
    tagged: bool = False        # this copy has the tags written in (and differs from the original)
    out_size: int | None = None  # its size then
    ledger: bytes | None = None  # copied earlier: the BLAKE3 the archive's list has for it


# ── the destination ────────────────────────────────────────────────────────────
_DEST = ("SELECT a.kname, a.dev_path, a.mount_path, a.mount_dev, a.volume_id, v.label, v.set_no, v.role "
         "FROM attached_device a "
         "JOIN volume v ON v.id=a.volume_id WHERE a.match_state='destination' AND v.role='destination' "
         "AND a.mount_path IS NOT NULL ")


def destination(conn, no: int | None = None) -> dict | None:
    """Archive disk ``no`` if it's connected and mounted (by default the one copying is filling)."""
    if no is None:
        plan = approved_plan(conn)
        no = cover.current_disk(conn, plan["id"]) if plan else None
    if no is None:
        d = db.fetch_one(conn, _DEST + "ORDER BY v.set_no LIMIT 1")
    else:
        d = db.fetch_one(conn, _DEST + "AND v.set_no=?", (no,))
    return d if mounts.live(d) else None


def disk_needed(conn) -> int | None:
    """The number of the archive disk copying needs now, or None when it needs none."""
    plan = approved_plan(conn)
    return cover.current_disk(conn, plan["id"]) if plan else None


def approved_plan(conn) -> dict | None:
    return db.fetch_one(conn, "SELECT * FROM plan WHERE state='approved' ORDER BY id DESC LIMIT 1")


def disk_words(conn, no: int) -> str:
    """“archive disk 2 “Archive 2””, or “archive disk 2 (a blank disk you add)”."""
    v = conn.execute("SELECT label FROM volume WHERE role='destination' AND set_no=?", (no,)).fetchone()
    return f"archive disk {no} “{v[0]}”" if v else f"archive disk {no} (a new blank disk)"


def source_areas(ctx: JobContext) -> list[str]:
    paths = [str(ctx.cfg.source_root)]
    paths += [r[0] for r in ctx.conn.execute("SELECT mount_path FROM attached_device WHERE match_state='matched' "
                                             "AND mount_path IS NOT NULL")]
    return paths


def open_destination(ctx: JobContext, no: int | None = None) -> tuple[dict, DestWriter]:
    """Archive disk ``no`` (by default the one being filled), ready to write to. The writer
    can't touch a source drive, nor any other archive disk."""
    dest = destination(ctx.conn, no)

    def gone() -> JobStopped:
        want = no if no is not None else disk_needed(ctx.conn)
        what = disk_words(ctx.conn, want) if want is not None else "the archive disk"
        return JobStopped("destination_disconnected", f"{what[0].upper()}{what[1:]} isn't connected.")

    if not dest:
        raise gone()
    others = [r[0] for r in ctx.conn.execute("SELECT a.mount_path FROM attached_device a JOIN volume v ON "
                                             "v.id=a.volume_id WHERE a.match_state IN ('destination', 'mirror') AND "
                                             "a.mount_path IS NOT NULL AND v.id<>?", (dest["volume_id"],))]
    try:
        return dest, DestWriter(dest["mount_path"], forbidden=source_areas(ctx) + others, dev=dest["mount_dev"])
    except OSError:
        raise gone() from None


def dest_present(conn, writer: DestWriter, vid: int | None = None) -> bool:
    if vid is None:
        dest = destination(conn)
    else:
        dest = db.fetch_one(conn, "SELECT mount_path, mount_dev FROM attached_device WHERE volume_id=? AND "
                                  "match_state='destination' AND mount_path IS NOT NULL", (vid,))
    if not mounts.live(dest) or os.path.realpath(dest["mount_path"]) != writer.root:
        return False
    try:
        writer.check_mounted()
        os.listdir(writer.root)
    except OSError:
        return False
    return True


def dest_failure(ctx: JobContext, writer: DestWriter, e: OSError, what: str, dest: dict | None = None) -> JobStopped:
    """What a write or read error on the archive disk means for the job."""
    who = f"archive disk {dest['set_no']} “{dest['label']}”" if dest else "the archive disk"
    if e.errno == errno.ENOSPC:
        return JobStopped("destination_full", f"{who[0].upper()}{who[1:]} is full.")
    if e.errno in DEST_GONE or e.errno in DENIED:
        if e.errno in DEST_GONE:
            ctx.sleep(RECHECK_DELAY)
        # Refused, and the folder isn't the disk any more: its mount went away and left an empty
        # folder that belongs to root. The disk is mounted again by itself, and copying goes on.
        if not dest_present(ctx.conn, writer, dest["volume_id"] if dest else None):
            return JobStopped("destination_disconnected", f"{who[0].upper()}{who[1:]} was disconnected.")
    if e.errno in DENIED:
        return JobStopped("destination_denied", f"{what} on {who} was refused{denied_where(writer, e)}: "
                          f"{e.strerror or e}.")
    if e.errno == errno.EROFS:
        return JobStopped("destination_errors", f"{who[0].upper()}{who[1:]} switched to read-only, which usually means "
                          "its filesystem needs checking (chkdsk in Windows).")
    return JobStopped("destination_errors", f"{what} on {who} failed: {e.strerror or e}.")



def flush_destination(ctx: JobContext, dest: dict) -> None:
    """Drop the destination's cached blocks so copies are read back from the disk itself."""
    if ctx.helper is None or not hasattr(ctx.helper, "flush_destination"):
        return
    try:
        ctx.helper.flush_destination(dest["dev_path"])
    except HelperError as e:
        log_event(ctx.conn, "warn", "flush_failed", f"Couldn't empty the destination's cache before checking copies "
                  f"({e}). Copies are still read back, but some reads may come from memory.", job_id=ctx.job_id,
                  dedup_key=f"flush:{ctx.job_id}")


# ── what this drive can give ───────────────────────────────────────────────────
def work_list(conn, plan_id: int, vid: int, no: int) -> list[Work]:
    """Every item still to copy to archive disk ``no`` that this drive holds a readable copy
    of, in the order the files sit on the drive (so a spinning disk reads them with little
    seeking)."""
    unreadable = cover.UNREADABLE
    not_tried = "(p.tried IS NULL OR instr(p.tried, ',' || ? || ',') = 0)"
    cols = ("p.id AS item, p.content_id, p.size, p.mtime_ns, coalesce(p.copied_path, p.dest_path) AS target, "
            "p.section, p.attempts, p.tags, f.id AS fid, f.name_raw, f.name, f.inode, f.read_error, f.partial_hash, "
            "d.path_raw, d.path")
    rows = db.fetch_all(conn,
        f"SELECT {cols}, c.blake3 FROM plan_item p JOIN file f ON f.content_id=p.content_id JOIN dir d ON d.id=f.dir_id "
        f"JOIN content c ON c.id=p.content_id WHERE {cover.TODO}{cover.ON_DISK} AND p.content_id IS NOT NULL "
        f"AND f.volume_id=? AND (f.flags & ?)=0 AND {not_tried} "
        f"UNION ALL SELECT {cols}, NULL FROM plan_item p JOIN file f ON f.id=p.file_id JOIN dir d ON d.id=f.dir_id "
        f"WHERE {cover.TODO}{cover.ON_DISK} AND p.content_id IS NULL AND f.volume_id=? AND (f.flags & ?)=0 "
        f"AND {not_tried}",
        (plan_id, no, vid, unreadable, vid, plan_id, no, vid, unreadable, vid))
    best: dict[int, dict] = {}
    for r in rows:
        cur = best.get(r["item"])
        if cur is None or (bool(cur["read_error"]), cur["fid"]) > (bool(r["read_error"]), r["fid"]):
            best[r["item"]] = r
    out = []
    sound = _sound_facts(conn, {r["content_id"] for r in best.values() if r["tags"] and r["content_id"]})
    for r in sorted(best.values(), key=lambda r: (r["inode"] or 0, r["fid"])):
        shown = f"{r['path']}/{r['name']}" if r["path"] else r["name"]
        lossless, checksum = sound.get(r["content_id"], (False, None))
        out.append(Work(item=r["item"], content_id=r["content_id"], size=r["size"], mtime_ns=r["mtime_ns"],
                        target=r["target"], section=r["section"], fid=r["fid"], path_raw=r["path_raw"] or b"",
                        name_raw=r["name_raw"], shown=shown, expect=r["blake3"], partial=r["partial_hash"],
                        tags=r["tags"] if checksum else None, ext=r["name"].rpartition(".")[2].lower(),
                        lossless=lossless, sound=checksum))
    return out


def _sound_facts(conn, cids: set) -> dict[int, tuple[bool, str | None]]:
    """For songs to tag: whether each is lossless, and its sound checksum from the scan."""
    out = {}
    ids = sorted(cids)
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        for cid, lossless, packets, pcm in conn.execute(
                f"SELECT am.content_id, am.lossless, aa.audio_md5, aa.pcm_md5 FROM audio_meta am JOIN audio_analysis aa "
                f"ON aa.content_id=am.content_id WHERE am.content_id IN ({','.join('?' * len(chunk))})", chunk):
            out[cid] = (bool(lossless), pcm if lossless else packets)
    return out


def other_copies(conn, w: Work, vid: int) -> bool:
    """Another drive, not tried yet, has these bytes."""
    if w.content_id is None:
        return False
    tried = conn.execute("SELECT tried FROM plan_item WHERE id=?", (w.item,)).fetchone()
    tried = (tried[0] if tried else None) or ""
    for (v,) in conn.execute("SELECT DISTINCT f.volume_id FROM file f JOIN volume v ON v.id=f.volume_id "
                             "WHERE f.content_id=? AND v.role='source' AND (f.flags & ?)=0 AND f.volume_id<>?",
                             (w.content_id, cover.UNREADABLE, vid)):
        if f",{v}," not in tried:
            return True
    return False


# ── the job ────────────────────────────────────────────────────────────────────
class Copier:
    def __init__(self, ctx: JobContext, plan: dict, dest: dict, writer: DestWriter):
        self.ctx = ctx
        self.conn = ctx.conn
        self.plan = plan
        self.dest = dest
        self.no = dest["set_no"] or 1
        self.writer = writer
        self.full = False               # the disk had no room for the rest: it moved on to the next disk
        self.vol = ctx.volume()
        self.vid = self.vol["id"]
        m = ctx.mount()
        self.connection_id = m.get("connection_id")
        self.mount_b = os.fsencode(m["mount_path"])
        self.reader = SourceReader([m["mount_path"]])
        self.names: dict[str, dict[str, str]] = {}       # folder -> casefold name -> name, on the destination
        self.keep = 0
        self.since_space_check = SPACE_CHECK_BYTES
        self.verify_failures = 0
        self.pending: list[Work] = []     # written this batch, not yet checked
        self.stats = {"files": 0, "bytes": 0, "failed": 0, "quarantined": 0, "adopted": 0, "renamed": 0, "moved_on": 0,
                      "tagged": 0, "untagged": 0}
        self.read_seconds = 0.0
        self.read_bytes = 0
        self.src_seconds = 0.0          # of read_seconds, the time spent waiting on the old drive alone
        self.pace = eta.pace(self.conn)
        self.src_bps = eta.read_speed(self.conn, self.vid)
        self._labels: dict[int, str] | None = None
        self.bytes_base = 0             # bytes of this drive's files done before the one being copied
        self.bytes_total = 0

    # names on the destination -------------------------------------------------
    def _folder(self, folder: str) -> dict[str, str]:
        if folder not in self.names:
            self.names[folder] = {n.casefold(): n for n in self.writer.names_in(folder) if not n.startswith(PARTIAL_PREFIX)}
        return self.names[folder]

    def _taken(self, target: str) -> str | None:
        folder, _, name = target.rpartition("/")
        return self._folder(folder).get(name.casefold())

    def _note(self, target: str) -> None:
        folder, _, name = target.rpartition("/")
        self._folder(folder)[name.casefold()] = name

    def _free_name(self, target: str) -> str:
        """The next ' (2)', ' (3)', ... name that's free on the destination and in the plan."""
        folder, _, name = target.rpartition("/")
        n = 2
        while True:
            cand = with_number(name, n)
            path = f"{folder}/{cand}" if folder else cand
            if not self._taken(path) and not self.conn.execute(
                    "SELECT 1 FROM plan_item WHERE plan_id=? AND dest_path=?", (self.plan["id"], path)).fetchone():
                return path
            n += 1

    def _move_to(self, w: Work, path: str) -> None:
        w.target = path
        self.conn.execute("UPDATE plan_item SET copied_path=? WHERE id=?", (path, w.item))
        self.stats["renamed"] += 1

    # space ------------------------------------------------------------------
    def _check_space(self, size: int) -> None:
        self.since_space_check += size
        if self.since_space_check < SPACE_CHECK_BYTES and size < SPACE_CHECK_BYTES:
            return
        self.since_space_check = 0
        try:
            free, total = self.writer.free_space()
        except OSError as e:
            raise dest_failure(self.ctx, self.writer, e, "Checking free space", self.dest) from None
        if not self.keep:
            self.keep = preflight.margin(self.conn, total)
        if free - size < self.keep:
            self.move_on(free)
            raise MovedOn()

    def move_on(self, free: int | None = None) -> None:
        """The disk has no room for the rest of what was planned for it: that goes on the next
        disk instead (what's been written and waits to be read back stays)."""
        from archivist.archive import pack
        from archivist.copy import control
        skip = [w.item for w in self.pending]
        out = pack.repack(self.conn, self.plan["id"], self.no, full=self.no, skip=skip)
        control.mark_full(self.conn, self.plan["id"], self.no)
        self.full = True
        self.stats["moved_on"] += out["moved"]
        disk = f"archive disk {self.no} “{self.dest['label']}”"
        left = f" with {human_bytes(free)} free, keeping {human_bytes(self.keep)} as the safety margin" if free else ""
        log_event(self.conn, "info", "disk_full", f"{disk[0].upper()}{disk[1:]} is full{left}. "
                  f"{out['moved']:,} file{'s' if out['moved'] != 1 else ''} planned for it go on archive disk "
                  f"{self.no + 1} instead.", job_id=self.ctx.job_id, volume_id=self.dest["volume_id"],
                  dedup_key=f"diskfull:{self.plan['id']}:{self.no}")

    # one file -----------------------------------------------------------------
    def _source_path(self, w: Work) -> bytes:
        return self.mount_b + b"/" + w.path_raw + b"/" + w.name_raw if w.path_raw else self.mount_b + b"/" + w.name_raw

    def write_one(self, w: Work) -> None:
        """Read the file from the source and write it to the destination (not yet verified)."""
        taken = self._taken(w.target)
        if taken is not None:
            if taken != w.target.rpartition("/")[2]:
                self._move_to(w, self._free_name(w.target))         # same name in other capitals: Windows would clash
            else:
                row = self.conn.execute("SELECT blake3, state, content_id, tags FROM archive_file WHERE volume_id=? "
                                        "AND dest_path=?", (self.dest["volume_id"], w.target)).fetchone()
                if row and row[1] == "ok" and w.expect is not None and (
                        row[0] == w.expect or (row[3] is not None and row[2] == w.content_id)):
                    w.adopt = True          # copied earlier (as it is, or with tags written in), and verified then
                    w.digest = w.ledger = row[0]
                    return
                if row and row[1] == "ok":
                    self._move_to(w, self._free_name(w.target))     # the archive has something else there
                else:
                    w.adopt = True          # unknown file at that name: read it back and see
                    return
        self._check_space(w.size)
        fd = tmp = None
        try:
            try:
                fd, tmp = self.writer.open_partial(w.target, w.item)
            except OSError as e:
                raise DestError(e) from None
            h = blake3()
            head = bytearray()
            tail = bytearray()
            total = 0
            # A song getting tags is read whole first: they're written in memory, once its
            # bytes are known to be the ones scanned.
            whole = bytearray() if (w.tags and w.expect is not None and w.sound
                                    and retag.can_tag(w.ext, w.size)) else None
            t0 = time.monotonic()
            chunks = self.reader.read_chunks(self._source_path(w), CHUNK)
            while True:
                t1 = time.monotonic()
                try:
                    chunk = next(chunks)
                except StopIteration:
                    self.src_seconds += time.monotonic() - t1
                    break
                except OSError as e:
                    raise SourceError(e) from None
                self.src_seconds += time.monotonic() - t1
                h.update(chunk)
                total += len(chunk)
                # A big file takes minutes: the count of bytes moves as it's read (at most once a
                # second), so the page shows progress and the stall watch knows reading goes on.
                self.ctx.report(bytes_done=min(self.bytes_base + total, self.bytes_total))
                if w.expect is None:
                    if len(head) < PARTIAL_SPAN:
                        need = PARTIAL_SPAN - len(head)
                        head += chunk[:need]
                        rest = chunk[need:]
                    else:
                        rest = chunk
                    if rest:
                        tail += rest
                        if len(tail) > PARTIAL_SPAN:
                            del tail[:len(tail) - PARTIAL_SPAN]
                if whole is not None:
                    whole += chunk
                else:
                    try:
                        self.writer.write(fd, chunk)
                    except OSError as e:
                        raise DestError(e) from None
                self.ctx.check_stop()
            self.read_seconds += time.monotonic() - t0
            self.read_bytes += total
            digest = h.digest()
            w.written = total
            changed = total != w.size or (w.expect is not None and digest != w.expect) or (
                w.expect is None and w.partial is not None and partial_hash(total, bytes(head), bytes(tail)) != w.partial)
            w.digest = digest
            target = w.target
            if changed:
                if other_copies(self.conn, w, self.vid):
                    raise Changed()
                target = self._quarantine_path(w)
                w.quarantined = target
            if whole is not None:
                self._write_whole(fd, w, bytes(whole), tag=not changed)
            try:
                self.writer.seal(fd, w.mtime_ns)
            except OSError as e:
                fd = None
                raise DestError(e) from None
            fd = None
            w.tmp, tmp = tmp, None
            self._note(target)          # keep the name for it while it waits to be checked
        except BaseException:
            self.writer.abort(fd, tmp)
            raise

    def _write_whole(self, fd: int, w: Work, data: bytes, tag: bool) -> None:
        """Write a song read whole: with its tags written in when that works, else as it is."""
        if tag:
            try:
                data = retag.apply(data, w.ext, json.loads(w.tags))
                w.tagged = True
                w.digest = blake3(data).digest()
                w.out_size = len(data)
            except (retag.RetagError, ValueError) as e:
                self._untagged(w, f"the tags couldn't be written into it ({e})")
        view = memoryview(data)
        for i in range(0, len(data), CHUNK):
            try:
                self.writer.write(fd, view[i:i + CHUNK])
            except OSError as e:
                raise DestError(e) from None
            self.ctx.check_stop()

    def _untagged(self, w: Work, why: str) -> None:
        """This song is copied as it is, without the tags (they still name its place in the archive)."""
        w.tags = None
        w.tagged = False
        w.out_size = None
        self.stats["untagged"] += 1
        log_event(self.conn, "warn", "tags_not_written", f"{w.shown}: {why}. It's copied unchanged; its place and name "
                  "in the archive still come from the tags it lacked.", job_id=self.ctx.job_id, volume_id=self.vid,
                  dedup_key=f"untagged:{self.ctx.job_id}")

    def _sound_ok(self, w: Work) -> bool:
        """The tagged copy's sound is bit-for-bit the original's (as measured when it was scanned)."""
        try:
            got = av.sound_checksum(str(self.writer.resolve(w.tmp)), w.lossless, timeout=max(300.0, w.size / 1e6))
        except OSError:
            return False
        return got is not None and got == w.sound

    def _quarantine_path(self, w: Work) -> str:
        if self._labels is None:
            self._labels = drive_labels(self.conn)
        parts = [p for p in os.fsdecode(w.path_raw).split("/") if p] + [os.fsdecode(w.name_raw)]
        safe = [safe_name(p)[0] for p in parts]
        path = "/".join(["_Quarantine", self._labels.get(self.vid, f"Drive {self.vid}"), *safe])
        return self._free_name(path) if self._taken(path) else path

    # failures -------------------------------------------------------------------
    def _tried(self, w: Work, why: str) -> None:
        """This drive can't give a good copy: leave it to the next drive, or give up."""
        w.errors.append(why)
        row = self.conn.execute("SELECT tried FROM plan_item WHERE id=?", (w.item,)).fetchone()
        tried = (row[0] if row else None) or ","
        tried += f"{self.vid},"
        more = other_copies(self.conn, w, self.vid)
        self.conn.execute("UPDATE plan_item SET tried=?, attempts=attempts+1, error=?, copy_state=? WHERE id=?",
                          (tried, why, None if more else "failed", w.item))
        if not more:
            self.stats["failed"] += 1
            log_event(self.conn, "error", "copy_failed", f"Couldn't copy {w.shown} from “{self.vol['label']}”: {why} "
                      "No other drive has it.", job_id=self.ctx.job_id, volume_id=self.vid,
                      dedup_key=f"copyfail:{self.ctx.job_id}")

    def copy_with_retry(self, w: Work) -> bool:
        """Write one file; True if it's waiting to be verified."""
        for attempt in (1, 2):
            try:
                self.write_one(w)
                return True
            except Changed:
                self._tried(w, f"It read differently from when it was scanned on “{self.vol['label']}”.")
                log_event(self.conn, "warn", "read_mismatch", f"{w.shown} on “{self.vol['label']}” read differently "
                          "from when it was scanned; another copy is used. The drive may be unreliable.",
                          job_id=self.ctx.job_id, volume_id=self.vid, dedup_key=f"cmismatch:{self.ctx.job_id}")
                return False
            except MovedOn:
                return False
            except DestError as e:
                if e.exc.errno == errno.ENOSPC:
                    self.move_on()          # fuller than it said: the rest goes on the next disk
                    return False
                raise dest_failure(self.ctx, self.writer, e.exc, "Writing", self.dest) from None
            except SourceError as e:
                exc = e.exc
                if isinstance(exc, NotRegularFileError):
                    self._tried(w, "It isn't a regular file on the drive any more.")
                    return False
                if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                    if not self.ctx.drive_present():
                        raise JobStopped("drive_disconnected", "The drive was disconnected.") from None
                    self._tried(w, "It isn't on the drive where the scan found it.")
                    return False
                self.ctx.io_error(exc, "copy", path=w.shown, file_id=w.fid)    # stops the job if the drive is gone
                if attempt == 2:
                    self._tried(w, f"Reading it failed twice: {exc.strerror or exc}.")
                    return False
        return False

    # verify -----------------------------------------------------------------
    def verify(self, batch: list[Work]) -> list[Work]:
        """Read back every file written in the batch, and name the ones that read back right.
        Returns the ones to copy again."""
        if not batch:
            return []
        try:
            for w in batch:
                self.writer.evict(w.target if w.adopt else w.tmp)
        except OSError as e:
            raise dest_failure(self.ctx, self.writer, e, "Reading back", self.dest) from None
        flush_destination(self.ctx, self.dest)
        again: list[Work] = []
        good: list[Work] = []
        self.ctx.report(force=True, phase="Checking copies", checking=len(batch), checked=0)
        try:
            self._verify_each(batch, again, good)
        finally:
            self._name_and_record(good)   # whatever read back right counts, even if the job stops here
        self.ctx.report(force=True, phase="Copying", checking=None, checked=None)
        return again

    def _verify_each(self, batch: list[Work], again: list[Work], good: list[Work]) -> None:
        for k, w in enumerate(batch):
            self.ctx.check_stop()
            self.ctx.report(checked=k)
            if w.adopt and w.digest is not None and w.digest == (w.ledger or w.expect) and \
                    self._ledger_ok(w.target, w.ledger or w.expect):
                good.append(w)
                continue
            try:
                h = blake3()
                n = 0
                for chunk in self.writer.read_chunks(w.target if w.adopt else w.tmp):
                    h.update(chunk)
                    n += len(chunk)
                    self.ctx.report()       # (at most once a second: reading back goes on)
                got = h.digest()
            except FileNotFoundError as e:
                # Gone because the disk was unplugged (its mount folder empties) isn't a bad copy.
                if not dest_present(self.conn, self.writer, self.dest["volume_id"] if self.dest else None):
                    raise dest_failure(self.ctx, self.writer, e, "Reading back", self.dest) from None
                got, n = None, -1
            except OSError as e:
                raise dest_failure(self.ctx, self.writer, e, "Reading back", self.dest) from None
            if w.adopt:
                if got is not None and w.expect is not None and got == w.expect:
                    w.digest = got
                    good.append(w)
                    self.stats["adopted"] += 1
                else:
                    w.adopt = False         # someone else's file: copy ours next to it
                    self._move_to(w, self._free_name(w.target))
                    again.append(w)
                continue
            if got == w.digest and n == (w.written if w.quarantined else (w.out_size if w.tagged else w.size)):
                if w.tagged and not self._sound_ok(w):
                    # Never kept: the original is copied unchanged instead.
                    self.writer.abort(None, w.tmp)
                    w.tmp = None
                    folder, _, name = w.target.rpartition("/")
                    self._folder(folder).pop(name.casefold(), None)
                    self._untagged(w, "with the tags written in, its sound didn't check out as the original's")
                    w.digest = None
                    again.append(w)
                    continue
                good.append(w)
                continue
            # It didn't read back right: remove our copy and try once more.
            self.verify_failures += 1
            self.writer.abort(None, w.tmp)
            w.tmp = None
            folder, _, name = (w.quarantined or w.target).rpartition("/")
            self._folder(folder).pop(name.casefold(), None)
            log_event(self.conn, "error", "verify_failed", f"{w.quarantined or w.target} didn't read back the same as it "
                      "was written. It's copied again; if this keeps happening the destination drive may be failing.",
                      job_id=self.ctx.job_id, dedup_key=f"verify:{self.ctx.job_id}")
            if self.verify_failures >= MAX_VERIFY_FAILURES:
                raise JobStopped("destination_errors", f"{self.verify_failures} copies didn't read back the same as "
                                 "they were written. The destination drive may be failing: check it before going on.")
            w.bad_readbacks += 1
            if w.bad_readbacks >= 2:
                self.conn.execute("UPDATE plan_item SET copy_state='failed', attempts=attempts+1, error=? WHERE id=?",
                                  ("It didn't read back right from the destination, twice.", w.item))
                self.stats["failed"] += 1
            else:
                w.quarantined = None
                again.append(w)

    def _name_and_record(self, good: list[Work]) -> None:
        """Give each checked copy its real name, sync the folders, and only then record it."""
        if not good:
            return
        named: list[tuple[Work, str, bool]] = []
        dirs: set[str] = set()
        err: OSError | None = None
        for w in good:
            if w.adopt:
                named.append((w, w.target, not self._ledger_ok(w.target, w.ledger or w.expect)))
                continue
            target = w.quarantined or w.target
            try:
                try:
                    self.writer.place(w.tmp, target)
                except FileExistsError:
                    # Something took the name meanwhile: it stays, ours gets the next free one.
                    target = self._free_name(target)
                    if w.quarantined:
                        w.quarantined = target
                    else:
                        self._move_to(w, target)
                    self.writer.place(w.tmp, target)
            except OSError as e:
                err = e
                break
            w.tmp = None
            self._note(target)
            dirs.add(str(self.writer.resolve(target).parent))
            named.append((w, target, True))
        if dirs:
            try:
                self.writer.sync_dirs(dirs)
            except OSError as e:
                err = err or e
                named = [n for n in named if not n[2]]   # their names may not be on the disk yet
        self._record(named)
        if err is not None:
            raise dest_failure(self.ctx, self.writer, err, "Naming the copies", self.dest)

    def _ledger_ok(self, path: str, digest: bytes | None) -> bool:
        row = self.conn.execute("SELECT blake3 FROM archive_file WHERE volume_id=? AND dest_path=? AND state='ok' "
                                "AND problem IS NULL", (self.dest["volume_id"], path)).fetchone()
        return bool(row) and row[0] == digest

    def _record(self, rows: list) -> None:
        if not rows:
            return
        now = now_iso()
        with db.tx(self.conn):
            for w, where, new in rows:
                digest = w.digest
                if new:
                    self.conn.execute(
                        "INSERT INTO archive_file (volume_id, dest_path, content_id, blake3, size, kind, source_file_id, "
                        "plan_id, copied_at, verified_at, state, tags) VALUES (?,?,?,?,?,'copy',?,?,?,?,'ok',?) "
                        "ON CONFLICT(volume_id, dest_path) DO UPDATE SET content_id=excluded.content_id, "
                        "blake3=excluded.blake3, size=excluded.size, kind='copy', source_file_id=excluded.source_file_id, "
                        "plan_id=excluded.plan_id, copied_at=excluded.copied_at, verified_at=excluded.verified_at, state='ok', "
                        "problem=NULL, found=NULL, tags=excluded.tags",
                        (self.dest["volume_id"], where, None if w.quarantined else w.content_id, digest,
                         w.written if w.quarantined else (w.out_size if w.tagged else w.size), w.fid,
                         self.plan["id"], now, now, w.tags if w.tagged else None))
                    if w.tagged:
                        self.stats["tagged"] += 1
                if w.quarantined:
                    self.conn.execute(
                        "UPDATE plan_item SET copy_state='quarantined', copied_path=?, copied_from=?, error=? WHERE id=?",
                        (where, w.fid, f"It read differently from when it was scanned, on every drive that has it, so "
                                       f"what “{self.vol['label']}” gave was put in quarantine.", w.item))
                    self.stats["quarantined"] += 1
                else:
                    self.conn.execute("UPDATE plan_item SET copy_state='done', copied_from=?, error=NULL, "
                                      "copied_path=CASE WHEN dest_path=? THEN NULL ELSE ? END WHERE id=?",
                                      (w.fid, where, where, w.item))
                self.stats["files"] += 1
                self.stats["bytes"] += w.size

    # the loop ---------------------------------------------------------------
    def run(self) -> str:
        t0 = time.monotonic()
        work = work_list(self.conn, self.plan["id"], self.vid, self.no)
        log.info("copy job %s: %d files to copy from “%s”, listed in %.1f s", self.ctx.job_id, len(work),
                 self.vol["label"], time.monotonic() - t0)
        try:
            self._loop(work)
        finally:
            for w in self.pending:
                if w.tmp is not None:
                    self.writer.abort(None, w.tmp)     # written but never checked: not part of the archive
        s = self.stats
        text = (f"Copied {s['files']:,} file{'s' if s['files'] != 1 else ''} ({human_bytes(s['bytes'])}) from "
                f"“{self.vol['label']}” to archive disk {self.no} “{self.dest['label']}”, each read back and checked.")
        if self.full:
            text += f" That disk is full: the rest goes on archive disk {self.no + 1}."
        if s["tagged"]:
            text += (f" {s['tagged']:,} song{'s' if s['tagged'] != 1 else ''} got the tags they lacked written in, "
                     "each checked to sound bit-for-bit like the original.")
        if s["untagged"]:
            text += f" {s['untagged']:,} couldn't take their tags and were copied unchanged."
        if s["quarantined"]:
            text += f" {s['quarantined']:,} read differently from when they were scanned and went to quarantine."
        if s["failed"]:
            text += f" {s['failed']:,} couldn't be copied: see the Plan page."
        return text

    def _left(self, files: int, nbytes: int) -> int:
        """Seconds of copying left on this drive, at the pace learnt so far."""
        bps = self.read_bytes / self.src_seconds if self.src_seconds > 2 else self.src_bps
        return round(self.pace.seconds(files, nbytes, bps))

    def _measured(self, files: int, nbytes: int, seconds: float, src_seconds: float, src_bytes: int) -> None:
        """A batch written and checked: learn the pace from it, and note how fast this drive reads."""
        self.pace = eta.record(self.conn, files, nbytes, seconds, src_seconds, src_bytes)
        if self.connection_id and self.src_seconds > 2 and self.read_bytes:
            self.conn.execute("UPDATE connection SET measured_read_mbps=? WHERE id=?",
                              (round(self.read_bytes / self.src_seconds / 1e6, 1), self.connection_id))

    def _loop(self, work: list[Work]) -> None:
        total_bytes = sum(w.size for w in work)
        self.bytes_total = total_bytes
        done_bytes = 0
        first = True
        self.ctx.report(force=True, phase="Copying", files_total=len(work), bytes_total=total_bytes, files_done=0,
                        bytes_done=0, failed=0, destination=self.dest["label"],
                        eta_seconds=self._left(len(work), total_bytes))
        queue = list(work)
        i = 0
        while i < len(queue):
            if settings.get(self.conn, "dry_run"):
                raise JobStopped("dry_run", "Dry run was switched on.")
            self.pending = []
            size = 0
            started, src0, read0, n, nbytes = time.monotonic(), self.src_seconds, self.read_bytes, 0, 0
            most_files, most_bytes = BATCH_FILES, BATCH_BYTES
            if first:
                most_files, most_bytes = min(FIRST_BATCH_FILES, most_files), min(FIRST_BATCH_BYTES, most_bytes)
            first = False
            while i < len(queue) and len(self.pending) < most_files and (
                    not self.pending or size + queue[i].size <= most_bytes):
                w = queue[i]
                i += 1
                self.ctx.check_stop()
                state = self.conn.execute("SELECT copy_state, disk_no FROM plan_item WHERE id=?", (w.item,)).fetchone()
                if state is None or state[0] is not None or state[1] != self.no:
                    continue            # done meanwhile, the plan was replaced, or it moved on to the next disk
                self.ctx.report(current=w.shown)
                self.bytes_base = min(done_bytes, total_bytes)
                if self.copy_with_retry(w):
                    self.pending.append(w)
                    size += w.size
                n += 1
                nbytes += w.size
                done_bytes += w.size
                files_done, bytes_done = min(i, len(work)), min(done_bytes, total_bytes)
                self.ctx.report(files_done=files_done, bytes_done=bytes_done,
                                failed=self.stats["failed"], copied=self.stats["files"],
                                mbps=round(self.read_bytes / self.read_seconds / 1e6, 1) if self.read_seconds else None,
                                eta_seconds=self._left(len(work) - files_done, total_bytes - bytes_done))
            queue += self.verify(self.pending)
            self.pending = []
            if n:
                self._measured(n, nbytes, time.monotonic() - started, self.src_seconds - src0, self.read_bytes - read0)
            self.ctx.report(force=True, copied=self.stats["files"], failed=self.stats["failed"],
                            eta_seconds=self._left(len(work) - min(i, len(work)),
                                                   total_bytes - min(done_bytes, total_bytes)))


def run_copy(ctx: JobContext) -> str:
    from archivist.archive.disks import note_free
    from archivist.copy import control
    conn = ctx.conn
    plan = approved_plan(conn)
    if not plan:
        return "Nothing to copy: there's no approved plan."
    if settings.get(conn, "dry_run"):
        raise JobStopped("dry_run", "Dry run is on.")
    no = cover.current_disk(conn, plan["id"])
    if no is None:
        control.after_drive(conn, plan["id"], None)
        return "Nothing left to copy."
    dest, writer = open_destination(ctx, no)
    # Before the first file: placing what goes on this disk (the first time copying reaches it)
    # and finding which files this drive gives can take a while with a large plan.
    ctx.report(force=True, phase="Getting ready", files_total=None, files_done=0, bytes_total=None, bytes_done=0,
               eta_seconds=None, current=None)
    note_free(conn, dest["volume_id"], dest["mount_path"], dest["mount_dev"])
    t0 = time.monotonic()
    control.fit_disk(conn, plan["id"], no, dest["volume_id"])
    copier = Copier(ctx, plan, dest, writer)
    log.info("copy job %s: ready in %.1f s", ctx.job_id, time.monotonic() - t0)
    try:
        summary = copier.run()
    finally:
        note_free(conn, dest["volume_id"], dest["mount_path"], dest["mount_dev"])
    control.after_drive(conn, plan["id"], copier.vid, copier.no)
    return summary
