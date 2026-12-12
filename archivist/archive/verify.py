"""The 'verify' job: checking an archive disk (the destination or the mirror).

Every file the archive recorded on the disk is read back from the disk itself (its cached
blocks are dropped first) and hashed again; the hash has to be the one recorded when it was
copied. Archived files are never edited, so it's also the hash of the original.

What a check finds is recorded with each file (``archive_file.problem``): ``missing``,
``mismatch`` (the bytes changed: the disk is rotting, or something edited the file) or
``unreadable`` (the disk returned errors). A later check that reads it right clears it.
It also lists files on the disk the archive didn't put there, and never touches them.

Checking only reads. It can run once a month by itself (the "scrub", Settings); it's
picked up where it stopped if the disk is unplugged or the job paused.
"""

from __future__ import annotations

import json
import os
import stat

from blake3 import blake3

from archivist import db
from archivist.archive import disks
from archivist.catalog import log_event
from archivist.jobs.context import JobContext, JobStopped
from archivist.safety.io import PARTIAL_PREFIX, NotRegularFileError, SourceReader
from archivist.util import CHUNK, human_bytes, now_iso

_HAS_FADVISE = hasattr(os, "posix_fadvise")
SAVE_EVERY = 500               # results written to the catalog this often
MAX_EXAMPLES = 300


def _hash(reader: SourceReader, path: bytes, ctx: JobContext) -> tuple[bytes, int]:
    fd = reader.open(path)
    try:
        if _HAS_FADVISE:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)     # read it from the disk, not from memory
        h = blake3()
        n = 0
        while True:
            buf = os.read(fd, CHUNK)
            if not buf:
                break
            h.update(buf)
            n += len(buf)
            ctx.check_stop()
        return h.digest(), n
    finally:
        reader.done_with(fd)


def _start_run(ctx: JobContext, vid: int) -> int:
    rid = ctx.checkpoint.get("run_id")
    if rid and ctx.conn.execute("SELECT 1 FROM verify_run WHERE id=? AND volume_id=?", (rid, vid)).fetchone():
        ctx.conn.execute("UPDATE verify_run SET state='running' WHERE id=?", (rid,))
        return rid
    rid = ctx.conn.execute("INSERT INTO verify_run (volume_id, job_id, scheduled, started_at, state) "
                           "VALUES (?,?,?,?, 'running')",
                           (vid, ctx.job_id, int(bool(ctx.params.get("scheduled"))), now_iso())).lastrowid
    ctx.save_checkpoint(run_id=rid, after=None)
    return rid


def unexpected_files(mount: str, recorded: set[str], ctx: JobContext) -> tuple[list[dict], int, int, int]:
    """Files on the disk the archive didn't put there: (examples, count, bytes, leftover partial files)."""
    root = os.fsencode(mount)
    examples: list[dict] = []
    count = size = partials = 0
    prefix = os.fsencode(PARTIAL_PREFIX)
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root)
        rel_dir = b"" if rel_dir == b"." else rel_dir
        if not rel_dir:
            dirnames[:] = [d for d in dirnames if os.fsdecode(d) not in disks.SYSTEM_DIRS
                           and not os.fsdecode(d).startswith(".Trash-")]
        dirnames.sort()
        for nm in sorted(filenames):
            if nm.startswith(prefix):
                partials += 1
                continue
            rel = os.fsdecode(os.path.join(rel_dir, nm) if rel_dir else nm)
            if rel in recorded or not disks.listed(rel):
                continue
            try:
                st = os.lstat(os.path.join(dirpath, nm))
            except OSError:
                continue
            count += 1
            size += st.st_size
            if len(examples) < MAX_EXAMPLES:
                examples.append({"path": rel, "size": st.st_size, "link": stat.S_ISLNK(st.st_mode)})
        ctx.check_stop()
    return examples, count, size, partials


def run_verify(ctx: JobContext) -> str:
    conn = ctx.conn
    d = disks.by_volume(conn, ctx.volume_id)
    if not d:
        return "Nothing to check: that isn't an archive disk."
    who = disks.name(d)
    if not disks.connected(d):
        raise JobStopped("archive_disconnected", f"{who[0].upper()}{who[1:]} isn't connected.")
    mount = d["mount_path"]
    root = os.path.realpath(mount)
    dev = os.stat(root).st_dev
    reader = SourceReader([root])
    vid = d["volume_id"]
    rid = _start_run(ctx, vid)
    after = ctx.checkpoint.get("after")
    rows = db.fetch_all(conn, "SELECT id, dest_path, blake3, size, state, problem FROM archive_file WHERE volume_id=? "
                              "AND (? IS NULL OR dest_path > ?) ORDER BY dest_path", (vid, after, after))
    total_files = conn.execute("SELECT count(*), coalesce(sum(size), 0) FROM archive_file WHERE volume_id=?",
                               (vid,)).fetchone()
    done_before = conn.execute("SELECT files, bytes FROM verify_run WHERE id=?", (rid,)).fetchone()
    files_done, bytes_done = done_before[0], done_before[1]
    ctx.report(force=True, phase="Reading every file back", files_total=total_files[0], bytes_total=total_files[1],
               files_done=files_done, bytes_done=bytes_done, disk=d["label"])
    disks.flush(ctx, d)

    results: list[tuple] = []           # (row id, problem, found, size)
    counts = {"ok": 0, "missing": 0, "mismatch": 0, "unreadable": 0}

    def save(last_path: str | None) -> None:
        if not results:
            return
        now = now_iso()
        with db.tx(conn):
            for aid, problem, found, _size in results:
                if problem is None:
                    conn.execute("UPDATE archive_file SET problem=NULL, found=NULL, verified_at=?, checked_at=? "
                                 "WHERE id=?", (now, now, aid))
                else:
                    conn.execute("UPDATE archive_file SET problem=?, found=?, checked_at=? WHERE id=?",
                                 (problem, found, now, aid))
            conn.execute("UPDATE verify_run SET files=files+?, bytes=bytes+?, ok=ok+?, missing=missing+?, "
                         "mismatch=mismatch+?, unreadable=unreadable+? WHERE id=?",
                         (len(results), sum(r[3] for r in results), sum(1 for r in results if r[1] is None),
                          sum(1 for r in results if r[1] == "missing"), sum(1 for r in results if r[1] == "mismatch"),
                          sum(1 for r in results if r[1] == "unreadable"), rid))
            ctx.save_checkpoint(after=last_path)
        results.clear()

    def gone() -> bool:
        try:
            return os.stat(root).st_dev != dev or not os.listdir(root)
        except OSError:
            return True

    last = None
    try:
        for r in rows:
            ctx.check_stop()
            path = os.path.join(root, r["dest_path"])
            expect = bytes(r["blake3"])
            ctx.report(current=r["dest_path"])
            problem = found = None
            try:
                if not expect:                  # a damaged file kept aside: what it holds isn't known
                    if not os.path.isfile(path):
                        raise FileNotFoundError(path)
                    got, n = expect, r["size"]
                else:
                    got, n = _hash(reader, os.fsencode(path), ctx)
                if got != expect or n != r["size"]:
                    problem, found = "mismatch", got
            except (FileNotFoundError, NotADirectoryError):
                if gone():
                    raise JobStopped("archive_disconnected", f"{who[0].upper()}{who[1:]} was disconnected.") from None
                problem = "missing"
            except NotRegularFileError:
                problem = "mismatch"
            except OSError as e:
                if gone():
                    raise JobStopped("archive_disconnected", f"{who[0].upper()}{who[1:]} was disconnected.") from None
                ctx.io_error(e, "verify", path=r["dest_path"])      # stops the job if the disk keeps failing
                problem = "unreadable"
            counts["ok" if problem is None else problem] += 1
            results.append((r["id"], problem, found, r["size"]))
            files_done += 1
            bytes_done += r["size"]
            last = r["dest_path"]
            if len(results) >= SAVE_EVERY:
                save(last)
            ctx.report(files_done=files_done, bytes_done=bytes_done, problems=sum(counts.values()) - counts["ok"])
    finally:
        save(last)

    ctx.report(force=True, phase="Looking for files the archive didn't put there", current=None)
    recorded = {r[0] for r in conn.execute("SELECT dest_path FROM archive_file WHERE volume_id=?", (vid,))}
    examples, n_unexp, b_unexp, partials = unexpected_files(root, recorded, ctx)
    run = db.fetch_one(conn, "SELECT * FROM verify_run WHERE id=?", (rid,))
    conn.execute("UPDATE verify_run SET state='done', finished_at=?, unexpected=?, unexpected_bytes=?, examples=? "
                 "WHERE id=?", (now_iso(), n_unexp, b_unexp, json.dumps({"unexpected": examples, "partials": partials}),
                                rid))
    ctx.save_checkpoint(run_id=None, after=None)
    # The totals over the whole check, including any part done before a pause.
    bad = conn.execute("SELECT problem, count(*) FROM archive_file WHERE volume_id=? AND problem IS NOT NULL "
                       "GROUP BY problem", (vid,)).fetchall()
    bad = {k: v for k, v in bad}
    n_bad = sum(bad.values())
    text = f"Read back {run['files']:,} files ({human_bytes(run['bytes'])}) from {who}"
    if n_bad:
        parts = [f"{bad[k]:,} {words}" for k, words in (("missing", "missing"), ("mismatch", "changed or damaged"),
                                                         ("unreadable", "unreadable")) if bad.get(k)]
        text += ": " + ", ".join(parts) + ". See the Archive page to repair them."
        log_event(conn, "error", "archive_problems", f"Checking {who} found problems: " + ", ".join(parts) + ".",
                  volume_id=vid, job_id=ctx.job_id)
        ctx.notify("archive", f"{d['label']}: problems found", text)
    else:
        text += ": every file is exactly as it was copied."
        if ctx.params.get("scheduled"):
            ctx.notify("archive", f"{d['label']}: monthly check passed", text)
    if n_unexp:
        text += (f" {n_unexp:,} file{'s' if n_unexp != 1 else ''} ({human_bytes(b_unexp)}) on the disk "
                 f"{'weren' if n_unexp != 1 else 'wasn'}'t put there by Archivist; they're listed, and left alone.")
    return text
