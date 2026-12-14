"""What the Review screens show: the summary banner, the queue of suggestions, one group
with its decision and explanation, your history, spot-checks, and the decision for one
file. Changing anything goes through :mod:`archivist.resolve.choices`."""

from __future__ import annotations

import hashlib
import json
import random
from collections import Counter, defaultdict

from archivist import db
from archivist.analysis.structure import KIND_LABELS
from archivist.catalog import NOT_CONTENT
from archivist.music import layout as music_layout
from archivist.resolve import choices, engine, rules as R, spotcheck
from archivist.util import human_bytes, now_iso
from archivist.web import duplicates as dup, music as music_views
from archivist.web.health import _cached

NC = int(NOT_CONTENT)
KIND_TEXT = {"folder": "Folder in several places", "atomic": "Library in several places",
             "near_photo": "Versions of the same photo", "near_video": "Versions of the same video",
             "burst": "Burst", "edit": "Edited photo", "music": "Versions of the same song"}
REVIEW_TEXT = {"savings": "Leaving out a copy would save space, but the rules aren't certain.",
               "conflict": "The rules disagree about which version is best.",
               "changed": "This changed since you decided: a copy was found or is gone. Please look again."}
DECISION_WORDS = {"keep": "Kept", "drop": "Left out", "quarantine": "Kept in quarantine", "keep_flagged": "Kept, flagged"}


def _meta(conn, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def status(conn) -> dict:
    job = db.fetch_one(conn, "SELECT id, kind, state, progress FROM job WHERE kind IN ('analyze','resolve') AND state IN "
                             "('queued','running') ORDER BY id DESC LIMIT 1")
    analyzed, resolved = _meta(conn, "analyzed_rev"), _meta(conn, "resolved_rev")
    return {"running": bool(job), "job_kind": job["kind"] if job else None,
            "phase": json.loads(job["progress"] or "{}").get("phase") if job else None,
            "ever": resolved is not None, "up_to_date": analyzed is not None and analyzed == resolved,
            "resolved_at": _meta(conn, "resolved_at")}


def summary(conn) -> dict:
    def compute():
        by = {r[0]: r[1:] for r in conn.execute(
            "SELECT status, count(*), coalesce(sum(could_save), 0), coalesce(sum(saves_bytes), 0) FROM dgroup "
            "WHERE status IS NOT NULL GROUP BY status")}
        auto, review, user = by.get("auto", (0, 0, 0)), by.get("review", (0, 0, 0)), by.get("user", (0, 0, 0))
        exact = conn.execute("SELECT count(*), coalesce(sum(CASE WHEN rule='user' THEN 1 ELSE 0 END), 0), "
                             "coalesce(sum((k.copies - 1) * c.size), 0) FROM keeper k JOIN content c ON c.id=k.content_id "
                             "WHERE k.main=1").fetchone()
        extras = conn.execute("SELECT coalesce(sum(c.size), 0) FROM keeper k JOIN content c ON c.id=k.content_id "
                              "WHERE k.main=0").fetchone()[0]
        outs = dict(conn.execute("SELECT action, count(*) FROM outcome GROUP BY action").fetchall())
        dropped_bytes = conn.execute("SELECT coalesce(sum(c.size), 0) FROM outcome o JOIN content c ON c.id=o.content_id "
                                     "WHERE o.action='drop'").fetchone()[0]
        library_bytes = conn.execute("SELECT coalesce(sum(saves_bytes), 0) FROM dgroup WHERE kind='atomic'").fetchone()[0]
        saved = exact[2] - extras + dropped_bytes + library_bytes
        queue = [r[0] or 0 for r in conn.execute("SELECT could_save FROM dgroup WHERE status='review' "
                                                 "ORDER BY priority DESC, id")]
        total = sum(queue)
        top = None
        if total and len(queue) >= 10:
            run = 0
            for i, v in enumerate(sorted(queue, reverse=True)):
                run += v
                if run >= 0.8 * total:
                    if i + 1 <= len(queue) // 2:
                        top = {"groups": i + 1, "share": 80}
                    break
        decided_auto = auto[0] + exact[0] - exact[1]
        text = f"{decided_auto:,} decided automatically" + (f" · {user[0] + exact[1]:,} by you" if user[0] + exact[1] else "")
        if review[0]:
            text += (f" · {review[0]:,} suggestion{'s' if review[0] != 1 else ''} for you"
                     + (f" (would save {human_bytes(review[1])})" if review[1] else "")
                     + ". Nothing has to wait for you: whatever you don't look at is kept.")
        else:
            text += ". Nothing is waiting on you."
        return {
            "auto": decided_auto, "suggestions": review[0], "could_save": review[1], "user": user[0] + exact[1],
            "saved_bytes": saved, "quarantine": outs.get("quarantine", 0), "flagged": outs.get("keep_flagged", 0),
            "left_out": outs.get("drop", 0), "exact": exact[0], "top": top,
            "text": text,
            "spotcheck": {"answered": conn.execute("SELECT count(*) FROM spot_check").fetchone()[0]},
        }
    return {**_cached(conn, ("review",), compute), "status": status(conn)}


# ── one group ──────────────────────────────────────────────────────────────────
def _archived_place(conn, cid: int) -> dict | None:
    row = db.fetch_one(conn, "SELECT f.id AS file_id, f.name, d.path AS dir_path, v.label, v.id AS volume_id, f.dir_id "
                             "FROM keeper k JOIN file f ON f.id=k.file_id JOIN dir d ON d.id=f.dir_id "
                             "JOIN volume v ON v.id=f.volume_id WHERE k.content_id=? AND k.main=1", (cid,))
    if not row:
        row = dup._first_place(conn, cid)
    if not row:
        return None
    row["path"] = f"{row['dir_path']}/{row['name']}" if row.get("dir_path") else row.get("name")
    return row


def _member_fields(m: dict) -> dict:
    return {"ref": f"{m['ref_type']}:{m['ref_id']}", "number": (m["rank"] or 0) + 1 if m["rank"] is not None else None,
            "decision": m["decision"], "decision_text": DECISION_WORDS.get(m["decision"] or "", m["decision"]),
            "suggested": m["suggested"], "reason": m["reason"], "reason_code": m["reason_code"],
            "merge_into": m["merge_into"]}


def group_card(conn, gid: int) -> dict | None:
    g = db.fetch_one(conn, "SELECT * FROM dgroup WHERE id=?", (gid,))
    if not g:
        return None
    members = []
    for m in db.fetch_all(conn, "SELECT * FROM dgroup_member WHERE group_id=? ORDER BY coalesce(rank, 99), rowid", (gid,)):
        base = _member_fields(m)
        if m["ref_type"] == "content":
            card = dup._content_card(conn, m["ref_id"], m["role"])
            card["archived"] = _archived_place(conn, m["ref_id"])
        elif m["ref_type"] == "dir":
            card = {**dup._dir_place(conn, m["ref_id"]), "role": m["role"], **json.loads(m["details"] or "{}")}
        else:
            a = db.fetch_one(conn, "SELECT a.*, d.path, v.label, v.id AS volume_id FROM atomic_item a "
                                   "JOIN dir d ON d.id=a.root_dir_id JOIN volume v ON v.id=a.volume_id WHERE a.id=?",
                             (m["ref_id"],)) or {}
            card = {"name": a.get("name"), "kind_text": KIND_LABELS.get(a.get("kind"), a.get("kind")),
                    "label": a.get("label"), "volume_id": a.get("volume_id"), "path": a.get("path"),
                    "dir_id": a.get("root_dir_id"), "files": a.get("n_files"), "bytes": a.get("n_bytes")}
        members.append({**card, **base})
    if g["kind"] == "music":
        tags = _member_tags(conn, [m["ref"] for m in members])
        for m in members:
            m["tags"] = tags.get(m["ref"])
    choice = db.fetch_one(conn, "SELECT id, ts, actor, summary, bulk_id FROM choice WHERE group_kind=? AND group_key=? "
                                "AND undone_at IS NULL ORDER BY id DESC LIMIT 1", (g["kind"], g["key"]))
    details = json.loads(g["details"] or "{}")
    pending = any(m["suggested"] == "drop" and m["decision"] != "drop" for m in members)
    return {
        "id": g["id"], "kind": g["kind"], "kind_text": KIND_TEXT.get(g["kind"], g["kind"]),
        "title": choices.group_title(conn, g), "label": g["label"],
        "label_text": dup.LABEL_WORDS.get(g["label"], g["label"]) if g["kind"] == "folder" else None,
        "found": g["explanation"], "status": g["status"], "review_reason": g["review_reason"],
        "review_text": REVIEW_TEXT.get(g["review_reason"] or ""), "confidence": g["decision_confidence"],
        "decided_by": g["decided_by"], "decided_by_text": _rule_text(g["decided_by"]),
        "decision": g["decision"], "suggestion": g["suggestion"], "saves": g["saves_bytes"] or 0,
        "could_save": g["could_save"] or 0, "trace": json.loads(g["rule_trace"] or "[]"),
        "relations": details.get("relations", []), "members": members,
        "can": {"accept": pending, "keep_all": g["kind"] in choices.REF_TYPES,
                "keep": g["kind"] in choices.REF_TYPES},
        "choice": choice,
    }


def _member_tags(conn, refs: list[str]) -> dict[str, dict | None]:
    facts = music_views.tag_facts(conn, [int(r.split(":")[1]) for r in refs if r.startswith("content:")])
    return {r: facts.get(int(r.split(":")[1])) if r.startswith("content:") else None for r in refs}


def group_tags(conn, gid: int) -> dict | None:
    """A song group's kept songs: where each goes in the archive and where its tags come from,
    for a card waiting for the layout to catch up with your latest choices."""
    if not conn.execute("SELECT 1 FROM dgroup WHERE id=? AND kind='music'", (gid,)).fetchone():
        return None
    refs = [f"{t}:{i}" for t, i in conn.execute("SELECT ref_type, ref_id FROM dgroup_member WHERE group_id=?", (gid,))]
    return {"current": music_layout.is_current(conn), "tags": _member_tags(conn, refs)}


def _rule_text(key: str | None) -> str | None:
    if not key:
        return None
    if key == "user":
        return "Your choice"
    if key in R.RULES:
        return R.RULES[key]["label"]
    if key in R.DROP_KINDS:
        return R.DROP_KINDS[key]["label"] + " left out"
    return {"keep_all": "Not certain: everything kept", "never_drop": "Bursts and edits are always kept",
            "player_art": "Old players' album art isn't compared"}.get(key, key)


# ── the queue, its filters, and accepting everything shown ───────────────────────
FACETS = ("kind", "what", "why", "drive")
FACET_KINDS = {"music": "Songs", "near_photo": "Photos", "near_video": "Videos", "folder": "Folders",
               "atomic": "Libraries"}
WHAT_TEXT = {**{k: v["label"] for k, v in R.DROP_KINDS.items()}, "reencode": "Re-encoded videos",
             "remaster": "Other masterings", "mixed": "More than one kind"}
WHY_TEXT = {"no_match": "Nothing else says it's a copy", "not_close": "Not a close enough match",
            "neither_better": "Neither is clearly better", "tags_differ": "Same sound, different tags",
            "lossless": "Lossless files", "your_rule": "You asked to be asked", "always_ask": "Always asked about",
            "conflict": "The rules disagree", "changed": "Changed since you decided", "other": "Other"}
# Less certain than the rest: worth a look at the samples before accepting them all.
UNSURE = ("no_match", "not_close", "neither_better")


def _queue_rows(conn) -> list[dict]:
    """Every suggestion with what it can be filtered by, best first. Cached until the next
    decision."""
    def compute():
        rows = db.fetch_all(conn, "SELECT id, kind, review_reason, doubt, could_save FROM dgroup WHERE status='review' "
                                  "ORDER BY priority DESC, id")
        whats: dict[int, set] = defaultdict(set)
        for gid, code in conn.execute(
                "SELECT m.group_id, m.reason_code FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
                "WHERE g.status='review' AND m.suggested='drop' AND m.decision<>'drop'"):
            whats[gid].add(code or "")
        # The drives with the copies that would be left out; for a group with nothing to leave
        # out, the drives with any of its copies.
        left: dict[int, set] = defaultdict(set)
        anywhere: dict[int, set] = defaultdict(set)
        for gid, vol, pending in conn.execute(
                "SELECT DISTINCT m.group_id, f.volume_id, (m.suggested='drop' AND m.decision<>'drop') "
                "FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id JOIN file f ON f.content_id=m.ref_id "
                "WHERE g.status='review' AND m.ref_type='content' AND (f.flags & ?)=0", (NC,)):
            (left if pending else anywhere)[gid].add(str(vol))
        for gid, vol in conn.execute(
                "SELECT m.group_id, d.volume_id FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
                "JOIN dir d ON d.id=m.ref_id WHERE g.status='review' AND m.ref_type='dir' UNION "
                "SELECT m.group_id, a.volume_id FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
                "JOIN atomic_item a ON a.id=m.ref_id WHERE g.status='review' AND m.ref_type='atomic'"):
            anywhere[gid].add(str(vol))
        out = []
        for r in rows:
            w = whats.get(r["id"], set())
            reason = r["review_reason"]
            out.append({"id": r["id"], "kind": r["kind"], "reason": reason, "could_save": r["could_save"] or 0,
                        "why": reason if reason in ("conflict", "changed") else (r["doubt"] or "other"),
                        "what": (next(iter(w)) or "mixed") if len(w) == 1 else ("mixed" if w else None),
                        "drives": frozenset(left.get(r["id"]) or anywhere.get(r["id"]) or ())})
        return out
    return _cached(conn, ("review_rows",), compute)


def clean_filters(raw: dict | None) -> dict:
    out = {}
    for k in FACETS:
        v = (raw or {}).get(k)
        if v not in (None, ""):
            out[k] = str(v)
    return out


def _matches(r: dict, f: dict, skip: str | None = None) -> bool:
    for k, v in f.items():
        if k == skip:
            continue
        if not (v in r["drives"] if k == "drive" else r[k] == v):
            return False
    return True


def _facet_text(conn, name: str, value: str, labels: dict) -> str:
    if name == "kind":
        return FACET_KINDS.get(value, KIND_TEXT.get(value, value))
    if name == "what":
        return WHAT_TEXT.get(value, value or "Other")
    if name == "why":
        return WHY_TEXT.get(value, value)
    return labels.get(value) or f"Drive {value}"


def _facets(conn, rows: list[dict], f: dict) -> dict:
    """For each filter, its choices and how many suggestions each would show, given the
    other filters you've chosen. A chosen one is listed even when nothing is left in it,
    so it can be cleared."""
    labels = {str(i): lab for i, lab in conn.execute("SELECT id, label FROM volume")}
    order = list(FACET_KINDS)
    out = {}
    for name in FACETS:
        counts: Counter = Counter()
        for r in rows:
            if _matches(r, f, skip=name):
                for v in (r["drives"] if name == "drive" else (r[name],)):
                    if v is not None:
                        counts[v] += 1
        if f.get(name) and f[name] not in counts:
            counts[f[name]] = 0
        items = [{"value": v, "text": _facet_text(conn, name, v, labels), "count": n} for v, n in counts.items()]
        if name == "kind":
            items.sort(key=lambda x: order.index(x["value"]) if x["value"] in order else 99)
        else:
            items.sort(key=lambda x: (-x["count"], x["text"].casefold()))
        out[name] = items
    return out


def facets(conn, filters: dict | None = None) -> dict:
    rows = _queue_rows(conn)
    f = clean_filters(filters)
    shown = [r for r in rows if _matches(r, f)]
    return {"total": len(shown), "all": len(rows), "could_save": sum(r["could_save"] for r in shown), "filters": f,
            "facets": _facets(conn, rows, f)}


def queue(conn, offset: int = 0, limit: int = 20, filters: dict | None = None) -> dict:
    rows = _queue_rows(conn)
    f = clean_filters(filters)
    shown = [r for r in rows if _matches(r, f)]
    return {"total": len(shown), "all": len(rows), "could_save": sum(r["could_save"] for r in shown),
            "offset": offset, "filters": f, "facets": _facets(conn, rows, f),
            "items": [c for c in (group_card(conn, r["id"]) for r in shown[offset:offset + limit]) if c]}


def _token(ids: list[int]) -> str:
    return hashlib.sha1(",".join(map(str, sorted(ids))).encode()).hexdigest()[:16]


def _bulk_text(conn, f: dict, n: int) -> str:
    labels = {str(i): lab for i, lab in conn.execute("SELECT id, label FROM volume")}
    bits = [_facet_text(conn, k, f[k], labels) for k in FACETS if k in f]
    if "drive" in f:
        bits[-1] = f"on “{bits[-1]}”"
    return f"Accepted all {n:,} shown" + (f": {' · '.join(bits)}" if bits else "")


def bulk_preview(conn, filters: dict | None = None) -> dict:
    """What "accept all shown" would do: the suggestions it takes (those with a copy to
    leave out that the rules were only unsure about), what it skips, and a few samples."""
    f = clean_filters(filters)
    shown = [r for r in _queue_rows(conn) if _matches(r, f)]
    take = [r for r in shown if r["reason"] == "savings" and r["what"] is not None]
    taken = {r["id"] for r in take}
    skipped = Counter("other" if r["reason"] == "savings" else r["reason"] for r in shown if r["id"] not in taken)
    pick = random.Random(len(take)).sample(take, min(8, len(take)))
    samples = []
    for r in sorted(pick, key=lambda r: -r["could_save"]):
        g = db.fetch_one(conn, "SELECT * FROM dgroup WHERE id=?", (r["id"],))
        if g:
            samples.append({"id": r["id"], "title": choices.group_title(conn, g),
                            "kind_text": FACET_KINDS.get(r["kind"], r["kind"]),
                            "what_text": WHAT_TEXT.get(r["what"] or "", ""), "could_save": r["could_save"],
                            "why_text": WHY_TEXT.get(r["why"], "")})
    by_what = Counter(r["what"] for r in take)
    by_why = Counter(r["why"] for r in take)
    return {"groups": len(take), "saves": sum(r["could_save"] for r in take), "filters": f,
            "token": _token([r["id"] for r in take]), "text": _bulk_text(conn, f, len(take)),
            "by_what": [{"value": k, "text": WHAT_TEXT.get(k, k), "count": n} for k, n in by_what.most_common()],
            "by_why": [{"value": k, "text": WHY_TEXT.get(k, k), "count": n, "unsure": k in UNSURE}
                       for k, n in by_why.most_common()],
            "skipped": {"conflict": skipped.get("conflict", 0), "changed": skipped.get("changed", 0),
                        "other": skipped.get("other", 0)},
            "samples": samples, "_ids": [r["id"] for r in take]}


def bulk_accept(conn, filters: dict | None, token: str) -> dict:
    """Accept every suggestion the preview listed, as one decision you can undo in one go.
    Refused when the suggestions changed since the preview (``token`` no longer matches)."""
    p = bulk_preview(conn, filters)
    if not p["groups"]:
        raise choices.ChoiceError("There's nothing here to accept any more.")
    if token != p["token"]:
        raise choices.ChoiceError("The suggestions changed since you looked. Have a look at the new list and "
                                  "try again.")
    with db.tx(conn):
        bid = conn.execute("INSERT INTO bulk (ts, description, pattern, n_groups, saves_bytes) VALUES (?,?,?,?,?)",
                           (now_iso(), p["text"], json.dumps({"action": "accept", "filters": p["filters"]}),
                            p["groups"], p["saves"])).lastrowid
        done = choices.choose_many(conn, p["_ids"], "accept", bulk_id=bid)
        conn.execute("UPDATE bulk SET n_groups=? WHERE id=?", (len(done), bid))
    return db.fetch_one(conn, "SELECT * FROM bulk WHERE id=?", (bid,))


def exact_card(conn, cid: int) -> dict | None:
    card = dup._content_card(conn, cid, None)
    if not card:
        return None
    out = db.fetch_one(conn, "SELECT action, reason, rule FROM outcome WHERE content_id=?", (cid,))
    places = db.fetch_all(conn, "SELECT f.id AS file_id, f.name, d.path AS dir_path, v.label, v.id AS volume_id, f.dir_id "
                                "FROM file f JOIN dir d ON d.id=f.dir_id JOIN volume v ON v.id=f.volume_id "
                                "WHERE f.content_id=? AND (f.flags & ?)=0 AND f.atomic_item_id IS NULL "
                                "ORDER BY v.label, d.path LIMIT 50", (cid, NC))
    keep = {r[0]: r[1] for r in conn.execute("SELECT file_id, main FROM keeper WHERE content_id=?", (cid,))}
    for p in places:
        p["path"] = f"{p['dir_path']}/{p['name']}" if p["dir_path"] else p["name"]
        p["archived"] = p["file_id"] in keep
        p["main"] = bool(keep.get(p["file_id"]))
    choice = db.fetch_one(conn, "SELECT id, ts, summary FROM choice WHERE scope='content' AND group_key=? "
                                "AND undone_at IS NULL ORDER BY id DESC LIMIT 1", (str(cid),))
    return {"content": card, "outcome": out, "copies": places, "explanation": engine.explain_content(conn, cid),
            "choice": choice}


# ── history ────────────────────────────────────────────────────────────────────
def history(conn, offset: int = 0, limit: int = 50) -> dict:
    total = conn.execute("SELECT count(*) FROM choice").fetchone()[0]
    rows = db.fetch_all(conn, "SELECT c.*, b.description AS bulk_text, b.n_groups AS bulk_groups, "
                              "b.undone_at AS bulk_undone FROM choice c "
                              "LEFT JOIN bulk b ON b.id=c.bulk_id ORDER BY c.id DESC LIMIT ? OFFSET ?", (limit, offset))
    for r in rows:
        r.pop("decisions", None)
        if r["scope"] == "group":
            g = conn.execute("SELECT id FROM dgroup WHERE kind=? AND key=?", (r["group_kind"], r["group_key"])).fetchone()
            r["group_id"] = g[0] if g else None
        else:
            r["content_id"] = int(r["group_key"])
        r["kind_text"] = KIND_TEXT.get(r["group_kind"], "Identical files")
    return {"total": total, "offset": offset, "items": rows,
            "plan_locked": False}   # Phase 6: decisions can't be undone once their files are copied


# ── one file ───────────────────────────────────────────────────────────────────
def file_decision(conn, file_id: int, content_id: int | None) -> dict | None:
    """What happens to this file, in one sentence, with a link to the decision."""
    f = db.fetch_one(conn, "SELECT f.id, f.flags, f.atomic_item_id, f.hash_state, f.read_error FROM file f WHERE f.id=?",
                     (file_id,))
    if not f:
        return None
    if f["flags"] & NC:
        return {"kind": "skipped", "text": "Not archived: junk, system or trash files are listed in the report only."}
    if not content_id:
        if f["hash_state"] == "error":
            return {"kind": "unreadable", "text": "Couldn't be read, so it can't be archived. It's in the report."}
        return {"kind": "pending", "text": "Decided after the drive's deep scan."}
    if f["atomic_item_id"]:
        g = db.fetch_one(conn, "SELECT g.id, m.decision FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
                               "WHERE g.kind='atomic' AND m.ref_id=?", (f["atomic_item_id"],))
        a = db.fetch_one(conn, "SELECT name FROM atomic_item WHERE id=?", (f["atomic_item_id"],))
        if g and g["decision"] == "drop":
            return {"kind": "library", "group_id": g["id"],
                    "text": f"Archived as part of the identical copy of “{a['name']}” kept elsewhere."}
        return {"kind": "library", "group_id": g["id"] if g else None,
                "text": f"Archived as part of “{a['name'] if a else 'its library'}”, which is kept whole."}
    out = db.fetch_one(conn, "SELECT * FROM outcome WHERE content_id=?", (content_id,))
    if out and out["action"] == "drop":
        better = _archived_place(conn, out["better_id"]) if out["better_id"] else None
        return {"kind": "drop", "group_id": out["group_id"], "text": out["reason"] + ".",
                "better": better}
    keep = db.fetch_all(conn, "SELECT file_id, main, rule FROM keeper WHERE content_id=?", (content_id,))
    tail = ""
    if out and out["action"] == "quarantine":
        tail = " " + out["reason"]
    elif out and out["action"] == "keep_flagged":
        tail = " " + out["reason"]
    if not keep:
        return {"kind": out["action"] if out else "keep", "text": ("Archived from here." + tail).strip()}
    mine = next((k for k in keep if k["file_id"] == file_id), None)
    exp = engine.explain_content(conn, content_id)
    main = next((k for k in keep if k["main"]), keep[0])
    place = _archived_place(conn, content_id)
    if mine:
        text = ("This is the copy that's archived" + (" (your choice)." if mine["rule"] == "user" else ".")
                if mine["main"] else "An extra copy is archived from here too, as you chose.")
    else:
        why = next((o["why"] for o in (exp or {}).get("others", []) if o["file_id"] == file_id), None)
        text = (f"Not copied again: the identical copy at “{place['path']}” on “{place['label']}” is archived instead."
                + (f" This one wasn't chosen because {why}." if why and why != "all else being equal" else ""))
    return {"kind": out["action"] if out else "keep", "text": text + tail, "archived": place, "main_file_id": main["file_id"],
            "this_is_archived": bool(mine), "explanation": exp, "content_id": content_id}


def spot(conn, rule: str | None = None) -> dict:
    nxt = spotcheck.next_check(conn, rule)
    out = {"stats": spotcheck.stats(conn), "item": None}
    if nxt:
        item = {**nxt}
        if nxt["target"] == "group":
            item["group"] = group_card(conn, nxt["id"])
        else:
            item["exact"] = exact_card(conn, nxt["id"])
        out["item"] = item
    return out
