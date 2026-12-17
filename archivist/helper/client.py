"""Talking to the root helper, and the interface the worker relies on."""

from __future__ import annotations

import json
import socket
from typing import Protocol

from archivist.helper.service import HelperError


class Helper(Protocol):
    def mount_source(self, dev: str, fstype: str, codepage: str | None = None) -> str: ...
    def unmount(self, path: str, lazy: bool = False) -> None: ...
    def setro(self, dev: str) -> None: ...
    def read_signature(self, dev: str) -> dict: ...
    def smart(self, dev: str, dtype: str | None = None) -> dict: ...
    def register_destination(self, dev: str, label: str = "", role: str = "destination") -> dict: ...
    def mount_destination(self, dev: str, fstype: str, role: str = "destination", slot: int | None = None) -> str: ...
    def flush_destination(self, dev: str) -> None: ...
    def erase_disk(self, dev: str, part: str, fs_uuid: str, disk_size: int, listing_hash: str,
                   label: str = "") -> dict: ...
    def finish_erase(self, dev: str, disk_size: int, label: str = "") -> dict: ...


# Erasing a disk runs several steps, formatting alone allowed an hour (helper.service.STEP_TIMEOUT).
ERASE_WAIT = 2 * 3600


class HelperClient:
    def __init__(self, socket_path: str, timeout: float = 240):
        self.path = str(socket_path)
        self.timeout = timeout

    def call(self, cmd: str, _wait: float | None = None, **args) -> dict:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(_wait or self.timeout)
                s.connect(self.path)
                s.sendall(json.dumps({"cmd": cmd, "args": args}).encode() + b"\n")
                buf = b""
                while not buf.endswith(b"\n"):
                    part = s.recv(65536)
                    if not part:
                        break
                    buf += part
        except (FileNotFoundError, ConnectionRefusedError):
            raise HelperError("the Archivist helper service isn't running (systemctl status archivist-helper)") from None
        except socket.timeout:
            raise HelperError(f"the helper didn't answer {cmd} in time") from None
        resp = json.loads(buf or b"{}")
        if not resp.get("ok"):
            raise HelperError(resp.get("error") or "helper error")
        return resp.get("result") or {}

    def status(self) -> dict:
        return self.call("status")

    def mount_source(self, dev, fstype, codepage=None) -> str:
        return self.call("mount_source", dev=dev, fstype=fstype, codepage=codepage)["mount_path"]

    def unmount(self, path, lazy=False) -> None:
        self.call("unmount", path=path, lazy=lazy)

    def setro(self, dev) -> None:
        self.call("setro", dev=dev)

    def read_signature(self, dev) -> dict:
        return self.call("read_signature", dev=dev)

    def smart(self, dev, dtype=None) -> dict:
        return self.call("smart", dev=dev, dtype=dtype)

    # The role is sent only for the mirror, so a helper from before mirrors still mounts the destination.
    def register_destination(self, dev, label="", role="destination") -> dict:
        extra = {"role": role} if role != "destination" else {}
        return self.call("register_destination", dev=dev, label=label, **extra)

    def mount_destination(self, dev, fstype, role="destination", slot=None) -> str:
        extra = {"role": role} if role != "destination" else {}
        if slot is not None:
            extra["slot"] = int(slot)
        return self.call("mount_destination", dev=dev, fstype=fstype, **extra)["mount_path"]

    def flush_destination(self, dev) -> None:
        self.call("flush_destination", dev=dev)

    def erase_disk(self, dev, part, fs_uuid, disk_size, listing_hash, label="") -> dict:
        return self.call("erase_disk", _wait=ERASE_WAIT, dev=dev, part=part, fs_uuid=fs_uuid,
                         disk_size=int(disk_size), listing_hash=listing_hash, label=label)

    def finish_erase(self, dev, disk_size, label="") -> dict:
        return self.call("finish_erase", _wait=ERASE_WAIT, dev=dev, disk_size=int(disk_size), label=label)
