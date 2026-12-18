"""The inventory walk: every folder and file on a volume, with sizes and dates.

Resumable folder by folder: each folder is marked done as it's listed, so after an
unplug or a reboot the walk continues with the folders still pending. A new pass gets
a new revision number; at the end, anything not seen in this pass (deleted from the
drive since last time) is removed from the catalog.

Names are kept twice: the exact bytes from the filesystem, and an NFC-normalised form
for display, search and comparison (macOS writes "é" as two code points, Windows as
one; NFC makes them equal).
"""

from __future__ import annotations

import os
import stat
import time
from dataclasses import dataclass, field

from archivist import db, settings
from archivist.catalog import NOT_CONTENT, NOT_HASHED, Flags, log_event
from archivist.jobs.context import JobContext, JobStopped
from archivist.scan import stats
from archivist.scan.rules import Rules, detect_profile
from archivist.util import decode_name, ext_of, human_bytes, kind_of, now_iso

BATCH_SECONDS = 1.0
BATCH_ENTRIES = 5000


def _root_dir(conn, volume_id: int, rev: int) -> int:
    row = conn.execute("SELECT id FROM dir WHERE volume_id=? AND parent_id IS NULL", (volume_id,)).fetchone()
    if row:
        conn.execute("UPDATE dir SET scan_state='pending', seen_rev=? WHERE id=?", (rev, row[0]))
        return row[0]
    cur = conn.execute("INSERT INTO dir (volume_id, parent_id, name_raw, name, path, path_raw, depth, scan_state, seen_rev) "
                       "VALUES (?, NULL, x'', '', '', x'', 0, 'pending', ?)", (volume_id, rev))
    return cur.lastrowid


def run_inventory(ctx: JobContext) -> str:
    conn = ctx.conn
    vol = ctx.volume()
    m = ctx.mount()
    mount_b = os.fsencode(m["mount_path"])
    rev = ctx.checkpoint.get("rev")
    if not rev or ctx.checkpoint.get("phase") in ("done", "again"):
        rev = max(vol["scan_rev"], rev or 0) + 1      # "again": a fresh listing, nothing taken from the last
        profile = detect_profile(m["mount_path"])
        with db.tx(conn):
            conn.execute("UPDATE volume SET profile=?, scan_state='inventory' WHERE id=?", (profile, vol["id"]))
            _root_dir(conn, vol["id"], rev)
            ctx.save_checkpoint(rev=rev, phase="walk", started_at=now_iso())
            ctx.progress = {"phase": "Listing folders", "dirs_done": 0, "files_seen": 0, "bytes_seen": 0}
        if profile:
            what = "Windows" if profile == "windows_system" else "macOS"
            log_event(conn, "info", "system_drive", f"“{vol['label']}” has an old {what} installation. Your files are "
                      "cataloged and hashed; the OS and program folders are only listed.", volume_id=vol["id"],
                      job_id=ctx.job_id)
        vol = ctx.volume()
    rules = Rules.from_settings(settings.all_settings(conn), profile=vol["profile"],
                                include_system=bool(vol["include_system"]), fstype=vol["fs_type"] or "")
    dirs_done = int(ctx.progress.get("dirs_done") or 0)
    files_seen = int(ctx.progress.get("files_seen") or 0)
    bytes_seen = int(ctx.progress.get("bytes_seen") or 0)
    ctx.report(force=True, phase="Listing folders")

    vid = vol["id"]

    def flush(listed: list) -> None:
        """Write a batch of listed folders in one short transaction."""
        nonlocal files_seen, bytes_seen, dirs_done
        if not listed:
            return
        with db.tx(conn):
            for d, listing in listed:
                n, b = _store_dir(conn, vid, rev, d, listing)
                files_seen += n
                bytes_seen += b
                dirs_done += 1
        pending = conn.execute("SELECT count(*) FROM dir WHERE volume_id=? AND scan_state='pending' AND seen_rev=?",
                               (vid, rev)).fetchone()[0]
        ctx.report(dirs_done=dirs_done, dirs_pending=pending, files_seen=files_seen, bytes_seen=bytes_seen,
                   current=listed[-1][0]["path"] or "/")

    while True:
        batch = db.fetch_all(conn, "SELECT * FROM dir WHERE volume_id=? AND scan_state='pending' AND seen_rev=? "
                                   "ORDER BY depth, id LIMIT 500", (vid, rev))
        if not batch:
            break
        listed: list = []
        started = time.monotonic()
        entries = 0
        for d in batch:
            # Disk work happens outside any transaction, so the catalog stays writable
            # for everyone else (the UI's pause button, other drives' scans).
            listing = _list_dir(ctx, rules, mount_b, d)
            listed.append((d, listing))
            entries += len(listing.entries) + 1
            if time.monotonic() - started >= BATCH_SECONDS or entries >= BATCH_ENTRIES:
                flush(listed)
                listed, started, entries = [], time.monotonic(), 0
                ctx.check_stop()
        flush(listed)
        ctx.check_stop()

    if not ctx.drive_present():
        # Unplugged, or its mount went away (and maybe came back) while it was listed: some
        # folders may have been listed from the empty folder a mount leaves behind. Files are
        # never taken as gone from such a listing: the drive is listed again when it's back.
        ctx.save_checkpoint(phase="again")
        raise JobStopped("drive_disconnected", "The drive was disconnected.")
    ctx.report(force=True, phase="Totting up")
    with db.tx(conn):
        stale_files = "SELECT id FROM file WHERE volume_id=? AND seen_rev<?"
        conn.execute(f"DELETE FROM io_error WHERE file_id IN ({stale_files})", (vol["id"], rev))
        removed = conn.execute("DELETE FROM file WHERE volume_id=? AND seen_rev<?", (vol["id"], rev)).rowcount
        conn.execute("UPDATE io_error SET dir_id=NULL WHERE dir_id IN (SELECT id FROM dir WHERE volume_id=? AND seen_rev<?)",
                     (vol["id"], rev))
        conn.execute("DELETE FROM dir WHERE id IN (SELECT id FROM dir WHERE volume_id=? AND seen_rev<? ORDER BY depth DESC)",
                     (vol["id"], rev))
        _subtree_totals(conn, vol["id"])
        conn.execute("UPDATE volume SET scan_state=CASE WHEN scan_state='inventory' THEN 'inventoried' ELSE scan_state END, "
                     "scan_rev=?, last_inventory_at=? WHERE id=?", (rev, now_iso(), vol["id"]))
        stats.refresh_volumes(conn, [vol["id"]])
        db.bump_catalog_rev(conn)
        ctx.save_checkpoint(phase="done")
    v = ctx.volume()
    parts = [f"{v['file_count']:,} files, {human_bytes(v['total_bytes'])}"]
    if v["skipped_bytes"]:
        parts.append(f"{human_bytes(v['skipped_bytes'])} of system files, junk and trash set aside")
    if removed:
        parts.append(f"{removed:,} files no longer on the drive were removed from the catalog")
    if ctx.error_count:
        parts.append(f"{ctx.error_count} read errors")
    return "Inventory done: " + "; ".join(parts) + "."


@dataclass
class _Entry:
    name_raw: bytes
    name: str
    kind: str                 # dir | file | symlink | special
    size: int = 0
    mtime_ns: int | None = None
    ctime_ns: int | None = None
    inode: int | None = None
    nlink: int = 1
    flags: int = 0
    state: str = "pending"    # folders only
    target: str | None = None


@dataclass
class _Listing:
    entries: list = field(default_factory=list)
    error: str | None = None


def _list_dir(ctx: JobContext, rules: Rules, mount_b: bytes, d: dict) -> _Listing:
    """Read one folder from the drive. No catalog writes, except recording read errors."""
    rel_raw = d["path_raw"]
    abs_b = mount_b + b"/" + rel_raw if rel_raw else mount_b
    parts_lower = d["path"].lower().split("/") if d["path"] else []
    out = _Listing()
    try:
        with os.scandir(abs_b) as it:
            items = sorted(it, key=lambda e: e.name)   # deterministic: same catalog every time
    except OSError as e:
        ctx.io_error(e, "list", path=d["path"] or "/", dir_id=d["id"])
        out.error = e.strerror or str(e)
        return out
    inherited = d["flags"] & (Flags.SYSTEM | Flags.TRASH)
    for e in items:
        name_raw: bytes = e.name
        name = decode_name(name_raw)
        try:
            st = e.stat(follow_symlinks=False)
        except OSError as ex:
            ctx.io_error(ex, "stat", path=f"{d['path']}/{name}" if d["path"] else name, dir_id=d["id"])
            continue
        mode = st.st_mode
        ent = _Entry(name_raw, name, "file", st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, st.st_nlink)
        if stat.S_ISDIR(mode):
            ent.kind = "dir"
            ent.state, ent.flags = rules.dir_class(parts_lower + [name.lower()], d["flags"])
        elif stat.S_ISLNK(mode):
            ent.kind, ent.size, ent.flags = "symlink", 0, int(Flags.SYMLINK | inherited)
            try:
                ent.target = decode_name(os.readlink(e.path))
            except OSError:
                ent.target = "?"
        elif stat.S_ISREG(mode):
            ent.flags = int(rules.file_flags(name, d["depth"], d["flags"]) | rules.xattr_flags(e.path))
        else:
            ent.kind, ent.size, ent.flags = "special", 0, int(Flags.SPECIAL | inherited)
        out.entries.append(ent)
    return out


def _store_dir(conn, volume_id: int, rev: int, d: dict, listing: _Listing) -> tuple[int, int]:
    """Write one listed folder to the catalog. Returns (files, bytes) that count as content."""
    if listing.error is not None:
        conn.execute("UPDATE dir SET scan_state='error', error=?, seen_rev=? WHERE id=?", (listing.error, rev, d["id"]))
        return 0, 0
    rel_raw = d["path_raw"]
    old_files = {r["name_raw"]: r for r in db.fetch_all(
        conn, "SELECT id, name_raw, size, mtime_ns, hash_state FROM file WHERE dir_id=?", (d["id"],))}
    old_dirs = {r["name_raw"]: r["id"] for r in db.fetch_all(conn, "SELECT id, name_raw FROM dir WHERE parent_id=?", (d["id"],))}
    nfiles = nbytes = 0
    for ent in listing.entries:
        child_raw = rel_raw + b"/" + ent.name_raw if rel_raw else ent.name_raw
        child_path = f"{d['path']}/{ent.name}" if d["path"] else ent.name
        if ent.kind == "dir":
            did = old_dirs.get(ent.name_raw)
            if did:
                conn.execute("UPDATE dir SET name=?, path=?, path_raw=?, depth=?, scan_state=?, flags=?, seen_rev=?, "
                             "error=NULL WHERE id=?", (ent.name, child_path, child_raw, d["depth"] + 1, ent.state,
                                                       int(ent.flags), rev, did))
            else:
                conn.execute("INSERT INTO dir (volume_id, parent_id, name_raw, name, path, path_raw, depth, scan_state, "
                             "flags, seen_rev) VALUES (?,?,?,?,?,?,?,?,?,?)",
                             (volume_id, d["id"], ent.name_raw, ent.name, child_path, child_raw, d["depth"] + 1,
                              ent.state, int(ent.flags), rev))
            continue
        flags = ent.flags
        if ent.kind == "file" and ent.nlink > 1:
            first = conn.execute("SELECT id FROM file WHERE volume_id=? AND inode=? AND seen_rev=? AND "
                                 "(flags & ?)=0 AND NOT (dir_id=? AND name_raw=?) LIMIT 1",
                                 (volume_id, ent.inode, rev, int(Flags.HARDLINK_DUP), d["id"], ent.name_raw)).fetchone()
            if first:
                flags |= Flags.HARDLINK_DUP
        ext = ext_of(ent.name)
        old = old_files.get(ent.name_raw)
        unchanged = old is not None and old["size"] == ent.size and old["mtime_ns"] == ent.mtime_ns
        if flags & NOT_HASHED:
            hash_state = "skipped"
        elif unchanged and old["hash_state"] in ("full", "partial", "pending_reconnect"):
            hash_state = old["hash_state"]
        else:
            hash_state = "none"
        if old and unchanged:
            conn.execute("UPDATE file SET name=?, flags=?, hash_state=?, inode=?, nlink=?, ctime_ns=?, seen_rev=?, "
                         "symlink_target=? WHERE id=?",
                         (ent.name, int(flags), hash_state, ent.inode, ent.nlink, ent.ctime_ns, rev, ent.target, old["id"]))
        elif old:
            conn.execute("UPDATE file SET name=?, ext=?, kind=?, size=?, mtime_ns=?, ctime_ns=?, inode=?, nlink=?, flags=?, "
                         "partial_hash=NULL, content_id=NULL, hash_state=?, read_error=NULL, symlink_target=?, seen_rev=? "
                         "WHERE id=?",
                         (ent.name, ext, kind_of(ext), ent.size, ent.mtime_ns, ent.ctime_ns, ent.inode, ent.nlink,
                          int(flags), hash_state, ent.target, rev, old["id"]))
        else:
            conn.execute("INSERT INTO file (volume_id, dir_id, name_raw, name, ext, size, mtime_ns, ctime_ns, inode, nlink, "
                         "kind, flags, hash_state, symlink_target, seen_rev) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (volume_id, d["id"], ent.name_raw, ent.name, ext, ent.size, ent.mtime_ns, ent.ctime_ns,
                          ent.inode, ent.nlink, kind_of(ext), int(flags), hash_state, ent.target, rev))
        if not flags & NOT_CONTENT and not flags & Flags.HARDLINK_DUP:
            nfiles += 1
            nbytes += ent.size
    conn.execute("UPDATE dir SET scan_state='done', seen_rev=?, error=NULL WHERE id=?", (rev, d["id"]))
    return nfiles, nbytes


def _subtree_totals(conn, volume_id: int) -> None:
    direct = {r[0]: (r[1], r[2] or 0) for r in conn.execute(
        "SELECT dir_id, count(*), sum(size) FROM file WHERE volume_id=? AND (flags & ?)=0 GROUP BY dir_id",
        (volume_id, int(NOT_CONTENT | Flags.HARDLINK_DUP)))}
    dirs = conn.execute("SELECT id, parent_id FROM dir WHERE volume_id=? ORDER BY depth DESC", (volume_id,)).fetchall()
    totals: dict[int, list[int]] = {}
    for did, parent in dirs:
        t = totals.setdefault(did, [0, 0])
        f, b = direct.get(did, (0, 0))
        t[0] += f
        t[1] += b
        if parent is not None:
            p = totals.setdefault(parent, [0, 0])
            p[0] += t[0]
            p[1] += t[1]
    conn.executemany("UPDATE dir SET n_files=?, n_bytes=? WHERE id=?", [(v[0], v[1], k) for k, v in totals.items()])
