"""The safety layers: udev read-only script, helper refusals, mount options, confined I/O."""

import ast
import json
import os
import subprocess
from pathlib import Path

import pytest

from archivist.config import Config
from archivist.helper import mountopts
from archivist.helper.service import HelperError, HelperService
from archivist.safety.io import ConfinedWriter, NotRegularFileError, SourceReader, UnsafePathError

REPO = Path(__file__).resolve().parents[1]
UDEV_SCRIPT = REPO / "deploy/udev/archivist-ro"


# ── udev script ────────────────────────────────────────────────────────────────
def fake_sys(tmp: Path, disks: dict) -> Path:
    """disks: {"sdb": {"size": "1000", "parts": ["sdb1"], "holders": {"sdb1": ["dm-0"]}}}"""
    sysfs = tmp / "sys"
    for disk, spec in disks.items():
        ddir = sysfs / "devices/pci0/usb1" / disk
        ddir.mkdir(parents=True)
        (ddir / "size").write_text(spec["size"])
        (ddir / "holders").mkdir()
        for h in spec.get("holders", {}).get(disk, []):
            (ddir / "holders" / h).write_text("")
        cb = sysfs / "class/block"
        cb.mkdir(parents=True, exist_ok=True)
        (cb / disk).symlink_to(ddir)
        for part in spec.get("parts", []):
            pdir = ddir / part
            pdir.mkdir()
            (pdir / "partition").write_text("1")
            (pdir / "holders").mkdir()
            for h in spec.get("holders", {}).get(part, []):
                (pdir / "holders" / h).write_text("")
            (cb / part).symlink_to(pdir)
    return sysfs


def run_udev(tmp: Path, kname: str, *, ptuuids: dict, allow: str = "", mounts: str = "", swaps: str = "",
             erasing: dict | None = None) -> list[str]:
    bindir = tmp / "bin"
    bindir.mkdir(exist_ok=True)
    log = tmp / "calls.log"
    (bindir / "blockdev").write_text(f'#!/bin/sh\necho "blockdev $*" >> {log}\n')
    cases = "\n".join(f'  *{d}) echo {u} ;;' for d, u in ptuuids.items())
    (bindir / "blkid").write_text(f'#!/bin/sh\nfor last; do :; done\ncase "$last" in\n{cases}\nesac\n')
    (bindir / "logger").write_text("#!/bin/sh\nexit 0\n")
    for f in bindir.iterdir():
        f.chmod(0o755)
    proc = tmp / "proc"
    proc.mkdir(exist_ok=True)
    (proc / "mounts").write_text(mounts)
    (proc / "swaps").write_text(swaps)
    allowf = tmp / "allow"
    allowf.write_text(allow)
    marks = tmp / "run/erasing"
    marks.mkdir(parents=True, exist_ok=True)
    for disk, text in (erasing or {}).items():
        (marks / disk).write_text(text)
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", ARCHIVIST_SYSFS=str(tmp / "sys"),
               ARCHIVIST_PROC=str(proc), ARCHIVIST_DEVDIR="/dev", ARCHIVIST_ALLOWLIST=str(allowf),
               ARCHIVIST_RUNDIR=str(tmp / "run"))
    log.write_text("")
    subprocess.run(["sh", str(UDEV_SCRIPT), kname], env=env, check=True)
    return [ln for ln in log.read_text().splitlines() if ln]


def test_udev_sets_unknown_disks_read_only(tmp_path):
    fake_sys(tmp_path, {"sdb": {"size": "1000", "parts": ["sdb1"]}})
    calls = run_udev(tmp_path, "sdb1", ptuuids={"sdb": "aa-bb"})
    assert calls == ["blockdev --setro /dev/sdb1", "blockdev --setro /dev/sdb"]


def test_udev_leaves_allowlisted_disk_writable(tmp_path):
    fake_sys(tmp_path, {"sdb": {"size": "1000", "parts": ["sdb1"]}})
    calls = run_udev(tmp_path, "sdb1", ptuuids={"sdb": "aa-bb"}, allow="# dest\nptuuid=AA-BB size=1000 # destination\n")
    assert calls == []


def test_udev_allowlist_requires_matching_size(tmp_path):
    fake_sys(tmp_path, {"sdb": {"size": "2000", "parts": ["sdb1"]}})
    calls = run_udev(tmp_path, "sdb1", ptuuids={"sdb": "aa-bb"}, allow="ptuuid=aa-bb size=1000\n")
    assert "blockdev --setro /dev/sdb1" in calls


def test_udev_never_touches_a_disk_in_use(tmp_path):
    fake_sys(tmp_path, {"nvme0n1": {"size": "5000", "parts": ["nvme0n1p1", "nvme0n1p2"]}})
    assert run_udev(tmp_path, "nvme0n1p1", ptuuids={"nvme0n1": "cc"},
                    mounts="/dev/nvme0n1p2 / ext4 rw,relatime 0 0\n") == []
    fake_sys(tmp_path / "b", {"sdc": {"size": "5000", "parts": ["sdc1"], "holders": {"sdc1": ["dm-0"]}}})
    assert run_udev(tmp_path / "b", "sdc", ptuuids={"sdc": "dd"}) == []      # root on LVM/dm
    fake_sys(tmp_path / "c", {"sdd": {"size": "5000", "parts": ["sdd1"]}})
    assert run_udev(tmp_path / "c", "sdd1", ptuuids={"sdd": "ee"}, swaps="/dev/sdd1 partition 100 0 -2\n") == []


def test_udev_read_only_source_mount_is_not_in_use(tmp_path):
    fake_sys(tmp_path, {"sdb": {"size": "1000", "parts": ["sdb1"]}})
    calls = run_udev(tmp_path, "sdb1", ptuuids={"sdb": "ff"},
                     mounts="/dev/sdb1 /srv/archivist/src/sdb1 fuseblk ro,nosuid,nodev 0 0\n")
    assert "blockdev --setro /dev/sdb1" in calls


def test_udev_leaves_a_disk_the_helper_is_erasing_as_it_is(tmp_path):
    """Erasing changes a disk several times, and parted waits for udev after each change, so
    udev keeps running; the helper marks the disk instead, and sets it read-only when done."""
    fake_sys(tmp_path, {"sdb": {"size": "1000", "parts": ["sdb1"]}})
    for kname in ("sdb", "sdb1"):
        assert run_udev(tmp_path, kname, ptuuids={"sdb": "aa"}, erasing={"sdb": "size=1000\n"}) == []
    # A different disk that has come to be called sdb meanwhile is made read-only as usual.
    assert run_udev(tmp_path, "sdb1", ptuuids={"sdb": "aa"}, erasing={"sdb": "size=2000\n"}) == \
        ["blockdev --setro /dev/sdb1", "blockdev --setro /dev/sdb"]
    assert run_udev(tmp_path, "sdb1", ptuuids={"sdb": "aa"}, erasing={"sdc": "size=1000\n"}) != []


def test_udev_ignores_virtual_devices(tmp_path):
    fake_sys(tmp_path, {"sdb": {"size": "1000"}})
    assert run_udev(tmp_path, "loop0", ptuuids={}) == []
    assert run_udev(tmp_path, "../sdb", ptuuids={}) == []


# ── mount options ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("fs", sorted(mountopts.SOURCE_FS))
def test_every_source_mount_is_read_only(fs):
    cmd = mountopts.source_mount_command(fs, "/dev/sdb1", "/srv/archivist/src/sdb1", uid=999, gid=999)
    opts = cmd[cmd.index("-o") + 1].split(",")
    assert "ro" in opts and "rw" not in opts
    if fs in ("ext3", "ext4"):
        assert "noload" in opts
    if fs == "xfs":
        assert "norecovery" in opts
    if fs == "btrfs":
        assert "rescue=nologreplay" in opts
    if fs == "vfat":
        assert "tz=UTC" in opts and "codepage=437" in opts


def test_codepage_is_validated():
    with pytest.raises(ValueError):
        mountopts.source_mount_command("vfat", "/dev/sdb1", "/x", uid=1, gid=1, codepage="437,rw")


def test_unknown_filesystem_refused():
    with pytest.raises(mountopts.UnsupportedFilesystem):
        mountopts.source_mount_command("zfs_member", "/dev/sdb1", "/x", uid=1, gid=1)


def test_ntfs_destination_uses_windows_names():
    cmd = mountopts.dest_mount_command("ntfs", "/dev/sdk1", "/srv/archivist/dest", uid=1, gid=1)
    assert cmd[0] == "ntfs-3g" and "windows_names" in cmd[2]


# ── helper ─────────────────────────────────────────────────────────────────────
class FakeRunner:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    def __call__(self, cmd):
        self.calls.append(cmd)
        out = self.responses.get(cmd[0], "")
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")


def helper(tmp_path, runner=None) -> HelperService:
    cfg = Config(etc_dir=tmp_path / "etc", source_root=tmp_path / "src", dest_root=tmp_path / "dest",
                 helper_socket=tmp_path / "run/helper.sock")
    sysfs = fake_sys(tmp_path, {"sdb": {"size": "1000", "parts": ["sdb1"]}})
    (tmp_path / "proc/self").mkdir(parents=True)
    (tmp_path / "proc/self/mountinfo").write_text("")
    (tmp_path / "proc/swaps").write_text("")
    return HelperService(cfg, runner or FakeRunner(), sysfs=str(sysfs), proc=str(tmp_path / "proc"))


@pytest.mark.parametrize("dev", ["/etc/passwd", "/dev/sdb1;rm -rf /", "sdb1", "/dev/../dev/sdb1", "/dev/sdb1 ", "/dev/mapper/../x"])
def test_helper_rejects_bad_device_paths(tmp_path, dev):
    h = helper(tmp_path)
    resp = h.handle({"cmd": "mount_source", "args": {"dev": dev, "fstype": "ntfs"}})
    assert resp["ok"] is False and "not an allowed device path" in resp["error"]


def test_helper_rejects_unknown_commands(tmp_path):
    h = helper(tmp_path)
    assert h.handle({"cmd": "run", "args": {"cmd": "rm -rf /"}})["ok"] is False
    assert h.handle({"cmd": "mount_source", "args": {"dev": "/dev/sdb1", "fstype": "ntfs", "extra": "x"}})["ok"] is False


def test_helper_unmount_only_archivist_mounts(tmp_path):
    h = helper(tmp_path)
    for path in ("/", "/home", str(tmp_path / "src"), str(tmp_path / "src/../etc")):
        resp = h.handle({"cmd": "unmount", "args": {"path": path}})
        assert resp["ok"] is False, path


def test_helper_refuses_source_mount_on_allowlisted_disk(tmp_path):
    h = helper(tmp_path, FakeRunner({"blkid": "aa-bb\n"}))
    (tmp_path / "etc").mkdir(exist_ok=True)
    (tmp_path / "etc/writable-disks").write_text("ptuuid=aa-bb size=1000\n")
    h._require_block = lambda dev: None
    with pytest.raises(HelperError, match="system disk or a registered destination"):
        h.cmd_mount_source("/dev/sdb1", "ntfs")


def test_helper_flushes_only_a_registered_destination(tmp_path):
    runner = FakeRunner({"blkid": "aa-bb\n"})
    h = helper(tmp_path, runner)
    h._require_block = lambda dev: None
    with pytest.raises(HelperError, match="isn't registered as a destination"):
        h.cmd_flush_destination("/dev/sdb1")
    assert not any(c[0] == "blockdev" for c in runner.calls)
    (tmp_path / "etc").mkdir(exist_ok=True)
    (tmp_path / "etc/writable-disks").write_text("ptuuid=aa-bb size=1000\n")
    assert h.cmd_flush_destination("/dev/sdb1") == {"flushed": True}
    assert ["blockdev", "--flushbufs", "/dev/sdb1"] in runner.calls


def test_helper_undoes_a_mount_that_is_not_read_only(tmp_path):
    runner = FakeRunner({"blkid": "zz\n"})
    h = helper(tmp_path, runner)
    h._require_block = lambda dev: None
    h.kname = lambda dev: "sdb1"
    h._setro = lambda k: None
    target = str(tmp_path / "src/sdb1")
    (tmp_path / "proc/self/mountinfo").write_text("")

    def runner_with_mount(cmd):
        runner.calls.append(cmd)
        if cmd[0] == "ntfs-3g":   # pretend the driver ignored "ro"
            (tmp_path / "proc/self/mountinfo").write_text(
                f"36 35 8:17 / {target} rw,relatime shared:1 - fuseblk /dev/sdb1 rw\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="zz\n", stderr="")

    h.run = runner_with_mount
    with pytest.raises(HelperError, match="did not come up read-only"):
        h.cmd_mount_source("/dev/sdb1", "ntfs")
    assert ["umount", target] in runner.calls


def _dest_helper(tmp_path, runner):
    """A helper with sdb registered as an archive disk, whose mount table follows umount."""
    h = helper(tmp_path, runner)
    h._require_block = lambda dev: None
    h.uid = h.gid = os.getuid()
    (tmp_path / "etc").mkdir(exist_ok=True)
    (tmp_path / "etc/writable-disks").write_text("ptuuid=aa-bb size=1000\n")
    mounts = tmp_path / "proc/self/mountinfo"

    def run(cmd):
        runner.calls.append(cmd)
        if cmd[0] == "umount":
            mounts.write_text("".join(ln + "\n" for ln in mounts.read_text().splitlines() if f" {cmd[-1]} " not in ln))
        return subprocess.CompletedProcess(cmd, 0, stdout="aa-bb\n", stderr="")

    h.run = run
    return h, mounts


def test_helper_runs_ntfs_mounts_in_a_scope_of_their_own(tmp_path):
    """ntfs-3g keeps running for as long as the disk is mounted. Started in a systemd scope of its
    own, it isn't stopped when the helper restarts (each update restarts it): the NTFS disks stay
    mounted. Kernel mounts have no program behind them and are run as they are."""
    runner = FakeRunner({"blkid": "aa-bb\n"})
    h, _mounts = _dest_helper(tmp_path, runner)
    h.systemd_run = "/usr/bin/systemd-run"
    h.cmd_mount_destination("/dev/sdb1", "ntfs", slot=1)
    cmd = next(c for c in runner.calls if "ntfs-3g" in c)
    assert cmd[:5] == ["/usr/bin/systemd-run", "--scope", "--quiet", "--collect", f"--description=Archivist: disk "
                       f"at {tmp_path / 'dest/1'}"]
    assert cmd[5] == "--" and cmd[6] == "ntfs-3g" and cmd[-1] == str(tmp_path / "dest/1")
    assert h._own_scope(["mount", "-t", "ext4", "/dev/sdb1", "/x"], "/x") == ["mount", "-t", "ext4", "/dev/sdb1", "/x"]
    assert h._own_scope(["apfs-fuse", "-o", "ro", "/dev/sdb1", "/x"], "/x")[:2] == ["/usr/bin/systemd-run", "--scope"]
    h.systemd_run = None          # no systemd (a container, dev mode): run as it is
    assert h._own_scope(["ntfs-3g", "/dev/sdb1", "/x"], "/x") == ["ntfs-3g", "/dev/sdb1", "/x"]


def test_helper_mounts_directly_when_a_scope_cannot_be_made(tmp_path):
    """systemd-run failing must not leave the disk unmountable: the mount is run as it is."""
    runner = FakeRunner({"blkid": "aa-bb\n"})
    h, _mounts = _dest_helper(tmp_path, runner)
    h.systemd_run = "/usr/bin/systemd-run"
    plain = h.run

    def run(cmd):
        if cmd[0] == "/usr/bin/systemd-run":
            runner.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Failed to connect to bus")
        return plain(cmd)

    h.run = run
    assert h.cmd_mount_destination("/dev/sdb1", "ntfs", slot=1)["mount_path"] == str(tmp_path / "dest/1")
    assert runner.calls[-2][0] == "/usr/bin/systemd-run" and runner.calls[-1][0] == "ntfs-3g"


def test_helper_clears_a_dead_ntfs_mount_before_mounting_the_disk_again(tmp_path, monkeypatch):
    """An NTFS mount whose program stopped is still listed, but its folder can't be opened: it's
    unmounted, then the disk is mounted afresh rather than taken as already mounted."""
    runner = FakeRunner({"blkid": "aa-bb\n"})
    h, mounts = _dest_helper(tmp_path, runner)
    target = str(tmp_path / "dest/1")
    mounts.write_text(f"40 35 0:52 / {target} rw shared:1 - fuseblk /dev/sdb1 rw\n")
    real = os.listdir

    def listdir(path="."):
        if str(path) == target and f" {target} " in mounts.read_text():
            raise OSError(107, "Transport endpoint is not connected", target)
        return real(path)

    monkeypatch.setattr(os, "listdir", listdir)
    got = h.cmd_mount_destination("/dev/sdb1", "ntfs", slot=1)
    assert got["already"] is False
    assert ["umount", "-l", target] in runner.calls
    assert runner.calls.index(["umount", "-l", target]) < next(i for i, c in enumerate(runner.calls) if "ntfs-3g" in c)
    # A live mount is left as it is.
    runner.calls.clear()
    mounts.write_text(f"40 35 0:52 / {target} rw shared:1 - fuseblk /dev/sdb1 rw\n")
    monkeypatch.setattr(os, "listdir", real)
    assert h.cmd_mount_destination("/dev/sdb1", "ntfs", slot=1)["already"] is True
    assert not any(c[0] == "umount" for c in runner.calls)


def test_helper_mounts_each_archive_disk_at_its_number(tmp_path):
    """Archive disks go to dest/1, dest/2, ...; a disk mounted the old way, straight at dest,
    is moved to its number; nothing else is unmounted, and the number is checked."""
    runner = FakeRunner({"blkid": "aa-bb\n"})
    h = helper(tmp_path, runner)
    h._require_block = lambda dev: None
    h.uid = h.gid = os.getuid()
    (tmp_path / "etc").mkdir(exist_ok=True)
    (tmp_path / "etc/writable-disks").write_text("ptuuid=aa-bb size=1000\n")
    dest = tmp_path / "dest"
    mounts = tmp_path / "proc/self/mountinfo"

    def run(cmd):
        runner.calls.append(cmd)
        if cmd[0] == "umount":
            mounts.write_text("".join(ln + "\n" for ln in mounts.read_text().splitlines() if f" {cmd[-1]} " not in ln))
        return subprocess.CompletedProcess(cmd, 0, stdout="aa-bb\n", stderr="")

    h.run = run
    for bad in ("0", "01", "12345", "../x", "1/2", -1):
        assert h.handle({"cmd": "mount_destination", "args": {"dev": "/dev/sdb1", "fstype": "ntfs", "slot": bad}})["ok"] \
            is False, bad
    # Mounted the old way: unmounted from dest, then mounted at dest/2.
    mounts.write_text(f"40 35 8:17 / {dest} rw shared:1 - fuseblk /dev/sdb1 rw\n")
    got = h.cmd_mount_destination("/dev/sdb1", "ntfs", slot=2)
    assert got["mount_path"] == str(dest / "2") and ["umount", str(dest)] in runner.calls
    assert any(c[0] == "ntfs-3g" and c[-1] == str(dest / "2") for c in runner.calls)
    # Already at its number: nothing to do.
    mounts.write_text(f"40 35 8:17 / {dest / '2'} rw shared:1 - fuseblk /dev/sdb1 rw\n")
    assert h.cmd_mount_destination("/dev/sdb1", "ntfs", slot=2)["already"] is True
    # The same disk can't be mounted at two numbers, and another disk's number isn't taken over.
    with pytest.raises(HelperError, match="already mounted"):
        h.cmd_mount_destination("/dev/sdb1", "ntfs", slot=3)
    mounts.write_text(f"40 35 8:18 / {dest / '2'} rw shared:1 - fuseblk /dev/sdc1 rw\n")
    with pytest.raises(HelperError, match="something else is mounted"):
        h.cmd_mount_destination("/dev/sdb1", "ntfs", slot=2)
    # Another disk still mounted the old way at dest: refused, not unmounted.
    mounts.write_text(f"40 35 8:18 / {dest} rw shared:1 - fuseblk /dev/sdc1 rw\n")
    runner.calls.clear()
    with pytest.raises(HelperError, match="where archive disks used to go"):
        h.cmd_mount_destination("/dev/sdb1", "ntfs", slot=1)
    assert not any(c[0] == "umount" for c in runner.calls)
    # Unmounting: the numbered folders and the roots, nothing else under them.
    mounts.write_text(f"40 35 8:17 / {dest / '2'} rw shared:1 - fuseblk /dev/sdb1 rw\n")
    assert h.cmd_unmount(str(dest / "2"))["unmounted"] is True
    for path in (str(dest / "2/Photos"), str(dest / "x"), str(dest / "0")):
        assert h.handle({"cmd": "unmount", "args": {"path": path}})["ok"] is False, path


# ── erasing a new disk ─────────────────────────────────────────────────────────
MAKERS = {"WD Discovery/WD Discovery for Windows.exe": b"x" * 100, "Autorun.inf": b"[autorun]",
          "Install WD Discovery for Mac.dmg": b"y" * 50}


class EraseRig:
    """The helper with a new disk sdb (partition sdb1, exFAT, the maker's software on it) opened
    read-only for Archivist at src/sdb1, and a runner that answers like the real tools."""

    def __init__(self, tmp_path, monkeypatch, files=MAKERS, sides=None):
        from archivist.devices import erase, identity
        disks = {"sdb": {"size": "1000", "parts": ["sdb1", *(sides or {})]}}
        self.h = helper(tmp_path)
        sysfs = tmp_path / "sys"
        import shutil
        shutil.rmtree(sysfs)
        fake_sys(tmp_path, disks)
        for part in disks["sdb"]["parts"]:
            (sysfs / "class/block" / part / "size").write_text(str((sides or {}).get(part, {}).get("sectors", 900)))
        self.sides = sides or {}
        self.sysfs = sysfs
        self.h._require_block = lambda dev: None
        self.h._have = lambda tool: True
        self.mount = tmp_path / "src/sdb1"
        for rel, data in files.items():
            (self.mount / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.mount / rel).write_bytes(data)
        self.mountinfo = tmp_path / "proc/self/mountinfo"
        self.mountinfo.write_text(f"40 35 8:17 / {self.mount} ro,noatime shared:1 - exfat /dev/sdb1 ro\n")
        monkeypatch.setattr(erase, "used_bytes", lambda path: 5_000_000)
        self.hash = identity.root_listing(str(self.mount))["hash"]
        self.calls: list[list[str]] = []
        self.timeouts: dict[str, float | None] = {}
        self.fail = None                 # a tool that fails
        self.hang = None                 # a tool that doesn't finish in time
        self.fs = "exfat"                # what's on sdb1
        self.ptuuid = "old-pt"           # the disk's partition table
        self.unmarked = []               # writes made while the disk wasn't marked as being erased
        self.h.run = self.run
        self.h._head = lambda dev: b"\0" * 65536

    PART = "PART_ENTRY_TYPE=ebd0a0a2-b9e5-4433-87c0-68b6b72699c7\n"

    def run(self, cmd, timeout=None):
        self.calls.append(cmd)
        self.timeouts[cmd[0]] = timeout
        mark = self.h.erase_marks / "sdb"
        if cmd[0] in ("wipefs", "parted", "mkfs.ntfs") and not (mark.exists() and mark.read_text() == "size=1000\n"):
            self.unmarked.append(cmd)
        if self.hang and cmd[0] == self.hang:
            raise subprocess.TimeoutExpired(cmd, timeout)
        out, rc = "", 1 if self.fail and cmd[0] == self.fail else 0
        if cmd[0] == "blkid":
            dev = cmd[-1]
            if "PTUUID" in cmd:
                out = f"{self.ptuuid}\n" if self.ptuuid else ""
            elif dev == "/dev/sdb1":
                out = {"exfat": "TYPE=exfat\nUUID=ABCD-1234\n", "ntfs": "TYPE=ntfs\nUUID=0011223344556677\n",
                       "": ""}[self.fs] + self.PART
            elif dev[5:] in self.sides:
                out = f"PART_ENTRY_TYPE={self.sides[dev[5:]]['type']}\n"
            elif dev == "/dev/sdb":
                out = f"PTUUID={self.ptuuid}\n" if self.ptuuid else ""
        elif cmd[0] == "lsblk":
            out = "WD-TEST1\n"
        elif rc:
            pass
        elif cmd[0] == "umount":
            self.mountinfo.write_text("")
        elif cmd[0] == "wipefs":
            if cmd[-1] == "/dev/sdb1":
                self.fs = ""
            elif cmd[-1] == "/dev/sdb":
                self.ptuuid = ""
        elif cmd[0] == "mkfs.ntfs":
            self.fs = "ntfs"
        elif cmd[0] == "parted" and "mklabel" in cmd:
            self.ptuuid = "new-pt"
        elif cmd[0] == "parted":                 # the new table has one partition: sdb1
            for part in self.sides:
                link = self.sysfs / "class/block" / part
                (link.resolve() / "partition").unlink()
                link.unlink()
        return subprocess.CompletedProcess(cmd, rc, stdout=out, stderr="boom" if rc else "")

    def records(self):
        return self.h._erase_records()

    def erase(self, **kw):
        args = dict(dev="/dev/sdb", part="/dev/sdb1", fs_uuid="ABCD-1234", disk_size=512_000,
                    listing_hash=self.hash, label="Archive 1")
        args.update(kw)
        return self.h.cmd_erase_disk(**args)

    def wrote(self):
        return [c for c in self.calls if c[0] in ("wipefs", "parted", "mkfs.ntfs")]


def test_helper_erases_a_new_disk_and_formats_it_as_ntfs(tmp_path, monkeypatch):
    rig = EraseRig(tmp_path, monkeypatch)
    got = rig.erase()
    assert got == {"partition": "/dev/sdb1", "fs_uuid": "0011223344556677", "ptuuid": "new-pt"}
    steps = [c for c in rig.calls if c[0] not in ("blkid", "lsblk")]
    settle, rw, ro = ["udevadm", "settle", "--timeout=60"], ["blockdev", "--setrw"], ["blockdev", "--setro"]
    # udev is never paused (parted waits for it after every change, and stalls if it is); the
    # disk is marked for the udev rule to leave alone, and made writable again before each step.
    assert steps == [
        ["umount", str(rig.mount)],
        rw + ["/dev/sdb"], rw + ["/dev/sdb1"],
        ["wipefs", "--all", "/dev/sdb1"],
        settle, rw + ["/dev/sdb"], ["wipefs", "--all", "/dev/sdb"],
        settle, rw + ["/dev/sdb"], ["parted", "--script", "/dev/sdb", "mklabel", "gpt"],
        settle, rw + ["/dev/sdb"], ["parted", "--script", "/dev/sdb", "mkpart", "Archive", "ntfs", "1MiB", "100%"],
        ["partprobe", "/dev/sdb"], settle,
        rw + ["/dev/sdb"], rw + ["/dev/sdb1"],
        ["mkfs.ntfs", "--quick", "--label", "Archive 1", "/dev/sdb1"],
        settle, ro + ["/dev/sdb"], ro + ["/dev/sdb1"],
    ]
    assert not any("exec-queue" in " ".join(c) for c in rig.calls)
    assert rig.unmarked == [] and not (rig.h.erase_marks / "sdb").exists()
    # Formatting a big, slow drive can take minutes: it may take an hour before it's taken to be stuck.
    assert rig.timeouts["mkfs.ntfs"] == 3600 and rig.timeouts["parted"] == 600
    assert rig.records() == []                    # done: nothing left unfinished


def test_helper_leaves_the_disk_read_only_when_formatting_fails(tmp_path, monkeypatch):
    rig = EraseRig(tmp_path, monkeypatch)
    rig.fail = "mkfs.ntfs"
    with pytest.raises(HelperError, match="formatting it as NTFS failed"):
        rig.erase()
    # What formatting left is wiped, so nothing half-made can pass for a filesystem; the udev rule
    # looks after the disk again, and it's read-only.
    tail = [c for c in rig.calls if c[0] not in ("blkid", "lsblk")][-5:]
    assert tail == [["blockdev", "--setrw", "/dev/sdb1"], ["wipefs", "--all", "/dev/sdb1"],
                    ["udevadm", "settle", "--timeout=60"], ["blockdev", "--setro", "/dev/sdb"],
                    ["blockdev", "--setro", "/dev/sdb1"]]
    assert not (rig.h.erase_marks / "sdb").exists()
    [rec] = rig.records()
    assert rec["step"] == "formatting" and rec["ptuuid"] == "new-pt" and rec["serial"] == "WD-TEST1"
    assert rec["disk_size"] == 512_000 and rec["label"] == "Archive 1" and "boom" in rec["error"]


def test_helper_stops_a_format_that_takes_too_long_and_remembers_the_disk(tmp_path, monkeypatch):
    """A WD Elements drive whose format ran past the old 3-minute limit: it's stopped, said
    plainly, udev runs again, and the helper remembers the disk so the erase can be finished."""
    rig = EraseRig(tmp_path, monkeypatch)
    rig.hang = "mkfs.ntfs"
    resp = rig.h.handle({"cmd": "erase_disk", "args": dict(
        dev="/dev/sdb", part="/dev/sdb1", fs_uuid="ABCD-1234", disk_size=512_000, listing_hash=rig.hash,
        label="Archive 1")})
    assert resp["ok"] is False and "formatting it as NTFS didn't finish in 60 minutes" in resp["error"]
    assert [c for c in rig.calls if c[0] not in ("blkid", "lsblk")][-2:] == [
        ["blockdev", "--setro", "/dev/sdb"], ["blockdev", "--setro", "/dev/sdb1"]]
    assert not (rig.h.erase_marks / "sdb").exists()
    [rec] = rig.records()
    assert rec["step"] == "formatting" and "didn't finish" in rec["error"]


def test_a_disk_left_marked_by_a_helper_that_stopped_is_looked_after_again_when_it_starts(tmp_path, monkeypatch):
    rig = EraseRig(tmp_path, monkeypatch)
    rig.h._mark_erasing("sdb")
    assert (rig.h.erase_marks / "sdb").read_text() == "size=1000\n"
    rig.h.clear_erase_marks()                    # what the helper does when it starts
    assert list(rig.h.erase_marks.iterdir()) == []


def _left_half_erased(tmp_path, monkeypatch):
    rig = EraseRig(tmp_path, monkeypatch)
    rig.hang = "mkfs.ntfs"
    with pytest.raises(HelperError):
        rig.erase()
    rig.hang = None
    rig.calls.clear()
    return rig


def test_helper_finishes_an_erase_it_started(tmp_path, monkeypatch):
    rig = _left_half_erased(tmp_path, monkeypatch)
    assert rig.fs == "" and rig.ptuuid == "new-pt"
    got = rig.h.handle({"cmd": "finish_erase", "args": {"dev": "/dev/sdb", "disk_size": 512_000}})
    assert got == {"ok": True, "result": {"partition": "/dev/sdb1", "fs_uuid": "0011223344556677", "ptuuid": "new-pt"}}
    assert ["mkfs.ntfs", "--quick", "--label", "Archive 1", "/dev/sdb1"] in rig.calls   # the name asked for at first
    assert rig.records() == []
    # The partition table it wrote is gone, but the disk's serial number still names it.
    rig = _left_half_erased(tmp_path / "2", monkeypatch)
    rig.ptuuid = ""
    assert rig.h.handle({"cmd": "finish_erase", "args": {"dev": "/dev/sdb", "disk_size": 512_000}})["ok"]


def test_helper_finishes_an_erase_that_left_a_half_made_ntfs_on_its_own_partition_table(tmp_path, monkeypatch):
    """Stopped partway (unplugged mid-format, say), formatting can leave an NTFS that can't be
    opened. On the partition table the helper wrote, that's its own; anywhere else it isn't."""
    rig = _left_half_erased(tmp_path, monkeypatch)
    rig.fs = "ntfs"
    assert rig.h.handle({"cmd": "finish_erase", "args": {"dev": "/dev/sdb", "disk_size": 512_000}})["ok"]
    rig = _left_half_erased(tmp_path / "2", monkeypatch)
    rig.fs, rig.ptuuid = "ntfs", "made-elsewhere"       # the same disk by its serial, but formatted since
    with pytest.raises(HelperError, match=r"has a filesystem \(ntfs\) on it now"):
        rig.h.cmd_finish_erase("/dev/sdb", 512_000)
    assert not rig.wrote()


@pytest.mark.parametrize("case, match", [
    ("never started", "no record of starting to erase"),
    ("other disk", "no record of starting to erase"),
    ("size", "its size differs"),
    ("formatted since", r"has a filesystem \(exfat\) on it now"),
    ("encrypted since", "looks encrypted now"),
    ("mounted", "mounted"),
    ("allowlisted", "never erased"),
    ("partition", "a partition, not a whole disk"),
])
def test_helper_never_finishes_erasing_a_disk_it_did_not_start_or_that_changed(tmp_path, monkeypatch, case, match):
    rig = EraseRig(tmp_path, monkeypatch) if case == "never started" else _left_half_erased(tmp_path, monkeypatch)
    rig.fs = "" if case == "never started" else rig.fs      # a damaged drive looks the same: never touched
    real = rig.run
    kw = {"dev": "/dev/sdb", "disk_size": 512_000}
    if case == "other disk":
        rig.ptuuid = "someone-elses"
        rig.h.run = lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "OTHER-SERIAL\n", "") \
            if cmd[0] == "lsblk" else real(cmd, **k)
    elif case == "size":
        kw["disk_size"] = 1_024_000
    elif case == "formatted since":
        rig.fs = "exfat"
    elif case == "encrypted since":
        rig.h._head = lambda dev: os.urandom(65536) if dev == "/dev/sdb1" else b"\0" * 65536
    elif case == "mounted":
        rig.mountinfo.write_text(f"40 35 8:17 / {rig.mount} ro shared:1 - exfat /dev/sdb1 ro\n")
    elif case == "allowlisted":
        (tmp_path / "etc/writable-disks").write_text("ptuuid=new-pt size=1000\n")
    elif case == "partition":
        kw["dev"] = "/dev/sdb1"
    with pytest.raises(HelperError, match=match):
        rig.h.cmd_finish_erase(**kw)
    assert not rig.wrote() and not any(c[:2] == ["udevadm", "control"] for c in rig.calls)


def test_a_disk_with_a_readable_filesystem_is_no_longer_half_erased(tmp_path, monkeypatch):
    """Formatted and used elsewhere since: the record is dropped when it's opened, so finishing
    can never be offered for it again, even if its filesystem is damaged later."""
    rig = _left_half_erased(tmp_path, monkeypatch)
    rig.fs = "exfat"
    rig.h._setro = lambda kname: None
    real = rig.run

    def mounting(cmd, **k):
        if cmd[0] == "mount":
            rig.mountinfo.write_text(f"40 35 8:17 / {rig.mount} ro shared:1 - exfat /dev/sdb1 ro\n")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real(cmd, **k)
    rig.h.run = mounting
    rig.h.cmd_mount_source("/dev/sdb1", "exfat")
    assert rig.records() == []


@pytest.mark.parametrize("case, match", [
    ("size", "its size differs"),
    ("uuid", "its filesystem ID differs"),
    ("changed", "changed since you looked"),
    ("own files", "files of its own"),
    ("elsewhere", "by something else"),
    ("not open", "isn't open read-only"),
    ("partition", "a partition, not a whole disk"),
    ("allowlisted", "never erased"),
    ("system", "never erased"),
    ("bad path", "not an allowed device path"),
    ("no parted", "parted, partprobe isn't installed"),
])
def test_helper_never_erases_a_disk_that_is_not_what_was_confirmed(tmp_path, monkeypatch, case, match):
    files = {**MAKERS, "Photos/IMG_0001.JPG": b"me"} if case == "own files" else MAKERS
    rig = EraseRig(tmp_path, monkeypatch, files=files)
    kw = {}
    if case == "size":
        kw["disk_size"] = 512_000 * 2
    elif case == "uuid":
        kw["fs_uuid"] = "FFFF-0000"
    elif case == "changed":
        (rig.mount / "notes.txt").write_text("mine")
    elif case == "elsewhere":
        rig.mountinfo.write_text("40 35 8:17 / /media/usb ro shared:1 - exfat /dev/sdb1 ro\n")
    elif case == "not open":
        rig.mountinfo.write_text("")
    elif case == "partition":
        kw["dev"] = "/dev/sdb1"
    elif case == "allowlisted":
        (tmp_path / "etc").mkdir(exist_ok=True)
        (tmp_path / "etc/writable-disks").write_text("ptuuid=old-pt size=1000\n")
        real = rig.run
        rig.h.run = lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "old-pt\n", "") if "PTUUID" in cmd \
            else real(cmd, **k)
    elif case == "system":
        rig.mountinfo.write_text(rig.mountinfo.read_text() + "41 35 8:18 / / rw shared:2 - ext4 /dev/sdb1 rw\n")
    elif case == "bad path":
        kw["dev"] = "/dev/sdb;reboot"
    elif case == "no parted":
        rig.h._have = lambda tool: tool not in ("parted", "partprobe")
    with pytest.raises(HelperError, match=match):
        rig.erase(**kw)
    assert not rig.wrote() and not any(c[:2] == ["udevadm", "control"] for c in rig.calls)


def test_helper_never_erases_a_disk_with_another_partition_holding_data(tmp_path, monkeypatch):
    data = {"sdb2": {"type": "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7", "sectors": 900}}
    rig = EraseRig(tmp_path, monkeypatch, sides=data)
    with pytest.raises(HelperError, match="another part"):
        rig.erase()
    assert not rig.wrote()
    # A Microsoft reserved partition next to it holds nothing: that one's fine.
    rig = EraseRig(tmp_path / "2", monkeypatch, sides={"sdb2": {"type": "e3c9e316-0b5c-4db8-817d-f92df00215ae",
                                                                "sectors": 32768}})
    assert rig.erase()["fs_uuid"] == "0011223344556677"


# ── confined I/O ───────────────────────────────────────────────────────────────
def test_source_reader_refuses_paths_outside_mount(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "other.txt").write_text("x")
    r = SourceReader([tmp_path / "src"])
    with pytest.raises(UnsafePathError):
        r.read_small(str(tmp_path / "other.txt"))
    with pytest.raises(UnsafePathError):
        r.read_small(str(tmp_path / "src/../other.txt"))


def test_source_reader_never_blocks_on_fifo(tmp_path):
    (tmp_path / "src").mkdir()
    os.mkfifo(tmp_path / "src/pipe")
    with pytest.raises(NotRegularFileError):
        SourceReader([tmp_path / "src"]).read_small(str(tmp_path / "src/pipe"))


def test_source_reader_does_not_follow_symlinks(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/real").write_text("x")
    (tmp_path / "src/link").symlink_to("real")
    with pytest.raises(OSError):
        SourceReader([tmp_path / "src"]).read_small(str(tmp_path / "src/link"))


def test_confined_writer(tmp_path):
    (tmp_path / "dest").mkdir()
    (tmp_path / "src").mkdir()
    w = ConfinedWriter(tmp_path / "dest", forbidden=[tmp_path / "src"])
    w.write_atomic("a/b.txt", b"hello")
    assert (tmp_path / "dest/a/b.txt").read_bytes() == b"hello"
    with pytest.raises(UnsafePathError):
        w.write_atomic("../escape.txt", b"x")
    (tmp_path / "dest/evil").symlink_to(tmp_path / "src")
    with pytest.raises(UnsafePathError):
        w.write_atomic("evil/x.txt", b"x")
    with pytest.raises(UnsafePathError):
        ConfinedWriter(tmp_path / "src/sub", forbidden=[tmp_path / "src"])
    assert not list((tmp_path / "src").iterdir())


# ── nothing else writes files ──────────────────────────────────────────────────
WRITE_ALLOWED = {"archivist/safety/io.py", "archivist/helper/service.py", "archivist/helper/server.py",
                 "archivist/devices/fake.py"}
WRITE_ALLOWED_DIRS = ("archivist/testdata/",)
OS_WRITE_FUNCS = {"rename", "replace", "remove", "unlink", "rmdir", "removedirs", "truncate", "link", "symlink",
                  "chmod", "chown", "utime", "mkfifo", "rmtree", "copy", "copy2", "copyfile", "copytree", "move",
                  "makedirs", "mkdir", "write", "pwrite"}
PATH_WRITE_METHODS = {"write_text", "write_bytes", "unlink", "rename", "touch", "symlink_to", "hardlink_to",
                      "chmod", "rmdir", "mkdir"}


def _write_calls(tree: ast.AST):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Attribute):
            recv = f.value.id if isinstance(f.value, ast.Name) else ""
            if (recv in ("os", "shutil") and f.attr in OS_WRITE_FUNCS) or f.attr in PATH_WRITE_METHODS:
                yield node.lineno, ast.unparse(node)[:80]
                continue
        name = f.attr if isinstance(f, ast.Attribute) else (f.id if isinstance(f, ast.Name) else "")
        if name == "open":
            modes = [a.value for a in node.args[1:2] if isinstance(a, ast.Constant)]
            modes += [k.value.value for k in node.keywords if k.arg == "mode" and isinstance(k.value, ast.Constant)]
            flag_src = ast.unparse(node)
            if any(isinstance(m, str) and set(m) & set("wax+") for m in modes) or any(
                    fl in flag_src for fl in ("O_WRONLY", "O_RDWR", "O_CREAT", "O_TRUNC", "O_APPEND")):
                yield node.lineno, ast.unparse(node)[:80]


def test_only_the_safety_layer_writes_files():
    offenders = []
    for path in sorted((REPO / "archivist").rglob("*.py")):
        rel = path.relative_to(REPO).as_posix()
        if rel in WRITE_ALLOWED or rel.startswith(WRITE_ALLOWED_DIRS):
            continue
        for line, src in _write_calls(ast.parse(path.read_text())):
            offenders.append(f"{rel}:{line}: {src}")
    assert not offenders, "file writes outside archivist/safety/io.py:\n" + "\n".join(offenders)


def test_a_folder_a_mount_left_behind_is_never_taken_for_the_disk(tmp_path):
    """A mount that went away leaves an empty folder on the system disk. The device a disk was
    mounted as is noted; a folder on another device is not the disk: no writer for it, and jobs
    see the disk as not connected."""
    import errno

    from archivist.devices import mounts
    from archivist.safety.io import DestWriter
    root = tmp_path / "dest1"
    root.mkdir()
    dev = os.stat(root).st_dev
    assert DestWriter(root, dev=dev).dev == dev
    with pytest.raises(OSError) as e:
        DestWriter(root, dev=dev + 1)
    assert e.value.errno == errno.ENODEV
    assert mounts.device_of(root) == dev and mounts.device_of(tmp_path / "gone") is None
    assert mounts.live({"mount_path": str(root), "mount_dev": dev})
    assert not mounts.live({"mount_path": str(root), "mount_dev": dev + 1})
    assert not mounts.live({"mount_path": str(tmp_path / "gone"), "mount_dev": dev})
    assert not mounts.live({"mount_path": None, "mount_dev": dev}) and not mounts.live(None)
    # Noted before the device was: taken on trust while the folder is there (the worker notes it soon).
    assert mounts.live({"mount_path": str(root), "mount_dev": None})
