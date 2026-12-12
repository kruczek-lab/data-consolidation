"""Phase 3: duplicate folders, similar photos, units and libraries, against the
generator's ground truth (``Dataset.duplicates``)."""

import json
import random
import sqlite3

import pytest

from archivist import db
from archivist.analysis import photos
from archivist.analysis.photos import SAME_PICTURE, distance, hash_candidates
from archivist.jobs.queue import queue_job
from archivist.testdata import media
from tests.conftest import jobs_idle, run_until
from tests.test_scan_e2e import catalog_index, scan_everything

pytestmark = pytest.mark.skipif(not media.available(), reason="needs ffmpeg and piexif")


@pytest.fixture
def analysed(worker, dataset):
    scan_everything(worker, dataset)
    run_until(worker, lambda: jobs_idle(worker.conn) and not worker.threads, timeout=300)
    conn = worker.conn
    jobs = db.fetch_all(conn, "SELECT state, summary FROM job WHERE kind='analyze'")
    assert jobs and all(j["state"] == "done" for j in jobs), jobs
    return conn, dataset, catalog_index(conn)


def _content(idx, where):
    row = idx[(where[0], where[1])]
    assert row["content_id"], where
    return row["content_id"]


def _relation(conn, a, b):
    return db.fetch_all(conn, "SELECT * FROM relation WHERE a=? AND b=?", (min(a, b), max(a, b)))


def test_runs_by_itself_after_scans(analysed):
    conn, _, _ = analysed
    rev = conn.execute("SELECT value FROM meta WHERE key='catalog_rev'").fetchone()[0]
    assert str(rev) == conn.execute("SELECT value FROM meta WHERE key='analyzed_rev'").fetchone()[0]
    summary = db.fetch_one(conn, "SELECT summary FROM job WHERE kind='analyze' ORDER BY id DESC LIMIT 1")["summary"]
    assert "folder" in summary and "photo" in summary


def test_waits_for_scans_to_finish(analysed, worker):
    conn, _, _ = analysed
    vid = conn.execute("SELECT id FROM volume WHERE role='source' LIMIT 1").fetchone()[0]
    db.bump_catalog_rev(conn)
    scan = queue_job(conn, "inventory", vid)
    worker.schedule()
    assert not conn.execute("SELECT 1 FROM job WHERE kind='analyze' AND state='queued'").fetchone()
    # A scan that's paused (or waiting for its drive) doesn't hold it back.
    conn.execute("UPDATE job SET state='paused' WHERE id=?", (scan,))
    worker.schedule()
    assert conn.execute("SELECT 1 FROM job WHERE kind='analyze' AND state='queued'").fetchone()


def test_expected_photo_and_video_relations(analysed):
    conn, ds, idx = analysed
    wrong = []
    for exp in ds.duplicates["relations"]:
        a, b = _content(idx, exp["a"]), _content(idx, exp["b"])
        rels = _relation(conn, a, b)
        kinds = {r["kind"] for r in rels}
        if not kinds & set(exp["kinds"]):
            wrong.append(f"{exp['a'][1]} ~ {exp['b'][1]}: expected {exp['kinds']}, got {sorted(kinds) or 'nothing'}")
            continue
        r = next(r for r in rels if r["kind"] in exp["kinds"])
        if exp["better"]:
            want = a if exp["better"] == "a" else b
            if r["better"] != want:
                wrong.append(f"{exp['a'][1]} ~ {exp['b'][1]}: the better copy is the wrong one")
        if exp["confidence"] == "high" and r["confidence"] != "high":
            wrong.append(f"{exp['a'][1]} ~ {exp['b'][1]}: expected high confidence, got {r['confidence']}")
        if exp["confidence"] == "medium" and r["confidence"] == "high":
            wrong.append(f"{exp['a'][1]} ~ {exp['b'][1]}: high confidence without corroboration")
    assert not wrong, "\n".join(wrong)


def test_no_false_same_picture_relations(analysed):
    """Every "worse copy" relation found is one the ground truth expects."""
    conn, ds, idx = analysed
    expected = set()
    for exp in ds.duplicates["relations"]:
        if set(exp["kinds"]) & set(SAME_PICTURE + ("reencode",)):
            a, b = _content(idx, exp["a"]), _content(idx, exp["b"])
            expected.add((min(a, b), max(a, b)))
    for pair in ds.duplicates["never_same"]:
        a, b = _content(idx, pair[0]), _content(idx, pair[1])
        assert not [r for r in _relation(conn, a, b) if r["kind"] in SAME_PICTURE], pair
    names = {}
    for (drive, path), row in idx.items():
        if row["content_id"]:
            names.setdefault(row["content_id"], f"{drive}:{path}")
    unexpected = [f"{r['kind']}: {names.get(r['a'])} ~ {names.get(r['b'])}"
                  for r in db.fetch_all(conn, "SELECT * FROM relation") if r["kind"] in SAME_PICTURE + ("reencode",)
                  and (r["a"], r["b"]) not in expected]
    assert not unexpected, "\n".join(unexpected)


def test_bursts_and_edits_are_never_worse_copies(analysed):
    conn, ds, idx = analysed
    for exp in ds.duplicates["relations"]:
        if set(exp["kinds"]) <= {"burst", "edit"}:
            a, b = _content(idx, exp["a"]), _content(idx, exp["b"])
            assert not [r for r in _relation(conn, a, b) if r["kind"] in SAME_PICTURE], exp
    burst = db.fetch_one(conn, "SELECT * FROM dgroup WHERE kind='burst' AND n_members=4")
    assert burst and "kept" in burst["explanation"]


def _inner(conn, dir_id):
    """A folder's path, followed into the one folder it wraps (as the screens name it)."""
    while True:
        kids = db.fetch_all(conn, "SELECT id FROM dir WHERE parent_id=?", (dir_id,))
        files = conn.execute("SELECT count(*) FROM file WHERE dir_id=? AND (flags & 7)=0", (dir_id,)).fetchone()[0]
        if len(kids) == 1 and not files:
            dir_id = kids[0]["id"]
        else:
            break
    r = db.fetch_one(conn, "SELECT d.path, v.label FROM dir d JOIN volume v ON v.id=d.volume_id WHERE d.id=?", (dir_id,))
    return (r["label"], r["path"])


def test_expected_duplicate_folders(analysed):
    conn, ds, _ = analysed
    found = {}
    for g in db.fetch_all(conn, "SELECT * FROM dgroup WHERE kind='folder'"):
        members = frozenset(_inner(conn, m["ref_id"]) for m in
                            db.fetch_all(conn, "SELECT ref_id FROM dgroup_member WHERE group_id=?", (g["id"],)))
        found[members] = g
    for exp in ds.duplicates["folders"]:
        members = frozenset(tuple(m) for m in exp["members"])
        assert members in found, f"{exp} not in {[sorted(k) for k in found]}"
        assert found[members]["label"] == exp["label"], (exp, found[members]["label"])
    # Only the largest matching folders: no group lists a folder and one inside it.
    for members in found:
        for a in members:
            for b in members:
                assert a == b or a[0] != b[0] or not (b[1].startswith(a[1] + "/") or a[1] == ""), members


def test_folder_differences_are_listed(analysed):
    conn, _, _ = analysed
    g = db.fetch_one(conn, "SELECT * FROM dgroup WHERE kind='folder' AND explanation LIKE '%Holiday 2010%'")
    by_drive = {}
    for m in db.fetch_all(conn, "SELECT m.details, v.label FROM dgroup_member m JOIN dir d ON d.id=m.ref_id "
                                "JOIN volume v ON v.id=d.volume_id WHERE m.group_id=?", (g["id"],)):
        by_drive[m["label"]] = json.loads(m["details"])
    assert by_drive["wd2014"]["only_here"]["files"] == 2 and by_drive["kingston"]["only_here"]["files"] == 1
    assert by_drive["kingston"]["missing"]["files"] == 2


def test_units_and_categories(analysed):
    conn, ds, _ = analysed
    for exp in ds.duplicates["units"]:
        rows = db.fetch_all(conn,
            "SELECT u.kind, f.name, m.role FROM unit u JOIN unit_member m ON m.unit_id=u.id JOIN file f ON f.id=m.file_id "
            "JOIN dir d ON d.id=u.dir_id JOIN volume v ON v.id=u.volume_id WHERE v.label=? AND d.path=?",
            (exp["drive"], exp["dir"]))
        assert rows and {r["kind"] for r in rows} == {exp["kind"]}, (exp, rows)
        assert {r["name"]: r["role"] for r in rows} == exp["roles"]
    cats = dict(conn.execute(
        "SELECT f.name, f.category FROM file f JOIN volume v ON v.id=f.volume_id WHERE v.label IN ('wd2014','oldlaptop','macbook')"
    ).fetchall())
    assert cats["IMG_0401.JPG"] == "photo" and cats["IMG_3001.DNG"] == "photo"
    assert cats["01 Blue Platform.m4a"] == "music" and cats["Thesis final.doc"] == "files"
    assert cats["IMG_5001.MOV"] == "camera_video"


def test_libraries_are_kept_whole(analysed):
    conn, ds, _ = analysed
    items = {(r["label"], r["path"]): r for r in db.fetch_all(conn,
             "SELECT a.*, d.path, v.label FROM atomic_item a JOIN dir d ON d.id=a.root_dir_id JOIN volume v ON v.id=a.volume_id")}
    assert items[("lacie", "Projects/website")]["kind"] == "git"
    assert items[("wd2014", "Lightroom")]["kind"] == "lightroom"
    for pair in ds.duplicates["libraries"]:
        ids = {items[tuple(m)]["id"] for m in pair}
        g = [g for g in db.fetch_all(conn, "SELECT * FROM dgroup WHERE kind='atomic'")
             if {m["ref_id"] for m in db.fetch_all(conn, "SELECT ref_id FROM dgroup_member WHERE group_id=?", (g["id"],))} == ids]
        assert g and g[0]["label"] == "identical"
    # Files inside a library are marked, and never reported as part of a duplicate folder.
    inside = conn.execute("SELECT count(*) FROM file WHERE atomic_item_id IS NOT NULL").fetchone()[0]
    assert inside >= 12
    assert not conn.execute("SELECT 1 FROM dgroup_member m JOIN dir d ON d.id=m.ref_id WHERE m.ref_type='dir' "
                            "AND d.atomic_item_id IS NOT NULL").fetchone()


def test_running_again_finds_the_same(analysed, worker):
    conn, _, _ = analysed
    before = sorted((r["kind"], r["key"]) for r in db.fetch_all(conn, "SELECT kind, key FROM dgroup"))
    queue_job(conn, "analyze")
    run_until(worker, lambda: jobs_idle(conn) and not worker.threads, timeout=300)
    after = sorted((r["kind"], r["key"]) for r in db.fetch_all(conn, "SELECT kind, key FROM dgroup"))
    assert before == after


# ── the pieces on their own ────────────────────────────────────────────────────
def test_hash_candidates_find_every_pair_within_seven_bits():
    rng = random.Random(7)
    hashes, n = {}, 0
    for _ in range(300):
        base = rng.getrandbits(64)
        hashes[n] = photos._signed(base)
        n += 1
        for _ in range(rng.randint(0, 3)):
            v = base
            for bit in rng.sample(range(64), rng.randint(0, 9)):
                v ^= 1 << bit
            hashes[n] = photos._signed(v)
            n += 1
    found = hash_candidates(hashes)
    truth = {(i, j) for i in hashes for j in hashes if i < j and distance(hashes[i], hashes[j]) <= 7}
    assert truth <= found and all(distance(hashes[i], hashes[j]) <= 7 for i, j in found)


def test_measures_tell_copies_from_edits_and_other_pictures():
    import io
    from PIL import Image
    from archivist.integrity.images import make_previews

    def thumb(data):
        t, _ = make_previews(Image.open(io.BytesIO(data)))
        import numpy as np
        return np.asarray(Image.open(io.BytesIO(t)).convert("RGB"), dtype=float)

    orig = thumb(media.photo(1, "m:a"))
    copy = photos.measures(orig, thumb(media.scaled(1, "m:a", 240, 60)))
    warm = photos.measures(orig, thumb(media.toned(1, "m:a", "warm")))
    other = photos.measures(orig, thumb(media.photo(1, "m:b")))
    assert copy["corr"] >= photos.SAME_CORR and copy["edge"] >= photos.SAME_EDGE and copy["tone"] <= photos.TONE_EDIT
    assert warm["corr"] >= photos.SAME_CORR and warm["tone"] > photos.TONE_EDIT
    assert other["corr"] < photos.SAME_CORR or other["edge"] < photos.SAME_EDGE


def test_folder_summary_with_any_fingerprint():
    """A full fingerprint that happens to start with the byte 'p' (1 in 256) is still a full one."""
    from archivist.analysis.folders import Catalog, Dir, _key

    def tree(prefix: bytes) -> Catalog:
        cat = Catalog.__new__(Catalog)
        root = Dir(1, 1, None, "", "", 0, False, children=[2])
        sub = Dir(2, 1, 1, "Photos", "Photos", 1, False)
        for i in range(5):
            key, exact = _key(prefix + bytes([i]) * 31, None)
            sub.files.append((f"IMG_{i}.JPG", key, 1000, exact))
        cat.dirs = {1: root, 2: sub}
        cat.summarise()
        return cat

    for prefix in (b"p", b"q"):
        cat = tree(prefix)
        assert cat.dirs[2].tree is not None and cat.dirs[1].tree is not None, prefix
    # A partial fingerprint alone never makes an exact summary.
    cat = Catalog.__new__(Catalog)
    d = Dir(1, 1, None, "", "", 0, False)
    key, exact = _key(None, b"x" * 16)
    d.files.append(("a.jpg", key, 10, exact))
    cat.dirs = {1: d}
    cat.summarise()
    assert cat.dirs[1].tree is None


def test_contained_folder_is_described(analysed):
    conn, _, _ = analysed
    g = db.fetch_one(conn, "SELECT * FROM dgroup WHERE kind='folder' AND label='contained'")
    assert g, "the Lake 2011 copies should be a contained group"
    assert g["explanation"].startswith("Everything in “Lake 2011” on “wd2014”"), g["explanation"]
    assert "also in “Lake 2011” on “lacie”, which has 5 more files" in g["explanation"], g["explanation"]
    assert g["confidence"] == "high"


def test_finding_duplicates_leaves_the_catalog_free_while_it_works(worker, dataset, monkeypatch):
    """Each step works things out without holding the catalog: other writers (the worker
    starting a job, a login) only ever wait a moment. Holding it for minutes made the worker
    look stopped and blocked everything else."""
    import threading
    import time
    from archivist.analysis import folders as F, photos as P, structure as S
    from archivist.music import layout as L, playlists as PL
    from archivist.plan import build
    from tests.test_scan_e2e import scan_everything

    scan_everything(worker, dataset)
    run_until(worker, lambda: jobs_idle(worker.conn) and not worker.threads and build.ready(worker.conn) is None,
              timeout=300)

    # The expensive part of each step takes a while this time.
    slowed: list[str] = []

    def slow(mod, name):
        real = getattr(mod, name)
        state = {"first": True}

        def wrapper(*a, **kw):
            if state["first"]:
                state["first"] = False
                slowed.append(name)
                time.sleep(1.0)
            return real(*a, **kw)
        monkeypatch.setattr(mod, name, wrapper)
    for mod, name in ((S, "_atomic_kind"), (F, "_pair_kind"), (P, "classify"), (PL, "parse"), (L, "_buckets")):
        slow(mod, name)

    failures: list[str] = []
    stop = threading.Event()

    def writer():
        c = db.connect(worker.cfg.db_path)
        c.execute("PRAGMA busy_timeout=400")
        while not stop.is_set():
            try:
                c.execute("UPDATE meta SET value=value WHERE key='catalog_rev'")
            except sqlite3.OperationalError as e:
                failures.append(str(e))
            time.sleep(0.05)
        c.close()

    db.bump_catalog_rev(worker.conn)            # the catalog changed: look for duplicates again
    t = threading.Thread(target=writer, daemon=True)
    t.start()
    try:
        run_until(worker, lambda: db.fetch_one(worker.conn, "SELECT 1 FROM job WHERE kind='analyze' AND id > 1 "
                                                            "AND state='running'") is not None, timeout=30)
        run_until(worker, lambda: jobs_idle(worker.conn) and not worker.threads, timeout=300)
    finally:
        stop.set()
        t.join(5)
    job = db.fetch_one(worker.conn, "SELECT state, error FROM job WHERE kind='analyze' ORDER BY id DESC LIMIT 1")
    assert job["state"] == "done", job
    assert {"_atomic_kind", "_pair_kind", "classify", "_buckets"} <= set(slowed), slowed   # no playlists here
    assert not failures, failures[:3]
