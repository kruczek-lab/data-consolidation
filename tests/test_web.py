import json
import warnings

import pytest

warnings.filterwarnings("ignore", message=".*httpx.*")
from starlette.testclient import TestClient  # noqa: E402

from archivist import db, settings  # noqa: E402
from archivist.devices.fake import FakeHardware  # noqa: E402
from archivist.web.app import create_app  # noqa: E402
from archivist.web.auth import hash_password  # noqa: E402
from tests.conftest import jobs_idle, run_until  # noqa: E402

H = {"X-Archivist": "1"}


@pytest.fixture
def app(cfg):
    return create_app(cfg)


def client(app, ip="192.168.1.20"):
    return TestClient(app, client=(ip, 51000))


def set_pw(cfg, pw="correct horse"):
    c = db.open_catalog(cfg.db_path)
    settings.put(c, settings.PASSWORD_KEY, hash_password(pw))
    c.close()


def logged_in(app, cfg):
    set_pw(cfg)
    c = client(app)
    assert c.post("/api/auth/login", json={"password": "correct horse"}, headers=H).status_code == 200
    return c


def test_refuses_non_local_clients(app, cfg):
    set_pw(cfg)
    for ip in ("8.8.8.8", "2001:4860:4860::8888", "testclient"):
        r = client(app, ip).get("/api/auth/state")
        assert r.status_code == 403 and "local network" in r.json()["error"]
    for ip in ("192.168.0.5", "10.1.2.3", "127.0.0.1", "::1", "fd00::5"):
        assert client(app, ip).get("/api/auth/state").status_code == 200


def test_login_required_and_no_password_message(app, cfg):
    c = client(app)
    r = c.get("/api/status")
    assert r.status_code == 401 and r.json()["code"] == "no_password"
    set_pw(cfg)
    r = c.get("/api/status")
    assert r.status_code == 401 and r.json()["code"] == "login"


def test_login_logout_and_cookie_flags(app, cfg):
    set_pw(cfg)
    c = client(app)
    r = c.post("/api/auth/login", json={"password": "correct horse"}, headers=H)
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert c.get("/api/status").status_code == 200
    assert c.post("/api/auth/logout", headers=H).status_code == 200
    assert c.get("/api/status").status_code == 401


def test_rate_limit(app, cfg):
    set_pw(cfg)
    c = client(app, "192.168.1.99")
    for _ in range(5):
        assert c.post("/api/auth/login", json={"password": "nope"}, headers=H).status_code == 401
    r = c.post("/api/auth/login", json={"password": "correct horse"}, headers=H)
    assert r.status_code == 429 and "Retry-After" in r.headers


def test_state_changes_need_header_and_same_origin(app, cfg):
    c = logged_in(app, cfg)
    assert c.post("/api/backup").status_code == 403
    assert c.post("/api/backup", headers={**H, "Origin": "http://evil.example"}).status_code == 403
    assert c.post("/api/backup", headers={**H, "Origin": "http://testserver"}).status_code == 200


def test_security_headers(app, cfg):
    r = client(app).get("/api/auth/state")
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_dry_run_is_only_switched_off_by_start_copying(app, cfg):
    c = logged_in(app, cfg)
    r = c.patch("/api/settings", json={"dry_run": False}, headers=H)
    assert r.status_code == 400 and "Start copying" in r.json()["error"]
    r = c.patch("/api/settings", json={"hash_mode": "smart", "ntfy_url": "https://ntfy.sh/abc"}, headers=H)
    assert r.status_code == 200 and r.json()["hash_mode"] == "smart"


def test_register_scan_search_browse(app, cfg, worker, dataset):
    hw = FakeHardware(dataset.root)
    for k in hw.devices:
        hw.unplug(k)
    hw.plug(hw.by_drive("wd2014"))
    worker.tick()
    c = logged_in(app, cfg)
    st = c.get("/api/status").json()
    assert st["next_step"]["title"] == "Name the drive you just connected"
    dev = next(d for d in st["devices"] if d["state"] == "new")
    assert dev["fstype"] == "ntfs" and "My Pictures/" in dev["top_folders"]
    assert c.post(f"/api/devices/{dev['kname']}/register", json={"label": ""}, headers=H).status_code == 400
    vid = c.post(f"/api/devices/{dev['kname']}/register", json={"label": "WD Passport 2014"}, headers=H).json()["volume_id"]
    worker.tick()
    drives = c.get("/api/drives").json()["drives"]
    card = next(d for d in drives if d["id"] == vid)
    assert card["connected"] and card["health"]["verdict"] == "good" and card["link"]["label"].startswith("USB 3")
    assert c.get("/api/status").json()["next_step"]["title"] == "Scan “WD Passport 2014”"
    jid = c.post(f"/api/drives/{vid}/scan", json={"kind": "full"}, headers=H).json()["job_id"]
    run_until(worker, lambda: jobs_idle(worker.conn) and not worker.threads and
              worker.conn.execute("SELECT count(*) FROM job WHERE kind='hash' AND state='done'").fetchone()[0] == 1)
    detail = c.get(f"/api/drives/{vid}").json()
    assert detail["scan_state"] == "scanned" and detail["file_count"] > 50
    assert detail["set_aside"]["trash_folders"] == 1
    assert c.get(f"/api/jobs/{jid}").json()["state"] == "done"

    res = c.get("/api/search", params={"q": "Christmas", "type": "all"}).json()
    assert any(f["label"] == "WD Passport 2014" for f in res["folders"])
    res = c.get("/api/search", params={"q": "IMG_0412", "type": "files"}).json()
    f = res["files"][0]
    detail = c.get(f"/api/files/{f['id']}").json()
    assert detail["blake3"] and detail["path"].endswith("IMG_0412.JPG")

    root = c.get("/api/browse", params={"volume_id": vid}).json()
    names = {x["name"] for x in root["folders"]}
    assert {"My Pictures", "Documents", "$RECYCLE.BIN"} <= names
    trash = next(x for x in root["folders"] if x["name"] == "$RECYCLE.BIN")
    assert trash["scan_state"] == "trash"


def test_unhealthy_drive_needs_confirmation(app, cfg, worker, dataset):
    hw = FakeHardware(dataset.root)
    for k in hw.devices:
        hw.unplug(k)
    hw.plug(hw.by_drive("ext4usb"))      # 4 reallocated sectors, slow port
    worker.tick()
    c = logged_in(app, cfg)
    dev = next(d for d in c.get("/api/status").json()["devices"] if d["state"] == "new")
    vid = c.post(f"/api/devices/{dev['kname']}/register", json={"label": "Maxtor 160"}, headers=H).json()["volume_id"]
    worker.tick()
    st = c.get("/api/status").json()
    kinds = {a["kind"] for a in st["alerts"]}
    assert {"slow_port", "health"} <= kinds
    assert st["next_step"]["title"] == "Image “Maxtor 160” before scanning it"
    r = c.post(f"/api/drives/{vid}/scan", json={"kind": "full"}, headers=H)
    assert r.status_code == 409 and r.json()["needs_confirmation"]
    assert c.post(f"/api/drives/{vid}/scan", json={"kind": "inventory"}, headers=H).status_code == 200
    assert c.post(f"/api/drives/{vid}/scan", json={"kind": "full", "confirm_unhealthy": True}, headers=H).status_code == 200


def test_only_a_blank_disk_becomes_an_archive_disk(app, cfg, worker, dataset):
    hw = worker.probe.hw
    for k in list(hw.devices):
        hw.unplug(k)
    stick = hw.by_drive("kingston")
    hw.plug(stick)
    fat = hw.add_blank_disk("sdw1", fstype="vfat")

    def row(kname):
        return db.fetch_one(worker.conn, "SELECT * FROM attached_device WHERE kname=?", (kname,))

    run_until(worker, lambda: all(row(k) and row(k)["match_state"] == "new" for k in (stick, fat)), timeout=20)
    c = logged_in(app, cfg)

    def register(kname, label, confirm=None, role="destination"):
        return c.post(f"/api/devices/{kname}/destination", headers=H,
                      json={"label": label, "confirm": label if confirm is None else confirm, "role": role})

    # A stick with old photos on it, never scanned, is refused: only blank disks are written to.
    devs = {d["kname"]: d for d in c.get("/api/status").json()["devices"]}
    assert devs[fat]["blank"] and not devs[stick]["blank"]
    r = register(stick, "Archive")
    assert r.status_code == 409 and r.json()["error"].startswith("This drive isn't blank: it has ")
    # The worker refuses it too, should a request ever get past the page.
    info = json.loads(row(stick)["info"])
    info.update(requested_label="Archive", requested_role="destination")
    worker.conn.execute("UPDATE attached_device SET match_state='dest_requested', info=? WHERE kname=?",
                        (json.dumps(info), stick))
    worker.tick()
    assert row(stick)["match_state"] == "error" and "isn't blank" in row(stick)["mount_error"]
    assert not db.fetch_all(worker.conn, "SELECT id FROM volume WHERE role IN ('destination', 'mirror')")
    assert not [c for c in worker.helper.calls if c[0] == "register_destination"]
    # A blank disk must be formatted the way an archive disk can be: a FAT32 one is offered for erasing.
    assert devs[fat]["erase"] == {"found": [], "used": 0} and not devs[fat]["usable"]
    r = register(fat, "Archive")
    assert r.status_code == 409 and "Erase it" in r.json()["error"]
    # The worker refuses it too.
    info = json.loads(row(fat)["info"])
    info.update(requested_label="Archive", requested_role="destination")
    worker.conn.execute("UPDATE attached_device SET match_state='dest_requested', info=? WHERE kname=?",
                        (json.dumps(info), fat))
    worker.tick()
    assert row(fat)["match_state"] == "error" and "NTFS" in row(fat)["mount_error"]


def test_a_new_drive_with_only_its_makers_software_is_erased_for_the_archive(app, cfg, worker, dataset):
    """A drive straight from the shop: exFAT with WD's software on it. It can be erased from the
    Drives page and becomes an archive disk; a drive with anything else on it can't."""
    hw = worker.probe.hw
    for k in list(hw.devices):
        hw.unplug(k)
    stick = hw.by_drive("kingston")
    hw.plug(stick)
    shop = hw.add_makers_disk("sdv1")
    full = hw.add_makers_disk("sdu1", label="Old Passport", files={**hw.MAKERS_FILES, "Photos/IMG_0001.JPG": 3_000_000})
    big = hw.add_makers_disk("sdt1", label="Busy Passport", files={"WD Discovery/backup.bin": 5 * 1024 ** 3})

    def row(kname):
        return db.fetch_one(worker.conn, "SELECT * FROM attached_device WHERE kname=?", (kname,))

    run_until(worker, lambda: all(row(k) and row(k)["match_state"] == "new" for k in (stick, shop, full, big)),
              timeout=20)
    c = logged_in(app, cfg)
    devs = {d["kname"]: d for d in c.get("/api/status").json()["devices"]}
    d = devs[shop]
    assert not d["blank"] and not d["usable"] and not d["why_not"]
    assert d["erase"]["found"] == ["WD Discovery/", "Autorun.inf", "Install WD Discovery for Mac.dmg",
                                   "Install WD Discovery for Windows.exe", "Warranty.pdf"]
    # Old photos, or more than a maker's software takes: never offered, and the card says why.
    assert devs[full]["erase"] is None and devs[full]["own_files"] and "files of its own (Photos/" in devs[full]["why_not"]
    assert devs[big]["erase"] is None and "more than a maker's software takes" in devs[big]["why_not"]
    assert devs[stick]["erase"] is None and devs[stick]["own_files"] and not devs[shop]["own_files"]

    def wipe(kname, label="Archive", confirm=None, role="destination", expect=None):
        dd = devs[kname]
        return c.post(f"/api/devices/{kname}/erase", headers=H, json={
            "label": label, "confirm": label if confirm is None else confirm, "role": role,
            "expect": expect if expect is not None else {"uuid": dd["uuid"], "listing_hash": dd["listing_hash"]}})

    assert wipe(full).status_code == 409 and wipe(stick).status_code == 409
    assert wipe(shop, role="mirror").status_code == 409             # the second copy needs an archive disk first
    assert wipe(shop, confirm="archive").status_code == 400
    assert wipe(shop, expect={"uuid": "X", "listing_hash": "Y"}).status_code == 409
    # The destination button isn't the way for it: it isn't blank.
    r = c.post(f"/api/devices/{shop}/destination", headers=H, json={"label": "Archive", "confirm": "Archive"})
    assert r.status_code == 409
    # The worker checks again, on what the drive holds now: a file added meanwhile stops it.
    (hw.drive_dir(shop) / "notes.txt").write_text("mine")
    assert wipe(shop).status_code == 200
    worker.tick()
    assert row(shop)["match_state"] == "error" and "changed since you looked" in row(shop)["mount_error"]
    assert not [x for x in worker.helper.calls if x[0] == "erase_disk"]
    (hw.drive_dir(shop) / "notes.txt").unlink()
    c.post(f"/api/devices/{shop}/retry", headers=H)
    run_until(worker, lambda: row(shop) and row(shop)["match_state"] == "new", timeout=20)
    devs = {d["kname"]: d for d in c.get("/api/status").json()["devices"]}
    # Even past the page, a drive with files of its own isn't erased.
    info = json.loads(row(full)["info"])
    info.update(requested_label="Archive", requested_role="destination")
    worker.conn.execute("UPDATE attached_device SET match_state='erase_requested', info=? WHERE kname=?",
                        (json.dumps(info), full))
    worker.tick()
    assert row(full)["match_state"] == "error" and "files of its own" in row(full)["mount_error"]
    assert (hw.drive_dir(full) / "Photos/IMG_0001.JPG").exists()
    # Erased, formatted, and registered as archive disk 1 under the name typed.
    assert wipe(shop, label="Archive 1").status_code == 200
    run_until(worker, lambda: row(shop) and row(shop)["match_state"] == "destination", timeout=20)
    vol = db.fetch_one(worker.conn, "SELECT * FROM volume WHERE role='destination'")
    assert vol["label"] == "Archive 1" and vol["set_no"] == 1 and vol["fs_type"] == "ntfs"
    assert [x[0] for x in worker.helper.calls if x[0] in ("erase_disk", "register_destination")] == \
        ["erase_disk", "register_destination"]
    assert not any(hw.drive_dir(shop).iterdir()) or not (hw.drive_dir(shop) / "WD Discovery").exists()
    kinds = [r[0] for r in worker.conn.execute("SELECT code FROM event ORDER BY id")]
    assert "disk_erased" in kinds and "destination_registered" in kinds
    assert not worker.conn.execute("SELECT 1 FROM meta WHERE key LIKE 'erased:%'").fetchone()


def test_an_erase_that_did_not_finish_can_be_finished_from_the_card(app, cfg, worker, dataset):
    """Formatting a 4 TB WD Elements drive ran past the helper's time limit and was stopped, which
    left the drive with no filesystem. Its card says so (it isn't just "Not readable") and
    finishing the erase makes it the archive disk asked for. The worker isn't held up meanwhile."""
    hw = worker.probe.hw
    for k in list(hw.devices):
        hw.unplug(k)
    shop = hw.add_makers_disk("sdv1", label="Elements")

    def row(kname):
        return db.fetch_one(worker.conn, "SELECT * FROM attached_device WHERE kname=?", (kname,))

    run_until(worker, lambda: row(shop) and row(shop)["match_state"] == "new", timeout=20)
    c = logged_in(app, cfg)
    d = next(d for d in c.get("/api/status").json()["devices"] if d["kname"] == shop)
    hw.erase_fail = "formatting it as NTFS didn't finish in 60 minutes, so it was stopped."
    r = c.post(f"/api/devices/{shop}/erase", json={"label": "Archive 1", "confirm": "Archive 1", "role": "destination",
                                                   "expect": {"uuid": d["uuid"], "listing_hash": d["listing_hash"]}},
               headers=H)
    assert r.status_code == 200
    run_until(worker, lambda: row(shop) and row(shop)["match_state"] == "erase_failed", timeout=20)
    d = next(d for d in c.get("/api/status").json()["devices"] if d["kname"] == shop)
    assert d["erase_attempt"]["label"] == "Archive 1" and d["erase_attempt"]["role"] == "destination"
    assert "didn't finish in 60 minutes" in d["erase_attempt"]["error"] and not d["erase"]
    assert "erase_failed" in [r[0] for r in worker.conn.execute("SELECT code FROM event")]
    # Still the same after more looks: the card doesn't fall back to "Not readable".
    for _ in range(3):
        worker.tick()
    assert row(shop)["match_state"] == "erase_failed"
    assert c.post(f"/api/devices/{shop}/erase", json={}, headers=H).status_code == 409   # not a new drive now

    hw.erase_fail = None
    assert c.post(f"/api/devices/{shop}/finish-erase", headers=H).status_code == 200
    run_until(worker, lambda: row(shop) and row(shop)["match_state"] == "destination", timeout=20)
    vol = db.fetch_one(worker.conn, "SELECT * FROM volume WHERE role='destination'")
    assert vol["label"] == "Archive 1" and vol["set_no"] == 1
    assert [x[0] for x in worker.helper.calls if x[0] in ("erase_disk", "finish_erase", "register_destination")] == \
        ["erase_disk", "finish_erase", "register_destination"]
    assert not worker.conn.execute("SELECT 1 FROM meta WHERE key LIKE 'erase_attempt:%' OR key LIKE 'erased:%'").fetchone()
    assert c.post(f"/api/devices/{shop}/finish-erase", headers=H).status_code == 409


def test_finishing_an_erase_is_only_offered_for_a_disk_archivist_started_erasing(app, cfg, worker, dataset):
    """A drive with no filesystem that Archivist never touched (a damaged one, say) is only
    "Not readable": its card never offers to erase it, and the helper wouldn't."""
    hw = worker.probe.hw
    for k in list(hw.devices):
        hw.unplug(k)
    k = hw.add_makers_disk("sdw1", label="Mystery")
    hw.wipe(k)

    def row():
        return db.fetch_one(worker.conn, "SELECT * FROM attached_device WHERE kname=?", (k,))

    run_until(worker, lambda: row() and row()["match_state"] == "unsupported", timeout=20)
    c = logged_in(app, cfg)
    assert c.post(f"/api/devices/{k}/finish-erase", headers=H).status_code == 409
    worker.conn.execute("UPDATE attached_device SET match_state='erase_requested', info=json_set(info, '$.finish', 1, "
                        "'$.requested_label', 'Archive') WHERE kname=?", (k,))
    run_until(worker, lambda: row()["match_state"] == "error", timeout=20)
    assert "no record of starting to erase" in row()["mount_error"]
    assert not any(x[0] == "finish_erase" for x in worker.helper.calls)


def test_archive_and_second_copy_disks_are_registered(app, cfg, worker, dataset):
    hw = worker.probe.hw
    for k in list(hw.devices):
        hw.unplug(k)
    dest, mirror, third = hw.add_blank_disk("sdz1"), hw.add_blank_disk("sdy1"), hw.add_blank_disk("sdx1")

    def state(kname):
        row = db.fetch_one(worker.conn, "SELECT match_state FROM attached_device WHERE kname=?", (kname,))
        return row and row["match_state"]

    run_until(worker, lambda: all(state(k) == "new" for k in (dest, mirror, third)), timeout=20)
    c = logged_in(app, cfg)

    def register(kname, label, role):
        return c.post(f"/api/devices/{kname}/destination", json={"label": label, "confirm": label, "role": role}, headers=H)

    r = register(mirror, "Archive copy", "mirror")
    assert r.status_code == 409 and "archive disk first" in r.json()["error"]
    assert register(mirror, "Archive copy", "spare").status_code == 400
    assert register(dest, "Archive", "destination").status_code == 200
    run_until(worker, lambda: state(dest) == "destination", timeout=20)
    assert register(third, "Archive", "mirror").status_code == 409          # the name is taken
    assert register(mirror, "Archive copy", "mirror").status_code == 200
    run_until(worker, lambda: state(mirror) == "mirror", timeout=20)
    # More disks of either kind join their set, numbered.
    assert register(third, "Archive copy 2", "mirror").status_code == 200
    run_until(worker, lambda: state(third) == "mirror", timeout=20)

    o = c.get("/api/archive").json()
    assert [(d["role"], d["set_no"]) for d in o["disks"]] == [("destination", 1), ("mirror", 1), ("mirror", 2)]
    assert o["has_mirror"] and all(d["connected"] for d in o["disks"])
    assert o["disks"][2]["name"] == "second-copy disk 2 “Archive copy 2”"
    drives = c.get("/api/drives").json()
    assert {d["state"] for d in drives["devices"] if d["kname"] in (dest, mirror, third)} == {"destination", "mirror"}
    vid = next(d["volume_id"] for d in o["disks"] if d["role"] == "destination")
    # Dry run is on: checking only reads, so it's allowed; anything that writes waits.
    assert c.post("/api/archive/mirror", headers=H).status_code == 409
    assert c.post(f"/api/archive/{vid}/purge", json={"confirm": "Archive"}, headers=H).status_code == 409
    assert c.post(f"/api/archive/{vid}/check", headers=H).status_code == 200
    assert c.get("/api/archive/999/problems").status_code == 404


def test_spa_fallback_and_api_404(app, cfg):
    set_pw(cfg)
    c = client(app)
    r = c.get("/drives/12")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert logged_in(app, cfg).get("/api/nope").status_code == 404
    assert c.get("/../../etc/passwd").status_code in (200, 404)
    assert "root:" not in c.get("/..%2f..%2fetc/passwd").text


def test_dev_plug_endpoints(app, cfg, dataset):
    c = logged_in(app, cfg)
    drives = c.get("/api/dev/drives").json()["drives"]
    k = drives[0]["kname"]
    assert c.post(f"/api/dev/drives/{k}/unplug", headers=H).status_code == 200
    assert not next(d for d in c.get("/api/dev/drives").json()["drives"] if d["kname"] == k)["attached"]


def test_health_page_previews_and_file_health(app, cfg, worker, dataset):
    from tests.test_integrity import scan
    scan(worker, dataset, ("ext4usb",))
    c = logged_in(app, cfg)
    h = c.get("/api/health").json()
    assert h["grade"] == "corrupt" and h["counts"]["by_grade"]["corrupt"]["files"] >= 13
    assert h["counts"]["by_group"]["photos"]["corrupt"] >= 7
    item = next(i for i in h["items"] if i["name"] == "IMG_0405.JPG")
    assert item["word"] == "Damaged" and "missing" in item["summary"] and item["copies"][0]["label"] == "ext4usb"
    # Its preview shows the damage; previews are addressed by content hash only.
    r = c.get(f"/api/preview/{item['hex']}/preview")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg" and "immutable" in r.headers["cache-control"]
    assert c.get(f"/api/preview/{item['hex']}/clip").status_code == 404
    for bad in ("%2e%2e%2f%2e%2e%2fcatalog.db", "ABCDEF" * 10 + "abcd", item["hex"][:-1]):
        assert c.get(f"/api/preview/{bad}/thumb").status_code == 404
    assert c.get(f"/api/preview/{item['hex']}/%2e%2e").status_code == 404
    suspect = c.get("/api/health", params={"grade": "suspect", "group": "documents"}).json()
    assert {i["name"] for i in suspect["items"]} == {"cut off.pdf"}
    # The file sheet carries the grade, reasons and photo details.
    d = c.get(f"/api/files/{item['file_id']}").json()
    assert d["health"]["grade"] == "corrupt" and d["health"]["reasons"][0]["code"] == "TRUNCATED"
    assert d["health"]["meta"]["make"] == "Canon"
    # Search, browse and drive cards show health too.
    f = c.get("/api/search", params={"q": "IMG_0405", "type": "files"}).json()["files"][0]
    assert f["health"] == "corrupt" and f["thumb"] and f["health_why"]
    card = next(x for x in c.get("/api/drives").json()["drives"] if x["label"] == "ext4usb")
    assert card["checks"]["corrupt"] >= 13
    assert c.get("/api/status").json()["health"]["by_grade"]["corrupt"]["files"] >= 13


def test_duplicates_api(app, cfg, worker, dataset):
    from tests.test_scan_e2e import scan_everything
    scan_everything(worker, dataset)
    run_until(worker, lambda: jobs_idle(worker.conn) and not worker.threads, timeout=300)
    c = logged_in(app, cfg)
    s = c.get("/api/duplicates").json()
    assert s["status"]["up_to_date"] and not s["status"]["running"]
    assert s["exact"]["groups"] > 20 and s["folders"]["groups"] >= 4 and s["photos"]["near_photo"]["groups"] >= 8
    ex = c.get("/api/duplicates/exact", params={"limit": 5}).json()
    assert ex["items"][0]["copies"] >= 2 and ex["items"][0]["extra_bytes"] >= ex["items"][-1]["extra_bytes"]
    folders = c.get("/api/duplicates/folders").json()["items"]
    work = next(g for g in folders if g["label"] == "renamed")
    assert {m["label"] for m in work["members"]} == {"wd2014", "seagate2012"} and len(work["members"]) == 3
    cmp = c.get(f"/api/duplicates/folders/{work['id']}").json()
    assert cmp["same"]["files"] == 24 and cmp["differences_total"] == 0 and cmp["renamed_total"] == 24
    hol = next(g for g in folders if "Holiday 2010" in g["explanation"])
    cmp = c.get(f"/api/duplicates/folders/{hol['id']}").json()
    assert cmp["differences_total"] == 3 and all(None in d["in"] for d in cmp["differences"])
    photos = c.get("/api/duplicates/photos", params={"kind": "near_photo"}).json()["items"]
    email = next(g for g in photos if any("for email" in p["path"] for m in g["members"] for p in m["places"]))
    assert email["confidence"] == "high" and {m["role"] for m in email["members"]} == {"best", "smaller"}
    assert c.get("/api/duplicates/photos", params={"kind": "burst"}).json()["items"][0]["members"][0]["role"] == "burst"
    libs = c.get("/api/duplicates/libraries").json()["items"]
    photo_lib = next(i for i in libs if i["label"] == "lacie" and i["kind"] == "photos_library")
    assert photo_lib["identical_copies"] and photo_lib["also_outside"]["files"] == 5
    # The file sheet shows the unit and the other versions.
    f = c.get("/api/search", params={"q": "IMG_3001.DNG", "type": "files"}).json()["files"][0]
    d = c.get(f"/api/files/{f['id']}").json()
    assert d["unit"]["kind"] == "raw_jpeg" and len(d["unit"]["members"]) == 3 and d["category"] == "photo"
    f = c.get("/api/search", params={"q": "holiday.jpg", "type": "files"}).json()["files"][0]
    d = c.get(f"/api/files/{f['id']}").json()
    assert d["similar"][0]["kind"] == "downscaled" and d["similar"][0]["better"] == "other"
    # Browse marks folders that exist elsewhere; the analyze button queues a run.
    vid = next(x["id"] for x in c.get("/api/drives").json()["drives"] if x["label"] == "wd2014")
    root = c.get("/api/browse", params={"volume_id": vid}).json()
    assert next(x for x in root["folders"] if x["name"] == "Work")["duplicate"]["others"] == 2
    assert c.post("/api/analyze", headers=H).json()["job_id"]
    # Home's next step points at the duplicates and says how many damaged files have a healthy version.
    nxt = c.get("/api/status").json()["next_step"]
    assert nxt["href"] == "/duplicates" and "a healthy version of" in nxt["text"], nxt


def test_folder_compare_rolls_up_whole_folders(app, cfg, worker, dataset):
    """A folder only one copy has is one row, not a row per file."""
    from archivist.web.duplicates import _roll_up
    members = [{"path": "Pictures", "volume_id": 1}, {"path": "Backup/Pictures", "volume_id": 2}]
    differ = [{"size": 10, "in": [f"Italy/IMG_{i}.JPG", None], "file_id": i, "hex": None, "thumb": False} for i in range(30)]
    differ += [{"size": 5, "in": [None, "notes.txt"], "file_id": 99, "hex": None, "thumb": False},
               {"size": 7, "in": ["Mixed/a.jpg", None], "file_id": 100, "hex": None, "thumb": False},
               {"size": 7, "in": [None, "Mixed/b.jpg"], "file_id": 101, "hex": None, "thumb": False}]
    rows = _roll_up(worker.conn, members, differ)
    folder = next(r for r in rows if r.get("folder"))
    assert folder["folder"] == "Italy" and folder["files"] == 30 and folder["size"] == 300 and folder["in"] == ["Italy", None]
    assert [r.get("file_id") for r in rows if not r.get("folder")] == [99, 100, 101]


def test_tag_source_endpoint_checks_the_song_and_version(app, cfg):
    c = logged_in(app, cfg)
    r = c.post("/api/music/tag-source", json={"content_id": "x"}, headers=H)
    assert r.status_code == 400
    r = c.post("/api/music/tag-source", json={"content_id": 12345, "donor": 0}, headers=H)
    assert r.status_code == 409 and "no other versions" in r.json()["error"]
    assert c.post("/api/music/tag-source", json={"content_id": 1, "donor": None}).status_code == 403  # no CSRF header
    assert c.get("/api/review/groups/12345/tags").status_code == 404                       # no such song group
