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


def run_udev(tmp: Path, kname: str, *, ptuuids: dict, allow: str = "", mounts: str = "", swaps: str = "") -> list[str]:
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
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", ARCHIVIST_SYSFS=str(tmp / "sys"),
               ARCHIVIST_PROC=str(proc), ARCHIVIST_DEVDIR="/dev", ARCHIVIST_ALLOWLIST=str(allowf))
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
    cfg = Config(etc_dir=tmp_path / "etc", source_root=tmp_path / "src", dest_root=tmp_path / "dest")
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
