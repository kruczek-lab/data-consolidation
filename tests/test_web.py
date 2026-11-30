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


def test_dry_run_cannot_be_switched_off_yet(app, cfg):
    c = logged_in(app, cfg)
    r = c.patch("/api/settings", json={"dry_run": False}, headers=H)
    assert r.status_code == 400 and "approved" in r.json()["error"]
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


def test_destination_needs_typed_confirmation(app, cfg, worker, dataset):
    hw = FakeHardware(dataset.root)
    for k in hw.devices:
        hw.unplug(k)
    hw.plug(hw.by_drive("kingston"))
    worker.tick()
    c = logged_in(app, cfg)
    dev = next(d for d in c.get("/api/status").json()["devices"] if d["state"] == "new")
    r = c.post(f"/api/devices/{dev['kname']}/destination", json={"label": "Archive", "confirm": "archive"}, headers=H)
    assert r.status_code == 400
    r = c.post(f"/api/devices/{dev['kname']}/destination", json={"label": "Archive", "confirm": "Archive"}, headers=H)
    assert r.status_code == 200
    worker.tick()
    row = db.fetch_one(worker.conn, "SELECT match_state, mount_error FROM attached_device WHERE kname=?", (dev["kname"],))
    # A FAT32 stick is refused as a destination: NTFS or ext4 only.
    assert row["match_state"] == "error" and "NTFS" in row["mount_error"]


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
