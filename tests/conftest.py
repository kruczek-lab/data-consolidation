import json
import os
import shutil
import stat
import time
from pathlib import Path

import pytest

from archivist import db
from archivist.config import Config
from archivist.testdata import generator


@pytest.fixture(scope="session")
def dataset_template(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("template") / "ds"
    generator.generate(root, seed=1, scale=1)
    return root


@pytest.fixture
def dataset(dataset_template, tmp_path) -> generator.Dataset:
    """A fresh copy of the simulated drives for each test (tests unplug drives)."""
    return copy_dataset(dataset_template, tmp_path / "ds")


def copy_dataset(template: Path, root: Path) -> generator.Dataset:
    def skip_fifos(d, names):
        return [n for n in names if stat.S_ISFIFO(os.lstat(os.path.join(d, n)).st_mode)]

    shutil.copytree(template, root, symlinks=True, ignore=skip_fifos)
    # copytree turns the FIFO into nothing and hard links into copies: recreate both.
    special = root / "drives/ext4usb/special/pipe"
    if not special.exists():
        special.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(special)
    links = root / "drives/ext4usb/links"
    (links / "a_hardlink.txt").unlink(missing_ok=True)
    os.link(links / "a.txt", links / "a_hardlink.txt")
    return generator.load(root)


@pytest.fixture
def cfg(tmp_path, dataset) -> Config:
    c = Config(data_dir=tmp_path / "data", etc_dir=tmp_path / "etc", source_root=dataset.drives_dir,
               dest_root=dataset.root / "destination", fake_devices=dataset.root,
               helper_socket=tmp_path / "helper.sock")
    c.ensure_dirs()
    return c


class Notes(list):
    def __call__(self, kind, title, msg):
        self.append((kind, title, msg))


@pytest.fixture
def worker(cfg):
    from archivist.worker import Worker
    w = Worker(cfg, poll=0.05, notifier=Notes())
    w.recover()
    yield w
    w.stopping.set()
    for t in list(w.threads.values()):
        t.join(10)


def run_until(worker, predicate, timeout=60.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        worker.tick()
        if predicate():
            return True
        time.sleep(interval)
    raise AssertionError("timed out waiting for condition")


def jobs_idle(conn):
    return conn.execute("SELECT count(*) FROM job WHERE state IN ('queued', 'running')").fetchone()[0] == 0


def register_attached(worker, codepages=None):
    """Name every newly attached simulated drive after its dataset directory."""
    hw_devices = {d["kname"]: d for d in json.loads((worker.cfg.fake_devices / "devices.json").read_text())}
    conn = worker.conn
    worker.tick()
    ids = {}
    for row in db.fetch_all(conn, "SELECT * FROM attached_device WHERE match_state IN ('new', 'ambiguous')"):
        drive = hw_devices[row["kname"]]["drive"]
        info = json.loads(row["info"])
        fp = info.get("fingerprint") or {}
        cur = conn.execute("INSERT INTO volume (label, fs_type, fs_uuid, size_bytes, fingerprint, codepage, created_at) "
                           "VALUES (?,?,?,?,?,?,?)", (drive, info["fstype"], info["uuid"], info["size"], json.dumps(fp),
                                                       (codepages or {}).get(drive), "2026-01-01T00:00:00+00:00"))
        conn.execute("UPDATE attached_device SET match_state='link_requested', volume_id=? WHERE kname=?",
                     (cur.lastrowid, row["kname"]))
        ids[drive] = cur.lastrowid
    worker.tick()
    return ids
