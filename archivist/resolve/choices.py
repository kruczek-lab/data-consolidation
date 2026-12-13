"""Your decisions: making them, applying one to all similar groups, and undoing them.

A choice is stored against a group's stable key (not its id, which changes every time
duplicates are looked for again), so it survives re-runs. Undoing a choice hands the group
back to the rules, or to your previous choice for it. Choices can be undone until the
files are copied.
"""

from __future__ import annotations

import json
import random
import sqlite3

from archivist import db
from archivist.catalog import NOT_CONTENT
from archivist.jobs.queue import queue_job
from archivist.resolve import engine
from archivist.util import human_bytes, now_iso

NC = int(NOT_CONTENT)
REF_TYPES = {"folder": "dir", "atomic": "atomic", "near_photo": "content", "near_video": "content",
             "music": "content"}
SIMILAR_KINDS = ("near_photo", "near_video", "music")


class ChoiceError(ValueError):
    pass


def group_title(conn: sqlite3.Connection, g: dict) -> str:
    if g["kind"] == "folder":
        return (json.loads(g["details"] or "{}").get("name")) or "Folder"
    if g["kind"] == "atomic":
        row = conn.execute("SELECT a.name FROM dgroup_member m JOIN atomic_item a ON a.id=m.ref_id WHERE m.group_id=? "
                           "LIMIT 1", (g["id"],)).fetchone()
        return row[0] if row else "Library"
    if g["kind"] == "music":
        row = conn.execute("SELECT am.title, am.artist FROM dgroup_member m JOIN audio_meta am ON am.content_id=m.ref_id "
                           "WHERE m.group_id=? AND am.title IS NOT NULL AND am.title <> '' ORDER BY m.rank LIMIT 1",
                           (g["id"],)).fetchone()
        if row:
            return f"{row[1]} – {row[0]}" if row[1] else row[0]
    row = conn.execute("SELECT f.name FROM dgroup_member m JOIN file f ON f.content_id=m.ref_id WHERE m.group_id=? "
                       "AND (f.flags & ?)=0 ORDER BY m.rank, f.id LIMIT 1", (g["id"], NC)).fetchone()
    return row[0] if row else "Photo"


def decisions_for(conn: sqlite3.Connection, g: dict, action: str, keep: list[str] | None = None) -> dict[str, str]:
    """Turn a button press into decisions for every member of the group.

    * ``accept``: do what the suggestion says;
    * ``keep_all``: keep every copy or version;
    * ``keep``: keep exactly the members listed (``"content:12"``, ``"dir:4"``), leave out the rest.
    """
    members = db.fetch_all(conn, "SELECT ref_type, ref_id, decision, suggested FROM dgroup_member WHERE group_id=? "
                                 "ORDER BY rank", (g["id"],))
    refs = [f"{m['ref_type']}:{m['ref_id']}" for m in members]
    if action == "keep_all":
        return {r: "keep" for r in refs}
    if action == "accept":
        out = {f"{m['ref_type']}:{m['ref_id']}": ("drop" if m["suggested"] == "drop" else
                                                  "drop" if m["decision"] == "drop" else "keep") for m in members}
        if g["kind"] in ("folder", "atomic"):
            out = {f"{m['ref_type']}:{m['ref_id']}": ("keep" if m["decision"] == "keep" else "drop") for m in members}
        return out
    if action == "keep":
        wanted = set(keep or [])
        unknown = wanted - set(refs)
        if unknown or not wanted:
            raise ChoiceError("Choose at least one of this group's copies to keep.")
        return {r: ("keep" if r in wanted else "drop") for r in refs}
    raise ChoiceError(f"Unknown action {action!r}.")


def _describe(conn: sqlite3.Connection, g: dict, decisions: dict[str, str]) -> tuple[str, int]:
    members = db.fetch_all(conn, "SELECT m.ref_type, m.ref_id, m.rank, c.size FROM dgroup_member m "
                                 "LEFT JOIN content c ON m.ref_type='content' AND c.id=m.ref_id WHERE m.group_id=? "
                                 "ORDER BY m.rank", (g["id"],))
    kept = [m for m in members if decisions.get(f"{m['ref_type']}:{m['ref_id']}") == "keep"]
    dropped = [m for m in members if decisions.get(f"{m['ref_type']}:{m['ref_id']}") == "drop"]
    if not dropped:
        return ("Kept all " + str(len(members)) if len(members) > 2 else "Kept both"), 0
    if g["kind"] in ("folder", "atomic"):
        if kept and kept[0]["ref_type"] == "dir":
            row = conn.execute("SELECT v.label, d.path FROM dir d JOIN volume v ON v.id=d.volume_id WHERE d.id=?",
                               (kept[0]["ref_id"],)).fetchone()
        else:
            row = conn.execute("SELECT v.label, d.path FROM atomic_item a JOIN dir d ON d.id=a.root_dir_id "
                               "JOIN volume v ON v.id=a.volume_id WHERE a.id=?", (kept[0]["ref_id"],)).fetchone()
        return (f"Kept the copy on “{row[0]}”" if row else "Kept one copy"), 0
    saves = sum(m["size"] or 0 for m in dropped)
    return (f"Kept {', '.join(str(m['rank'] + 1) for m in kept)}, left out "
            f"{', '.join(str(m['rank'] + 1) for m in dropped)} (saves {human_bytes(saves)})"), saves


def choose(conn: sqlite3.Connection, gid: int, action: str, keep: list[str] | None = None, *,
           actor: str = "user", bulk_id: int | None = None, requeue: bool = True) -> dict:
    """Record a choice for a group and apply it right away. Returns the choice."""
    g = db.fetch_one(conn, "SELECT * FROM dgroup WHERE id=?", (gid,))
    if not g:
        raise ChoiceError("That group no longer exists: the duplicates were looked for again. Reload the page.")
    if g["kind"] not in REF_TYPES:
        raise ChoiceError("Bursts and edits are always kept; there's nothing to choose.")
    decisions = decisions_for(conn, g, action, keep)
    if not any(v == "keep" for v in decisions.values()):
        raise ChoiceError("At least one copy has to be kept.")
    summary, saves = _describe(conn, g, decisions)
    with db.tx(conn):
        cid = conn.execute(
            "INSERT INTO choice (ts, actor, bulk_id, scope, group_kind, group_key, title, decisions, summary, saves_bytes) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (now_iso(), actor, bulk_id, "group", g["kind"], g["key"], group_title(conn, g), json.dumps(decisions),
             summary, saves)).lastrowid
    engine.resolve_group(conn, gid)
    if requeue and g["kind"] in ("folder", "atomic"):
        queue_job(conn, "resolve")        # which identical copy is archived follows the folder
    return db.fetch_one(conn, "SELECT * FROM choice WHERE id=?", (cid,))


def choose_many(conn: sqlite3.Connection, gids: list[int], action: str, *, actor: str = "bulk",
                bulk_id: int | None = None) -> list[int]:
    """The same choice for many groups, recorded and applied in one go: all of them or, if
    anything fails, none. Groups it doesn't apply to (gone, or nothing to choose) are
    skipped. Returns the new choices' ids."""
    rows, done, kinds = [], [], set()
    ts = now_iso()
    for gid in dict.fromkeys(gids):
        g = db.fetch_one(conn, "SELECT * FROM dgroup WHERE id=?", (gid,))
        if not g or g["kind"] not in REF_TYPES:
            continue
        try:
            decisions = decisions_for(conn, g, action)
        except ChoiceError:
            continue
        if not any(v == "keep" for v in decisions.values()):
            continue
        summary, saves = _describe(conn, g, decisions)
        rows.append((ts, actor, bulk_id, "group", g["kind"], g["key"], group_title(conn, g), json.dumps(decisions),
                     summary, saves))
        done.append(gid)
        kinds.add(g["kind"])
    if not rows:
        return []
    with db.tx(conn):
        ids = [conn.execute("INSERT INTO choice (ts, actor, bulk_id, scope, group_kind, group_key, title, decisions, "
                            "summary, saves_bytes) VALUES (?,?,?,?,?,?,?,?,?,?)", r).lastrowid for r in rows]
        engine.resolve_groups(conn, done)
    if kinds & {"folder", "atomic"}:
        queue_job(conn, "resolve")
    return ids


def choose_copy(conn: sqlite3.Connection, content_id: int, file_ids: list[int], *, actor: str = "user") -> dict:
    """Identical files: archive from these copies (the first gives the name, folder and date)."""
    ids = [int(f) for f in file_ids]
    if not ids:
        raise ChoiceError("Choose a copy.")
    rows = {r[0]: r for r in conn.execute(
        f"SELECT f.id, f.name, v.label FROM file f JOIN volume v ON v.id=f.volume_id WHERE f.content_id=? "
        f"AND (f.flags & ?)=0 AND f.atomic_item_id IS NULL", (content_id, NC))}
    if any(i not in rows for i in ids):
        raise ChoiceError("That copy isn't one of this file's copies.")
    first = rows[ids[0]]
    summary = (f"Archive the copy on “{first[2]}”" if len(ids) == 1 else
               f"Archive {len(ids)} copies, the main one from “{first[2]}”")
    with db.tx(conn):
        cid = conn.execute(
            "INSERT INTO choice (ts, actor, scope, group_kind, group_key, title, decisions, summary, saves_bytes) "
            "VALUES (?,?,?,?,?,?,?,?,0)",
            (now_iso(), actor, "content", "exact", str(content_id), first[1], json.dumps({"keep": ids}),
             summary)).lastrowid
        conn.execute("DELETE FROM keeper WHERE content_id=?", (content_id,))
        conn.executemany("INSERT INTO keeper (content_id, file_id, main, rule, copies) VALUES (?,?,?,?,?)",
                         [(content_id, f, 1 if i == 0 else 0, "user", len(rows)) for i, f in enumerate(ids)])
        _bump(conn)
    return db.fetch_one(conn, "SELECT * FROM choice WHERE id=?", (cid,))


def _bump(conn) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES ('decisions_rev', '1') ON CONFLICT(key) "
                 "DO UPDATE SET value=CAST(value AS INTEGER) + 1")


def _current_group(conn, kind: str, key: str) -> int | None:
    row = conn.execute("SELECT id FROM dgroup WHERE kind=? AND key=?", (kind, key)).fetchone()
    return row[0] if row else None


def undo(conn: sqlite3.Connection, choice_id: int, *, requeue: bool = True) -> dict:
    c = db.fetch_one(conn, "SELECT * FROM choice WHERE id=?", (choice_id,))
    if not c:
        raise ChoiceError("No such decision.")
    if c["undone_at"]:
        return c
    with db.tx(conn):
        conn.execute("UPDATE choice SET undone_at=? WHERE id=?", (now_iso(), choice_id))
        _bump(conn)
    if c["scope"] == "content":
        queue_job(conn, "resolve")
    else:
        gid = _current_group(conn, c["group_kind"], c["group_key"])
        if gid:
            engine.resolve_group(conn, gid)
        if requeue and c["group_kind"] in ("folder", "atomic"):
            queue_job(conn, "resolve")
    return db.fetch_one(conn, "SELECT * FROM choice WHERE id=?", (choice_id,))


# ── apply to all similar ───────────────────────────────────────────────────────
def _pending(conn, gid: int) -> list[dict]:
    return db.fetch_all(conn, "SELECT ref_id, reason_code FROM dgroup_member WHERE group_id=? AND suggested='drop' "
                              "AND decision<>'drop'", (gid,))


def _folder_names(conn, cid: int) -> set[str]:
    return {r[0].lower() for r in conn.execute(
        "SELECT DISTINCT d.name FROM file f JOIN dir d ON d.id=f.dir_id WHERE f.content_id=? AND (f.flags & ?)=0",
        (cid, NC)) if r[0]}


def similar(conn: sqlite3.Connection, gid: int, action: str) -> dict:
    """Groups like this one, for "apply to all similar": the same kind of suggestion, and
    (narrower) with the lesser copy in a folder of the same name."""
    g = db.fetch_one(conn, "SELECT * FROM dgroup WHERE id=?", (gid,))
    if not g or g["kind"] not in SIMILAR_KINDS or action not in ("accept", "keep_all"):
        return {"patterns": []}
    mine = _pending(conn, gid)
    if not mine:
        return {"patterns": []}
    kind = mine[0]["reason_code"]
    folders = set()
    for m in mine:
        folders |= _folder_names(conn, m["ref_id"])
    cands = db.fetch_all(conn, "SELECT id, could_save FROM dgroup WHERE kind=? AND status='review' AND id<>? "
                               "AND review_reason='savings'", (g["kind"], gid))
    broad, narrow = [], []
    for c in cands:
        pend = _pending(conn, c["id"])
        if pend and all(p["reason_code"] == kind for p in pend):
            broad.append(c)
            if folders and any(_folder_names(conn, p["ref_id"]) & folders for p in pend):
                narrow.append(c)
    what = engine.KIND_WORDS.get(kind, "a worse copy")
    verb = "leave out" if action == "accept" else "keep"
    patterns = []
    if narrow and len(narrow) < len(broad):
        folder = sorted(folders)[0]
        patterns.append({"key": "folder", "groups": len(narrow) + 1,
                         "saves": sum(c["could_save"] or 0 for c in narrow) + (g["could_save"] or 0) if action == "accept" else 0,
                         "text": f"{verb.capitalize()} {what} in a folder called “{folder}”: {len(narrow) + 1} groups like this"})
    if broad:
        patterns.append({"key": "kind", "groups": len(broad) + 1,
                         "saves": sum(c["could_save"] or 0 for c in broad) + (g["could_save"] or 0) if action == "accept" else 0,
                         "text": f"{verb.capitalize()} {what} wherever it's suggested: {len(broad) + 1} groups like this"})
    for p in patterns:
        ids = [c["id"] for c in (narrow if p["key"] == "folder" else broad)]
        p["sample"] = [group_title(conn, db.fetch_one(conn, "SELECT * FROM dgroup WHERE id=?", (i,)))
                       for i in random.Random(gid).sample(ids, min(5, len(ids)))]
        p["_ids"] = ids
    return {"kind": kind, "action": action, "patterns": patterns}


def apply_similar(conn: sqlite3.Connection, gid: int, action: str, pattern: str) -> dict:
    found = similar(conn, gid, action)
    p = next((p for p in found["patterns"] if p["key"] == pattern), None)
    if not p:
        raise ChoiceError("Nothing else matches any more.")
    g = db.fetch_one(conn, "SELECT * FROM dgroup WHERE id=?", (gid,))
    with db.tx(conn):
        bid = conn.execute("INSERT INTO bulk (ts, description, pattern, n_groups, saves_bytes) VALUES (?,?,?,?,?)",
                           (now_iso(), p["text"].split(":")[0], json.dumps({"kind": found["kind"], "action": action,
                                                                            "pattern": pattern, "from": g["key"]}),
                            p["groups"], p["saves"])).lastrowid
    choose_many(conn, [gid] + p["_ids"], action, bulk_id=bid)
    return db.fetch_one(conn, "SELECT * FROM bulk WHERE id=?", (bid,))


def undo_bulk(conn: sqlite3.Connection, bulk_id: int) -> dict:
    b = db.fetch_one(conn, "SELECT * FROM bulk WHERE id=?", (bulk_id,))
    if not b:
        raise ChoiceError("No such decision.")
    rows = db.fetch_all(conn, "SELECT scope, group_kind, group_key FROM choice WHERE bulk_id=? AND undone_at IS NULL",
                        (bulk_id,))
    ts = now_iso()
    with db.tx(conn):
        conn.execute("UPDATE choice SET undone_at=? WHERE bulk_id=? AND undone_at IS NULL", (ts, bulk_id))
        _bump(conn)
        gids = [r[0] for r in conn.execute(
            "SELECT DISTINCT g.id FROM choice c JOIN dgroup g ON g.kind=c.group_kind AND g.key=c.group_key "
            "WHERE c.bulk_id=? AND c.scope='group' AND c.undone_at=?", (bulk_id, ts))]
        engine.resolve_groups(conn, gids)
        conn.execute("UPDATE bulk SET undone_at=? WHERE id=?", (ts, bulk_id))
    if any(r["scope"] == "content" or r["group_kind"] in ("folder", "atomic") for r in rows):
        queue_job(conn, "resolve")
    return db.fetch_one(conn, "SELECT * FROM bulk WHERE id=?", (bulk_id,))
