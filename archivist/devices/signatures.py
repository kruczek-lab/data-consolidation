"""Recognise filesystems and encryption from a volume's first sectors.

``blkid`` already reports most of these; this is the fallback when it reports
nothing, and the way to tell an encrypted container from a damaged one.
"""

from __future__ import annotations

import math
from collections import Counter

# GPT partition type of Apple Core Storage (FileVault 2 on older Macs, Fusion drives).
CORESTORAGE_GUID = "53746f72-6167-11aa-aa11-00306543ecac"
APFS_GUID = "7c3457ef-0000-11aa-aa11-00306543ecac"
BITLOCKER_BLKID = {"bitlocker", "BitLocker"}

READ_BYTES = 64 * 1024


def entropy(data: bytes) -> float:
    if not data:
        return 0.0
    counts = Counter(data)
    n = len(data)
    return -sum(c / n * math.log2(c / n) for c in counts.values())


def detect(data: bytes) -> str | None:
    """Return a filesystem/encryption name from raw volume bytes, or None."""
    if len(data) >= 11:
        oem = data[3:11]
        if oem == b"-FVE-FS-":
            return "bitlocker"
        if oem == b"NTFS    ":
            return "ntfs"
        if oem == b"EXFAT   ":
            return "exfat"
    if data[:6] == b"LUKS\xba\xbe" or data[:6] == b"SKUL\xba\xbe":
        return "crypto_LUKS"
    if len(data) >= 90 and data[82:90] == b"FAT32   ":
        return "vfat"
    if len(data) >= 62 and data[54:62] in (b"FAT12   ", b"FAT16   ", b"FAT     "):
        return "vfat"
    if len(data) >= 36 and data[32:36] == b"NXSB":
        return "apfs"
    if len(data) >= 1026 and data[1024:1026] in (b"H+", b"HX"):
        return "hfsplus"
    if len(data) >= 1026 and data[1024:1026] == b"BD":
        return "hfs"
    if len(data) >= 1082 and data[1080:1082] == b"\x53\xef":
        return "ext4"
    if data[:4] == b"XFSB":
        return "xfs"
    return None


def classify(fstype: str | None, parttype: str | None, data: bytes | None = None,
             entropy_value: float | None = None) -> dict:
    """Combine blkid's answer, the partition type and (optionally) raw bytes.

    Returns ``{"fstype", "encryption", "explanation"}`` where encryption is one of
    None, "bitlocker", "luks", "filevault", "unknown".
    """
    fs = (fstype or "").strip()
    pt = (parttype or "").lower()
    if not fs and data:
        fs = detect(data) or ""
    if fs in BITLOCKER_BLKID or fs == "bitlocker":
        return {"fstype": "bitlocker", "encryption": "bitlocker",
                "explanation": "This partition is encrypted with BitLocker. Unlock it read-only first "
                               "(sudo cryptsetup open --type bitlk --readonly <device> <name>), then it appears as a new volume."}
    if fs == "crypto_LUKS":
        return {"fstype": fs, "encryption": "luks",
                "explanation": "This partition is LUKS-encrypted. Unlock it read-only first "
                               "(sudo cryptsetup open --readonly <device> <name>), then it appears as a new volume."}
    if pt == CORESTORAGE_GUID:
        return {"fstype": "corestorage", "encryption": "filevault",
                "explanation": "This is an Apple Core Storage volume, usually FileVault 2 on an older Mac. "
                               "Unlock it read-only with fvdemount, or copy it on a Mac."}
    if fs:
        return {"fstype": fs, "encryption": None, "explanation": ""}
    if entropy_value is None and data:
        entropy_value = entropy(data)
    if (entropy_value or 0) > 7.9:
        return {"fstype": "", "encryption": "unknown",
                "explanation": "No recognisable filesystem, and the data looks random. It's probably an encrypted "
                               "container (for example VeraCrypt), or the start of the partition is damaged."}
    return {"fstype": "", "encryption": None,
            "explanation": "No recognisable filesystem on this partition."}
