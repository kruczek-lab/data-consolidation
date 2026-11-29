"""Small helpers shared across the app: names, hashing, time, formatting."""

from __future__ import annotations

import unicodedata
from datetime import datetime, timezone

from blake3 import blake3

CHUNK = 1 << 20            # 1 MiB reads
PARTIAL_SPAN = 64 * 1024   # first and last 64 KiB


def decode_name(raw: bytes) -> str:
    """Display/comparison form of a filename: UTF-8 (invalid bytes replaced), then NFC.

    The exact bytes are always kept separately, so nothing is lost.
    """
    return unicodedata.normalize("NFC", raw.decode("utf-8", "replace"))


def ext_of(name: str) -> str:
    dot = name.rfind(".")
    if dot <= 0 or dot == len(name) - 1:
        return ""
    return name[dot + 1:].lower()


def partial_hash(size: int, head: bytes, tail: bytes) -> bytes:
    """16-byte fingerprint of a file's size, first 64 KiB and last 64 KiB.

    ``head`` is the first min(size, 64 KiB) bytes. ``tail`` is the last
    min(size - len(head), 64 KiB) bytes, so small files are covered exactly once.
    """
    h = blake3()
    h.update(size.to_bytes(8, "little"))
    h.update(head)
    h.update(tail)
    return h.digest(16)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value)


def human_bytes(n: int | float | None) -> str:
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1000 or unit == "TB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:.1f} {unit}" if n < 100 else f"{n:.0f} {unit}"
        n /= 1000
    return f"{n:.1f} TB"


EXT_KIND = {}
for _kind, _exts in {
    "photo": "jpg jpeg jpe heic heif hif tif tiff",
    "raw": "cr2 cr3 crw nef nrw arw srf sr2 dng orf rw2 raf pef srw x3f 3fr erf kdc mrw rwl",
    "image": "png gif bmp webp psd svg ico tga pcx jp2",
    "video": "mov mp4 m4v avi mts m2ts 3gp 3g2 mkv wmv mpg mpeg vob flv webm mod tod",
    "audio": "mp3 m4a m4p m4b aac flac wav aif aiff wma ogg oga opus ape wv mpc mid midi amr",
    "document": ("doc docx dot dotx xls xlsx xlsm ppt pptx pps ppsx pdf odt ods odp rtf txt md csv "
                 "pages numbers key wpd wps html htm xml json eml msg pst ost mbox vcf ics tex"),
    "archive": "zip rar 7z tar gz tgz bz2 xz iso dmg cab img sit sitx",
}.items():
    for _e in _exts.split():
        EXT_KIND[_e] = _kind


FS_NAMES = {"ntfs": "NTFS", "ntfs3": "NTFS", "vfat": "FAT", "msdos": "FAT", "exfat": "exFAT", "hfsplus": "HFS+ (Mac)",
            "hfs": "HFS (Mac)", "apfs": "APFS (Mac)", "ext2": "ext2", "ext3": "ext3", "ext4": "ext4", "xfs": "XFS",
            "btrfs": "Btrfs", "iso9660": "CD/DVD image", "udf": "UDF"}


def fs_name(fstype: str | None) -> str:
    return FS_NAMES.get((fstype or "").lower(), (fstype or "?").upper())


def kind_of(ext: str) -> str:
    return EXT_KIND.get(ext, "other")
