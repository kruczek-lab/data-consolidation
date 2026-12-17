"""Fake hardware backed by a synthetic dataset, for tests and for trying the UI.

``FakeProbe`` reports the dataset's devices that are "plugged in". ``FakeHelper``
"mounts" a device by pointing at its directory. Unplugging renames the directory away,
so a running scan really does lose its files, exactly like a yanked USB cable.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import zlib
from pathlib import Path

from archivist.devices.probe import VolumeInfo
from archivist.helper.service import HelperError

_lock = threading.Lock()


class FakeHardware:
    def __init__(self, dataset_root: str | os.PathLike):
        self.root = Path(dataset_root)
        self.devices = {d["kname"]: d for d in json.loads((self.root / "devices.json").read_text())}
        extra = self.root / "extra_devices.json"
        if extra.exists():
            self.devices.update({d["kname"]: d for d in json.loads(extra.read_text())})
        self.state_file = self.root / "state.json"
        if not self.state_file.exists():
            self._save({k: bool(d.get("attached")) for k, d in self.devices.items()})
        self.dest_dir = self.root / "destination"
        self.mirror_dir = self.root / "mirror"
        self.roles_file = self.root / "archive_roles.json"

    # state -----------------------------------------------------------------
    def _load(self) -> dict:
        try:
            return json.loads(self.state_file.read_text())
        except (OSError, json.JSONDecodeError):
            return {}

    def _save(self, state: dict) -> None:
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(state))
        os.replace(tmp, self.state_file)

    def attached(self, kname: str) -> bool:
        return bool(self._load().get(kname))

    def drive_dir(self, kname: str) -> Path:
        return self.root / "drives" / self.devices[kname]["drive"]

    def add_blank_disk(self, kname: str = "sdz1", label: str = "New archive disk", size: int = 8 * 10 ** 12,
                       attached: bool = True, description: str = "An empty disk: use it for the archive to try copying",
                       capacity: int | None = None, fstype: str = "ntfs") -> str:
        """A new, empty disk (NTFS: for the archive or its second copy). Kept in extra_devices.json.

        ``capacity``: how much the disk holds, as fs_space() reports it (else the free space
        of the folder the fake lives in)."""
        d = {"kname": kname, "drive": f"blank-{kname}", "disk_kname": kname.rstrip("0123456789"), "fstype": fstype,
             "uuid": f"BLANK{kname.upper()}0000", "partuuid": f"blank-{kname}-part", "label": label, "size": size,
             "ptuuid": f"blank-{kname}-pt", "serial": f"BLANK-{kname}", "model": "Blank Disk", "vendor": "Fake",
             "tran": "usb", "rota": True, "link": {"bus": "usb", "mbps": 5000, "usb_driver": "uas"},
             "description": description, "capacity": capacity}
        extra = self.root / "extra_devices.json"
        rows = json.loads(extra.read_text()) if extra.exists() else []
        rows = [r for r in rows if r["kname"] != kname] + [d]
        extra.write_text(json.dumps(rows))
        self.devices[kname] = d
        self.drive_dir(kname).mkdir(parents=True, exist_ok=True)
        with _lock:
            state = self._load()
            state[kname] = attached
            self._save(state)
        return kname

    MAKERS_FILES = {"WD Discovery/WD Discovery for Windows.exe": 96_000_000,
                    "WD Discovery/WD Discovery for Mac.dmg": 88_000_000,
                    "Install WD Discovery for Windows.exe": 1_200_000, "Install WD Discovery for Mac.dmg": 900_000,
                    "Autorun.inf": 120, "Warranty.pdf": 210_000}

    def add_makers_disk(self, kname: str = "sdv1", label: str = "My Passport", size: int = 5 * 10 ** 12,
                        attached: bool = True, files: dict[str, int] | None = None, fstype: str = "exfat") -> str:
        """A new drive as it comes from the shop: exFAT, with only its maker's software on it
        (sparse files, so they take no room here). It can be erased to become an archive disk."""
        d = {"kname": kname, "drive": f"new-{kname}", "disk_kname": kname.rstrip("0123456789"), "fstype": fstype,
             "uuid": "{0:04X}-{1:04X}".format(*divmod(zlib.crc32(f"{kname}:{label}".encode()), 0x10000)),
             "partuuid": f"new-{kname}-part", "label": label, "size": size, "ptuuid": f"new-{kname}-pt",
             "serial": f"WX{kname.upper()}1234", "model": "WD My Passport 2626", "vendor": "WD", "tran": "usb",
             "rota": True, "link": {"bus": "usb", "mbps": 5000, "usb_driver": "uas"},
             "description": "A new drive with only its maker's software on it: erase it to use it for the archive"}
        self._save_extra(d)
        top = self.drive_dir(kname)
        for rel, n in (self.MAKERS_FILES if files is None else files).items():
            path = top / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "wb") as fh:
                fh.truncate(n)
        with _lock:
            state = self._load()
            state[kname] = attached
            self._save(state)
        return kname

    def _save_extra(self, d: dict) -> None:
        extra = self.root / "extra_devices.json"
        rows = json.loads(extra.read_text()) if extra.exists() else []
        rows = [r for r in rows if r["kname"] != d["kname"]] + [d]
        extra.write_text(json.dumps(rows))
        self.devices[d["kname"]] = d
        self.drive_dir(d["kname"]).mkdir(parents=True, exist_ok=True)

    def erase(self, kname: str, label: str) -> dict:
        """What formatting does: the drive comes back empty, NTFS, with new IDs."""
        d = dict(self.devices[kname])
        shutil.rmtree(self.drive_dir(kname), ignore_errors=True)
        n = d.get("erased", 0) + 1
        d.update(drive=f"blank-{kname}", fstype="ntfs", uuid=f"ERASED{kname.upper()}{n:04d}", label=label[:32],
                 ptuuid=f"erased-{kname}-pt{n}", partuuid=f"erased-{kname}-part{n}", erased=n,
                 description="Erased from the Drives page")
        self._save_extra(d)
        return d

    def wipe(self, kname: str) -> dict:
        """What an erase that stopped partway leaves: a new partition table and no filesystem."""
        d = dict(self.devices[kname])
        shutil.rmtree(self.drive_dir(kname), ignore_errors=True)
        n = d.get("erased", 0) + 1
        d.update(drive=f"wiped-{kname}", fstype="", uuid="", label="", ptuuid=f"wiped-{kname}-pt{n}",
                 partuuid=f"wiped-{kname}-part{n}", erased=n, description="An erase that didn't finish")
        self._save_extra(d)
        return d

    def resize_blank_disks(self, size: int) -> None:
        """Make every blank disk hold ``size`` bytes (dev mode's --disk-mb)."""
        extra = self.root / "extra_devices.json"
        rows = json.loads(extra.read_text()) if extra.exists() else []
        for r in rows:
            if r["drive"].startswith("blank-"):
                r["capacity"] = r["size"] = size
                self.devices[r["kname"]] = r
        extra.write_text(json.dumps(rows))

    def is_destination(self, kname: str) -> bool:
        """A blank disk: the destination or the mirror once registered."""
        return self.devices.get(kname, {}).get("drive", "").startswith("blank-")

    def roles(self) -> dict[str, dict]:
        """kname -> {"role": destination | mirror, "slot": its number}."""
        try:
            raw = json.loads(self.roles_file.read_text())
        except (OSError, json.JSONDecodeError):
            return {}
        return {k: (v if isinstance(v, dict) else {"role": v, "slot": 1}) for k, v in raw.items()}

    def set_role(self, kname: str, role: str, slot: int | None = None) -> None:
        roles = self.roles()
        old = roles.get(kname) or {}
        roles[kname] = {"role": role, "slot": slot or old.get("slot") or 1}
        self.roles_file.write_text(json.dumps(roles))

    def archive_dir(self, kname: str) -> Path | None:
        """Where a registered blank disk keeps its files (where it's "mounted"): archive disk 1
        in destination/, disk 2 in destination-2/, ...; second-copy disks in mirror/, mirror-2/."""
        r = self.roles().get(kname)
        if not r or r["role"] not in ("destination", "mirror"):
            return None
        base = self.dest_dir if r["role"] == "destination" else self.mirror_dir
        slot = int(r.get("slot") or 1)
        return base if slot == 1 else base.with_name(f"{base.name}-{slot}")

    def fs_space(self, path) -> tuple[int, int]:
        """Like safety.io.fs_space, but a blank disk with a capacity is as full as its files make it."""
        real = os.path.realpath(path)
        for kname, d in self.devices.items():
            cap = d.get("capacity")
            where = self.archive_dir(kname) if cap else None
            if where is not None and (real == str(where) or real.startswith(str(where) + os.sep)):
                used = 0
                for dirpath, _dirs, files in os.walk(where):
                    for f in files:
                        try:
                            used += -(-os.lstat(os.path.join(dirpath, f)).st_size // 4096) * 4096
                        except OSError:
                            pass
                return max(0, cap - used), cap
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize

    def _hidden_dir(self, kname: str) -> Path:
        return self.root / "drives" / f".unplugged-{self.devices[kname]['drive']}"

    def plug(self, kname: str) -> None:
        with _lock:
            where = self.archive_dir(kname)
            if where is not None:
                hidden = self.root / f".unplugged-{where.name}"
                if hidden.exists() and not where.exists():
                    os.rename(hidden, where)
            hidden = self._hidden_dir(kname)
            if hidden.exists() and not self.drive_dir(kname).exists():
                os.rename(hidden, self.drive_dir(kname))
            state = self._load()
            state[kname] = True
            self._save(state)

    def unplug(self, kname: str) -> None:
        """Yank the cable: the drive's files disappear immediately."""
        with _lock:
            where = self.archive_dir(kname)
            if where is not None and where.exists():
                os.rename(where, self.root / f".unplugged-{where.name}")
            d = self.drive_dir(kname)
            if d.exists():
                os.rename(d, self._hidden_dir(kname))
            state = self._load()
            state[kname] = False
            self._save(state)

    def by_drive(self, drive: str) -> str:
        return next(k for k, d in self.devices.items() if d["drive"] == drive)


class FakeProbe:
    def __init__(self, hw: FakeHardware):
        self.hw = hw

    def list_volumes(self) -> list[VolumeInfo]:
        out = []
        for kname, d in self.hw.devices.items():
            if not self.hw.attached(kname):
                continue
            out.append(VolumeInfo(
                kname=kname, dev_path=f"/dev/{kname}", disk_kname=d["disk_kname"], fstype=d["fstype"],
                uuid=d["uuid"], partuuid=d["partuuid"], label=d["label"], size=d["size"],
                part_number=1, part_offset=d.get("part_offset"), parttype=d.get("parttype", ""), ptuuid=d["ptuuid"],
                disk_size=d["size"] + 2 * 1048576, serial=d["serial"], model=d["model"], vendor=d["vendor"],
                tran=d["tran"], rota=d["rota"], link=dict(d["link"]),
            ))
        return out

    def present(self, kname: str) -> bool:
        return kname in self.hw.devices and self.hw.attached(kname)

    @staticmethod
    def used_bytes(mount_path: str | None) -> int | None:
        """What the files in the drive's folder add up to (not the space used where the fake lives)."""
        if not mount_path or not os.path.isdir(mount_path):
            return None
        total = 0
        for dirpath, _dirs, files in os.walk(mount_path):
            for f in files:
                try:
                    total += os.lstat(os.path.join(dirpath, f)).st_size
                except OSError:
                    pass
        return total

    def usb3_ports_available(self) -> bool:
        return True


class FakeHelper:
    def __init__(self, hw: FakeHardware, allowlist: str | os.PathLike | None = None):
        self.hw = hw
        self.calls: list[tuple] = []
        self.allowlist = Path(allowlist) if allowlist else None
        self.unfinished: dict[str, dict] = {}    # serial -> an erase started and not finished, as the helper keeps

    def _kname(self, dev: str) -> str:
        k = os.path.basename(dev)
        if k not in self.hw.devices:
            raise HelperError(f"{dev} is not connected")
        return k

    def mount_source(self, dev, fstype, codepage=None) -> str:
        k = self._kname(dev)
        self.calls.append(("mount_source", k, fstype, codepage))
        if not self.hw.attached(k) or not self.hw.drive_dir(k).exists():
            raise HelperError(f"{dev} is not connected")
        self.unfinished.pop(self.hw.devices[k]["serial"], None)     # readable: not left half-erased
        return str(self.hw.drive_dir(k))

    def unmount(self, path, lazy=False) -> None:
        self.calls.append(("unmount", path, lazy))

    def setro(self, dev) -> None:
        self.calls.append(("setro", dev))

    def read_signature(self, dev) -> dict:
        k = self._kname(dev)
        d = self.hw.devices[k]
        return {"detected": d["fstype"] or None, "entropy": 4.0,
                "blkid": {"TYPE": d["fstype"], "UUID": d["uuid"], "LABEL": d["label"]}}

    def smart(self, dev, dtype=None) -> dict:
        k = self._kname(dev)
        data = self.hw.devices[k].get("smart")
        if data is None:
            return {"exit_code": 2, "data": {}}
        return {"exit_code": 0, "data": data}

    def register_destination(self, dev, label="", role="destination") -> dict:
        """Like the real helper: the disk goes on the writable-disks list, so it's known
        as the destination (or the mirror) when it's plugged in again."""
        self.calls.append(("register_destination", dev, role))
        k = self._kname(dev)
        d = self.hw.devices[k]
        self.hw.set_role(k, role)
        if self.allowlist is not None:
            self.allowlist.parent.mkdir(parents=True, exist_ok=True)
            with open(self.allowlist, "a") as fh:
                fh.write(f"ptuuid={d['ptuuid']} size={(d['size'] + 2 * 1048576) // 512} # {role} {label}\n")
        return {"registered": True, "ptuuid": d["ptuuid"]}

    def erase_disk(self, dev, part, fs_uuid, disk_size, listing_hash, label="") -> dict:
        """Like the real helper, with the checks it can make here: the same drive, the same listing."""
        from archivist.devices import erase, identity
        k = self._kname(part)
        self.calls.append(("erase_disk", dev, k))
        d = self.hw.devices[k]
        if not self.hw.attached(k):
            raise HelperError(f"{part} is not connected")
        if d["uuid"] != fs_uuid or d["size"] + 2 * 1048576 != disk_size:
            raise HelperError("this isn't the drive you confirmed. Nothing was erased.")
        listing = identity.root_listing(str(self.hw.drive_dir(k)))
        if listing["hash"] != listing_hash:
            raise HelperError("what's on the drive changed since you looked. Nothing was erased.")
        fp = {"listing_hash": listing["hash"], "listing_names": listing["names"], "listing_count": listing["count"]}
        verdict = erase.check(fp, FakeProbe.used_bytes(str(self.hw.drive_dir(k))))
        if not verdict["ok"]:
            raise HelperError(f"it can't be erased: {verdict['why']} Nothing was erased.")
        return self._wipe_and_format(k, label)

    def _wipe_and_format(self, k: str, label: str) -> dict:
        """``hw.erase_fail``: the error to stop with partway (a format that timed out, say)."""
        from archivist.devices import erase
        d = self.hw.devices[k]
        self.unfinished[d["serial"]] = {"disk_size": d["size"] + 2 * 1048576, "label": erase.fs_label(label)}
        if getattr(self.hw, "erase_fail", None):
            self.hw.wipe(k)
            raise HelperError(self.hw.erase_fail)
        new = self.hw.erase(k, erase.fs_label(label))
        self.unfinished.pop(d["serial"], None)
        return {"partition": f"/dev/{k}", "fs_uuid": new["uuid"], "ptuuid": new["ptuuid"]}

    def finish_erase(self, dev, disk_size, label="") -> dict:
        """Like the real helper: only a disk whose erasing it started itself, with no filesystem."""
        disk = os.path.basename(dev)
        k = next((k for k, d in self.hw.devices.items() if d["disk_kname"] == disk and self.hw.attached(k)), None)
        if k is None:
            raise HelperError(f"{dev} is not connected")
        self.calls.append(("finish_erase", dev, k))
        d = self.hw.devices[k]
        rec = self.unfinished.get(d["serial"])
        if not rec or rec["disk_size"] != disk_size:
            raise HelperError("Archivist has no record of starting to erase this disk, so it won't erase it now. "
                              "Nothing was erased.")
        if d["fstype"]:
            raise HelperError(f"/dev/{k} has a filesystem ({d['fstype']}) on it now, so it isn't as Archivist left it. "
                              "Nothing was erased.")
        return self._wipe_and_format(k, label or rec["label"])

    def flush_destination(self, dev) -> None:
        self.calls.append(("flush_destination", dev))
        if getattr(self.hw, "dest_flush_error", None):
            raise HelperError(self.hw.dest_flush_error)

    def mount_destination(self, dev, fstype, role="destination", slot=None) -> str:
        k = self._kname(dev)
        self.calls.append(("mount_destination", k, role, slot))
        if not self.hw.attached(k):
            raise HelperError(f"{dev} is not connected")
        self.hw.set_role(k, role, slot)
        where = self.hw.archive_dir(k)
        where.mkdir(exist_ok=True)
        return str(where)
