"""How a drive is connected (USB 2, USB 3, SATA, NVMe) and whether that's holding it back."""

from __future__ import annotations

import glob
import os
import re
from pathlib import Path


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def link_info(disk_kname: str, sysfs: str = "/sys") -> dict:
    """Walk up the device's sysfs path to find its USB device, ATA link or NVMe controller."""
    node = Path(sysfs) / "class/block" / disk_kname
    if not node.exists():
        node = Path(sysfs) / "block" / disk_kname
    try:
        cur = Path(os.path.realpath(node))
    except OSError:
        return {"bus": "other"}
    info: dict = {"bus": "other"}
    driver = None
    root = Path(os.path.realpath(sysfs))
    while cur != cur.parent and cur != root:
        name = cur.name
        if (cur / "bInterfaceClass").exists() and (cur / "driver").exists() and driver is None:
            driver = os.path.basename(os.path.realpath(cur / "driver"))
        if (cur / "speed").exists() and (cur / "idVendor").exists():
            speed = _read(cur / "speed")
            info = {"bus": "usb", "mbps": int(float(speed)) if speed else None,
                    "device_version": _read(cur / "version"), "driver": driver,
                    "port": name}
            break
        m = re.fullmatch(r"ata(\d+)", name)
        if m:
            spd = _read(Path(sysfs) / f"class/ata_link/link{m.group(1)}/sata_spd")
            mbps = None
            mm = re.match(r"([\d.]+)\s*Gbps", spd)
            if mm:
                mbps = int(float(mm.group(1)) * 1000)
            info = {"bus": "sata", "mbps": mbps, "sata_spd": spd}
            break
        if name.startswith("nvme") and (cur / "device" / "current_link_speed").exists():
            info = {"bus": "nvme", "pcie_speed": _read(cur / "device" / "current_link_speed"),
                    "pcie_width": _read(cur / "device" / "current_link_width")}
            break
        if "virtio" in name:
            info = {"bus": "virtio"}
            break
        cur = cur.parent
    return info


def has_usb3_root_hub(sysfs: str = "/sys") -> bool:
    for path in glob.glob(os.path.join(sysfs, "bus/usb/devices/usb*/speed")):
        try:
            if int(float(Path(path).read_text().strip())) >= 5000:
                return True
        except (OSError, ValueError):
            continue
    return False


def describe(link: dict) -> str:
    bus = link.get("bus")
    mbps = link.get("mbps")
    if bus == "usb":
        names = {1: "USB 1.0", 12: "USB 1.1", 480: "USB 2", 5000: "USB 3 (5 Gb/s)",
                 10000: "USB 3 (10 Gb/s)", 20000: "USB 3 (20 Gb/s)"}
        text = names.get(mbps, f"USB ({mbps} Mb/s)")
        if link.get("driver") == "uas":
            text += ", UAS"
        return text
    if bus == "sata":
        return f"SATA ({link.get('sata_spd') or '?'})"
    if bus == "nvme":
        return f"NVMe ({link.get('pcie_speed') or '?'})"
    if bus == "loop":
        return "Disk image (read-only)"
    return "Unknown connection"


def assess(link: dict, usb3_ports: bool) -> tuple[bool, str]:
    """(slow, plain-language reason) for the drive card's slow-port warning."""
    if link.get("bus") != "usb" or not link.get("mbps"):
        return False, ""
    mbps = link["mbps"]
    version = (link.get("device_version") or "").strip()
    if mbps <= 12:
        return True, ("Connected at USB 1 speed (12 Mb/s or less), which is extremely slow. "
                      "Try another port or cable.")
    if mbps <= 480:
        if version.startswith("3") or version == "2.10":
            return True, ("Connected at USB 2 (480 Mb/s), but this drive looks USB 3-capable. "
                          "Use a blue USB 3 port and the drive's own cable: scans will be about 4× faster.")
        if usb3_ports:
            return True, ("Connected at USB 2 (480 Mb/s). This PC has USB 3 ports, so if the drive or its "
                          "enclosure supports USB 3, plug it into one of those.")
        return True, "Connected at USB 2 (480 Mb/s). This PC has no USB 3 ports, so this is as fast as it gets."
    return False, ""
