"""The Music screen: the Music folder as it will be, playlists, and old player files.

Everything is read from the layout (``archivist.music.layout``), which is worked out again
first whenever the decisions or the folder templates have changed. Nothing is copied.
"""

from __future__ import annotations

import json
from collections import defaultdict

from archivist import db, settings
from archivist.analysis import music as AM
from archivist.catalog import NOT_CONTENT
from archivist.music import layout, output

NC = int(NOT_CONTENT)
STATUS_WORDS = {"album": "Album", "compilation": "Compilation", "loose": "No album", "unsorted": "Unsorted"}
TAGS_FROM_WORDS = {"file": None, "itunes": "tags from an old iTunes library",
                   "itunes_folder": "tags from iTunes' own folder names", "version": "tags from another version"}
FIELD_WORDS = {"title": "title", "artist": "artist", "album_artist": "album artist", "album": "album",
               "date": "year", "genre": "genre", "track": "track number", "disc": "disc number",
               "compilation": "compilation", "name": "file name"}
HOW_WORDS = {"path": "found where the playlist says", "suffix": "found by its folder and file name",
             "tags": "found by its artist and title"}


def summary(conn) -> dict:
    s = layout.ensure(conn)
    analyzed = conn.execute("SELECT value FROM meta WHERE key='analyzed_rev'").fetchone()
    lists = conn.execute(
        "SELECT count(*), sum(e.status IN ('found','ambiguous')), sum(e.status='missing'), sum(e.status='ambiguous') "
        "FROM playlist p JOIN playlist_entry e ON e.playlist_id=p.id WHERE p.out_name IS NOT NULL").fetchone()
    hist = output.history_rows(conn)
    player = conn.execute("SELECT count(*), coalesce(sum(f.size), 0) FROM music_extra x JOIN file f ON f.id=x.file_id "
                          "WHERE x.role LIKE 'player%'").fetchone()
    return {
        "analyzed": analyzed is not None,
        "summary": s,
        "line": _line(s),
        "playlists": {"written": s.get("playlists", 0), "entries": lists[0] or 0, "found": lists[1] or 0,
                      "missing": lists[2] or 0, "ambiguous": lists[3] or 0,
                      "unreadable": conn.execute("SELECT count(*) FROM playlist WHERE error IS NOT NULL").fetchone()[0]},
        "history": {"libraries": len(set().union(*(r["library_ids"] for r in hist))) if hist else 0,
                    "songs": len(hist), "rated": sum(1 for r in hist if r["rating"]),
                    "played": sum(1 for r in hist if r["plays"]),
                    "not_found": sum(1 for r in hist if r["content_id"] is None)},
        "player_files": {"count": player[0], "bytes": player[1],
                         "kept": bool(settings.get(conn, "music_keep_player_files", False))},
        "templates": layout.templates(conn),
        "default_templates": layout.DEFAULT_TEMPLATES,
    }


def _line(s: dict) -> str:
    if not s.get("songs"):
        return ""
    parts = [f"{s['songs']:,} song{'s' if s['songs'] != 1 else ''}",
             f"{s['albums']:,} album{'s' if s['albums'] != 1 else ''} by {s['artists']:,} "
             f"artist{'s' if s['artists'] != 1 else ''}"]
    if s.get("compilations"):
        parts.append(f"{s['compilations']:,} compilation{'s' if s['compilations'] != 1 else ''}")
    if s.get("unsorted"):
        parts.append(f"{s['unsorted']:,} unsorted")
    if s.get("playlists"):
        parts.append(f"{s['playlists']:,} playlist{'s' if s['playlists'] != 1 else ''}")
    return " · ".join(parts)


# ── the Music folder ───────────────────────────────────────────────────────────
def browse(conn, path: str) -> dict:
    """One folder of the Music folder as it will be: its subfolders, and its songs with
    where each comes from."""
    layout.ensure(conn)
    path = "/".join(p for p in (path or "").split("/") if p)
    prefix = path + "/" if path else ""
    folders: dict[str, dict] = {}
    for folder, n, size, status in conn.execute(
            "SELECT m.folder, count(*), sum(c.size), min(m.status) FROM music_place m JOIN content c ON c.id=m.content_id "
            "WHERE m.folder = ? OR m.folder LIKE ? ESCAPE '\\' GROUP BY m.folder",
            (path, _like(prefix) + "%")):
        if folder == path:
            continue
        name = folder[len(prefix):].split("/", 1)[0]
        f = folders.setdefault(name, {"name": name, "path": prefix + name, "songs": 0, "bytes": 0, "folders": 0,
                                      "status": status, "_subs": set()})
        f["songs"] += n
        f["bytes"] += size or 0
        rest = folder[len(prefix) + len(name) + 1:]
        if rest:
            f["_subs"].add(rest.split("/", 1)[0])
        if status != f["status"]:
            f["status"] = "mixed"
    covers = {r[0]: r[1] for r in conn.execute(
        "SELECT x.folder, c.blake3 FROM music_extra x JOIN content c ON c.id=x.content_id "
        "WHERE x.role='cover' AND c.has_thumb=1 AND (x.folder=? OR x.folder LIKE ? ESCAPE '\\') ORDER BY x.rowid DESC",
        (path, _like(prefix) + "%"))}
    # A folder shows its own cover, or else (an artist's folder) the first of its albums'.
    first: dict[str, bytes] = {}
    for k in sorted(covers):
        if k != path:
            first.setdefault(k[len(prefix):].split("/", 1)[0], covers[k])
    for f in folders.values():
        hexd = covers.get(f["path"]) or first.get(f["name"])
        f["cover"] = hexd.hex() if hexd else None
        f["folders"] = len(f.pop("_subs"))
    songs = _songs(conn, "m.folder = ?", (path,))
    extras = [{"name": r[0], "role": r[1], "note": r[2], "before": _before(r[3], r[4], r[5])}
              for r in conn.execute(
                  "SELECT x.name, x.role, x.note, v.label, d.path, f.name FROM music_extra x JOIN file f ON f.id=x.file_id "
                  "JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id WHERE x.folder=? ORDER BY x.name",
                  (path,))]
    order = sorted(folders.values(), key=lambda f: (f["name"].startswith("_"), f["name"] == "Compilations",
                                                     f["name"].casefold()))
    crumbs = []
    acc = []
    for p in path.split("/") if path else []:
        acc.append(p)
        crumbs.append({"name": p, "path": "/".join(acc)})
    cover = covers.get(path)
    return {"path": path, "crumbs": crumbs, "folders": order, "songs": songs, "extras": extras,
            "cover": cover.hex() if cover else None, "album": _album_facts(songs)}


def _like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _before(label: str, dpath: str, name: str) -> dict:
    return {"drive": label, "path": f"{dpath}/{name}" if dpath else name}


def _songs(conn, where: str, args: tuple, limit: int = 2000) -> list[dict]:
    rows = db.fetch_all(conn,
        f"SELECT m.*, c.size, c.health, c.has_clip, c.blake3, v.label, d.path AS dpath, f.name AS src_name, "
        f"am.duration_s, am.codec, am.bitrate, am.lossless FROM music_place m JOIN content c ON c.id=m.content_id "
        f"JOIN file f ON f.id=m.file_id JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id "
        f"LEFT JOIN audio_meta am ON am.content_id=m.content_id WHERE {where} "
        f"ORDER BY m.folder, m.disc, m.track, m.name LIMIT ?", (*args, limit))
    tracks = AM.load_tracks(conn, [r["content_id"] for r in rows], with_fp=False) if rows else {}
    copies = dict(conn.execute(
        f"SELECT content_id, count(*) FROM file WHERE content_id IN ({','.join('?' * len(rows))}) "
        f"AND (flags & ?)=0 GROUP BY content_id", (*[r["content_id"] for r in rows], NC)).fetchall()) if rows else {}
    donors = donor_facts(conn, {r["tags_donor"] for r in rows if r.get("tags_donor")})
    out = []
    for r in rows:
        t = tracks.get(r["content_id"])
        quality = t.quality_words() if t else _plain_quality(r)
        taken = borrowed_words(r.get("borrowed"))
        from_version = _from_version(taken, donors.get(r.get("tags_donor")))
        note = r["note"]
        if from_version and note:      # said below, with where that version is
            note = "; ".join(n for n in note.split("; ") if not n.startswith("named after another version")) or None
        out.append({
            "content_id": r["content_id"], "hex": r["blake3"].hex(), "folder": r["folder"], "name": r["name"],
            "title": r["title"], "artist": r["artist"], "album_artist": r["album_artist"], "album": r["album"],
            "year": r["year"], "disc": r["disc"], "track": r["track"], "status": r["status"],
            "tags_from": None if from_version else TAGS_FROM_WORDS.get(r["tags_from"]), "note": note,
            "from_version": from_version, "size": r["size"],
            "duration_s": r["duration_s"], "quality": quality, "health": r["health"], "clip": bool(r["has_clip"]),
            "before": _before(r["label"], r["dpath"], r["src_name"]),
            "copies": copies.get(r["content_id"], 1),
            "group_id": _group_of(conn, r["content_id"]),
        })
    return out


def borrowed_words(raw: str | None) -> dict[str, list[str]]:
    """{where from: [field names in words]} for what the layout took from elsewhere."""
    out: dict[str, list[str]] = defaultdict(list)
    for f, (where, _value) in (json.loads(raw) if raw else {}).items():
        out[where].append(FIELD_WORDS.get(f, f))
    return dict(out)


def donor_facts(conn, cids: set) -> dict[int, dict]:
    """Where each version that gave its tags or file name is, and how it sounds."""
    ids = sorted(c for c in cids if c)
    if not ids:
        return {}
    tracks = AM.load_tracks(conn, ids, with_fp=False)
    out: dict[int, dict] = {}
    for r in db.fetch_all(conn,
            f"SELECT f.content_id, v.label, d.path AS dpath, f.name, am.codec, am.bitrate, am.lossless "
            f"FROM file f JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id "
            f"LEFT JOIN audio_meta am ON am.content_id=f.content_id "
            f"WHERE f.content_id IN ({','.join('?' * len(ids))}) AND (f.flags & ?)=0 ORDER BY f.id", (*ids, NC)):
        if r["content_id"] in out:
            continue
        t = tracks.get(r["content_id"])
        out[r["content_id"]] = {"content_id": r["content_id"], **_before(r["label"], r["dpath"], r["name"]),
                                "quality": t.quality_words() if t else _plain_quality(r)}
    return out


def _from_version(taken: dict, donor: dict | None) -> str | None:
    fields = taken.get("version")
    if not fields or not donor:
        return None
    what = "its file name" if fields == ["file name"] else ", ".join(fields)
    return f"{what} from another version: {donor['quality'] or 'a copy'} on {donor['drive']} · {donor['path']}"


def _plain_quality(r: dict) -> str | None:
    if not r.get("codec"):
        return None
    name = AM.LOSSLESS_NAMES.get(r["codec"]) or AM.LOSSY_NAMES.get(r["codec"]) or r["codec"].upper()
    kbps = round((r["bitrate"] or 0) / 1000)
    return name if r["lossless"] or not kbps else f"{name}, {kbps} kbit/s"


def _group_of(conn, cid: int) -> int | None:
    row = conn.execute("SELECT m.group_id FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
                       "WHERE g.kind='music' AND m.ref_type='content' AND m.ref_id=?", (cid,)).fetchone()
    return row[0] if row else None


def _album_facts(songs: list[dict]) -> dict | None:
    if not songs or songs[0]["status"] not in ("album", "compilation"):
        return None
    keys = {(s["status"], s["album"]) for s in songs}
    if len(keys) != 1:
        return None
    discs = {s["disc"] for s in songs if s["disc"]}
    return {"status": songs[0]["status"], "album": songs[0]["album"], "artist": songs[0]["album_artist"],
            "year": songs[0]["year"], "discs": len(discs) or 1, "songs": len(songs),
            "bytes": sum(s["size"] or 0 for s in songs),
            "seconds": round(sum(s["duration_s"] or 0 for s in songs)),
            "sources": sorted({s["before"]["drive"] for s in songs})}


def search(conn, q: str, limit: int = 100) -> dict:
    layout.ensure(conn)
    q = (q or "").strip()
    if len(q) < 2:
        return {"q": q, "songs": [], "folders": []}
    like = "%" + _like(q) + "%"
    songs = _songs(conn, "(m.title LIKE ? ESCAPE '\\' OR m.artist LIKE ? ESCAPE '\\' OR m.album LIKE ? ESCAPE '\\' "
                         "OR m.name LIKE ? ESCAPE '\\' OR f.name LIKE ? ESCAPE '\\')", (like,) * 5, limit)
    folders = [{"path": r[0], "songs": r[1]} for r in conn.execute(
        "SELECT folder, count(*) FROM music_place WHERE folder LIKE ? ESCAPE '\\' GROUP BY folder "
        "ORDER BY folder LIMIT 30", (like,))]
    return {"q": q, "songs": songs, "folders": folders}


# ── playlists ──────────────────────────────────────────────────────────────────
def playlists(conn) -> dict:
    layout.ensure(conn)
    stats = defaultdict(lambda: [0, 0, 0, 0])
    for pid, status, n in conn.execute("SELECT playlist_id, status, count(*) FROM playlist_entry GROUP BY 1, 2"):
        i = {"found": 0, "ambiguous": 1, "missing": 2, "stream": 3}.get(status, 2)
        stats[pid][i] += n
    rows = db.fetch_all(conn,
        "SELECT p.*, v.label, d.path AS dpath, f.name AS src_name FROM playlist p LEFT JOIN file f ON f.id=p.file_id "
        "LEFT JOIN dir d ON d.id=f.dir_id LEFT JOIN volume v ON v.id=f.volume_id "
        "ORDER BY p.error IS NOT NULL, p.same_as IS NOT NULL, p.out_name IS NULL, lower(p.name), p.id")
    names = {r["id"]: r["out_name"] for r in rows}
    out = []
    for r in rows:
        found, ambiguous, missing, streams = stats[r["id"]]
        out.append({"id": r["id"], "name": r["name"], "out_name": r["out_name"], "format": r["format"],
                    "format_words": "iTunes playlist" if r["format"] == "itunes" else
                    {"m3u": "M3U", "pls": "PLS", "wpl": "Windows Media Player", "xspf": "XSPF",
                     "asx": "ASX"}.get(r["format"], r["format"]),
                    "smart": bool(r["smart"]), "entries": r["n_entries"], "found": found, "ambiguous": ambiguous,
                    "missing": missing, "streams": streams, "error": r["error"],
                    "same_as": r["same_as"], "same_as_name": names.get(r["same_as"]),
                    "source": _before(r["label"], r["dpath"], r["src_name"]) if r["label"] else None})
    return {"items": out, "history": history(conn, 12)}


def playlist(conn, pid: int) -> dict | None:
    layout.ensure(conn)
    p = next((x for x in playlists(conn)["items"] if x["id"] == pid), None)
    if not p:
        return None
    redirect = layout.kept_content(conn)
    outcome = dict(conn.execute("SELECT content_id, action FROM outcome").fetchall())
    entries = []
    for pos, raw, hint, cid, how, status in conn.execute(
            "SELECT pos, raw, hint, content_id, how, status FROM playlist_entry WHERE playlist_id=? ORDER BY pos",
            (pid,)):
        e = {"pos": pos, "raw": raw, "shown": output.readable(raw), "hint": hint, "status": status,
             "how": HOW_WORDS.get(how), "target": None, "redirected": False, "note": None}
        if cid is not None:
            kept = redirect.get(cid, cid)
            e["redirected"] = kept != cid
            if outcome.get(kept) == "quarantine":
                # Found, but not in the rebuilt playlist: it stays there as a comment.
                e["status"] = "left_out"
                e["hint"] = hint or output.known_as(conn, kept)
                e["note"] = ("This song is damaged and has no healthy copy: it goes to _Quarantine, and the "
                             "rebuilt playlist lists it as a comment.")
            else:
                e["target"] = archive_path(conn, kept)
                if e["redirected"]:
                    e["note"] = "The file it named is left out; this better copy of the same song is kept."
        entries.append(e)
    return {**p, "lines": entries, "left_out": sum(e["status"] == "left_out" for e in entries)}


def archive_path(conn, cid: int) -> str | None:
    """Where a kept file will be in the archive, as far as is known before the plan."""
    m = conn.execute("SELECT folder, name FROM music_place WHERE content_id=?", (cid,)).fetchone()
    if m:
        return f"Music/{m[0]}/{m[1]}"
    row = conn.execute(
        "SELECT v.label, d.path, f.name, f.category FROM file f JOIN dir d ON d.id=f.dir_id JOIN volume v "
        "ON v.id=f.volume_id LEFT JOIN keeper k ON k.content_id=f.content_id AND k.main=1 "
        "WHERE f.content_id=? AND (f.flags & ?)=0 AND (k.file_id=f.id OR k.file_id IS NULL) ORDER BY f.id LIMIT 1",
        (cid, NC)).fetchone()
    if not row:
        return None
    if row[3] in ("photo", "camera_video"):
        return "Photos/ (with the photos from its folder)"
    return "Files/" + "/".join(x for x in (row[0], row[1], row[2]) if x)


def history(conn, limit: int = 50) -> dict:
    """Ratings and play counts from old iTunes libraries, as saved in library-history.csv:
    a song in two libraries counts once, with its highest numbers."""
    rows = output.history_rows(conn)
    return {"top": [{"key": r["key"], "name": r["title"], "artist": r["artist"], "plays": r["plays"],
                     "stars": r["stars"], "target": r["archived"], "found": r["content_id"] is not None,
                     "last_played": r["last"]} for r in rows[:limit]],
            "songs": len(rows)}


# ── old player files ───────────────────────────────────────────────────────────
def player_files(conn) -> dict:
    layout.ensure(conn)
    groups: dict[str, dict] = {}
    for note, label, dpath, name, size in conn.execute(
            "SELECT x.note, v.label, d.path, f.name, f.size FROM music_extra x JOIN file f ON f.id=x.file_id "
            "JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id WHERE x.role LIKE 'player%' "
            "ORDER BY x.note, v.label, d.path, f.name"):
        g = groups.setdefault(note, {"what": note, "count": 0, "bytes": 0, "examples": []})
        g["count"] += 1
        g["bytes"] += size or 0
        if len(g["examples"]) < 5:
            g["examples"].append(_before(label, dpath, name))
    return {"kept": bool(settings.get(conn, "music_keep_player_files", False)),
            "groups": sorted(groups.values(), key=lambda g: -g["bytes"])}


# ── folder templates ───────────────────────────────────────────────────────────
EXAMPLES = [
    ("album", {"albumartist": "Radiohead", "artist": "Radiohead", "album": "OK Computer", "year": "1997", "disc": None,
               "track": 1, "title": "Airbag", "genre": "Rock"}, "flac"),
    ("album", {"albumartist": "Pink Floyd", "artist": "Pink Floyd", "album": "The Wall", "year": "1979", "disc": 2,
               "track": 5, "title": "Comfortably Numb", "genre": "Rock"}, "mp3"),
    ("album", {"albumartist": "Moby", "artist": "Moby feat. Gwen Stefani", "album": "18", "year": "2002",
               "disc": None, "track": 3, "title": "South Side", "genre": ""}, "m4a"),
    ("compilation", {"albumartist": "", "artist": "Blur", "album": "Now That's What I Call Music! 33", "year": "1996",
                     "disc": None, "track": 4, "title": "Country House", "genre": "Pop"}, "mp3"),
]


def template_preview(templates: dict) -> dict:
    """Example songs filed with these templates, or what's wrong with them."""
    out, errors = [], {}
    clean = {}
    for kind, default in layout.DEFAULT_TEMPLATES.items():
        try:
            clean[kind] = layout.check_template(templates.get(kind) or default, kind)
        except ValueError as e:
            errors[kind] = str(e)
    for kind, values, ext in EXAMPLES:
        if kind in clean:
            parts = layout.render(clean[kind], values)
            out.append({"kind": kind, "path": "Music/" + "/".join(parts) + "." + ext,
                        "song": f"{values['artist']} – {values['title']}"})
    return {"ok": not errors, "errors": errors, "examples": out}


# ── which version a kept song's name and tags come from (Review) ───────────────
class TagSourceError(ValueError):
    pass


def set_tag_source(conn, cid: int, donor: int | None) -> None:
    """None: worked out automatically. 0: the song's own tags only. A version: its tags fill the gaps."""
    gid = _group_of(conn, cid)
    if gid is None:
        raise TagSourceError("That song has no other versions any more: duplicates were looked for again. "
                             "Reload the page.")
    if donor and (donor == cid or _group_of(conn, donor) != gid):
        raise TagSourceError("Tags can only come from another version of the same song.")
    with db.tx(conn):
        if donor is None:
            conn.execute("DELETE FROM tag_source WHERE content_id=?", (cid,))
        else:
            conn.execute("INSERT INTO tag_source (content_id, donor_id, ts) VALUES (?, ?, datetime('now')) "
                         "ON CONFLICT(content_id) DO UPDATE SET donor_id=excluded.donor_id, ts=excluded.ts",
                         (cid, donor))
        conn.execute("INSERT INTO meta (key, value) VALUES ('tags_rev', '1') "
                     "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER) + 1")


def tag_facts(conn, cids: list[int]) -> dict[int, dict]:
    """For each kept song: where it will be filed, what was taken from another version, and your choice.

    Read from the layout as it was last worked out, never waiting for it to be worked out again
    (that takes seconds with a large library, and every choice in Review changes it): the worker
    does that in the background once your choices pause. ``current`` says whether your latest
    choices are in it yet; a song kept by a choice not in it yet has no place (``archive_path``
    None) until then."""
    if not cids:
        return {}
    current = layout.is_current(conn)
    q = ",".join("?" * len(cids))
    places = {r["content_id"]: r for r in db.fetch_all(
        conn, f"SELECT content_id, folder, name, tags_donor, borrowed, status FROM music_place "
              f"WHERE content_id IN ({q})", tuple(cids))}
    picks = dict(conn.execute(f"SELECT content_id, donor_id FROM tag_source WHERE content_id IN ({q})",
                              tuple(cids)).fetchall())
    donors = donor_facts(conn, {p["tags_donor"] for p in places.values() if p["tags_donor"]})
    out = {}
    for cid, p in places.items():
        taken = borrowed_words(p["borrowed"])
        out[cid] = {"archive_path": f"Music/{p['folder']}/{p['name']}", "unsorted": p["status"] == "unsorted",
                    "donor": p["tags_donor"], "from_version": _from_version(taken, donors.get(p["tags_donor"])),
                    "taken": taken.get("version", []), "pick": picks.get(cid), "current": current}
    if not current:
        for cid in cids:
            out.setdefault(cid, {"archive_path": None, "unsorted": False, "donor": None, "from_version": None,
                                 "taken": [], "pick": picks.get(cid), "current": False})
    return out
