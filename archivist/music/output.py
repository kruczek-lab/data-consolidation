"""The files written to ``Music/_Playlists/``: rebuilt playlists and the play history.

They're produced from the catalog, so they can be shown before anything is copied; Phase
6 writes them into the archive with everything else.

* A rebuilt playlist is a UTF-8 ``.m3u8`` with paths relative to ``Music/_Playlists/``
  and forward slashes, which players on Windows, Macs and Linux all accept. An entry that
  couldn't be found, or whose song is in quarantine, stays in the file as a comment, so
  nothing the playlist said is lost.
* ``library-history.csv`` has the ratings and play counts from old iTunes libraries, one
  row per song, readable in any spreadsheet. A song found in two libraries (an old and a
  newer copy) gets its highest numbers, not their sum.
"""

from __future__ import annotations

import csv
import io
from urllib.parse import unquote

from archivist.catalog import NOT_CONTENT
from archivist.music.layout import clean_name, kept_content

NC = int(NOT_CONTENT)


def archive_target(conn, cid: int) -> tuple[str | None, str]:
    """(path relative to Music/_Playlists/, or None; what it is) for a kept song."""
    m = conn.execute("SELECT folder, name FROM music_place WHERE content_id=?", (cid,)).fetchone()
    if m:
        return f"../{m[0]}/{m[1]}", "music"
    action = conn.execute("SELECT action FROM outcome WHERE content_id=?", (cid,)).fetchone()
    if action and action[0] == "quarantine":
        return None, "quarantine"
    row = conn.execute(
        "SELECT v.label, d.path, f.name, f.category FROM file f JOIN dir d ON d.id=f.dir_id JOIN volume v "
        "ON v.id=f.volume_id LEFT JOIN keeper k ON k.content_id=f.content_id AND k.main=1 "
        "WHERE f.content_id=? AND (f.flags & ?)=0 AND f.atomic_item_id IS NULL AND (k.file_id=f.id OR k.file_id IS NULL) "
        "ORDER BY f.id LIMIT 1", (cid, NC)).fetchone()
    if not row:
        return None, "missing"
    if row[3] in ("photo", "camera_video"):
        return None, "photos"
    parts = [clean_name(row[0])] + [clean_name(p) for p in (row[1] or "").split("/") if p] + [clean_name(row[2])]
    return "../../Files/" + "/".join(parts), "files"


def playlist_m3u8(conn, pid: int, where=None) -> str | None:
    """The rebuilt playlist. ``where(content_id)`` gives a song's place as archive_target()
    does; by default it's worked out from the catalog, and Phase 6 passes the copied paths."""
    p = conn.execute(
        "SELECT p.name, p.format, p.smart, v.label, d.path, f.name FROM playlist p LEFT JOIN file f ON f.id=p.file_id "
        "LEFT JOIN dir d ON d.id=f.dir_id LEFT JOIN volume v ON v.id=f.volume_id WHERE p.id=? AND p.error IS NULL",
        (pid,)).fetchone()
    if not p:
        return None
    name, fmt, smart, label, dpath, fname = p
    source = "/".join(x for x in (dpath, fname) if x)
    out = ["#EXTM3U", f"#PLAYLIST:{_line(name)}"]
    what = "the iTunes library" if fmt == "itunes" else "the playlist"
    out.append(f"# Rebuilt by Archivist from {what} {source} on {label}" + (" (a smart playlist, as last saved)" if smart else ""))
    redirect = kept_content(conn)
    for raw, hint, cid, status in conn.execute(
            "SELECT raw, hint, content_id, status FROM playlist_entry WHERE playlist_id=? ORDER BY pos", (pid,)):
        hint = _line(hint or "")
        if status == "stream":
            out += [f"#EXTINF:-1,{hint}" if hint else "#EXTINF:-1,", _line(raw)]
            continue
        if cid is None:
            out.append(f"# Not found: {readable(raw)}" + (f" ({hint})" if hint else ""))
            continue
        kept = redirect.get(cid, cid)
        target, kind = where(kept) if where else archive_target(conn, kept)
        if target is None:
            why = {"quarantine": "damaged, in _Quarantine", "photos": "archived with the photos",
                   "missing": "not archived"}[kind]
            known = hint or known_as(conn, kept)
            out.append(f"# Left out ({why}): {readable(raw)}" + (f" ({known})" if known else ""))
            continue
        dur = conn.execute("SELECT duration_s FROM audio_meta WHERE content_id=?", (kept,)).fetchone()
        title = hint or _title(conn, kept)
        out.append(f"#EXTINF:{round(dur[0]) if dur and dur[0] else -1},{title}")
        out.append(target)
    return "\r\n".join(out) + "\r\n"


def _from_archive_root(target: str) -> str:
    """'../Artist/Album/x.mp3' -> 'Music/Artist/Album/x.mp3'; '../../Files/...' -> 'Files/...'."""
    return target[6:] if target.startswith("../../") else "Music/" + target[3:]


def _title(conn, cid: int) -> str:
    row = conn.execute("SELECT artist, title FROM music_place WHERE content_id=?", (cid,)).fetchone()
    return _line(" - ".join(x for x in (row or ()) if x))


def known_as(conn, cid: int) -> str:
    """A song that isn't filed: its artist and title, or else one of its file names."""
    row = conn.execute("SELECT artist, title FROM audio_meta WHERE content_id=?", (cid,)).fetchone()
    words = " - ".join(x for x in (row or ()) if x)
    if not words:
        f = conn.execute("SELECT name FROM file WHERE content_id=? ORDER BY id LIMIT 1", (cid,)).fetchone()
        words = f[0] if f else ""
    return _line(words)


def readable(raw: str) -> str:
    """An entry as a person would read it: a file:// address as the plain path it names."""
    s = _line(raw)
    if s[:5].lower() != "file:":
        return s
    path = unquote(s[5:])
    if path.startswith("//"):
        rest = path[2:]
        host, slash, tail = rest.partition("/")
        path = "/" + tail if host in ("", "localhost") else "//" + rest
    if len(path) > 2 and path[0] == "/" and path[2] == ":" and path[1].isalpha():
        path = path[1:]                         # /C:/Music -> C:/Music
    return path or s


def _line(s: str) -> str:
    return " ".join(str(s).split())


HISTORY_COLUMNS = ["Artist", "Title", "Album", "Rating (stars)", "Plays", "Skips", "Added", "Last played",
                   "Archived as", "From library"]


def history_rows(conn, where=None) -> list[dict]:
    """Ratings and play counts from old iTunes libraries, one row per song: a song in two
    libraries (or an MP3 in one and its FLAC in another) counts once, with its highest
    numbers. Songs the libraries list but no drive has are kept, by name. Most played first."""
    redirect = kept_content(conn)
    rows: dict[tuple, dict] = {}
    for (lib, cid, name, artist, album, rating, plays, skips, added, last, label, dpath, fname) in conn.execute(
            "SELECT t.library_id, t.content_id, t.name, t.artist, t.album, t.rating, t.play_count, t.skip_count, "
            "t.date_added, t.last_played, v.label, d.path, f.name FROM library_track t "
            "LEFT JOIN file f ON f.id=(SELECT min(id) FROM file WHERE content_id=t.library_id) "
            "LEFT JOIN dir d ON d.id=f.dir_id LEFT JOIN volume v ON v.id=f.volume_id "
            "WHERE coalesce(t.play_count, 0) > 0 OR coalesce(t.rating, 0) > 0 OR coalesce(t.skip_count, 0) > 0 "
            "ORDER BY t.library_id, t.track_id"):
        kept = redirect.get(cid, cid) if cid is not None else None
        key = ("c", kept) if kept is not None else ("t", (name or "").casefold(), (artist or "").casefold(),
                                                    (album or "").casefold())
        r = rows.get(key)
        source = f"{label} · {'/'.join(x for x in (dpath, fname) if x)}" if label else ""
        if r is None:
            target = (where(kept) if where else archive_target(conn, kept))[0] if kept is not None else None
            rows[key] = r = {"key": "/".join(str(x) for x in key), "content_id": kept, "artist": artist or "",
                             "title": name or "", "album": album or "", "rating": 0, "plays": 0, "skips": 0,
                             "added": added, "last": last,
                             "archived": _from_archive_root(target) if target else None, "libs": [],
                             "library_ids": set()}
        r["rating"] = max(r["rating"], rating or 0)
        r["plays"] = max(r["plays"], plays or 0)
        r["skips"] = max(r["skips"], skips or 0)
        r["added"] = min(x for x in (r["added"], added) if x) if (r["added"] or added) else None
        r["last"] = max(x for x in (r["last"], last) if x) if (r["last"] or last) else None
        r["library_ids"].add(lib)
        if source and source not in r["libs"]:
            r["libs"].append(source)
    out = sorted(rows.values(), key=lambda r: (-r["plays"], -r["rating"], r["artist"].casefold(), r["title"].casefold()))
    for r in out:
        r["stars"] = round(r["rating"] / 20) if r["rating"] else None
    return out


def history_csv(conn, where=None) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(HISTORY_COLUMNS)
    for r in history_rows(conn, where):
        w.writerow([r["artist"], r["title"], r["album"], r["stars"] or "", r["plays"] or "", r["skips"] or "",
                    r["added"] or "", r["last"] or "", r["archived"] or "not found", "; ".join(r["libs"])])
    return "\ufeff" + buf.getvalue()      # the byte-order mark makes Excel read it as UTF-8
