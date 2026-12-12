"""The 'finish' job: the files the archive keeps about itself, written once everything has
been copied (and again after each later copy).

* ``README.txt`` at the top: what the disk is and what's where;
* ``_Archivist/manifest.csv.gz``: every archived file with its size, BLAKE3 hash and the
  drive and path it came from;
* ``_Archivist/every-file.csv.gz``: every file found on every drive, and what became of it
  (archived where, an identical copy archived, replaced by a better copy, left out and why);
* ``_Archivist/report.html``: totals per drive and the problems, to read or print;
* ``_Quarantine/QUARANTINE.html``: the damaged files, why, and where they came from;
* ``Music/_Playlists/``: the rebuilt playlists and ``library-history.csv``.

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
from archivist.archive import disks as archive_disks, supersede
from archivist.catalog import Flags, log_event
from archivist.copy.engine import approved_plan, open_destination
from archivist.jobs.context import JobContext, JobStopped
from archivist.music import output as music_output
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
            if e.errno == 28:
                raise JobStopped("destination_full", "The destination drive is full.") from None
            raise JobStopped("destination_errors", f"Writing {path} on the destination failed: {e.strerror or e}.") from None
        digest = blake3(data).digest()
        if h.digest() != digest:
            raise JobStopped("destination_errors", f"{path} didn't read back the same as it was written. "
                             "The destination drive may be failing.")
        now = now_iso()
        self.conn.execute(
            "INSERT INTO archive_file (volume_id, dest_path, content_id, blake3, size, kind, plan_id, copied_at, "
            "verified_at, state) VALUES (?,?,NULL,?,?,'generated',?,?,?,'ok') ON CONFLICT(volume_id, dest_path) DO UPDATE "
            "SET blake3=excluded.blake3, size=excluded.size, plan_id=excluded.plan_id, copied_at=excluded.copied_at, "
            "verified_at=excluded.verified_at, state='ok', problem=NULL, found=NULL",
            (self.dest["volume_id"], path, digest, len(data), approved_plan(self.conn)["id"], now, now))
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

    def __init__(self, conn, dest_vid: int, plan_id: int):
        self.conn = conn
        self.by_source: dict[int, str] = {}
        self.by_content: dict[int, str] = {}
        for path, cid, src in conn.execute(
                "SELECT dest_path, content_id, source_file_id FROM archive_file WHERE volume_id=? AND kind='copy' "
                "AND state='ok' ORDER BY CASE WHEN dest_path LIKE '\\_Quarantine/%' ESCAPE '\\' THEN 1 ELSE 0 END, id",
                (dest_vid,)):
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


def readme(totals: dict, dest_label: str, quarantined: int, superseded: int = 0) -> bytes:
    lines = [
        f"This disk, \"{dest_label}\", is an archive made by Archivist. Last updated {totals['when']} UTC.",
        "",
        f"It holds {totals['files']:,} files ({human_bytes(totals['bytes'])}) gathered from {totals['drives']} drives,",
        "each file once, even where the drives had several copies.",
        "",
        "What's where",
        "",
        "  Photos\\       Photos and camera videos, by year and folder (or by month).",
        "                A photo's raw file, edits, live-photo clip and sidecar sit next to it.",
        "  Music\\        Songs by artist and album. Music\\_Playlists holds the rebuilt playlists",
        "                and library-history.csv, the ratings and play counts from old music libraries.",
        "  Files\\        Everything else, by the drive it came from, in the folders it had there.",
    ]
    if quarantined:
        lines.append("  _Quarantine\\  Damaged files with no copy known to be good. See _Quarantine\\QUARANTINE.html.")
    lines += [
        "  _Archivist\\   About the archive:",
        "                report.html          totals per drive, and anything that went wrong",
        "                manifest.csv.gz      every file here: size, BLAKE3 hash, where it came from",
        "                every-file.csv.gz    every file on every drive, and what became of it",
    ]
    if superseded:
        lines += [
            "                superseded\\          files a better copy replaced later, kept until you remove them",
            "                                     (the report lists them, and what replaced each)",
        ]
    lines += [
        "",
        "Every file is a byte-for-byte copy of the original: nothing was edited, re-saved or",
        "tagged. Each was read back from this disk after it was written and checked against the",
        "original's BLAKE3 hash. Names were changed only where Windows couldn't use them, or where",
        "two files would have had the same name; the manifest gives each file's original name.",
        "",
        "To check a file yourself, compare its BLAKE3 hash (the b3sum tool) with the manifest.",
        "",
        "The disk is formatted NTFS: Windows reads and writes it, Macs read it.",
    ]
    return (CRLF.join(lines) + CRLF).encode("utf-8")


def run_finish(ctx: JobContext) -> str:
    conn = ctx.conn
    plan = approved_plan(conn)
    if not plan:
        return "Nothing to finish: there's no approved plan."
    if settings.get(conn, "dry_run"):
        raise JobStopped("dry_run", "Dry run is on.")
    dest, writer = open_destination(ctx)
    out = Out(ctx, dest, writer)
    dvid = dest["volume_id"]
    steps = 8
    ctx.report(force=True, phase="Tidying up", step=1, steps=steps)
    try:
        swept = writer.sweep_partials()
    except OSError:
        swept = 0

    # Files this plan replaced with better copies: moved aside, never deleted.
    ctx.report(force=True, phase="Moving replaced files aside", step=2, steps=steps)
    aside = supersede.run(ctx, archive_disks.by_volume(conn, dvid), writer, plan["id"])
    ctx.check_stop()

    # The manifest.
    ctx.report(force=True, phase="Writing the manifest", step=3, steps=steps)
    rows = conn.execute(
        "SELECT a.dest_path, a.size, a.blake3, v.label, d.path, f.name, a.copied_at, a.verified_at FROM archive_file a "
        "LEFT JOIN file f ON f.id=a.source_file_id LEFT JOIN dir d ON d.id=f.dir_id LEFT JOIN volume v ON v.id=f.volume_id "
        "WHERE a.volume_id=? AND a.state='ok' AND a.kind='copy' ORDER BY a.dest_path", (dvid,))
    out.put("_Archivist/manifest.csv.gz", _gz(_csv_rows(
        ["path", "size", "blake3", "from_drive", "from_path", "copied_at", "verified_at"],
        ((p, s, b.hex(), lab or "", _src(dp, fn), c, v) for p, s, b, lab, dp, fn, c, v in rows))))
    ctx.check_stop()

    # What became of every file.
    ctx.report(force=True, phase="Listing what became of every file", step=4, steps=steps)
    fates = Fates(conn, dvid, plan["id"])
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
            yield label, _src(dpath, name), size, fate, path, why
    out.put("_Archivist/every-file.csv.gz", _gz(_csv_rows(
        ["drive", "path_on_drive", "size", "what_became_of_it", "archive_path", "why"], every())))
    ctx.check_stop()

    # Quarantine.
    ctx.report(force=True, phase="Listing the quarantined files", step=5, steps=steps)
    quar = db.fetch_all(conn,
        "SELECT a.dest_path, a.size, c.health_reasons, v.label, d.path AS dpath, f.name, p.error "
        "FROM archive_file a LEFT JOIN content c ON c.id=a.content_id LEFT JOIN file f ON f.id=a.source_file_id "
        "LEFT JOIN dir d ON d.id=f.dir_id LEFT JOIN volume v ON v.id=f.volume_id "
        "LEFT JOIN plan_item p ON p.plan_id=? AND coalesce(p.copied_path, p.dest_path)=a.dest_path "
        "WHERE a.volume_id=? AND a.kind='copy' AND a.state='ok' AND a.dest_path LIKE '\\_Quarantine/%' ESCAPE '\\' "
        "ORDER BY a.dest_path", (plan["id"], dvid))
    if quar:
        e = html.escape
        body = ["<h1>Quarantine</h1>",
                f"<p>{len(quar):,} damaged file{'s' if len(quar) != 1 else ''} with no copy known to be good. They're "
                "kept here exactly as they were found, in folders named after the drive and the path they came from, "
                "so nothing is thrown away. Some may still open, or be partly recoverable.</p>",
                "<table><tr><th>File</th><th>Why</th><th>From</th><th class=n>Size</th></tr>"]
        for r in quar:
            reasons = json.loads(r["health_reasons"] or "[]")
            why = "; ".join(x.get("text", "") for x in reasons if x.get("grade") in ("corrupt", "suspect")) or r["error"] or ""
            rel = r["dest_path"][len("_Quarantine/"):]
            body.append(f"<tr><td><a href='{e(rel)}'>{e(rel)}</a></td><td>{e(why)}</td>"
                        f"<td>{e(r['label'] or '')}<br><small>{e(_src(r['dpath'], r['name']))}</small></td>"
                        f"<td class=n>{e(human_bytes(r['size']))}</td></tr>")
        body.append("</table>")
        out.put("_Quarantine/QUARANTINE.html", _page("Quarantine", body))
    ctx.check_stop()

    # Playlists and play history, pointing at where the songs were copied.
    ctx.report(force=True, phase="Writing the playlists", step=6, steps=steps)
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

    n_lists = 0
    for pid, out_name in conn.execute("SELECT id, out_name FROM playlist WHERE out_name IS NOT NULL ORDER BY id").fetchall():
        text = music_output.playlist_m3u8(conn, pid, where=where)
        if text:
            out.put(f"Music/{PLAYLISTS}/{out_name}", text.encode("utf-8"))
            n_lists += 1
    hist = music_output.history_rows(conn, where=where)
    if hist:
        out.put(f"Music/{PLAYLISTS}/library-history.csv", music_output.history_csv(conn, where=where).encode("utf-8"))
    ctx.check_stop()

    # The report.
    ctx.report(force=True, phase="Writing the report", step=7, steps=steps)
    tot = conn.execute("SELECT count(*), coalesce(sum(size),0) FROM archive_file WHERE volume_id=? AND kind='copy' "
                       "AND state='ok'", (dvid,)).fetchone()
    drives = conn.execute("SELECT count(DISTINCT f.volume_id) FROM archive_file a JOIN file f ON f.id=a.source_file_id "
                          "WHERE a.volume_id=? AND a.kind='copy' AND a.state='ok'", (dvid,)).fetchone()[0]
    failed = db.fetch_all(conn,
        "SELECT p.dest_path, p.size, p.error, v.label, d.path AS dpath, f.name FROM plan_item p JOIN file f ON f.id=p.file_id "
        "JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id WHERE p.plan_id=? AND p.copy_state='failed' "
        "ORDER BY p.dest_path", (plan["id"],))
    flagged = db.fetch_all(conn,
        "SELECT coalesce(p.copied_path, p.dest_path) AS path, p.size FROM plan_item p WHERE p.plan_id=? AND p.flagged=1 "
        "AND (p.pinned=1 OR p.copy_state='done') ORDER BY 1", (plan["id"],))
    when = now_iso()[:16].replace("T", " ")
    e = html.escape
    body = [f"<h1>Archive report: {e(dest['label'])}</h1><p>Written {e(when)} UTC.</p>",
            f"<p><b>{tot[0]:,} files ({e(human_bytes(tot[1]))})</b> from {drives} drive{'s' if drives != 1 else ''}, "
            "each read back after copying and checked against its original's BLAKE3 hash.</p>"]
    if failed:
        body.append(f"<h2>Couldn't be copied ({len(failed):,})</h2><table><tr><th>File</th><th>Why</th><th>From</th></tr>")
        for r in failed[:2000]:
            body.append(f"<tr><td>{e(r['dest_path'])}</td><td>{e(r['error'] or '')}</td>"
                        f"<td>{e(r['label'])}<br><small>{e(_src(r['dpath'], r['name']))}</small></td></tr>")
        body.append("</table>")
    if quar:
        body.append(f"<h2>Quarantined ({len(quar):,})</h2><p>Damaged files with no copy known to be good: see "
                    "<a href='../_Quarantine/QUARANTINE.html'>_Quarantine/QUARANTINE.html</a>.</p>")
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
    moved = db.fetch_all(conn, "SELECT a.dest_path, a.moved_from, a.size, a.reason, b.dest_path AS by_path "
                               "FROM archive_file a LEFT JOIN archive_file b ON b.id=a.superseded_by WHERE a.volume_id=? "
                               "AND a.state='superseded' ORDER BY a.superseded_at DESC, a.dest_path", (dvid,))
    if moved:
        why = {"replaced": "A better copy replaced it", "duplicate": "The same file is kept elsewhere",
               "damaged": "Damaged on the disk; a good copy replaced it", "changed": "Changed"}
        body.append(f"<h2>Moved aside ({len(moved):,}, {e(human_bytes(sum(r['size'] for r in moved)))})</h2>"
                    "<p>Files a later plan replaced. They're kept in <code>_Archivist/superseded</code>, in the "
                    "folders they had, until you remove them on the Archive page.</p>"
                    "<table><tr><th>Was</th><th>Why</th><th>What replaced it</th></tr>")
        for r in moved[:2000]:
            body.append(f"<tr><td>{e(r['moved_from'] or r['dest_path'])}</td><td>{e(why.get(r['reason'] or '', ''))}</td>"
                        f"<td>{e(r['by_path'] or '')}</td></tr>")
        body.append("</table>")
    out.put("_Archivist/report.html", _page(f"Archive report: {dest['label']}", body))

    ctx.report(force=True, phase="Writing the README", step=8, steps=steps)
    out.put("README.txt", readme({"when": when, "files": tot[0], "bytes": tot[1], "drives": drives}, dest["label"],
                                 len(quar), len(moved)))
    log_event(conn, "info", "copy_finished", f"The archive on “{dest['label']}” is up to date: {tot[0]:,} files "
              f"({human_bytes(tot[1])}). Its README, manifest and report are written.")
    ctx.notify("copying", "Copying finished", f"{tot[0]:,} files ({human_bytes(tot[1])}) are in the archive, "
               "each checked. You can unplug the drives.")
    text = (f"The archive holds {tot[0]:,} files ({human_bytes(tot[1])}). Wrote the README, manifest, report"
            + (f" and {n_lists} playlist{'s' if n_lists != 1 else ''}" if n_lists else "") + ".")
    if aside["files"]:
        text += (f" Moved {aside['files']:,} file{'s' if aside['files'] != 1 else ''} ({human_bytes(aside['bytes'])}) that "
                 "better copies replaced to _Archivist/superseded, where they stay until you remove them.")
    if swept:
        text += f" Removed {swept} unfinished partial file{'s' if swept != 1 else ''}."
    if failed:
        text += f" {len(failed):,} file{'s' if len(failed) != 1 else ''} couldn't be copied: see the report."
    if archive_disks.disk(conn, "mirror"):
        from archivist.jobs.queue import queue_job
        queue_job(conn, "mirror", archive_disks.disk(conn, "mirror")["volume_id"])
        text += " The second copy is updated next."
    return text
