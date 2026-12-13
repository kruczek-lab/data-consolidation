"""Phase 4: deciding what to keep, and changing it.

* the safety rules of the decision engine, checked on random cases (Hypothesis);
* the rule chain, the path scores and the "same time" tolerance;
* ground truth on the simulated drives: what's kept, left out and quarantined, and why;
* your choices: they win, survive a new analysis, and can be undone, one at a time or in bulk;
* rule changes: validation, preview and saving.
"""

import json
import random
import warnings

import pytest
from hypothesis import HealthCheck, given, settings as hsettings, strategies as st

from archivist import db
from archivist.testdata import media
from archivist.jobs.queue import queue_job
from archivist.resolve import choices, engine, rules as R, spotcheck
from archivist.resolve.engine import Cand, Edge, Pic, decide_versions, run_chain
from tests.conftest import jobs_idle, run_until

warnings.filterwarnings("ignore", message=".*httpx.*")
from tests.test_duplicates import analysed  # noqa: E402,F401
from tests.test_web import H, app, logged_in  # noqa: E402,F401

HEALTHS = ("healthy", "unchecked", "suspect", "corrupt")
RANK = engine.HEALTH_RANK
KINDS = ("resave", "downscaled", "damaged_copy", "reencode", "burst", "edit", "similar")


# ── the engine's safety rules, on random cases ─────────────────────────────────
@st.composite
def version_case(draw):
    n = draw(st.integers(2, 5))
    pics = [Pic(id=i + 1, health=draw(st.sampled_from(HEALTHS)), w=draw(st.sampled_from([0, 320, 640, 1600])),
                h=draw(st.sampled_from([0, 240, 480, 1200])), exif=draw(st.booleans()),
                size=draw(st.integers(1, 10_000_000)), place=(draw(st.integers(1, 3)), draw(st.integers(-3, 3))))
            for i in range(n)]
    edges = []
    for a in range(1, n + 1):
        for b in range(a + 1, n + 1):
            if draw(st.booleans()):
                edges.append(Edge(a=a, b=b, kind=draw(st.sampled_from(KINDS)),
                                  better=draw(st.sampled_from([a, b, None])),
                                  confidence=draw(st.sampled_from(["high", "medium", "low"]))))
    rules = json.loads(json.dumps(R.DEFAULT_RULES))
    photo = rules["chains"]["photo"]
    draw(st.randoms()).shuffle(photo)
    for r in photo:
        r["on"] = draw(st.booleans())
    for k in rules["auto_drop"]:
        rules["auto_drop"][k] = draw(st.booleans())
    rules["review_min_bytes"] = draw(st.sampled_from([0, 5_000_000, 10 ** 12]))
    never = frozenset(draw(st.sets(st.integers(1, n), max_size=n)))
    choice = None
    if draw(st.booleans()):
        choice = {f"content:{i}": draw(st.sampled_from(["keep", "drop"]))
                  for i in draw(st.sets(st.integers(1, n), min_size=1, max_size=n))}
    return pics, edges, rules, never, choice, draw(st.booleans())


@hsettings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(version_case())
def test_versions_never_lose_anything(case):
    pics, edges, rules, never, choice, partial = case
    d = decide_versions("near_photo", pics, edges, rules, never_drop=never, choice=choice,
                        partial=partial and bool(choice))
    by = {p.id: p for p in pics}
    members = {m.ref[1]: m for m in d.members.values()}
    assert set(members) == set(by)
    kept = [i for i, m in members.items() if m.decision in engine.KEPT]
    dropped = [i for i, m in members.items() if m.decision == "drop"]
    # At least one version is kept, and nothing is left out while only worse-conditioned versions are kept.
    assert kept
    best_kept = max(RANK[by[i].health] for i in kept)
    assert all(RANK[by[i].health] <= best_kept for i in dropped)
    # Damaged versions that are kept go to quarantine; suspect ones are flagged.
    for i, m in members.items():
        if m.decision != "drop":
            assert m.decision == {"corrupt": "quarantine", "suspect": "keep_flagged"}.get(by[i].health, "keep")
    # The space saved is what's left out.
    assert d.saves == sum(by[i].size for i in dropped)
    if not choice:
        best = next(i for i, m in members.items() if m.rank == 0)
        for i in dropped:
            # The rules only leave out a version on a high-confidence finding of an allowed kind
            # that says it's a worse copy of the best one; never a burst shot or an edit.
            assert i not in never
            e = next(e for e in edges if {e.a, e.b} == {i, best} and e.kind in engine.SAME_PICTURE + ("reencode",))
            assert e.confidence == "high" and e.better == best and rules["auto_drop"].get(e.kind)
            assert RANK[by[best].health] >= RANK[by[i].health]
            # A copy left out by the rules isn't itself up for review; the group is only when another
            # copy still waits for you (a likely but not certain re-save) or after a change.
            waiting = any(m.suggested == "drop" and m.decision != "drop" for m in members.values())
            assert d.status != "review" or d.review_reason == "changed" or (d.review_reason == "savings" and waiting)
    else:
        # Your choice wins wherever the safety rules allow it.
        for ref, want in choice.items():
            m = d.members[engine._ref(ref)]
            if want == "keep":
                assert m.decision in engine.KEPT
    if d.status == "review":
        assert d.review_reason in ("savings", "conflict", "changed")


def test_burst_shot_is_never_left_out_by_the_rules():
    pics = [Pic(1, "healthy", 640, 480, True, 90_000), Pic(2, "healthy", 320, 240, False, 20_000)]
    edges = [Edge(1, 2, "downscaled", 1, "high")]
    d = decide_versions("near_photo", pics, edges, R.DEFAULT_RULES)
    assert d.members[("content", 2)].decision == "drop"
    d = decide_versions("near_photo", pics, edges, R.DEFAULT_RULES, never_drop=frozenset({2}))
    assert d.members[("content", 2)].decision == "keep"


def test_unsure_cases_keep_both_and_ask_when_worth_it():
    pics = [Pic(1, "healthy", 640, 480, True, 9_000_000), Pic(2, "healthy", 320, 240, False, 6_000_000)]
    edges = [Edge(1, 2, "downscaled", 1, "medium")]
    d = decide_versions("near_photo", pics, edges, R.DEFAULT_RULES)
    assert all(m.decision == "keep" for m in d.members.values())
    assert d.members[("content", 2)].suggested == "drop"
    assert d.status == "review" and d.review_reason == "savings" and d.could_save == 6_000_000
    assert d.doubt == "no_match" and "nothing else says it's a copy" in d.suggestion
    signed = [Edge(1, 2, "downscaled", 1, "medium", ["the same name"])]
    assert decide_versions("near_photo", pics, signed, R.DEFAULT_RULES).doubt == "not_close"
    same = decide_versions("near_photo", pics, [Edge(1, 2, "downscaled", None, "high")], R.DEFAULT_RULES)
    assert same.doubt == "neither_better" and "neither is clearly better" in same.suggestion
    video = decide_versions("near_video", pics, [Edge(1, 2, "reencode", 1, "high", ["the same name"])], R.DEFAULT_RULES)
    assert video.doubt == "always_ask" and "never left out without asking" in video.suggestion
    small = [Pic(1, "healthy", 640, 480, True, 90_000), Pic(2, "healthy", 320, 240, False, 20_000)]
    d = decide_versions("near_photo", small, edges, R.DEFAULT_RULES)
    assert d.status == "auto" and d.could_save == 20_000       # under the threshold: kept without asking


def test_switched_off_drop_kind_becomes_a_suggestion():
    pics = [Pic(1, "healthy", 640, 480, True, 9_000_000), Pic(2, "healthy", 640, 480, False, 6_000_000)]
    edges = [Edge(1, 2, "resave", 1, "high")]
    rules = json.loads(json.dumps(R.DEFAULT_RULES))
    assert decide_versions("near_photo", pics, edges, rules).members[("content", 2)].decision == "drop"
    rules["auto_drop"]["resave"] = False
    d = decide_versions("near_photo", pics, edges, rules)
    assert d.members[("content", 2)].decision == "keep" and d.status == "review"
    assert d.doubt == "your_rule" and "asked to be asked" in d.suggestion


def test_damaged_largest_is_a_conflict():
    # The healthy version ranks first, but the damaged one is much larger: ask, keep both.
    pics = [Pic(1, "healthy", 640, 480, True, 90_000), Pic(2, "corrupt", 3000, 2000, True, 2_000_000)]
    edges = [Edge(1, 2, "damaged_copy", 1, "high")]
    d = decide_versions("near_photo", pics, edges, R.DEFAULT_RULES)
    assert d.status == "review" and d.review_reason == "conflict"
    assert d.members[("content", 2)].decision == "quarantine"


def _cands():
    return [Cand(1, vol=2, path="Backup/Pics", name="a.jpg", mtime=10**18, score=(-2, ())),
            Cand(2, vol=1, path="Pictures/2009", name="a.jpg", mtime=10**18 + 3600 * 10**9, score=(2, ())),
            Cand(3, vol=3, path="Pictures", name="a (1).jpg", mtime=10**18 - 86400 * 10**9, score=(0, ()))]


def test_chain_is_deterministic_and_explains_losers():
    tiers = {1: {"tier": 3}, 2: {"tier": 3}, 3: {"tier": 2}}
    keys = R.enabled(R.DEFAULT_RULES, "exact")
    winners = set()
    for seed in range(20):
        cs = _cands()
        random.Random(seed).shuffle(cs)
        w, trace, decided = run_chain(cs, keys, tiers)
        winners.add(w.id)
        assert all(c.lost for c in cs if c is not w)
    assert winners == {2}                                       # vol 3 is worn; then the sensible path wins
    cs = _cands()
    w, _, decided = run_chain(cs, ["oldest"], tiers)
    assert w.id == 3 and decided == "oldest"


def test_same_time_tolerates_timezones_only():
    s = 10 ** 9
    assert engine._same_time(0, 2 * s)
    assert engine._same_time(0, 3600 * s) and engine._same_time(0, 5 * 3600 * s + 1800 * s)
    assert not engine._same_time(0, 3700 * s)
    assert not engine._same_time(0, 15 * 3600 * s)


@pytest.mark.parametrize("worse,better", [
    ("Backup/Pics/Christmas 2009", "My Pictures/2009/Christmas 2009"),
    ("Users/me/Downloads", "Users/me/Pictures/Holiday"),
    ("Recovered files/folder 12", "Pictures/Lake 2011"),
    (".cache/thumbs", "Photos/2012-08 Lake"),
    ("Old stuff/Copy of Pictures", "Pictures/Wedding"),
    ("Pictures/Docs", "DCIM/100CANON"),
])
def test_path_scores(worse, better):
    assert R.path_score(worse)[0] < R.path_score(better)[0]


def test_name_scores():
    assert R.name_score("Copy of IMG_0001.JPG")[0] < 0
    assert R.name_score("IMG_0001 (1).JPG")[0] < 0
    assert R.name_score("IMG_0001.JPG")[0] == 0


def test_rule_sets_are_validated():
    ok = R.validate({"review_min_bytes": 0})
    assert ok["review_min_bytes"] == 0 and ok["chains"] == R.DEFAULT_RULES["chains"]
    bad_chain = {"chains": {"exact": [{"key": "oldest"}]}}
    with pytest.raises(ValueError):
        R.validate(bad_chain)
    with pytest.raises(ValueError):
        R.validate({"chains": {"exact": [{"key": k} for k in ["oldest"] * 5]}})
    with pytest.raises(ValueError):
        R.validate({"review_min_bytes": -1})
    flipped = R.validate({"chains": {"photo": [{"key": "file_size"}, {"key": "health", "on": False},
                                               {"key": "resolution"}, {"key": "camera_info"}]}})
    assert R.enabled(flipped, "photo") == ["file_size", "resolution", "camera_info"]


# ── ground truth on the simulated drives ───────────────────────────────────────
needs_media = pytest.mark.skipif(not media.available(), reason="needs ffmpeg and piexif")


def _cid(idx, drive, path):
    return idx[(drive, path)]["content_id"]


def _outcome(conn, cid):
    row = conn.execute("SELECT action, rule FROM outcome WHERE content_id=?", (cid,)).fetchone()
    return tuple(row) if row else None


def _folder_kept(conn, name):
    rows = db.fetch_all(conn, "SELECT v.label, d.path, m.decision FROM dgroup g JOIN dgroup_member m ON m.group_id=g.id "
                              "JOIN dir d ON d.id=m.ref_id JOIN volume v ON v.id=d.volume_id "
                              "WHERE g.kind='folder' AND d.name=?", (name,))
    return {(r["label"], r["path"]) for r in rows if r["decision"] == "keep"}, rows


@needs_media
def test_decisions_on_the_simulated_drives(analysed):
    conn, ds, idx = analysed
    job = db.fetch_one(conn, "SELECT summary FROM job WHERE kind='analyze' ORDER BY id DESC LIMIT 1")
    assert "decided automatically" in job["summary"] and "quarantine" in job["summary"]
    assert engine.check_no_loss(conn) == []

    # Worse copies of photos whose better copy is archived are left out, and only those.
    for drive, path, kind in [("seagate2012", "Backup old/web/IMG_0415.jpg", "resave"),
                              ("oldlaptop", "Documents and Settings/Owner/Desktop/for email/IMG_0412.jpg", "downscaled"),
                              ("ext4usb", "recovered/Christmas 2009/IMG_0405.JPG", "damaged_copy"),
                              ("ext4usb", "recovered/Lake 2011/DSCN0871.JPG", "damaged_copy")]:
        assert _outcome(conn, _cid(idx, drive, path)) == ("drop", kind), path
    drops = {r[0] for r in conn.execute("SELECT content_id FROM outcome WHERE action='drop'")}
    assert len(drops) == 7
    # A damaged copy that doesn't match its healthy copy closely enough is kept, in quarantine.
    assert _outcome(conn, _cid(idx, "ext4usb", "recovered/Christmas 2009/IMG_0409.JPG"))[0] == "quarantine"
    # Every damaged file with no better copy goes to quarantine; suspect ones are kept and flagged.
    for cid, health in conn.execute("SELECT id, health FROM content WHERE health IN ('corrupt', 'suspect')"):
        action = _outcome(conn, cid)[0]
        assert action == ("drop" if cid in drops else "quarantine" if health == "corrupt" else "keep_flagged")
    # Bursts and edits are all kept.
    assert not conn.execute("SELECT 1 FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
                            "WHERE g.kind IN ('burst','edit') AND m.decision='drop'").fetchone()

    # Folders: the copy in a backup folder gives way; the most complete copy is kept.
    kept, _ = _folder_kept(conn, "Christmas 2009")
    assert kept == {("wd2014", "My Pictures/2009/Christmas 2009")}
    kept, rows = _folder_kept(conn, "Lake 2011")
    assert kept == {("lacie", "Pictures/Lake 2011")}
    kept, rows = _folder_kept(conn, "Holiday 2010")
    assert kept == {("wd2014", "My Pictures/Holiday 2010")}
    assert any(r["decision"] == "drop" for r in rows)

    # Identical files: archived once, from the right place, with the reason.
    def archived(drive, path):
        cid = _cid(idx, drive, path)
        x = engine.explain_content(conn, cid)
        return x["archived"][0]["drive"], x["archived"][0]["path"], x
    d, p, x = archived("ext4usb", "big/Holiday video.mov")
    assert (d, p) == ("wd2014", "Videos/Holiday video.mov")
    assert x["decided_by"] == "drive_health" and "showing wear" in x["text"]
    d, p, x = archived("seagate2012", "Backup/Pics/Christmas 2009/IMG_0401.JPG")
    assert (d, p) == ("wd2014", "My Pictures/2009/Christmas 2009/IMG_0401.JPG")
    assert x["decided_by"] == "keep_together"


@needs_media
def test_resolving_again_changes_nothing(analysed):
    conn, _, _ = analysed
    before = (conn.execute("SELECT group_concat(content_id || ':' || file_id || ':' || main) FROM "
                           "(SELECT * FROM keeper ORDER BY content_id, file_id)").fetchone()[0],
              conn.execute("SELECT group_concat(content_id || action) FROM (SELECT * FROM outcome ORDER BY content_id)")
              .fetchone()[0])
    engine.resolve_all(conn)
    after = (conn.execute("SELECT group_concat(content_id || ':' || file_id || ':' || main) FROM "
                          "(SELECT * FROM keeper ORDER BY content_id, file_id)").fetchone()[0],
             conn.execute("SELECT group_concat(content_id || action) FROM (SELECT * FROM outcome ORDER BY content_id)")
             .fetchone()[0])
    assert before == after


# ── your choices ────────────────────────────────────────────────────────────────
def _idle(worker):
    run_until(worker, lambda: jobs_idle(worker.conn) and not worker.threads, timeout=300)


@needs_media
def test_review_choices_undo_and_bulk(analysed, worker, app, cfg):
    conn, ds, idx = analysed
    c = logged_in(app, cfg)

    def get(p):
        r = c.get(p, headers=H)
        assert r.status_code == 200, (p, r.text)
        return r.json()

    def post(p, body=None, code=200):
        r = c.post(p, json=body or {}, headers=H)
        assert r.status_code == code, (p, r.text)
        return r.json()

    # The defaults ask about nothing this small. Ask about everything.
    rules = get("/api/rules")
    assert rules["version"] == 0
    new = json.loads(json.dumps(rules["rules"]))
    new["review_min_bytes"] = 0
    preview = post("/api/rules/preview", {"rules": new})
    assert preview["suggestions"] == 5 and preview["changed_groups"] == 5 and "5 decisions" in preview["text"]
    assert conn.execute("SELECT count(*) FROM dgroup WHERE status='review'").fetchone()[0] == 0   # preview changes nothing
    r = c.put("/api/rules", json={"rules": new}, headers=H)
    assert r.status_code == 200 and r.json()["version"] == 1
    _idle(worker)
    s = get("/api/review")
    assert s["suggestions"] == 5 and "5 suggestions for you" in s["text"]
    q = get("/api/review/queue")
    assert [g["could_save"] for g in q["items"]] == sorted((g["could_save"] for g in q["items"]), reverse=True)
    assert conn.execute("SELECT count(*) FROM dgroup WHERE status='review' AND review_reason='savings' "
                        "AND doubt IS NULL").fetchone()[0] == 0

    # Re-deciding many groups at once gives what deciding everything gives.
    def snapshot():
        return (conn.execute("SELECT id, status, review_reason, doubt, decided_by, decision, suggestion, saves_bytes, "
                             "could_save, priority FROM dgroup ORDER BY id").fetchall(),
                conn.execute("SELECT group_id, ref_type, ref_id, decision, suggested, reason_code, reason, rank, "
                             "merge_into FROM dgroup_member ORDER BY 1, 2, 3").fetchall(),
                conn.execute("SELECT * FROM outcome ORDER BY content_id").fetchall())
    before = snapshot()
    every = [r[0] for r in conn.execute("SELECT id FROM dgroup")]
    assert len(engine.resolve_groups(conn, every)) == len(every)
    assert snapshot() == before

    # Accept one: the smaller version is left out; undo puts it back.
    g = next(x for x in q["items"] if x["kind"] == "near_photo" and x["label"] == "downscaled")
    worse = next(m for m in g["members"] if m["suggested"] == "drop")
    res = post(f"/api/review/groups/{g['id']}", {"action": "accept"})
    assert res["group"]["status"] == "user" and res["summary"]["suggestions"] == 4
    assert _outcome(conn, worse["content_id"]) == ("drop", "user")
    assert engine.check_no_loss(conn) == []

    # It survives a new analysis (the duplicates are looked for again from scratch).
    aid = queue_job(conn, "analyze")
    _idle(worker)
    assert db.fetch_one(conn, "SELECT state FROM job WHERE id=?", (aid,))["state"] == "done"
    gid = conn.execute("SELECT id FROM dgroup WHERE kind='near_photo' AND key=?",
                       (db.fetch_one(conn, "SELECT group_key FROM choice WHERE id=?", (res["choice"]["id"],))["group_key"],)
                       ).fetchone()[0]
    assert get(f"/api/review/groups/{gid}")["status"] == "user"
    assert _outcome(conn, worse["content_id"]) == ("drop", "user")

    hist = get("/api/review/history")
    assert hist["items"][0]["summary"].startswith("Kept 1, left out 2")
    post(f"/api/review/choices/{res['choice']['id']}/undo")
    assert _outcome(conn, worse["content_id"]) is None
    assert get(f"/api/review/groups/{gid}")["status"] == "review"

    # You can't leave everything out, and bursts have nothing to choose.
    post(f"/api/review/groups/{gid}", {"action": "keep", "keep": []}, code=409)
    burst = conn.execute("SELECT id FROM dgroup WHERE kind='burst'").fetchone()[0]
    post(f"/api/review/groups/{burst}", {"action": "keep_all"}, code=409)

    # Keep everything for all re-saved copies at once, then undo it in one go.
    resaves = [x for x in get("/api/review/queue")["items"] if x["label"] == "resave"]
    assert len(resaves) == 2
    sim = get(f"/api/review/groups/{resaves[0]['id']}/similar?action=keep_all")
    pat = next(p for p in sim["patterns"] if p["key"] == "kind")
    assert pat["groups"] == 2
    b = post(f"/api/review/groups/{resaves[0]['id']}/similar", {"action": "keep_all", "pattern": "kind"})
    assert b["bulk"]["n_groups"] == 2 and b["summary"]["suggestions"] == 3
    post(f"/api/review/bulk/{b['bulk']['id']}/undo")
    assert get("/api/review")["suggestions"] == 5

    # Filters: how many suggestions each would show, given the others you've chosen.
    q = get("/api/review/queue?limit=100")
    assert q["total"] == q["all"] == 5 and set(q["facets"]) == {"kind", "what", "why", "drive"}
    what = {x["value"]: x["count"] for x in q["facets"]["what"]}
    assert what["resave"] == 2 and sum(what.values()) == 5
    kinds = q["facets"]["kind"]
    assert [x["text"] for x in kinds] == ["Photos", "Videos"] and sum(x["count"] for x in kinds) == 5
    rs = get("/api/review/queue?what=resave")
    assert rs["total"] == 2 and rs["all"] == 5 and {x["label"] for x in rs["items"]} == {"resave"}
    assert {x["value"]: x["count"] for x in rs["facets"]["what"]} == what     # not narrowed by its own filter
    assert sum(x["count"] for x in rs["facets"]["why"]) == 2
    drive = rs["facets"]["drive"][0]
    assert drive["text"] in {r[0] for r in conn.execute("SELECT label FROM volume")}
    both = get(f"/api/review/facets?what=resave&drive={drive['value']}")
    assert both["total"] == drive["count"] and both["filters"] == {"what": "resave", "drive": drive["value"]}
    assert get("/api/review/queue?kind=music")["total"] == 0

    # Accept all shown: a preview first, then one decision, undone in one go.
    everything = get("/api/review/bulk-preview")
    assert everything["groups"] + sum(everything["skipped"].values()) == 5
    pv = get("/api/review/bulk-preview?what=resave")
    assert pv["groups"] == 2 and pv["saves"] == rs["could_save"] > 0 and "_ids" not in pv
    assert len(pv["samples"]) == 2 and pv["by_what"] == [{"value": "resave", "text": "Re-saved copies", "count": 2}]
    assert pv["text"] == "Accepted all 2 shown: Re-saved copies"
    post("/api/review/bulk-accept", {"filters": {"what": "resave"}, "token": "stale"}, code=409)
    b = post("/api/review/bulk-accept", {"filters": {"what": "resave"}, "token": pv["token"]})
    assert b["bulk"]["n_groups"] == 2 and b["summary"]["suggestions"] == 3
    after = get("/api/review/queue?what=resave")
    assert after["total"] == 0 and {"value": "resave", "text": "Re-saved copies", "count": 0} in after["facets"]["what"]
    left = conn.execute("SELECT count(*) FROM outcome WHERE action='drop' AND rule='user'").fetchone()[0]
    assert left == 2 and engine.check_no_loss(conn) == []
    hist = get("/api/review/history")["items"]
    assert [h["bulk_text"] for h in hist[:2]] == [pv["text"]] * 2
    post("/api/review/bulk-accept", {"filters": {"what": "resave"}, "token": pv["token"]}, code=409)   # nothing left
    post(f"/api/review/bulk/{b['bulk']['id']}/undo")
    assert get("/api/review")["suggestions"] == 5
    assert conn.execute("SELECT count(*) FROM outcome WHERE action='drop' AND rule='user'").fetchone()[0] == 0

    # A folder choice: keep the backup copy instead. Identical files inside follow the folder.
    fg = db.fetch_one(conn, "SELECT g.id FROM dgroup g JOIN dgroup_member m ON m.group_id=g.id JOIN dir d ON d.id=m.ref_id "
                            "WHERE g.kind='folder' AND d.name='Christmas 2009' LIMIT 1")["id"]
    card = get(f"/api/review/groups/{fg}")
    backup = next(m for m in card["members"] if m["label"] == "seagate2012")
    res = post(f"/api/review/groups/{fg}", {"action": "keep", "keep": [backup["ref"]]})
    assert "As you chose" in res["group"]["decision"] or res["group"]["status"] == "user"
    _idle(worker)
    x = engine.explain_content(conn, _cid(idx, "wd2014", "My Pictures/2009/Christmas 2009/IMG_0401.JPG"))
    assert x["archived"][0]["drive"] == "seagate2012"
    assert engine.check_no_loss(conn) == []

    # Archive a particular identical copy instead.
    cid = _cid(idx, "ext4usb", "big/Holiday video.mov")
    other = idx[("ext4usb", "big/Holiday video.mov")]["id"]
    res = post(f"/api/review/exact/{cid}", {"keep": [other]})
    f = get(f"/api/files/{other}")
    assert f["decision"]["this_is_archived"] and "your choice" in f["decision"]["text"]
    post(f"/api/review/exact/{cid}", {"keep": [999999999]}, code=409)

    # Spot-checks: the next one, an answer, and switching a rule's checks off.
    sp = get("/api/review/spotcheck")
    item = sp["item"]
    assert item and item["rule"] in spotcheck.CHECKS
    r = post("/api/review/spotcheck", {"rule": item["rule"], "target": item["target"], "id": item["id"],
                                       "verdict": "correct", "title": "x"})
    assert next(s for s in r["stats"] if s["key"] == item["rule"])["correct"] == 1
    post("/api/review/spotcheck", {"rule": "folder", "on": False})
    for _ in range(10):
        assert get("/api/review/spotcheck")["item"]["rule"] != "folder"


@needs_media
def test_decisions_are_redone_after_an_upgrade(analysed, worker):
    conn, _, _ = analysed
    conn.execute("UPDATE meta SET value='0' WHERE key='resolved_rev'")
    worker.schedule()
    assert conn.execute("SELECT 1 FROM job WHERE kind='resolve' AND state='queued'").fetchone()
    # Analysis and deciding never run at the same time.
    queue_job(conn, "analyze")
    worker.tick()
    running = [r[0] for r in conn.execute("SELECT kind FROM job WHERE state='running'")]
    assert not ("analyze" in running and "resolve" in running)
    _idle(worker)
    assert engine.check_no_loss(conn) == []
    assert conn.execute("SELECT value FROM meta WHERE key='resolved_rev'").fetchone()[0] == \
        conn.execute("SELECT value FROM meta WHERE key='analyzed_rev'").fetchone()[0]


def test_choices_error_on_unknown_actions(tmp_path):
    conn = db.open_catalog(tmp_path / "c.db")
    with pytest.raises(choices.ChoiceError):
        choices.choose(conn, 12345, "accept")
