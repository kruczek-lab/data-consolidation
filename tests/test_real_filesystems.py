"""Real filesystems on loop devices: the whole read-only stack, end to end.

Needs root, loop devices and the mkfs tools, so it's skipped elsewhere. On the
Archivist box you can run it from the repository with:

    sudo .venv/bin/python -m pytest tests/test_real_filesystems.py -v

Each image is filled from the simulated drives, its SHA-256 is recorded, then the real
worker (real lsblk probe, real root helper, real mount commands) registers and scans it.
Afterwards every image must be byte-for-byte unchanged.
"""

import hashlib
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from archivist import db
from archivist.catalog import NOT_CONTENT
from archivist.config import Config
from archivist.devices.probe import Probe
from archivist.helper.client import HelperClient
from archivist.helper.service import HelperError, HelperService
from archivist.jobs.queue import queue_job
from archivist.worker import Worker
from tests.conftest import Notes, jobs_idle, run_until

FILESYSTEMS = {
    # fs: (mkfs command, kernel/fuse requirement, dataset drive to copy)
    "ext4": (["mkfs.ext4", "-q", "-F"], "ext4", "wd2014"),
    "ntfs": (["mkfs.ntfs", "-q", "-F", "-Q"], "fuseblk", "lacie"),
    "vfat": (["mkfs.vfat", "-F", "32"], "vfat", "seagate2012"),
    "exfat": (["mkfs.exfat"], "exfat", "kingston"),
    "hfsplus": (["mkfs.hfsplus"], "hfsplus", "macbook"),
}


def _kernel_has(fs: str) -> bool:
    try:
        return any(line.split()[-1] == fs for line in Path("/proc/filesystems").read_text().splitlines())
    except OSError:
        return False


def _available(fs: str) -> bool:
    mkfs, need, _ = FILESYSTEMS[fs]
    tools = shutil.which(mkfs[0]) and (fs != "ntfs" or shutil.which("ntfs-3g"))
    return bool(tools) and _kernel_has(need)


pytestmark = [
    pytest.mark.root,
    pytest.mark.skipif(os.geteuid() != 0 or not Path("/dev/loop-control").exists() or not shutil.which("losetup"),
                       reason="needs root and loop devices"),
]


def sh(*cmd, check=True):
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def make_image(tmp: Path, fs: str, source_dir: Path, size_mb: int = 96) -> Path:
    """Create a filesystem image and copy a simulated drive into it."""
    img = tmp / f"{fs}.img"
    with open(img, "wb") as f:
        f.truncate(size_mb << 20)
    sh(*FILESYSTEMS[fs][0], str(img))
    loop = sh("losetup", "-f", "--show", str(img)).stdout.strip()
    sh("blockdev", "--setrw", loop)          # loop devices get reused; clear any old read-only flag
    mnt = tmp / f"fill-{fs}"
    mnt.mkdir()
    try:
        if fs == "ntfs":
            sh("ntfs-3g", loop, str(mnt))
        else:
            sh("mount", loop, str(mnt))

        def skip(d, names):
            return [n for n in names if stat.S_ISFIFO(os.lstat(os.path.join(d, n)).st_mode)]

        shutil.copytree(source_dir, mnt, symlinks=fs in ("ext4", "ntfs", "hfsplus"), dirs_exist_ok=True, ignore=skip)
    finally:
        sh("umount", str(mnt), check=False)
        sh("losetup", "-d", loop, check=False)
    return img


class LocalHelper(HelperClient):
    """The real root helper, called in-process instead of over its socket."""

    def __init__(self, service: HelperService):
        self.service = service

    def call(self, cmd, **args):
        resp = self.service.handle({"cmd": cmd, "args": args})
        if not resp["ok"]:
            raise HelperError(resp["error"])
        return resp["result"]


def test_plain_read_only_mount_writes_but_ours_does_not(tmp_path):
    """The reason for `noload` and the kernel read-only flag, demonstrated."""
    if not _available("ext4") or not shutil.which("debugfs"):
        pytest.skip("ext4 tools not available")
    img = tmp_path / "dirty.img"
    with open(img, "wb") as f:
        f.truncate(64 << 20)
    sh("mkfs.ext4", "-q", "-F", str(img))
    sh("debugfs", "-w", "-R", "feature needs_recovery", str(img))   # as if unplugged mid-write
    control = tmp_path / "control.img"
    shutil.copy(img, control)
    mnt = tmp_path / "m"
    mnt.mkdir()

    # Control: an ordinary `mount -o ro` on a writable device replays the journal.
    before = sha(control)
    loop = sh("losetup", "-f", "--show", str(control)).stdout.strip()
    sh("blockdev", "--setrw", loop)
    sh("mount", "-o", "ro", loop, str(mnt))
    sh("umount", str(mnt))
    sh("losetup", "-d", loop)
    assert sha(control) != before, "expected the control mount to modify the image"

    # Archivist's way: kernel read-only flag, then ro + noload.
    before = sha(img)
    loop = sh("losetup", "-f", "--show", str(img)).stdout.strip()
    sh("blockdev", "--setro", loop)
    refused = sh("mount", "-o", "ro", loop, str(mnt), check=False)
    assert refused.returncode != 0                    # the kernel flag blocks the replay
    sh("mount", "-o", "ro,noload", loop, str(mnt))
    sh("umount", str(mnt))
    sh("losetup", "-d", loop)
    assert sha(img) == before


@pytest.mark.parametrize("fs", list(FILESYSTEMS))
def test_full_scan_of_a_real_filesystem_changes_nothing(tmp_path, dataset, fs):
    if not _available(fs):
        pytest.skip(f"{fs} isn't available in this kernel or the tools are missing")
    drive = FILESYSTEMS[fs][2]
    img = make_image(tmp_path, fs, dataset.drive_path(drive))
    if fs == "ext4":
        sh("debugfs", "-w", "-R", "feature needs_recovery", str(img), check=False)
    before = sha(img)

    cfg = Config(data_dir=tmp_path / "data", etc_dir=tmp_path / "etc", source_root=tmp_path / "src",
                 dest_root=tmp_path / "dest", helper_socket=tmp_path / "h.sock")
    cfg.ensure_dirs()
    service = HelperService(cfg)
    worker = Worker(cfg, probe=Probe(), helper=LocalHelper(service), poll=0.05, notifier=Notes())
    loop = sh("losetup", "-r", "-f", "--show", str(img)).stdout.strip()   # how you attach a ddrescue image
    kname = os.path.basename(loop)
    try:
        worker.tick()
        row = db.fetch_one(worker.conn, "SELECT * FROM attached_device WHERE kname=?", (kname,))
        assert row is not None, "the probe didn't see the loop device"
        assert row["match_state"] == "new", row["mount_error"]
        assert Path(f"/sys/class/block/{kname}/ro").read_text().strip() == "1"
        mount_line = next(l for l in Path("/proc/self/mountinfo").read_text().splitlines() if f" {row['mount_path']} " in l)
        assert " ro," in f" {mount_line.split()[5]}," or mount_line.split()[5].startswith("ro")
        info = json.loads(row["info"])
        vid = worker.conn.execute(
            "INSERT INTO volume (label, fs_type, fs_uuid, size_bytes, fingerprint, created_at) VALUES (?,?,?,?,?,?)",
            (f"{fs} image", info["fstype"], info["uuid"], info["size"], json.dumps(info.get("fingerprint") or {}),
             "2026-01-01T00:00:00+00:00")).lastrowid
        worker.conn.execute("UPDATE attached_device SET match_state='link_requested', volume_id=? WHERE kname=?", (vid, kname))
        worker.tick()
        queue_job(worker.conn, "inventory", vid, then_kind="hash")
        run_until(worker, lambda: jobs_idle(worker.conn) and not worker.threads and worker.conn.execute(
            "SELECT count(*) FROM job WHERE kind='hash' AND state='done'").fetchone()[0] == 1, timeout=180)

        # Every regular file the scan should see was cataloged with the right hash.
        got = {}
        for r in db.fetch_all(worker.conn, "SELECT f.name_raw, f.flags, d.path_raw, c.blake3 FROM file f JOIN dir d ON "
                                           "d.id=f.dir_id LEFT JOIN content c ON c.id=f.content_id WHERE f.volume_id=?", (vid,)):
            rel = os.fsdecode(r["path_raw"] + b"/" + r["name_raw"] if r["path_raw"] else r["name_raw"])
            got[rel] = r
        missing, wrong = [], []
        for e in dataset.entries_for(drive):
            if e.type != "file" or e.expect != "catalog":
                continue
            r = got.get(e.path)
            if r is None:
                # FAT and exFAT can't store some names; those files never made it into the image.
                if fs in ("vfat", "exfat") and not (dataset.drive_path(drive) / e.path).exists():
                    continue
                missing.append(e.path)
            elif r["flags"] & NOT_CONTENT or r["blake3"] is None or r["blake3"].hex() != e.blake3:
                wrong.append(e.path)
        assert not missing and not wrong, f"missing={missing[:5]} wrong={wrong[:5]}"
    finally:
        for r in db.fetch_all(worker.conn, "SELECT mount_path FROM attached_device WHERE mount_path IS NOT NULL"):
            if r["mount_path"].startswith(str(cfg.source_root)):
                sh("umount", r["mount_path"], check=False)
        sh("losetup", "-d", loop, check=False)
        worker.stopping.set()
    assert sha(img) == before, f"the {fs} image changed during the scan"
