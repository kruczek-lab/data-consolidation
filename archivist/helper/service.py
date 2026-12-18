"""What the root helper is allowed to do, with all the checks.

Every request names a device or a path. Devices must look like real block devices
(``/dev/sdb1``, ``/dev/nvme0n1p2``, ...). Source mounts always go under the source
root, read-only, after the device has been set read-only in the kernel, and the
result is checked: a mount that isn't read-only is undone at once. Writable mounts
are only possible for disks on the destination allowlist.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import json
import logging
import os
import pwd
import re
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from archivist.config import Config
from archivist.devices import signatures
from archivist.helper import mountopts

DEV_RE = re.compile(r"^/dev/(sd[a-z]{1,3}\d{0,3}|nvme\d+n\d+(p\d+)?|mmcblk\d+(p\d+)?|vd[a-z]{1,2}\d{0,3}"
                    r"|loop\d+(p\d+)?|mapper/[A-Za-z0-9_.-]{1,64})$")
SMART_TYPES = {None, "sat", "usbjmicron", "usbcypress", "usbsunplus", "usbprolific",
               "sntjmicron", "sntasmedia", "sntrealtek", "nvme", "ata", "scsi"}
SLOT_RE = re.compile(r"^[1-9][0-9]{0,3}$")      # archive disk numbers: 1 to 9999
SYSTEM_MOUNTS = {"/", "/boot", "/boot/efi", "/usr", "/var", "/home", "/etc"}
ERASE_TOOLS = ("udevadm", "blockdev", "wipefs", "parted", "partprobe", "mkfs.ntfs")
# How long each step of erasing a disk may take before the drive is taken to be stuck.
# Formatting writes a few hundred MB at places across the disk: a slow USB drive (an SMR
# drive, say) can take several minutes, so it gets an hour.
STEP_TIMEOUT = {"wipefs": 600, "parted": 600, "partprobe": 600, "mkfs.ntfs": 3600}

log = logging.getLogger("archivist.helper")


class HelperError(Exception):
    pass


Runner = Callable[[list[str]], subprocess.CompletedProcess]


def default_runner(cmd: list[str], timeout: float = 180) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, stdout="", stderr=f"{cmd[0]} isn't installed")



def blkid_value(value: str) -> str:
    """A value from ``blkid -o export``, which puts a backslash before spaces and shell
    characters (``LABEL=Backup\\ Plus``): without them."""
    return re.sub(r"\\(.)", r"\1", value)


@dataclass
class MountEntry:
    source: str
    target: str
    options: str
    fstype: str


class HelperService:
    def __init__(self, config: Config, runner: Runner = default_runner, *,
                 sysfs: str = "/sys", proc: str = "/proc", owner: str = "archivist", systemd_run: str | None = None):
        self.cfg = config
        self.run = runner
        self.sysfs = sysfs
        self.proc = proc
        # Where systemd-run is, when systemd runs the machine (see _own_scope); None runs mounts directly.
        self.systemd_run = systemd_run
        try:
            pw = pwd.getpwnam(owner)
            self.uid, self.gid = pw.pw_uid, pw.pw_gid
        except KeyError:
            self.uid, self.gid = os.getuid(), os.getgid()
        self._erasing: set[str] = set()          # disks being erased right now (one request at a time each)
        self._erasing_lock = threading.Lock()
        # Disks being erased, one file each, for archivist-ro (the udev rule) to leave alone. In the
        # helper's own runtime directory, which only root can write to.
        self.erase_marks = Path(config.helper_socket).parent / "erasing"

    # ── request dispatch ────────────────────────────────────────────────────────
    COMMANDS = ("status", "setro", "read_signature", "mount_source", "unmount", "smart",
                "register_destination", "mount_destination", "flush_destination", "allowlist", "erase_disk",
                "finish_erase")

    def handle(self, request: dict) -> dict:
        cmd = request.get("cmd")
        if cmd not in self.COMMANDS:
            return {"ok": False, "error": f"unknown command {cmd!r}"}
        args = request.get("args") or {}
        if not isinstance(args, dict):
            return {"ok": False, "error": "args must be an object"}
        try:
            result = getattr(self, "cmd_" + cmd)(**args)
            return {"ok": True, "result": result}
        except HelperError as e:
            return {"ok": False, "error": str(e)}
        except TypeError as e:
            return {"ok": False, "error": f"bad arguments: {e}"}
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": "the command timed out (the drive may be failing or unplugged)"}
        except OSError as e:
            return {"ok": False, "error": f"{cmd} failed: {e.strerror or e}"}

    # ── helpers ─────────────────────────────────────────────────────────────────
    @staticmethod
    def check_dev(dev: str) -> str:
        if not isinstance(dev, str) or not DEV_RE.match(dev):
            raise HelperError(f"not an allowed device path: {dev!r}")
        return dev

    def _require_block(self, dev: str) -> None:
        import stat
        try:
            st = os.stat(dev)
        except FileNotFoundError:
            raise HelperError(f"{dev} is not connected") from None
        if not stat.S_ISBLK(st.st_mode):
            raise HelperError(f"{dev} is not a block device")

    def kname(self, dev: str) -> str:
        real = os.path.realpath(dev)
        return os.path.basename(real)

    def disk_of(self, kname: str) -> str:
        node = Path(self.sysfs) / "class/block" / kname
        if (node / "partition").exists():
            return Path(os.path.realpath(node)).parent.name
        return kname

    def partitions_of(self, disk: str) -> list[str]:
        base = Path(os.path.realpath(Path(self.sysfs) / "class/block" / disk))
        return sorted(p.name for p in base.glob(f"{disk}*") if (p / "partition").exists())

    def read_only_flag(self, kname: str) -> bool:
        try:
            return (Path(self.sysfs) / "class/block" / kname / "ro").read_text().strip() == "1"
        except OSError:
            return False

    def mounts(self) -> list[MountEntry]:
        out = []
        try:
            text = Path(self.proc, "self/mountinfo").read_text()
        except OSError:
            return out
        for line in text.splitlines():
            parts = line.split(" ")
            try:
                sep = parts.index("-")
            except ValueError:
                continue
            target = parts[4].replace("\\040", " ")
            options = parts[5]
            fstype = parts[sep + 1]
            source = parts[sep + 2]
            out.append(MountEntry(source, target, options, fstype))
        return out

    def _mounts_of_disk(self, disk: str) -> list[MountEntry]:
        names = {disk, *self.partitions_of(disk)}
        devs = {f"/dev/{n}" for n in names}
        return [m for m in self.mounts() if m.source in devs]

    def disk_identity(self, disk: str) -> tuple[str, str]:
        res = self.run(["blkid", "-p", "-o", "value", "-s", "PTUUID", f"/dev/{disk}"])
        ptuuid = (res.stdout or "").strip()
        try:
            size = (Path(self.sysfs) / "class/block" / disk / "size").read_text().strip()
        except OSError:
            size = ""
        return ptuuid, size

    def allowlisted(self, disk: str) -> bool:
        ptuuid, size = self.disk_identity(disk)
        if not ptuuid:
            return False
        want = f"ptuuid={ptuuid} size={size}"
        for line in self._allowlist_lines():
            if line.split("#", 1)[0].strip() == want:
                return True
        return False

    def _allowlist_lines(self) -> list[str]:
        try:
            return self.cfg.writable_disks_file.read_text().splitlines()
        except FileNotFoundError:
            return []

    def is_system_disk(self, disk: str) -> bool:
        for m in self._mounts_of_disk(disk):
            if m.target in SYSTEM_MOUNTS:
                return True
        try:
            swaps = Path(self.proc, "swaps").read_text()
        except OSError:
            swaps = ""
        names = {disk, *self.partitions_of(disk)}
        if any(f"/dev/{n} " in swaps for n in names):
            return True
        for n in names:
            holders = Path(self.sysfs) / "class/block" / n / "holders"
            if holders.is_dir() and any(holders.iterdir()):
                return True
        return False

    def _setro(self, kname: str) -> None:
        disk = self.disk_of(kname)
        for name in dict.fromkeys([disk, kname]):
            res = self.run(["blockdev", "--setro", f"/dev/{name}"])
            if res.returncode != 0:
                raise HelperError(f"could not set /dev/{name} read-only: {res.stderr.strip()}")
        if not self.read_only_flag(kname):
            raise HelperError(f"/dev/{kname} did not become read-only; refusing to continue")

    # ── commands ────────────────────────────────────────────────────────────────
    def cmd_status(self) -> dict:
        return {"uid": os.getuid(), "source_root": str(self.cfg.source_root), "dest_root": str(self.cfg.dest_root),
                "mirror_root": str(self.cfg.mirror_root)}

    def cmd_setro(self, dev: str) -> dict:
        dev = self.check_dev(dev)
        self._require_block(dev)
        kname = self.kname(dev)
        if self.allowlisted(self.disk_of(kname)):
            raise HelperError("this disk is the system disk or a registered destination")
        self._setro(kname)
        return {"read_only": True}

    @staticmethod
    def _head(dev: str) -> bytes:
        """The first sectors of a device (read only)."""
        fd = os.open(dev, os.O_RDONLY | os.O_CLOEXEC)
        try:
            return os.pread(fd, signatures.READ_BYTES, 0)
        finally:
            os.close(fd)

    def cmd_read_signature(self, dev: str) -> dict:
        dev = self.check_dev(dev)
        self._require_block(dev)
        data = self._head(dev)
        res = self.run(["blkid", "-p", "-o", "export", dev])
        blkid = {}
        for line in (res.stdout or "").splitlines():
            key, _, value = line.partition("=")
            if key in ("TYPE", "UUID", "LABEL", "PART_ENTRY_UUID", "PART_ENTRY_TYPE", "PTUUID"):
                blkid[key] = blkid_value(value)
        return {"detected": signatures.detect(data), "entropy": round(signatures.entropy(data), 3),
                "head_b64": base64.b64encode(data[:4096]).decode(), "blkid": blkid}

    def _own_scope(self, cmd: list[str], target: str) -> list[str]:
        """Run a FUSE mount (ntfs-3g, apfs-fuse) in a systemd scope of its own.

        Such a filesystem is a program that runs for as long as the disk is mounted. Started
        straight from the helper it would belong to the helper's service, and systemd stops a
        service's programs with it: every restart of the helper (each update does one) would
        unmount the NTFS drives, leaving their folders as empty folders on the system disk.
        In a scope of its own it keeps running until the disk is unmounted, and at shutdown
        it's stopped like any other program (ntfs-3g then finishes writing and unmounts)."""
        if not self.systemd_run or cmd[0] == "mount":
            return cmd
        return [self.systemd_run, "--scope", "--quiet", "--collect", f"--description=Archivist: disk at {target}",
                "--", *cmd]

    def _run_mount(self, cmd: list[str], target: str):
        """Run a mount command, a FUSE one in its own scope. Should that fail (systemd not
        answering, say), the mount is run directly, as before scopes were used: a disk that
        can't be mounted is worse than one a helper restart unmounts (the worker mounts it again)."""
        scoped = self._own_scope(cmd, target)
        res = self.run(scoped)
        if res.returncode != 0 and scoped is not cmd and not any(m.target == target for m in self.mounts()):
            log.warning("mounting %s in a scope of its own failed (%s); mounting it directly", target,
                        (res.stderr or res.stdout or "").strip())
            res = self.run(cmd)
        return res

    def _clear_dead_mount(self, target: str) -> None:
        """A FUSE mount whose program has stopped is still listed, but its folder can't be opened
        ("Transport endpoint is not connected"): take it away so the disk can be mounted again."""
        if not any(m.target == target for m in self.mounts()):
            return
        try:
            os.listdir(target)
        except OSError as e:
            if e.errno in (errno.ENOTCONN, errno.EIO, errno.ENXIO, errno.ENODEV):
                log.warning("%s was a mount whose program had stopped (%s); unmounting what's left", target, e)
                self.run(["umount", "-l", target])

    def cmd_mount_source(self, dev: str, fstype: str, codepage: str | None = None) -> dict:
        dev = self.check_dev(dev)
        self._require_block(dev)
        kname = self.kname(dev)
        disk = self.disk_of(kname)
        if self.allowlisted(disk) or self.is_system_disk(disk):
            raise HelperError("this disk is the system disk or a registered destination, so it can't be a source")
        target = str(self.cfg.source_root / kname)
        self._clear_dead_mount(target)
        for m in self.mounts():
            if m.source == f"/dev/{kname}":
                if m.target == target and mountopts.is_read_only_mount(m.options):
                    return {"mount_path": target, "already": True}
                raise HelperError(f"/dev/{kname} is already mounted at {m.target}. Unmount it first.")
        self._setro(kname)
        os.makedirs(target, exist_ok=True)
        cmd = mountopts.source_mount_command(fstype, dev, target, uid=self.uid, gid=self.gid, codepage=codepage)
        res = self._run_mount(cmd, target)
        if res.returncode != 0:
            raise HelperError(f"mount failed: {(res.stderr or res.stdout).strip()}")
        mine = [m for m in self.mounts() if m.target == target]
        if not mine or not mountopts.is_read_only_mount(mine[-1].options):
            self.run(["umount", target])
            raise HelperError("the mount did not come up read-only, so it was undone")
        self._forget_erase(disk)        # it has a readable filesystem: not a disk left half-erased
        return {"mount_path": target, "already": False, "command": cmd}

    def cmd_unmount(self, path: str, lazy: bool = False) -> dict:
        real = os.path.realpath(path)
        src = os.path.realpath(self.cfg.source_root)
        roots = {os.path.realpath(self.cfg.dest_root), os.path.realpath(self.cfg.mirror_root)}
        archive = real in roots or (os.path.dirname(real) in roots and SLOT_RE.match(os.path.basename(real)))
        if not (real.startswith(src + os.sep) or archive):
            raise HelperError(f"{path} is not an Archivist mount")
        if not any(m.target == real for m in self.mounts()):
            return {"unmounted": False, "reason": "not mounted"}
        res = self.run(["umount", "-l", real] if lazy else ["umount", real])
        if res.returncode != 0:
            raise HelperError(f"unmount failed: {res.stderr.strip()}")
        return {"unmounted": True}

    def cmd_smart(self, dev: str, dtype: str | None = None) -> dict:
        dev = self.check_dev(dev)
        self._require_block(dev)
        if dtype not in SMART_TYPES:
            raise HelperError(f"unsupported SMART device type {dtype!r}")
        disk = "/dev/" + self.disk_of(self.kname(dev))
        cmd = ["smartctl", "-j", "-a"] + (["-d", dtype] if dtype else []) + [disk]
        res = self.run(cmd)
        try:
            data = json.loads(res.stdout or "{}")
        except json.JSONDecodeError:
            data = {}
        return {"exit_code": res.returncode, "data": data}

    def _archive_root(self, role: str) -> str:
        if role == "destination":
            return str(self.cfg.dest_root)
        if role == "mirror":
            return str(self.cfg.mirror_root)
        raise HelperError(f"unknown archive disk role {role!r}")

    def cmd_register_destination(self, dev: str, label: str = "", role: str = "destination") -> dict:
        """Put the disk on the writable-disks list: the destination, or the mirror (a second
        copy of the archive)."""
        self._archive_root(role)
        dev = self.check_dev(dev)
        self._require_block(dev)
        disk = self.disk_of(self.kname(dev))
        if self.is_system_disk(disk) and not self.allowlisted(disk):
            raise HelperError("this looks like the system disk; it can't be used as the destination")
        ptuuid, size = self.disk_identity(disk)
        if not ptuuid:
            raise HelperError("this disk has no partition-table ID. Format it with a GPT partition table first "
                              "(the setup guide shows how).")
        if not self.allowlisted(disk):
            clean = re.sub(r"[^\w .-]", "", label)[:60]
            line = f"ptuuid={ptuuid} size={size} # {role} {clean} added {datetime.now():%Y-%m-%d}\n"
            path = self.cfg.writable_disks_file
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a") as fh:
                fh.write(line)
        for name in [disk, *self.partitions_of(disk)]:
            self.run(["blockdev", "--setrw", f"/dev/{name}"])
        return {"registered": True, "ptuuid": ptuuid}

    def _archive_slot(self, role: str, slot) -> str:
        """Where archive disk number ``slot`` of the archive (or of its second copy) is mounted."""
        root = self._archive_root(role)
        if slot is None:
            return root                 # a worker from before archive disks were numbered
        if not SLOT_RE.match(str(slot)):
            raise HelperError(f"bad archive disk number {slot!r}")
        return os.path.join(root, str(int(slot)))

    def cmd_mount_destination(self, dev: str, fstype: str, role: str = "destination", slot=None) -> dict:
        target = self._archive_slot(role, slot)
        roots = {self._archive_root("destination"), self._archive_root("mirror")}
        dev = self.check_dev(dev)
        self._require_block(dev)
        kname = self.kname(dev)
        disk = self.disk_of(kname)
        if not self.allowlisted(disk):
            raise HelperError("this disk isn't registered as a destination")
        mine = f"/dev/{kname}"
        self._clear_dead_mount(target)
        for m in self.mounts():
            if m.target == target:
                if m.source == mine:
                    return {"mount_path": target, "already": True}
                raise HelperError(f"something else is mounted at {target}")
            archive = m.target in roots or os.path.dirname(m.target) in roots
            if m.source == mine and archive:
                if m.target in roots and target not in roots:
                    # Mounted the old way, straight at the root, before archive disks were numbered:
                    # unmount it there, so it can be mounted at its number.
                    res = self.run(["umount", m.target])
                    if res.returncode != 0:
                        raise HelperError(f"couldn't unmount it from {m.target}: {(res.stderr or res.stdout).strip()}")
                    continue
                raise HelperError(f"this disk is already mounted at {m.target}")
            if m.target in roots and target not in roots and os.path.dirname(target) == m.target:
                raise HelperError(f"another disk is mounted at {m.target}, where archive disks used to go. Unmount "
                                  f"it (sudo umount {m.target}) or run the setup script again.")
        os.makedirs(target, exist_ok=True)
        res = self._run_mount(mountopts.dest_mount_command(fstype, dev, target, uid=self.uid, gid=self.gid), target)
        if res.returncode != 0:
            raise HelperError(f"mount failed: {(res.stderr or res.stdout).strip()}")
        if fstype in ("ext4", "xfs", "btrfs"):
            os.chown(target, self.uid, self.gid)
        return {"mount_path": target, "already": False}

    def cmd_flush_destination(self, dev: str) -> dict:
        """Write out and forget the destination's cached blocks, so copies are read back from
        the disk itself when they're verified (ntfs-3g reads through the device's cache)."""
        dev = self.check_dev(dev)
        self._require_block(dev)
        if not self.allowlisted(self.disk_of(self.kname(dev))):
            raise HelperError("this disk isn't registered as a destination")
        res = self.run(["blockdev", "--flushbufs", dev])
        if res.returncode != 0:
            raise HelperError(f"flushing the destination's cache failed: {(res.stderr or res.stdout).strip()}")
        return {"flushed": True}

    def _blkid(self, dev: str) -> dict:
        res = self.run(["blkid", "-p", "-o", "export", dev])
        out = {}
        for line in (res.stdout or "").splitlines():
            key, _, value = line.partition("=")
            out[key] = blkid_value(value)
        return out

    def _sectors(self, kname: str) -> int:
        try:
            return int((Path(self.sysfs) / "class/block" / kname / "size").read_text().strip())
        except (OSError, ValueError):
            return 0

    @staticmethod
    def _have(tool: str) -> bool:
        import shutil
        return shutil.which(tool) is not None

    def _must(self, cmd: list[str], what: str) -> None:
        """Run one step of erasing a disk; it must succeed, within its time limit."""
        limit = STEP_TIMEOUT.get(cmd[0], 180)
        started = time.monotonic()
        try:
            res = self.run(cmd, timeout=limit)
        except subprocess.TimeoutExpired:
            log.warning("erase: %s didn't finish in %ds and was stopped", what, limit)
            raise HelperError(f"{what} didn't finish in {limit // 60} minutes, so it was stopped. The drive may be "
                              "failing, or its USB connection dropping out.") from None
        log.info("erase: %s took %.1fs (exit %s)", what, time.monotonic() - started, res.returncode)
        if res.returncode != 0:
            raise HelperError(f"{what} failed: {(res.stderr or res.stdout).strip()}")

    def _try(self, cmd: list[str], timeout: float = 180) -> None:
        """A step whose failure doesn't matter."""
        try:
            self.run(cmd, timeout=timeout)
        except subprocess.TimeoutExpired:
            log.warning("erase: %s didn't finish in %ds", " ".join(cmd), timeout)

    def _settle(self) -> None:
        """Wait for udev to finish handling the last change to a disk being erased."""
        self._try(["udevadm", "settle", "--timeout=60"], timeout=120)

    def _writable(self, *names: str) -> None:
        for name in names:
            self._must(["blockdev", "--setrw", f"/dev/{name}"], f"making /dev/{name} writable")

    def _mark_erasing(self, disk: str) -> None:
        """Tell archivist-ro to leave this disk as it is while it's erased. The mark names the
        disk's size too, so a different disk that comes to take its name isn't left alone."""
        self.erase_marks.mkdir(mode=0o755, parents=True, exist_ok=True)
        with open(self.erase_marks / disk, "w") as fh:
            fh.write(f"size={self._sectors(disk)}\n")

    def _unmark_erasing(self, disk: str) -> None:
        (self.erase_marks / disk).unlink(missing_ok=True)

    def clear_erase_marks(self) -> None:
        """At start-up no disk is being erased, so none is left out of the udev rule."""
        if self.erase_marks.is_dir():
            for mark in self.erase_marks.iterdir():
                mark.unlink(missing_ok=True)

    @contextlib.contextmanager
    def _erase_slot(self, disk: str):
        with self._erasing_lock:
            if disk in self._erasing:
                raise HelperError("this disk is being erased right now. Nothing else was done.")
            self._erasing.add(disk)
        try:
            yield
        finally:
            with self._erasing_lock:
                self._erasing.discard(disk)

    # Unfinished erases: written here, by root, before anything on a disk is touched, and
    # removed once it's formatted. Only a disk on this list may be erased again without a
    # listing of what's on it (finish_erase): one this helper itself started wiping.
    @property
    def _records_file(self) -> Path:
        return self.cfg.etc_dir / "unfinished-erases.json"

    def _erase_records(self) -> list[dict]:
        try:
            data = json.loads(self._records_file.read_text())
        except (OSError, ValueError):
            return []
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []

    def _save_erase_records(self, records: list[dict]) -> None:
        path = self._records_file
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w") as fh:
            json.dump(records, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def _disk_serial(self, disk: str) -> str:
        res = self.run(["lsblk", "-dno", "SERIAL", f"/dev/{disk}"])
        return (res.stdout or "").strip() if res.returncode == 0 else ""

    def _records_of(self, disk: str) -> tuple[list[dict], list[dict]]:
        """(records of this disk, the others): the same size, and the partition table this helper
        wrote or the same serial number."""
        recs = self._erase_records()
        if not recs:
            return [], []
        size = self._sectors(disk) * 512
        ptuuid = self._blkid(f"/dev/{disk}").get("PTUUID", "")
        serial = self._disk_serial(disk)
        mine, others = [], []
        for r in recs:
            same = r.get("disk_size") == size and size > 0 and (
                (r.get("ptuuid") and r["ptuuid"] == ptuuid) or (r.get("serial") and r["serial"] == serial))
            (mine if same else others).append(r)
        return mine, others

    def _forget_erase(self, disk: str) -> None:
        mine, others = self._records_of(disk)
        if mine:
            self._save_erase_records(others)

    def cmd_erase_disk(self, dev: str, part: str, fs_uuid: str, disk_size: int, listing_hash: str,
                       label: str = "") -> dict:
        """Erase a new disk that holds nothing of yours (only what its maker put on it, or
        nothing), and format it as one NTFS partition on a GPT partition table.

        Everything is checked here again, on what the disk holds now: it's the disk that was
        shown (size, the partition's filesystem ID, the same listing), it's not the system disk
        or an archive disk, only Archivist has it mounted (read-only, under the source root),
        and the listing made here passes the same rule as on the Drives page. The worker
        registers the new partition as an archive disk afterwards.
        """
        from archivist.devices import erase, identity
        dev, part = self.check_dev(dev), self.check_dev(part)
        self._require_block(dev)
        self._require_block(part)
        disk = self.kname(dev)
        pk = self.kname(part)
        if self.disk_of(disk) != disk:
            raise HelperError(f"{dev} is a partition, not a whole disk")
        if self.disk_of(pk) != disk:
            raise HelperError(f"{part} isn't on {dev}")
        with self._erase_slot(disk):
            if self.allowlisted(disk) or self.is_system_disk(disk):
                raise HelperError("this disk is the system disk or a registered archive disk; it's never erased")
            if not isinstance(disk_size, int) or self._sectors(disk) * 512 != disk_size:
                raise HelperError("this isn't the disk you confirmed (its size differs). Nothing was erased.")
            if not fs_uuid or self._blkid(part).get("UUID") != fs_uuid:
                raise HelperError("this isn't the drive you confirmed (its filesystem ID differs). Nothing was erased.")
            src = os.path.realpath(self.cfg.source_root)
            target = os.path.join(src, pk)
            mine = None
            for m in self._mounts_of_disk(disk):
                if not m.target.startswith(src + os.sep) or not mountopts.is_read_only_mount(m.options):
                    raise HelperError(f"{m.source} is mounted at {m.target} by something else. Nothing was erased.")
                if m.source == f"/dev/{pk}" and m.target == target:
                    mine = m
            if mine is None:
                raise HelperError("the drive isn't open read-only for Archivist to look at, so it can't be checked. "
                                  "Unplug it and plug it back in.")
            listing = identity.root_listing(target)
            if not listing.get("hash") or listing["hash"] != listing_hash:
                raise HelperError("what's on the drive changed since you looked. Nothing was erased.")
            sides = []
            for p in self.partitions_of(disk):
                if p != pk:
                    b = self._blkid(f"/dev/{p}")
                    sides.append({"kname": p, "parttype": b.get("PART_ENTRY_TYPE", ""), "label": b.get("LABEL", ""),
                                  "size": self._sectors(p) * 512})
            fp = {"listing_hash": listing["hash"], "listing_names": listing["names"], "listing_count": listing["count"]}
            verdict = erase.check(fp, erase.used_bytes(target), sides)
            if not verdict["ok"]:
                raise HelperError(f"it can't be erased: {verdict['why']} Nothing was erased.")
            self._require_erase_tools()
            for m in self._mounts_of_disk(disk):
                self._must(["umount", m.target], f"unmounting {m.target}")
            if self._mounts_of_disk(disk):
                raise HelperError("the drive is still mounted. Nothing was erased.")
            return self._wipe_and_format(disk, label)

    def cmd_finish_erase(self, dev: str, disk_size: int, label: str = "") -> dict:
        """Erase and format again a disk whose erasing this helper started and didn't finish
        (formatting timed out, the drive was unplugged, the PC lost power).

        There's nothing to list on such a disk, so instead it must be on this helper's own
        list of unfinished erases (its size, and the partition table written here or its
        serial number), and hold no filesystem and nothing that looks encrypted: a disk you
        formatted and used since then is never touched.
        """
        dev = self.check_dev(dev)
        self._require_block(dev)
        disk = self.kname(dev)
        if self.disk_of(disk) != disk:
            raise HelperError(f"{dev} is a partition, not a whole disk")
        with self._erase_slot(disk):
            if self.allowlisted(disk) or self.is_system_disk(disk):
                raise HelperError("this disk is the system disk or a registered archive disk; it's never erased")
            if not isinstance(disk_size, int) or self._sectors(disk) * 512 != disk_size:
                raise HelperError("this isn't the disk you confirmed (its size differs). Nothing was erased.")
            mine, _others = self._records_of(disk)
            if not mine:
                raise HelperError("Archivist has no record of starting to erase this disk, so it won't erase it now. "
                                  "Nothing was erased.")
            if self._mounts_of_disk(disk):
                raise HelperError("the disk is mounted, so it isn't as Archivist left it. Nothing was erased.")
            parts = self.partitions_of(disk)
            # Formatting stopped partway can leave an NTFS that can't be opened. On the partition
            # table written here, as its only partition, that one is this helper's own: it may go.
            # (Any filesystem that can be opened drops the record when it's mounted.)
            ptuuid = self._blkid(f"/dev/{disk}").get("PTUUID", "")
            own_ntfs = len(parts) == 1 and any(
                r.get("ptuuid") and r["ptuuid"] == ptuuid and r.get("step") == "formatting" for r in mine)
            for name in [disk, *parts]:
                b = self._blkid(f"/dev/{name}")
                head = self._head(f"/dev/{name}")
                found = b.get("TYPE") or (signatures.detect(head) if name != disk else None)
                if found and not (own_ntfs and name != disk and found == "ntfs"):
                    raise HelperError(f"/dev/{name} has a filesystem ({found}) on it now, so it isn't as Archivist "
                                      "left it. Nothing was erased.")
                if name != disk and signatures.entropy(head) > 7.9:
                    raise HelperError(f"/dev/{name} looks encrypted now, so it isn't as Archivist left it. Nothing "
                                      "was erased.")
            self._require_erase_tools()
            return self._wipe_and_format(disk, label or mine[-1].get("label") or "")

    def _require_erase_tools(self) -> None:
        missing = [t for t in ERASE_TOOLS if not self._have(t)]
        if missing:
            raise HelperError(f"{', '.join(missing)} isn't installed: run the setup script again (sudo "
                              "./deploy/setup.sh). Nothing was erased.")

    def _wipe_and_format(self, disk: str, label: str) -> dict:
        """Wipe a checked, unmounted disk and format it as one NTFS partition on GPT. A record
        of it is kept until it's done, so an erase that doesn't finish can be finished later."""
        from archivist.devices import erase
        size = self._sectors(disk) * 512
        rec = {"id": secrets.token_hex(8), "serial": self._disk_serial(disk), "disk_size": size, "ptuuid": "",
               "label": erase.fs_label(label), "started": datetime.now().isoformat(timespec="seconds"),
               "step": "wiping", "error": ""}
        _mine, others = self._records_of(disk)
        self._save_erase_records(others + [rec])

        def note(**kw) -> None:
            rec.update(kw)
            self._save_erase_records([r for r in self._erase_records() if r.get("id") != rec["id"]] + [rec])

        old = self.partitions_of(disk)
        new: list[str] = []
        log.info("erase: erasing /dev/%s (%d bytes, partitions %s)", disk, size, old)
        try:
            # udev keeps running throughout: parted waits for it to finish handling each change, and
            # stalls if it's paused. Its rule (archivist-ro) makes every disk read-only the moment
            # it changes, except one marked as being erased; and in case an older copy of the rule
            # is installed, the disk is made writable again before every step.
            self._mark_erasing(disk)
            try:
                self._writable(disk, *old)
                for name in old:
                    self._must(["wipefs", "--all", f"/dev/{name}"], f"clearing /dev/{name}")
                self._settle()
                self._writable(disk)
                self._must(["wipefs", "--all", f"/dev/{disk}"], f"clearing /dev/{disk}")
                note(step="partitioning")
                self._settle()
                self._writable(disk)
                self._must(["parted", "--script", f"/dev/{disk}", "mklabel", "gpt"], "writing a new partition table")
                self._settle()
                self._writable(disk)
                self._must(["parted", "--script", f"/dev/{disk}", "mkpart", "Archive", "ntfs", "1MiB", "100%"],
                           "adding the partition")
                self._try(["partprobe", f"/dev/{disk}"], timeout=STEP_TIMEOUT["partprobe"])
                self._settle()
                for _ in range(50):
                    new = self.partitions_of(disk)
                    if len(new) == 1:
                        break
                    time.sleep(0.2)
                if len(new) != 1:
                    raise HelperError(f"the new partition didn't appear (found {len(new)}); unplug the disk and plug "
                                      "it back in, then try again")
                note(step="formatting", ptuuid=self._blkid(f"/dev/{disk}").get("PTUUID", ""))
                self._writable(disk, new[0])
                try:
                    self._must(["mkfs.ntfs", "--quick", "--label", erase.fs_label(label), f"/dev/{new[0]}"],
                               "formatting it as NTFS")
                except HelperError:
                    # Leave no half-made filesystem that could pass for a finished one.
                    self._try(["blockdev", "--setrw", f"/dev/{new[0]}"], timeout=60)
                    self._try(["wipefs", "--all", f"/dev/{new[0]}"], timeout=120)
                    raise
            finally:
                # Read-only again, like any disk Archivist hasn't been told it may write to. Making
                # it an archive disk adds it to the allowlist, which makes it writable.
                self._unmark_erasing(disk)
                self._settle()
                for name in [disk, *self.partitions_of(disk)]:
                    self._try(["blockdev", "--setro", f"/dev/{name}"], timeout=60)
            made = self._blkid(f"/dev/{new[0]}")
            if made.get("TYPE") != "ntfs" or not made.get("UUID"):
                raise HelperError("formatting didn't leave an NTFS filesystem; unplug the disk and plug it back in, "
                                  "then try again")
        except Exception as e:
            note(error=str(e) or type(e).__name__)
            log.warning("erase: /dev/%s not finished: %s", disk, e)
            raise
        self._save_erase_records([r for r in self._erase_records() if r.get("id") != rec["id"]])
        log.info("erase: /dev/%s erased and formatted as NTFS", disk)
        return {"partition": f"/dev/{new[0]}", "fs_uuid": made["UUID"],
                "ptuuid": self._blkid(f"/dev/{disk}").get("PTUUID", "")}

    def cmd_allowlist(self) -> dict:
        return {"lines": [ln for ln in self._allowlist_lines() if ln.strip() and not ln.startswith("#")]}
