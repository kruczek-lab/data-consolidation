import gzip
import json
import sqlite3

import pytest

from archivist import db, settings
from archivist.backup import backup_catalog
from archivist.doctor import Doctor
from archivist.notify import Notifier, _header
from archivist.devices.fake import FakeHardware
from tests.conftest import register_attached, run_until


def test_backup_is_valid_and_rotates(cfg):
    conn = db.open_catalog(cfg.db_path)
    conn.execute("INSERT INTO volume (label, created_at) VALUES ('x', 'now')")
    settings.put(conn, "backup_keep", 2)
    for _ in range(3):
        msg = backup_catalog(cfg, conn)
        assert "to the SSD" in msg
        import time
        time.sleep(1.05)   # one-second timestamps in the file names
    files = sorted(cfg.backup_dir.glob("catalog-*.db.gz"))
    assert len(files) == 2
    raw = gzip.decompress(files[-1].read_bytes())
    restored = cfg.data_dir / "restored.db"
    restored.write_bytes(raw)
    c2 = sqlite3.connect(restored)
    assert c2.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert c2.execute("SELECT label FROM volume").fetchone()[0] == "x"
    assert not list(cfg.backup_dir.glob(".*partial*"))


def test_backup_goes_to_destination_when_connected(cfg, worker, dataset):
    conn = worker.conn
    dest = dataset.root / "destination"
    dest.mkdir()
    conn.execute("INSERT INTO attached_device (kname, dev_path, info, match_state, mount_path, first_seen, updated_at) "
                 "VALUES ('sdk1', '/dev/sdk1', '{}', 'destination', ?, 'now', 'now')", (str(dest),))
    msg = backup_catalog(cfg, conn)
    assert "the destination drive" in msg
    assert list((dest / "_Archivist/catalog-backups").glob("catalog-*.db.gz"))


def test_nightly_backup_is_scheduled(worker, dataset):
    hw = FakeHardware(dataset.root)
    hw.plug(hw.by_drive("kingston"))
    register_attached(worker)
    run_until(worker, lambda: worker.conn.execute("SELECT count(*) FROM job WHERE kind='backup' AND state='done'").fetchone()[0])
    assert worker.conn.execute("SELECT value FROM meta WHERE key='last_backup_at'").fetchone()


def test_doctor_on_a_configured_system(tmp_path, cfg):
    cfg.fake_devices = None
    root = tmp_path / "root"
    for p, text in {"etc/udev/rules.d/61-archivist-readonly.rules": "x", "usr/local/lib/archivist/archivist-ro": "#!/bin/sh",
                    "etc/mdadm/mdadm.conf": "AUTO -all\n", "etc/updatedb.conf": 'PRUNEPATHS="/tmp /srv/archivist"\n',
                    "etc/udev/rules.d/62-archivist-usb-power.rules": "x",
                    "proc/self/mountinfo": "36 35 8:17 / /srv/archivist/src/sdb1 ro,nosuid,nodev,noexec shared:1 - fuseblk /dev/sdb1 ro\n",
                    "sys/class/block/sdb1/ro": "1\n", "sys/class/block/sdb/ro": "1\n"}.items():
        f = root / p
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
    (root / "usr/local/lib/archivist/archivist-ro").chmod(0o755)
    cfg.etc_dir.mkdir(parents=True, exist_ok=True)
    cfg.writable_disks_file.write_text("ptuuid=aa size=1\n")
    cfg.source_root = root / "srv/archivist/src"
    conn = db.open_catalog(cfg.db_path)
    conn.execute("INSERT INTO attached_device (kname, dev_path, disk_kname, info, match_state, first_seen, updated_at) "
                 "VALUES ('sdb1', '/dev/sdb1', 'sdb', '{}', 'matched', 'now', 'now')")
    results = {r["id"]: r for r in Doctor(cfg, conn, root=str(root)).run()}
    for key in ("udev_rule", "allowlist", "source_ro", "raid", "updatedb", "usb_power", "shares"):
        assert results[key]["status"] == "ok", results[key]
    (root / "sys/class/block/sdb1/ro").write_text("0\n")
    results = {r["id"]: r for r in Doctor(cfg, conn, root=str(root)).run()}
    assert results["source_ro"]["status"] == "fail"
    (root / "etc/mdadm/mdadm.conf").write_text("ARRAY /dev/md0\n")
    assert {r["id"]: r for r in Doctor(cfg, conn, root=str(root)).run()}["raid"]["status"] == "warn"


def test_notifier_respects_settings(cfg):
    conn = db.open_catalog(cfg.db_path)
    sent = []
    n = Notifier(cfg.db_path, sender=lambda url, title, msg, **kw: sent.append((url, title, msg, kw)) or (True, ""))
    n("scan_finished", "Done", "x")
    settings.put(conn, "ntfy_url", "https://ntfy.sh/topic-xyz")
    n("scan_finished", "WD 2014: scan finished", "All done")
    import time
    time.sleep(0.2)
    assert len(sent) == 1 and sent[0][0] == "https://ntfy.sh/topic-xyz"
    settings.put(conn, "notify", {"scan_finished": False, "drive_disconnected": True, "drive_errors": True, "backup_failed": True})
    n("scan_finished", "x", "y")
    time.sleep(0.2)
    assert len(sent) == 1


def test_non_ascii_titles_are_encoded():
    assert _header("plain") == "plain"
    assert _header("“WD” unplugged").startswith("=?UTF-8?B?")


@pytest.mark.parametrize("key,value", [("dry_run", False), ("hash_mode", "fast"), ("ntfy_url", "ftp://x"),
                                       ("backup_hour", 25), ("home_tz", "Mars/Olympus")])
def test_settings_validation_rejects(key, value):
    with pytest.raises(Exception):
        settings.validate_update(key, value)


def test_settings_validation_accepts():
    assert settings.validate_update("hash_mode", "smart") == "smart"
    assert settings.validate_update("home_tz", "Europe/London") == "Europe/London"
    assert settings.validate_update("dry_run", True) is True


def test_the_music_layout_is_worked_out_again_in_the_background(worker, monkeypatch):
    """Review reads the Music folder's layout as last worked out and never waits for it; the
    worker works it out again once your choices pause, and not while finding duplicates or
    deciding (those work it out themselves)."""
    import threading
    from archivist import worker as worker_mod
    from archivist.music import layout
    conn = worker.conn

    def changed():
        conn.execute("INSERT INTO meta (key, value) VALUES ('decisions_rev', '1') "
                     "ON CONFLICT(key) DO UPDATE SET value=CAST(value AS INTEGER) + 1")

    def settle():
        t = worker._layout_thread
        if t is not None:
            t.join(30)

    worker.refresh_music_layout()
    assert layout.saved_key(conn) is None            # never worked out: finding duplicates does that first
    layout.ensure(conn)
    assert layout.is_current(conn)
    changed()
    assert not layout.is_current(conn)
    # Choices in quick succession: it waits for a pause.
    for _ in range(3):
        worker.refresh_music_layout()
        changed()
    settle()
    assert not layout.is_current(conn)
    monkeypatch.setattr(worker_mod, "LAYOUT_QUIET_S", 0.0)
    # Not while the duplicates are being decided.
    jid = conn.execute("INSERT INTO job (kind, state, created_at) VALUES ('resolve', 'running', 'now')").lastrowid
    worker.threads[jid] = threading.Thread()
    try:
        for _ in range(3):
            worker.refresh_music_layout()
        settle()
        assert not layout.is_current(conn)
    finally:
        del worker.threads[jid]
    worker.refresh_music_layout()                    # notes the change
    worker.refresh_music_layout()                    # paused long enough
    settle()
    assert layout.is_current(conn)
