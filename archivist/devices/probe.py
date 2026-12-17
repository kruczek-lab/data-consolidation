"""What's plugged in: block devices from ``lsblk`` plus a few sysfs details."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from archivist.devices import linkspeed

SKIP_PREFIXES = ("ram", "zram", "sr", "fd", "nbd", "md", "dm-")


@dataclass
class VolumeInfo:
    kname: str
    dev_path: str
    disk_kname: str
    fstype: str = ""
    uuid: str = ""
    partuuid: str = ""
    label: str = ""
    size: int = 0
    part_number: int | None = None
    part_offset: int | None = None
    parttype: str = ""
    ptuuid: str = ""
    disk_size: int = 0
    serial: str = ""
    model: str = ""
    vendor: str = ""
    wwn: str = ""
    tran: str = ""
    rota: bool = True
    read_only: bool = False
    mountpoints: list[str] = field(default_factory=list)
    link: dict = field(default_factory=dict)
    crypt_parent: str | None = None     # set for an unlocked LUKS/BitLocker mapping

    def to_dict(self) -> dict:
        return asdict(self)


def _s(v) -> str:
    return "" if v is None else str(v).strip()


def _int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


class Probe:
    """Real hardware. Unprivileged: reads lsblk's JSON and sysfs."""

    def __init__(self, sysfs: str = "/sys", lsblk_json: str | None = None):
        self.sysfs = sysfs
        self._fixed_json = lsblk_json  # tests feed a captured lsblk output

    def _lsblk(self) -> dict:
        if self._fixed_json is not None:
            return json.loads(self._fixed_json)
        res = subprocess.run(["lsblk", "-J", "-b", "-O"], capture_output=True, text=True, timeout=30)
        if res.returncode != 0:
            return {"blockdevices": []}
        return json.loads(res.stdout or '{"blockdevices": []}')

    def _is_snap_image(self, kname: str) -> bool:
        try:
            backing = (Path(self.sysfs) / "class/block" / kname / "loop/backing_file").read_text().strip()
        except OSError:
            return False
        return backing.startswith(("/var/lib/snapd/", "/snap/")) or backing.endswith(".snap")

    def _sys_int(self, kname: str, attr: str) -> int | None:
        try:
            return int((Path(self.sysfs) / "class/block" / kname / attr).read_text().strip())
        except (OSError, ValueError):
            return None

    def list_volumes(self) -> list[VolumeInfo]:
        out: list[VolumeInfo] = []
        for disk in self._lsblk().get("blockdevices", []):
            kname = _s(disk.get("kname") or disk.get("name"))
            if kname.startswith(SKIP_PREFIXES):
                continue
            if disk.get("type") == "loop":
                # Only read-only loop devices: a ddrescue image attached with `losetup -r -P`.
                # Not the system's own images: Ubuntu's snap packages are read-only squashfs
                # images on loop devices too.
                if not disk.get("ro") or not disk.get("size"):
                    continue
                if _s(disk.get("fstype")).lower() == "squashfs" or self._is_snap_image(kname):
                    continue
            elif disk.get("type") != "disk":
                continue
            base = dict(
                disk_kname=kname,
                ptuuid=_s(disk.get("ptuuid")),
                disk_size=_int(disk.get("size")),
                serial=_s(disk.get("serial")),
                model=_s(disk.get("model")),
                vendor=_s(disk.get("vendor")),
                wwn=_s(disk.get("wwn")),
                tran=_s(disk.get("tran")),
                rota=bool(disk.get("rota")) if disk.get("rota") is not None else True,
                link={"bus": "loop"} if disk.get("type") == "loop" else linkspeed.link_info(kname, self.sysfs),
            )
            children = disk.get("children") or []
            parts = [c for c in children if c.get("type") == "part"]
            if not parts and (disk.get("fstype") or not children):
                out.append(self._volume(disk, base))
            for part in parts:
                out.append(self._volume(part, base))
                for crypt in part.get("children") or []:
                    if crypt.get("type") == "crypt":
                        v = self._volume(crypt, base)
                        v.crypt_parent = _s(part.get("kname") or part.get("name"))
                        out.append(v)
        return out

    def _volume(self, node: dict, base: dict) -> VolumeInfo:
        kname = _s(node.get("kname") or node.get("name"))
        mps = node.get("mountpoints") or ([node["mountpoint"]] if node.get("mountpoint") else [])
        start = self._sys_int(kname, "start")
        return VolumeInfo(
            kname=kname,
            dev_path=_s(node.get("path")) or f"/dev/{kname}",
            fstype=_s(node.get("fstype")),
            uuid=_s(node.get("uuid")),
            partuuid=_s(node.get("partuuid")),
            label=_s(node.get("label")),
            size=_int(node.get("size")),
            part_number=self._sys_int(kname, "partition"),
            part_offset=start * 512 if start is not None else None,
            parttype=_s(node.get("parttype")),
            read_only=bool(node.get("ro")),
            mountpoints=[m for m in mps if m],
            **base,
        )

    def present(self, kname: str) -> bool:
        return (Path(self.sysfs) / "class/block" / kname).exists()

    @staticmethod
    def used_bytes(mount_path: str | None) -> int | None:
        """Space used on a drive opened for a look (to tell a new drive with only its maker's software)."""
        from archivist.devices.erase import used_bytes
        return used_bytes(mount_path)

    def usb3_ports_available(self) -> bool:
        return linkspeed.has_usb3_root_hub(self.sysfs)


def read_allowlist(path: str | os.PathLike) -> set[tuple[str, str]]:
    """(ptuuid, size-in-sectors) pairs of disks that may be writable."""
    out = set()
    try:
        text = Path(path).read_text()
    except OSError:
        return out
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        fields = dict(f.split("=", 1) for f in line.split() if "=" in f)
        if fields.get("ptuuid"):
            out.add((fields["ptuuid"].lower(), fields.get("size", "")))
    return out


def disk_allowlisted(v: VolumeInfo, allow: set[tuple[str, str]]) -> bool:
    if not v.ptuuid:
        return False
    sectors = str(v.disk_size // 512) if v.disk_size else ""
    return (v.ptuuid.lower(), sectors) in allow
