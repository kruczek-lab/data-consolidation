"""Fake hardware backed by a synthetic dataset, for tests and for trying the UI.

``FakeProbe`` reports the dataset's devices that are "plugged in". ``FakeHelper``
"mounts" a device by pointing at its directory. Unplugging renames the directory away,
so a running scan really does lose its files, exactly like a yanked USB cable.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from archivist.devices.probe import VolumeInfo
from archivist.helper.service import HelperError

_lock = threading.Lock()


class FakeHardware:
    def __init__(self, dataset_root: str | os.PathLike):
        self.root = Path(dataset_root)
        self.devices = {d["kname"]: d for d in json.loads((self.root / "devices.json").read_text())}
        self.state_file = self.root / "state.json"
        if not self.state_file.exists():
            self._save({k: bool(d.get("attached")) for k, d in self.devices.items()})
        self.dest_dir = self.root / "destination"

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

    def _hidden_dir(self, kname: str) -> Path:
        return self.root / "drives" / f".unplugged-{self.devices[kname]['drive']}"

    def plug(self, kname: str) -> None:
        with _lock:
            hidden = self._hidden_dir(kname)
            if hidden.exists() and not self.drive_dir(kname).exists():
                os.rename(hidden, self.drive_dir(kname))
            state = self._load()
            state[kname] = True
            self._save(state)

    def unplug(self, kname: str) -> None:
        """Yank the cable: the drive's files disappear immediately."""
        with _lock:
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

    def usb3_ports_available(self) -> bool:
        return True


class FakeHelper:
    def __init__(self, hw: FakeHardware):
        self.hw = hw
        self.calls: list[tuple] = []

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

    def register_destination(self, dev, label="") -> dict:
        self.calls.append(("register_destination", dev))
        return {"registered": True}

    def mount_destination(self, dev, fstype) -> str:
        self.hw.dest_dir.mkdir(exist_ok=True)
        return str(self.hw.dest_dir)
