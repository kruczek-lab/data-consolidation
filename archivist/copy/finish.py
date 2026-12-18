"""The 'finish' job: the files each archive disk keeps about itself and the whole archive,
written once copying is done with the disk (and again whenever the disk is connected after
the archive changed elsewhere).

Each archive disk stands on its own: open any one and it says what it is, what it holds,
and what's on the others.

* ``README.txt`` at the top: which disk of the archive this is, what's on it, what's on the
  other disks;
* ``_Archivist/manifest.csv.gz``: every file of the whole archive with its size, BLAKE3
  hash, the archive disk it's on and the drive and path it came from;
* ``_Archivist/every-file.csv.gz``: every file found on every drive, and what became of it
  (archived where, an identical copy archived, replaced by a better copy, left out and why);
* ``_Archivist/report.html``: the archive disks, totals per drive and the problems;
* ``_Quarantine/QUARANTINE.html`` (on a disk holding quarantined files): the damaged files,
  why, and where they came from;
* ``Music/_Playlists/`` (on the disk with most of the music): the rebuilt playlists and
  ``library-history.csv``. They name each song's place in the archive, so songs on another
  disk play once the disks' folders are copied together.

Each is written to a partial file, renamed into place and read back, and recorded in
``archive_file`` as ``generated``. A file with the same name that Archivist didn't write
is never replaced: the new one gets a numbered name next to it.
"""

from __future__ import annotations

import csv
import gzip
import html
import io
import json
import os
from collections import Counter, defaultdict

from blake3 import blake3

from archivist import db, settings
from archivist.archive import disks as archive_disks, pack, supersede
from archivist.catalog import Flags, log_event
from archivist.copy.engine import approved_plan, dest_failure, disk_needed, open_destination
from archivist.jobs.context import JobContext, JobStopped
from archivist.music import output as music_output, retag
from archivist.music.layout import PLAYLISTS
from archivist.plan.names import with_number
from archivist.util import human_bytes, now_iso

FLAG_WORDS = [
    (Flags.PLACEHOLDER, "A cloud placeholder: its content was never on the drive."),
    (Flags.EFS, "Encrypted with Windows EFS, which can't be read here."),
    (Flags.DECMPFS, "macOS-compressed, which can't be read here."),
    (Flags.SYMLINK, "A shortcut (symbolic link), not a file."),
    (Flags.SPECIAL, "A device, pipe or socket, not a file."),
    (Flags.HARDLINK_DUP, "Another name for a file on the same drive (a hard link)."),
    (Flags.TRASH, "In the trash."),
    (Flags.SYSTEM, "Part of the operating system or a program."),
    (Flags.JUNK, "System clutter (thumbnail caches, .DS_Store and the like)."),
]
CRLF = "\r\n"


# ── writing ────────────────────────────────────────────────────────────────────
class Out:
    def __init__(self, ctx: JobContext, dest: dict, writer):
        self.ctx = ctx
        self.conn = ctx.conn
        self.dest = dest
        self.writer = writer
        self.written: list[str] = []

    def _ours(self, path: str) -> bool:
        row = self.conn.execute("SELECT kind FROM archive_file WHERE volume_id=? AND dest_path=?",
                                (self.dest["volume_id"], path)).fetchone()
        return bool(row) and row[0] == "generated"

    def put(self, path: str, data: bytes) -> str:
        folder, _, name = path.rpartition("/")
        n = 2
        while os.path.lexists(self.writer.resolve(path)) and not self._ours(path):
            path = f"{folder}/{with_number(name, n)}" if folder else with_number(name, n)
            n += 1
        try:
            self.writer.write_atomic(path, data)
            self.writer.evict(path)
            h = blake3()
            for chunk in self.writer.read_chunks(path):
                h.update(chunk)
        except OSError as e:
            # Full, unplugged (waits for the disk) or failing.
            if self.dest.get("role") == "mirror":
                raise archive_disks.failure(self.ctx, self.dest, self.writer, e, f"Writing {path}") from None
            raise dest_failure(self.ctx, self.writer, e, f"Writing {path}", self.dest) from None
        digest = blake3(data).digest()
        if h.digest() != digest:
            raise JobStopped("destination_errors", f"{path} didn't read back the same as it was written. "
                             "The disk may be failing.")
        now = now_iso()
        plan = approved_plan(self.conn)
        self.conn.execute(
            "INSERT INTO archive_file (volume_id, dest_path, content_id, blake3, size, kind, plan_id, copied_at, "
            "verified_at, state) VALUES (?,?,NULL,?,?,'generated',?,?,?,'ok') ON CONFLICT(volume_id, dest_path) DO UPDATE "
            "SET blake3=excluded.blake3, size=excluded.size, plan_id=excluded.plan_id, copied_at=excluded.copied_at, "
            "verified_at=excluded.verified_at, state='ok', problem=NULL, found=NULL, copy_of=NULL",
            (self.dest["volume_id"], path, digest, len(data), plan["id"] if plan else None, now, now))
        self.written.append(path)
        return path


def _gz(text_parts) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        for part in text_parts:
            gz.write(part.encode("utf-8"))
    return buf.getvalue()


def _csv_rows(header: list[str], rows):
    """CSV text in chunks, with a byte-order mark so spreadsheets read it as UTF-8."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator=CRLF)
    w.writerow(header)
    yield "\ufeff" + buf.getvalue()
    buf.seek(0)
    buf.truncate()
    for i, row in enumerate(rows, 1):
        w.writerow(row)
        if i % 5000 == 0:
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate()
    yield buf.getvalue()


def _src(dpath: str | None, name: str | None) -> str:
    return "/".join(x for x in (dpath, name) if x)


# ── what became of every file ──────────────────────────────────────────────────
class Fates:
    """What happened to each file on each drive."""

    def __init__(self, conn, plan_id: int):
        self.conn = conn
        self.by_source: dict[int, str] = {}
        self.by_content: dict[int, str] = {}
        self.disk_of: dict[str, int] = {}
        for path, cid, src, no in conn.execute(
                "SELECT a.dest_path, a.content_id, a.source_file_id, coalesce(v.set_no, 1) FROM archive_file a "
                "JOIN volume v ON v.id=a.volume_id WHERE v.role='destination' AND a.kind='copy' AND a.state='ok' "
                "ORDER BY CASE WHEN a.dest_path LIKE '\\_Quarantine/%' ESCAPE '\\' THEN 1 ELSE 0 END, a.id"):
            self.disk_of.setdefault(path, no)
            if src is not None:
                self.by_source.setdefault(src, path)
            if cid is not None:
                self.by_content.setdefault(cid, path)
        self.better = dict(conn.execute("SELECT content_id, better_id FROM outcome WHERE action='drop'").fetchall())
        self.failed = {r[0]: r[1] for r in conn.execute(
            "SELECT file_id, error FROM plan_item WHERE plan_id=? AND copy_state='failed'", (plan_id,))}
        self.failed_content = {r[0]: r[1] for r in conn.execute(
            "SELECT content_id, error FROM plan_item WHERE plan_id=? AND copy_state='failed' AND content_id IS NOT NULL",
            (plan_id,))}
        self.player = {r[0] for r in conn.execute("SELECT content_id FROM music_extra WHERE role IN ('player_db','player_art')")}

    def of(self, fid: int, cid: int | None, flags: int, hash_state: str, read_error: str | None) -> tuple[str, str, str]:
        """(outcome, archive path, why)."""
        if fid in self.by_source:
            path = self.by_source[fid]
            if path.startswith("_Quarantine/"):
                return "quarantined", path, "Damaged, with no copy known to be good."
            return "archived", path, ""
        if cid is not None and cid in self.by_content:
            return "identical copy archived", self.by_content[cid], ""
        for flag, words in FLAG_WORDS:
            if flags & flag:
                return "left out", "", words
        if fid in self.failed or (cid is not None and cid in self.failed_content):
            return "couldn't be copied", "", self.failed.get(fid) or self.failed_content.get(cid) or ""
        if cid is None:
            if hash_state == "error":
                return "left out", "", f"Unreadable: {read_error or 'the drive returned errors'}."
            return "left out", "", "Not scanned yet."
        b, hops = self.better.get(cid), 0
        while b is not None and b not in self.by_content and b in self.better and hops < 20:
            b, hops = self.better[b], hops + 1
        if b is not None and b in self.by_content:
            return "replaced by a better copy", self.by_content[b], "A smaller, re-saved or shorter version of it."
        if cid in self.player:
            return "left out", "", "An old music player's database or artwork cache."
        return "not archived yet", "", "Still to copy."


# ── the files ──────────────────────────────────────────────────────────────────
STYLE = ("body{font:15px/1.5 system-ui,sans-serif;max-width:960px;margin:2em auto;padding:0 16px;color:#222}"
         "h1{font-size:1.5em}h2{font-size:1.15em;margin-top:2em}table{border-collapse:collapse;width:100%}"
         "td,th{text-align:left;padding:4px 8px;border-bottom:1px solid #ddd;vertical-align:top}"
         "td.n,th.n{text-align:right;white-space:nowrap}small{color:#666}code{font-size:.9em}")


def _page(title: str, body: list[str]) -> bytes:
    head = (f"<!doctype html><html lang='en'><head><meta charset='utf-8'><meta name='viewport' "
            f"content='width=device-width, initial-scale=1'><title>{html.escape(title)}</title><style>{STYLE}</style>"
            "</head><body>")
    return (head + "".join(body) + "</body></html>").encode("utf-8")




# ── the archive disks ──────────────────────────────────────────────────────────
def manifest_bytes(conn) -> bytes:
    """manifest.csv.gz: every file of the whole archive, the archive disk it's on, and where it came from."""
    rows = conn.execute(
        "SELECT a.dest_path, a.size, a.blake3, v.label, d.path, f.name, a.copied_at, a.verified_at, "
        "coalesce(dv.set_no, 1), dv.label, a.tags, c.blake3 FROM archive_file a JOIN volume dv ON dv.id=a.volume_id "
        "LEFT JOIN file f ON f.id=a.source_file_id LEFT JOIN dir d ON d.id=f.dir_id LEFT JOIN volume v ON v.id=f.volume_id "
        "LEFT JOIN content c ON c.id=a.content_id "
        "WHERE dv.role='destination' AND a.state='ok' AND a.kind='copy' ORDER BY a.dest_path")
    # A song with tags written in differs from its original: which tags, and the original's own BLAKE3.
    return _gz(_csv_rows(
        ["path", "size", "blake3", "from_drive", "from_path", "copied_at", "verified_at", "archive_disk",
         "archive_disk_name", "tags_written", "original_blake3"],
        ((p, s, b.hex(), lab or "", _src(dp, fn), c, v, n, dl, _written(tags), ob.hex() if tags and ob else "")
         for p, s, b, lab, dp, fn, c, v, n, dl, tags, ob in rows)))


def _written(tags: str | None) -> str:
    if not tags:
        return ""
    try:
        return retag.describe(json.loads(tags))
    except ValueError:
        return ""


def set_mark(conn) -> str:
    """Changes whenever what each disk's own files say would change: what's archived on any
    disk, what was moved aside, the number of disks, the plan being copied."""
    r = conn.execute("SELECT count(*), coalesce(max(a.id), 0), coalesce(max(a.superseded_at), ''), "
                     "coalesce(sum(CASE WHEN a.state='ok' THEN a.size ELSE 0 END), 0) FROM archive_file a "
                     "JOIN volume v ON v.id=a.volume_id WHERE v.role='destination' AND a.kind='copy'").fetchone()
    n = conn.execute("SELECT count(*) FROM volume WHERE role='destination'").fetchone()[0]
    plan = conn.execute("SELECT value FROM meta WHERE key='copy_plan_id'").fetchone()
    return ":".join(str(x) for x in (*r, n, plan[0] if plan else ""))


def disks_total(conn) -> int:
    plan = approved_plan(conn)
    planned = conn.execute("SELECT coalesce(max(disk_no), 0) FROM plan_item WHERE plan_id=?",
                           (plan["id"],)).fetchone()[0] if plan else 0
    have = conn.execute("SELECT coalesce(max(set_no), 0) FROM volume WHERE role='destination'").fetchone()[0]
    return max(planned, have, 1)


def contents(conn) -> dict[int, dict]:
    """What's on each archive disk now: {number: {label, files, bytes, parts}}."""
    labels = {r[0]: r[1] for r in conn.execute("SELECT coalesce(set_no, 1), label FROM volume WHERE role='destination'")}
    rows = conn.execute("SELECT coalesce(v.set_no, 1), a.dest_path, a.size, 0 FROM archive_file a JOIN volume v "
                        "ON v.id=a.volume_id WHERE v.role='destination' AND a.kind='copy' AND a.state='ok'")
    out = {d["no"]: {**d, "label": labels.get(d["no"], "")} for d in pack.describe(rows)}
    for no, label in labels.items():
        out.setdefault(no, {"no": no, "label": label, "files": 0, "bytes": 0, "parts": []})
    return out


def parts_text(parts: list[dict], sep: str = "\\") -> list[str]:
    out = []
    for p in parts:
        if not p["top"]:
            out.append(f"files at the top ({human_bytes(p['bytes'])})")
            continue
        span = ""
        if not p["whole"] and p["first"]:
            span = f" {p['first']}" if p["first"] == p["last"] else f" {p['first']} … {p['last']}"
        out.append(f"{p['top']}{sep}{span}{' (all of it)' if p['whole'] else ''} — {p['files']:,} files, "
                   f"{human_bytes(p['bytes'])}")
    return out


def readme(totals: dict, dest_label: str, quarantined: int, superseded: int = 0, *, no: int = 1, of: int = 1,
           disks: dict[int, dict] | None = None, playlists_here: bool = True, tagged: int = 0) -> bytes:
    disks = disks or {}
    if of > 1:
        intro = [f"This disk, \"{dest_label}\", is archive disk {no} of {of} of an archive made by Archivist.",
                 f"Last updated {totals['when']} UTC."]
    else:
        intro = [f"This disk, \"{dest_label}\", is an archive made by Archivist. Last updated {totals['when']} UTC."]
    lines = intro + [
        "",
        f"It holds {totals['files']:,} files ({human_bytes(totals['bytes'])}) gathered from {totals['drives']} drives,",
        "each file once, even where the drives had several copies.",
    ]
    if of > 1:
        mine = disks.get(no) or {"files": 0, "bytes": 0, "parts": []}
        lines[-2] = (f"The whole archive holds {totals['all_files']:,} files ({human_bytes(totals['all_bytes'])}) gathered "
                     f"from {totals['drives']} drives,")
        lines += ["", f"This disk holds {mine['files']:,} of them ({human_bytes(mine['bytes'])}):"]
        lines += [f"  {t}" for t in parts_text(mine["parts"])] or ["  nothing yet"]
        lines += ["", "The other archive disks:"]
        for n in range(1, of + 1):
            if n == no:
                continue
            d = disks.get(n)
            if not d:
                lines.append(f"  Disk {n}: still to come")
                continue
            lines.append(f"  Disk {n}, \"{d['label']}\": {d['files']:,} files, {human_bytes(d['bytes'])}")
            lines += [f"      {t}" for t in parts_text(d["parts"])]
        lines += ["",
                  "The folders continue from one disk to the next: copy every disk's folders into one place and",
                  "you have the whole archive, with nothing overwritten. The manifest on every disk lists every",
                  "file of the archive and the disk it's on."]
    lines += [
        "",
        "What's where",
        "",
        "  Photos\\       Photos and camera videos, by year and folder (or by month).",
        "                A photo's raw file, edits, live-photo clip and sidecar sit next to it.",
        "  Music\\        Songs by artist and album. Music\\_Playlists holds the rebuilt playlists",
        "                and library-history.csv, the ratings and play counts from old music libraries.",
    ]
    if not playlists_here:
        lines.append("                (They're on the archive disk with most of the music.)")
    lines.append("  Files\\        Everything else, by the drive it came from, in the folders it had there.")
    if quarantined:
        lines.append("  _Quarantine\\  Damaged files with no copy known to be good. See _Quarantine\\QUARANTINE.html.")
    lines += [
        "  _Archivist\\   About the archive:",
        "                report.html          the archive disks, totals per drive, anything that went wrong",
        "                manifest.csv.gz      every file in the archive: size, BLAKE3 hash, which disk,",
        "                                     where it came from",
        "                every-file.csv.gz    every file on every drive, and what became of it",
    ]
    if superseded:
        lines += [
            "                superseded\\          files a better copy replaced later, kept until you remove them",
            "                                     (the report lists them, and what replaced each)",
        ]
    if tagged:
        lines += [
            "",
            "Every file is a byte-for-byte copy of the original, except for "
            f"{tagged:,} song{'s' if tagged != 1 else ''} that got the",
            "tags they lacked (artist, album, title...) written in, as you chose in Settings. Their sound",
            "is bit-for-bit the original's, which was checked after each was written; the manifest lists",
            "them (tags_written) with the original's BLAKE3 hash. Nothing else was edited or re-saved.",
            "Each file was read back from this disk after it was written and checked against its",
            "BLAKE3 hash. Names were changed only where Windows couldn't use them, or where two files",
            "would have had the same name; the manifest gives each file's original name.",
            "",
        ]
    else:
        lines += [
            "",
            "Every file is a byte-for-byte copy of the original: nothing was edited, re-saved or",
            "tagged. Each was read back from this disk after it was written and checked against the",
            "original's BLAKE3 hash. Names were changed only where Windows couldn't use them, or where",
            "two files would have had the same name; the manifest gives each file's original name.",
            "",
        ]
    lines += [
        "To check a file yourself, compare its BLAKE3 hash (the b3sum tool) with the manifest.",
        "",
        "The disk is formatted NTFS: Windows reads and writes it, Macs read it.",
    ]
    return (CRLF.join(lines) + CRLF).encode("utf-8")


def _which_disk(ctx: JobContext) -> int | None:
    """The archive disk this finish job is for: its volume, or (a job queued before archive
    disks were numbered) the one copying was on."""
    conn = ctx.conn
    if ctx.volume_id:
        row = conn.execute("SELECT set_no FROM volume WHERE id=? AND role='destination'", (ctx.volume_id,)).fetchone()
        return (row[0] or 1) if row else None
    meta = conn.execute("SELECT value FROM meta WHERE key='copy_disk'").fetchone()
    if meta and meta[0]:
        return int(meta[0])
    no = disk_needed(conn)
    if no is not None:
        return no
    row = conn.execute("SELECT coalesce(min(set_no), 1) FROM volume WHERE role='destination'").fetchone()
    return row[0] if row else None


def music_disk(conn, plan_id: int) -> int | None:
    """The archive disk with most of the music: the playlists go there."""
    row = conn.execute("SELECT disk_no FROM plan_item WHERE plan_id=? AND section='music' AND disk_no IS NOT NULL "
                       "GROUP BY disk_no ORDER BY count(*) DESC, disk_no LIMIT 1", (plan_id,)).fetchone()
    return row[0] if row else None


def run_finish(ctx: JobContext) -> str:
    conn = ctx.conn
    plan = approved_plan(conn)
    if not plan:
        return "Nothing to finish: there's no approved plan."
    if settings.get(conn, "dry_run"):
        raise JobStopped("dry_run", "Dry run is on.")
    no = _which_disk(ctx)
    if no is None:
        return "Nothing to finish: that isn't an archive disk."
    dest, writer = open_destination(ctx, no)
    out = Out(ctx, dest, writer)
    dvid = dest["volume_id"]
    of = disks_total(conn)
    disk_name = f"archive disk {no} “{dest['label']}”" if of > 1 else f"“{dest['label']}”"
    steps = 8
    ctx.report(force=True, phase="Tidying up", step=1, steps=steps, disk=dest["label"])
    try:
        swept = writer.sweep_partials()
    except OSError:
        swept = 0

    # Files this plan replaced with better copies: moved aside, never deleted.
    ctx.report(force=True, phase="Moving replaced files aside", step=2, steps=steps)
    aside = supersede.run(ctx, archive_disks.by_volume(conn, dvid), writer, plan["id"])
    ctx.check_stop()

    # The manifest: the whole archive, on every disk.
    ctx.report(force=True, phase="Writing the manifest", step=3, steps=steps)
    out.put("_Archivist/manifest.csv.gz", manifest_bytes(conn))
    ctx.check_stop()

    # What became of every file.
    ctx.report(force=True, phase="Listing what became of every file", step=4, steps=steps)
    fates = Fates(conn, plan["id"])
    per_drive: dict[str, Counter] = defaultdict(Counter)
    per_drive_bytes: dict[str, Counter] = defaultdict(Counter)
    left_why: dict[str, Counter] = defaultdict(Counter)

    def every():
        for fid, cid, flags, state, err, size, label, dpath, name in conn.execute(
                "SELECT f.id, f.content_id, f.flags, f.hash_state, f.read_error, f.size, v.label, d.path, f.name "
                "FROM file f JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id WHERE v.role='source' "
                "ORDER BY v.label, d.path, f.name"):
            fate, path, why = fates.of(fid, cid, flags, state, err)
            per_drive[label][fate] += 1
            per_drive_bytes[label][fate] += size or 0
            if fate == "left out":
                left_why[why][label] += 1
            yield label, _src(dpath, name), size, fate, path, why, fates.disk_of.get(path, "") if path else ""
    out.put("_Archivist/every-file.csv.gz", _gz(_csv_rows(
        ["drive", "path_on_drive", "size", "what_became_of_it", "archive_path", "why", "archive_disk"], every())))
    ctx.check_stop()

    # Quarantine: listed on each disk that holds some of it.
    ctx.report(force=True, phase="Listing the quarantined files", step=5, steps=steps)
    quar = db.fetch_all(conn,
        "SELECT a.dest_path, a.size, a.volume_id, coalesce(dv.set_no, 1) AS disk, c.health_reasons, v.label, "
        "d.path AS dpath, f.name, p.error "
        "FROM archive_file a JOIN volume dv ON dv.id=a.volume_id LEFT JOIN content c ON c.id=a.content_id "
        "LEFT JOIN file f ON f.id=a.source_file_id LEFT JOIN dir d ON d.id=f.dir_id LEFT JOIN volume v ON v.id=f.volume_id "
        "LEFT JOIN plan_item p ON p.plan_id=? AND coalesce(p.copied_path, p.dest_path)=a.dest_path "
        "WHERE dv.role='destination' AND a.kind='copy' AND a.state='ok' AND a.dest_path LIKE '\\_Quarantine/%' ESCAPE '\\' "
        "ORDER BY a.dest_path", (plan["id"],))
    here = [r for r in quar if r["volume_id"] == dvid]
    if here:
        e = html.escape
        body = ["<h1>Quarantine</h1>",
                f"<p>{len(quar):,} damaged file{'s' if len(quar) != 1 else ''} with no copy known to be good. They're "
                "kept here exactly as they were found, in folders named after the drive and the path they came from, "
                "so nothing is thrown away. Some may still open, or be partly recoverable.</p>"]
        if len(here) != len(quar):
            body.append(f"<p>{len(here):,} of them are on this disk; the others are on the archive disk named next to "
                        "each.</p>")
        body.append("<table><tr><th>File</th><th>Why</th><th>From</th><th class=n>Size</th></tr>")
        for r in quar:
            reasons = json.loads(r["health_reasons"] or "[]")
            why = "; ".join(x.get("text", "") for x in reasons if x.get("grade") in ("corrupt", "suspect")) or r["error"] or ""
            rel = r["dest_path"][len("_Quarantine/"):]
            name = (f"<a href='{e(rel)}'>{e(rel)}</a>" if r["volume_id"] == dvid
                    else f"{e(rel)}<br><small>on archive disk {r['disk']}</small>")
            body.append(f"<tr><td>{name}</td><td>{e(why)}</td>"
                        f"<td>{e(r['label'] or '')}<br><small>{e(_src(r['dpath'], r['name']))}</small></td>"
                        f"<td class=n>{e(human_bytes(r['size']))}</td></tr>")
        body.append("</table>")
        out.put("_Quarantine/QUARANTINE.html", _page("Quarantine", body))
    ctx.check_stop()

    # Playlists and play history, pointing at where the songs were copied, on the disk with the music.
    ctx.report(force=True, phase="Writing the playlists", step=6, steps=steps)
    n_lists = 0
    mdisk = music_disk(conn, plan["id"])
    playlists_here = mdisk is None or mdisk == no
    if playlists_here:
        placed: dict[int, tuple[str, str]] = {}
        for cid, path, section in conn.execute(
                "SELECT p.content_id, coalesce(p.copied_path, p.dest_path), p.section FROM plan_item p "
                "WHERE p.plan_id=? AND p.content_id IS NOT NULL AND (p.pinned=1 OR p.copy_state='done') "
                "ORDER BY CASE p.section WHEN 'music' THEN 0 WHEN 'files' THEN 1 ELSE 2 END, p.id", (plan["id"],)):
            placed.setdefault(cid, (path, section))

        def where(cid: int):
            got = placed.get(cid)
            if not got:
                return None, "missing"
            path, section = got
            if section == "quarantine":
                return None, "quarantine"
            if section == "photos":
                return None, "photos"
            if path.startswith("Music/"):
                return "../" + path[len("Music/"):], "music"
            return "../../" + path, "files"

        for pid, out_name in conn.execute("SELECT id, out_name FROM playlist WHERE out_name IS NOT NULL ORDER BY id").fetchall():
            text = music_output.playlist_m3u8(conn, pid, where=where)
            if text:
                out.put(f"Music/{PLAYLISTS}/{out_name}", text.encode("utf-8"))
                n_lists += 1
        hist = music_output.history_rows(conn, where=where)
        if hist:
            out.put(f"Music/{PLAYLISTS}/library-history.csv", music_output.history_csv(conn, where=where).encode("utf-8"))
    ctx.check_stop()

    # The report: the whole archive.
    ctx.report(force=True, phase="Writing the report", step=7, steps=steps)
    tot = conn.execute("SELECT count(*), coalesce(sum(size),0) FROM archive_file WHERE volume_id=? AND kind='copy' "
                       "AND state='ok'", (dvid,)).fetchone()
    all_tot = conn.execute("SELECT count(*), coalesce(sum(a.size),0) FROM archive_file a JOIN volume v ON v.id=a.volume_id "
                           "WHERE v.role='destination' AND a.kind='copy' AND a.state='ok'").fetchone()
    drives = conn.execute("SELECT count(DISTINCT f.volume_id) FROM archive_file a JOIN file f ON f.id=a.source_file_id "
                          "JOIN volume v ON v.id=a.volume_id WHERE v.role='destination' AND a.kind='copy' "
                          "AND a.state='ok'").fetchone()[0]
    failed = db.fetch_all(conn,
        "SELECT p.dest_path, p.size, p.error, v.label, d.path AS dpath, f.name FROM plan_item p JOIN file f ON f.id=p.file_id "
        "JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id WHERE p.plan_id=? AND p.copy_state='failed' "
        "ORDER BY p.dest_path", (plan["id"],))
    flagged = db.fetch_all(conn,
        "SELECT coalesce(p.copied_path, p.dest_path) AS path, p.size FROM plan_item p WHERE p.plan_id=? AND p.flagged=1 "
        "AND (p.pinned=1 OR p.copy_state='done') ORDER BY 1", (plan["id"],))
    disks = contents(conn)
    when = now_iso()[:16].replace("T", " ")
    e = html.escape
    title = f"Archive report: {dest['label']}" if of == 1 else "Archive report"
    body = [f"<h1>{e(title)}</h1><p>Written {e(when)} UTC" + (f" on archive disk {no}, “{e(dest['label'])}”" if of > 1 else "")
            + ".</p>",
            f"<p><b>{all_tot[0]:,} files ({e(human_bytes(all_tot[1]))})</b> from {drives} drive{'s' if drives != 1 else ''}, "
            "each read back after copying and checked against its original's BLAKE3 hash.</p>"]
    if of > 1:
        body.append(f"<h2>The archive disks ({of})</h2><table><tr><th>Disk</th><th>What's on it</th>"
                    "<th class=n>Files</th><th class=n>Size</th></tr>")
        for n in range(1, of + 1):
            d = disks.get(n)
            if not d:
                body.append(f"<tr><td>{n}</td><td><small>still to come</small></td><td class=n>–</td><td class=n>–</td></tr>")
                continue
            what = "<br>".join(e(t) for t in parts_text(d["parts"], "/")) or "<small>nothing yet</small>"
            body.append(f"<tr><td>{n}<br><small>{e(d['label'])}</small></td><td>{what}</td><td class=n>{d['files']:,}</td>"
                        f"<td class=n>{e(human_bytes(d['bytes']))}</td></tr>")
        body.append("</table>")
    if failed:
        body.append(f"<h2>Couldn't be copied ({len(failed):,})</h2><table><tr><th>File</th><th>Why</th><th>From</th></tr>")
        for r in failed[:2000]:
            body.append(f"<tr><td>{e(r['dest_path'])}</td><td>{e(r['error'] or '')}</td>"
                        f"<td>{e(r['label'])}<br><small>{e(_src(r['dpath'], r['name']))}</small></td></tr>")
        body.append("</table>")
    if quar:
        link = ("<a href='../_Quarantine/QUARANTINE.html'>_Quarantine/QUARANTINE.html</a>" if here
                else "_Quarantine/QUARANTINE.html on the disk that holds them")
        body.append(f"<h2>Quarantined ({len(quar):,})</h2><p>Damaged files with no copy known to be good: see {link}.</p>")
    if flagged:
        body.append(f"<h2>Possibly damaged ({len(flagged):,})</h2><p>Archived in their usual place, but a check found "
                    "something wrong and no better copy exists.</p><table>")
        for r in flagged[:2000]:
            body.append(f"<tr><td>{e(r['path'])}</td><td class=n>{e(human_bytes(r['size']))}</td></tr>")
        body.append("</table>")
    fates_order = ["archived", "identical copy archived", "replaced by a better copy", "quarantined", "left out",
                   "couldn't be copied", "not archived yet"]
    body.append("<h2>Each drive</h2><table><tr><th>Drive</th>" +
                "".join(f"<th class=n>{e(f.capitalize())}</th>" for f in fates_order) + "</tr>")
    for label in sorted(per_drive, key=str.casefold):
        c = per_drive[label]
        body.append(f"<tr><td>{e(label)}</td>" + "".join(
            f"<td class=n>{c[f]:,}<br><small>{e(human_bytes(per_drive_bytes[label][f]))}</small></td>" if c[f]
            else "<td class=n>–</td>" for f in fates_order) + "</tr>")
    body.append("</table><p><small>“Identical copy archived”: the same bytes are in the archive from another place. "
                "“Replaced by a better copy”: a smaller, re-saved or shorter version of something archived. "
                "every-file.csv.gz lists each file.</small></p>")
    if left_why:
        body.append("<h2>Left out, and why</h2><table><tr><th>Why</th><th class=n>Files</th></tr>")
        for why, c in sorted(left_why.items(), key=lambda kv: -sum(kv[1].values())):
            body.append(f"<tr><td>{e(why)}<br><small>" + ", ".join(f"{e(k)}: {v:,}" for k, v in sorted(c.items()))
                        + f"</small></td><td class=n>{sum(c.values()):,}</td></tr>")
        body.append("</table>")
    moved = db.fetch_all(conn, "SELECT a.dest_path, a.moved_from, a.size, a.reason, a.volume_id, coalesce(v.set_no, 1) "
                               "AS disk, b.dest_path AS by_path FROM archive_file a JOIN volume v ON v.id=a.volume_id "
                               "LEFT JOIN archive_file b ON b.id=a.superseded_by WHERE v.role='destination' "
                               "AND a.state='superseded' ORDER BY a.superseded_at DESC, a.dest_path")
    moved_here = sum(1 for r in moved if r["volume_id"] == dvid)
    if moved:
        why = {"replaced": "A better copy replaced it", "duplicate": "The same file is kept elsewhere",
               "damaged": "Damaged on the disk; a good copy replaced it", "changed": "Changed"}
        body.append(f"<h2>Moved aside ({len(moved):,}, {e(human_bytes(sum(r['size'] for r in moved)))})</h2>"
                    "<p>Files a later plan replaced. They're kept in <code>_Archivist/superseded</code>, in the "
                    "folders they had, until you remove them on the Archive page.</p>"
                    "<table><tr><th>Was</th><th>Why</th><th>What replaced it</th>"
                    + ("<th>Disk</th>" if of > 1 else "") + "</tr>")
        for r in moved[:2000]:
            body.append(f"<tr><td>{e(r['moved_from'] or r['dest_path'])}</td><td>{e(why.get(r['reason'] or '', ''))}</td>"
                        f"<td>{e(r['by_path'] or '')}</td>" + (f"<td>{r['disk']}</td>" if of > 1 else "") + "</tr>")
        body.append("</table>")
    out.put("_Archivist/report.html", _page(title, body))

    ctx.report(force=True, phase="Writing the README", step=8, steps=steps)
    out.put("README.txt", readme({"when": when, "files": tot[0], "bytes": tot[1], "drives": drives,
                                  "all_files": all_tot[0], "all_bytes": all_tot[1]}, dest["label"],
                                 len(here), moved_here, no=no, of=of, disks=disks, playlists_here=playlists_here,
                                 tagged=conn.execute("SELECT count(*) FROM archive_file WHERE volume_id=? AND "
                                                     "state='ok' AND tags IS NOT NULL", (dvid,)).fetchone()[0]))
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (f"disk_files:{dvid}", set_mark(conn)))
    archive_disks.note_free(conn, dvid, dest["mount_path"], dest.get("mount_dev"))
    refresh = bool(ctx.params.get("refresh"))
    log_event(conn, "info", "disk_files_written" if refresh else "copy_finished", f"{disk_name[0].upper()}{disk_name[1:]} is up to date: {tot[0]:,} files "
              f"({human_bytes(tot[1])}). Its README, manifest and report are written.", volume_id=dvid)
    text = (f"{disk_name[0].upper()}{disk_name[1:]} holds {tot[0]:,} files ({human_bytes(tot[1])}). Wrote its README, "
            "manifest, report" + (f" and {n_lists} playlist{'s' if n_lists != 1 else ''}" if n_lists else "") + ".")
    if of > 1:
        text += f" The whole archive: {all_tot[0]:,} files ({human_bytes(all_tot[1])}) on {of} disks."
    if aside["files"]:
        text += (f" Moved {aside['files']:,} file{'s' if aside['files'] != 1 else ''} ({human_bytes(aside['bytes'])}) that "
                 "better copies replaced to _Archivist/superseded, where they stay until you remove them.")
    if swept:
        text += f" Removed {swept} unfinished partial file{'s' if swept != 1 else ''}."
    if failed:
        text += f" {len(failed):,} file{'s' if len(failed) != 1 else ''} couldn't be copied: see the report."
    from archivist.copy import control as copy_control
    others = [j for j in copy_control.active_jobs(conn) if j["id"] != ctx.job_id]
    if not refresh and copy_control.copying_plan(conn) == plan["id"] and not others and disk_needed(conn) is None:
        ctx.notify("copying", "Copying finished", f"{all_tot[0]:,} files ({human_bytes(all_tot[1])}) are in the archive, "
                   "each checked. You can unplug the drives.")
    from archivist.archive import mirror as archive_mirror
    if archive_mirror.queue_for(conn, dvid):
        text += " Its second copy is updated next."
    return text
