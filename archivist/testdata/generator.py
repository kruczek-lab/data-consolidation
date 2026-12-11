"""Generate fake drives with known contents, for tests and for trying the UI.

Layout of a generated dataset::

    <root>/
      devices.json     fake hardware: what each drive looks like when "plugged in"
      manifest.json    ground truth: every entry, its hash and what the scanner should do
      drives/<name>/   one directory per fake drive, scanned like a mounted volume

Phase 1 covers the catalog: duplicates under different names and folders, duplicate
folder trees, junk and trash, Windows and macOS system drives, Unicode NFC/NFD names,
case-only differences, characters Windows forbids, very long paths, hard links,
symbolic links (including loops), a FIFO, cloud placeholders, empty files and folders,
and partial-hash traps (same size, start and end, different middle).

Phase 2 makes the media real (see :mod:`archivist.testdata.media`): photos are JPEGs
with camera EXIF data and thumbnails, music and video come from ffmpeg, and documents
have the structure of their format. The worn ext4 drive also holds a damaged set (cut
off, zeroed sectors, cross-linked clusters, damaged-then-resaved photos) and traps that
look damaged but aren't. Every file's expected health grade is in the manifest.

Everything is deterministic for a given seed: the same logical file has the same bytes
on every drive it appears on.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import unicodedata
from dataclasses import asdict, dataclass, field
from pathlib import Path

from blake3 import blake3

from archivist.testdata import media

# What the scanner should make of an entry.
CATALOG = "catalog"        # cataloged as a normal file and hashed
ABSENT = "absent"          # inside a junk or trash folder: not cataloged at all


@dataclass
class Entry:
    drive: str
    path: str                      # relative to the drive root, as written on disk
    type: str                      # file | dir | symlink | special
    size: int = 0
    blake3: str = ""
    expect: str = CATALOG          # catalog | absent | junk | trash | system | placeholder | symlink | special | hardlink_dup
    note: str = ""
    health: str = ""               # expected grade (healthy | suspect | corrupt | unchecked) for cataloged files


@dataclass
class Device:
    drive: str
    kname: str
    disk_kname: str
    fstype: str
    uuid: str
    partuuid: str
    label: str
    size: int
    serial: str
    model: str
    vendor: str
    tran: str
    rota: bool
    ptuuid: str
    link: dict
    smart: dict | None
    attached: bool
    part_offset: int = 1048576
    encryption: str | None = None
    profile: str | None = None
    description: str = ""


@dataclass
class Dataset:
    root: Path
    seed: int
    scale: int
    entries: list[Entry] = field(default_factory=list)
    devices: list[Device] = field(default_factory=list)
    duplicates: dict = field(default_factory=dict)   # Phase 3 ground truth: relations, folders, units, libraries
    music: dict = field(default_factory=dict)        # Phase 5 ground truth (testdata.music): the Music folder

    @property
    def drives_dir(self) -> Path:
        return self.root / "drives"

    def drive_path(self, drive: str) -> Path:
        return self.drives_dir / drive

    def entries_for(self, drive: str) -> list[Entry]:
        return [e for e in self.entries if e.drive == drive]

    def duplicate_groups(self) -> dict[str, list[tuple[str, str]]]:
        """blake3 -> [(drive, path)] for content that exists more than once."""
        groups: dict[str, list[tuple[str, str]]] = {}
        for e in self.entries:
            if e.type == "file" and e.expect == CATALOG:
                groups.setdefault(e.blake3, []).append((e.drive, e.path))
        return {h: v for h, v in groups.items() if len(v) > 1}


class _Builder:
    def __init__(self, ds: Dataset):
        self.ds = ds
        self.seed = ds.seed

    # deterministic content -------------------------------------------------
    def blob(self, key: str, size: int, *, prefix: bytes = b"", suffix: bytes = b"") -> bytes:
        rng = random.Random(f"{self.seed}:{key}")
        body = rng.randbytes(max(0, size - len(prefix) - len(suffix)))
        return prefix + body + suffix

    def photo(self, key: str) -> bytes:
        if media.available():
            return media.photo(self.seed, key)
        size = random.Random(f"{self.seed}:size:{key}").randint(150_000, 600_000)
        return self.blob("photo:" + key, size, prefix=b"\xff\xd8\xff\xe0\x00\x10JFIF\x00", suffix=b"\xff\xd9")

    def doc(self, key: str) -> bytes:
        size = random.Random(f"{self.seed}:size:{key}").randint(1_000, 300_000)
        body = self.blob("doc:" + key, size)
        ext = key.rsplit(".", 1)[-1].lower() if "." in key else ""
        if ext == "pdf":
            return media.pdf(body)
        if ext in ("docx", "xlsx", "pptx"):
            return media.office_zip(body)
        if ext in ("doc", "xls", "ppt"):
            return media.ole(body)
        return body

    def track(self, key: str, artist: str = "", album: str = "", title: str = "", number: int = 0) -> bytes:
        if media.available():
            ext = key.rsplit(".", 1)[-1].lower()
            return media.track(self.seed, key, ext, artist, album, title, number)
        size = random.Random(f"{self.seed}:size:{key}").randint(300_000, 900_000)
        return self.blob("track:" + key, size, prefix=b"ID3\x04\x00\x00")

    # filesystem writers ----------------------------------------------------
    def _abs(self, drive: str, rel: str) -> Path:
        return self.ds.drive_path(drive) / rel

    def file(self, drive: str, rel: str, data: bytes, expect: str = CATALOG, note: str = "",
             mtime: float | None = None, health: str | None = None) -> None:
        p = self._abs(drive, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "wb") as fh:
            fh.write(data)
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        if health is None:
            health = "" if expect != CATALOG or not media.available() else ("unchecked" if not data else "healthy")
        self.ds.entries.append(Entry(drive, rel, "file", len(data), blake3(data).hexdigest(), expect, note, health))

    def dir(self, drive: str, rel: str, expect: str = CATALOG, note: str = "") -> None:
        self._abs(drive, rel).mkdir(parents=True, exist_ok=True)
        self.ds.entries.append(Entry(drive, rel, "dir", expect=expect, note=note))

    def symlink(self, drive: str, rel: str, target: str, note: str = "") -> None:
        p = self._abs(drive, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        os.symlink(target, p)
        self.ds.entries.append(Entry(drive, rel, "symlink", expect="symlink", note=note))

    def hardlink(self, drive: str, rel: str, existing: str) -> None:
        p = self._abs(drive, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        os.link(self._abs(drive, existing), p)
        src = next(e for e in self.ds.entries if e.drive == drive and e.path == existing)
        self.ds.entries.append(Entry(drive, rel, "file", src.size, src.blake3, "hardlink_dup",
                                     note=f"hard link to {existing}", health=src.health))

    def fifo(self, drive: str, rel: str) -> None:
        p = self._abs(drive, rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(p)
        self.ds.entries.append(Entry(drive, rel, "special", expect="special", note="FIFO: must never be opened"))


def _smart(reallocated=0, pending=0, crc=0, hours=27000, temp=38, passed=True) -> dict:
    return {
        "smart_status": {"passed": passed},
        "ata_smart_attributes": {"table": [
            {"id": 5, "name": "Reallocated_Sector_Ct", "raw": {"value": reallocated}},
            {"id": 197, "name": "Current_Pending_Sector", "raw": {"value": pending}},
            {"id": 198, "name": "Offline_Uncorrectable", "raw": {"value": 0}},
            {"id": 199, "name": "UDMA_CRC_Error_Count", "raw": {"value": crc}},
        ]},
        "power_on_time": {"hours": hours},
        "temperature": {"current": temp},
    }


USB3 = {"bus": "usb", "mbps": 5000, "driver": "uas", "device_version": "3.10"}
USB2_CAPABLE3 = {"bus": "usb", "mbps": 480, "driver": "usb-storage", "device_version": "2.10"}
USB2 = {"bus": "usb", "mbps": 480, "driver": "usb-storage", "device_version": "2.00"}


def generate(root: str | os.PathLike, *, seed: int = 1, scale: int = 1, clean: bool = True) -> Dataset:
    root = Path(root)
    if clean and root.exists():
        shutil.rmtree(root)
    (root / "drives").mkdir(parents=True, exist_ok=True)
    ds = Dataset(root=root, seed=seed, scale=scale)
    b = _Builder(ds)
    n = max(1, scale)
    T0 = 1_260_000_000  # Dec 2009, for a few fixed mtimes

    xmas = [f"IMG_{i:04d}.JPG" for i in range(401, 401 + 20 * n)]
    lake = [f"DSCN{i:04d}.JPG" for i in range(870, 870 + 20 * n)]
    work = [f"Work/Clients/{c}/{doc}" for c in ("Acme", "Birch", "Corvo")
            for doc in ("Contract.docx", "Invoice 01.pdf", "Invoice 02.pdf", "Notes.txt")]
    work += [f"Work/Invoices/2011/INV-{i:03d}.pdf" for i in range(1, 1 + 12 * n)]
    docs = ["Thesis final.doc", "Resume.doc", "Budget 2008.xls", "Tax return 2010.pdf",
            "Letter to bank.doc", "Recipes.txt", "Car insurance.pdf"]
    docs += [f"Report {i:03d}.docx" for i in range(1, 1 + 10 * n)]
    tracks = ["01 Blue Platform.m4a", "02 Night Ferry.m4a", "03 Arrivals.m4a", "04 Signal Box.m4a"]

    # Partial-hash traps: same size and same first/last 64 KiB, different middle.
    trap_a = bytearray(b.blob("trap", 300_000))
    trap_b = bytearray(trap_a)
    trap_b[150_000:150_016] = b"DIFFERENT-MIDDLE"
    same1 = b.blob("same-size-1", 100_000)
    same2 = b.blob("same-size-2", 100_000)
    video = media.video(seed, "holiday") if media.available() else b.blob("holiday-video", 6_000_000)
    iso = b.blob("win7-iso", 8_000_000)

    # ── wd2014: NTFS, USB 3, healthy. Your main photo and document drive. ──────────
    d = "wd2014"
    for name in xmas:
        b.file(d, f"My Pictures/2009/Christmas 2009/{name}", b.photo("xmas:" + name), mtime=T0)
    for name in lake[: 15 * n]:
        b.file(d, f"My Pictures/Lake 2011/{name}", b.photo("lake:" + name))
    b.file(d, "My Pictures/2009/Christmas 2009/Thumbs.db", b.blob("thumbs1", 20_000), "junk")
    for name in ("Thesis final.doc", "Resume.doc"):
        b.file(d, f"Documents/University/{name}", b.doc(name))
    for name in ("Budget 2008.xls", "Tax return 2010.pdf"):
        b.file(d, f"Documents/Finance/{name}", b.doc(name))
    b.file(d, "Documents/desktop.ini", b"[.ShellClassInfo]\r\nIconResource=x\r\n", "junk")
    b.file(d, "Documents/Café menu.txt", b"Soup of the day\n", note="NFC name")
    for rel in work:
        b.file(d, rel, b.doc(rel))
    b.file(d, "Videos/Holiday video.mov", video)
    b.file(d, "empty.txt", b"", note="zero-byte file")
    b.dir(d, "$RECYCLE.BIN", "trash")
    b.file(d, "$RECYCLE.BIN/S-1-5-21-1111/$RXYZ123.doc", b.doc("Old draft.doc"), ABSENT, "in trash")
    b.dir(d, "System Volume Information", "junk")
    b.file(d, "System Volume Information/tracking.log", b.blob("svi", 4_000), ABSENT, "junk folder")

    # ── seagate2012: FAT32 backup drive, everything also exists elsewhere. ─────────
    d = "seagate2012"
    for name in xmas:
        b.file(d, f"Backup/Pics/Christmas 2009/{name}", b.photo("xmas:" + name))
    b.file(d, "Backup old/Copy of pics/IMG_0412 (2).JPG", b.photo("xmas:IMG_0412.JPG"), note="renamed copy")
    b.file(d, "Backup old/Copy of pics/Copy of IMG_0413.JPG", b.photo("xmas:IMG_0413.JPG"), note="renamed copy")
    for rel in work:
        b.file(d, rel, b.doc(rel))
    b.file(d, "Backup/Docs/Thesis final.doc", b.doc("Thesis final.doc"))
    b.file(d, "Backup/Images/Win7_SP1.iso", iso)
    b.file(d, "traps/trap_b.bin", bytes(trap_b), note="partial-hash trap B")
    b.file(d, "traps/same_size_2.dat", same2, note="same size as same_size_1, different content")

    # ── oldlaptop: NTFS, Windows XP system drive. ──────────────────────────────────
    d = "oldlaptop"
    b.file(d, "WINDOWS/system32/drivers/etc/hosts", b"127.0.0.1 localhost\r\n", "system")
    b.file(d, "WINDOWS/system32/kernel32.dll", b.blob("kernel32", 200_000), "system")
    b.file(d, "WINDOWS/Fonts/arial.ttf", b.blob("arial", 120_000), "system")
    b.file(d, "Program Files/Winamp/winamp.exe", b.blob("winamp", 150_000), "system")
    b.file(d, "Program Files/Common Files/shared.dll", b.blob("shared", 50_000), "system")
    b.file(d, "pagefile.sys", b.blob("pagefile", 512_000), "system")
    b.file(d, "hiberfil.sys", b.blob("hiberfil", 256_000), "system")
    home = "Documents and Settings/Owner"
    for name in ("Thesis final.doc", "Letter to bank.doc", "Recipes.txt"):
        b.file(d, f"{home}/My Documents/{name}", b.doc(name))
    b.file(d, f"{home}/My Documents/Downloads/Win7_SP1.iso", iso)
    for name in xmas[:10]:
        b.file(d, f"{home}/Desktop/xmas pics/{name}", b.photo("xmas:" + name))
    for i in range(450, 453):
        b.file(d, f"{home}/Desktop/xmas pics/IMG_{i:04d}.JPG", b.photo(f"xmas-extra:{i}"), note="only on this drive")
    b.file(d, f"{home}/Desktop/for email/IMG_0412.jpg",
           media.emailed(seed, "xmas:IMG_0412.JPG") if media.available() else b.photo("email:IMG_0412"),
           note="same name, different bytes: shrunk for email")
    b.file(d, f"{home}/Desktop/Thumbs.db", b.blob("thumbs2", 9_000), "junk")
    itunes = f"{home}/My Documents/My Music/iTunes"
    b.file(d, f"{itunes}/iTunes Library.itl", b.blob("itl", 80_000))
    b.file(d, f"{itunes}/iTunes Music Library.xml", b"<?xml version=\"1.0\"?><plist version=\"1.0\"><dict/></plist>\n")
    for t in tracks:
        b.file(d, f"{itunes}/iTunes Music/Marta Reyes/Night Trains/{t}",
               b.track("night:" + t, "Marta Reyes", "Night Trains", t[3:-4], int(t[:2])))
    b.file(d, f"{home}/Local Settings/Temp/~tmp123.tmp", b.blob("tmp", 3_000), "system")
    b.file(d, f"{home}/Local Settings/Application Data/Microsoft/Outlook/Outlook.pst", b.blob("pst", 400_000),
           note="valuable app data: kept")
    b.dir(d, "RECYCLER", "trash")
    b.file(d, "RECYCLER/S-1-5-21-2222/Dc1.doc", b.doc("Deleted letter.doc"), ABSENT, "in trash")
    b.dir(d, "System Volume Information", "junk")
    b.file(d, "System Volume Information/_restore{AB12}/RP1/change.log", b.blob("rp", 2_000), ABSENT, "junk folder")

    # ── lacie: HFS+, Mac data drive. ───────────────────────────────────────────────
    d = "lacie"
    for name in lake:
        b.file(d, f"Pictures/Lake 2011/{name}", b.photo("lake:" + name))
    lib = "Pictures/iPhoto Library.photolibrary"
    for name in lake[:5]:
        b.file(d, f"{lib}/Masters/2011/08/14/{name}", b.photo("lake:" + name), note="inside a photo library")
    b.file(d, f"{lib}/AlbumData.xml", b"<plist/>\n")
    nfd = unicodedata.normalize("NFD", "Café menu.txt")
    b.file(d, f"Documents/{nfd}", b"Soup of the day\n", note="NFD name, same content as the NFC one on wd2014")
    b.file(d, ".DS_Store", b.blob("ds1", 6_000), "junk")
    b.file(d, "Pictures/.DS_Store", b.blob("ds2", 6_000), "junk")
    b.file(d, "Pictures/._DSCN0870.JPG", b.blob("appledouble", 4_096), "junk")
    b.file(d, "Pictures/.IMG_9999.JPG.icloud", b"bplist00 placeholder", "placeholder")
    b.dir(d, ".Trashes", "trash")
    b.file(d, ".Trashes/501/old notes.txt", b"old notes\n", ABSENT, "in trash")
    b.dir(d, ".Spotlight-V100", "junk")
    b.file(d, ".Spotlight-V100/Store-V2/store.db", b.blob("spot", 10_000), ABSENT, "junk folder")
    b.dir(d, ".fseventsd", "junk")
    b.file(d, ".fseventsd/0000000000a1b2c3", b.blob("fsev", 1_000), ABSENT, "junk folder")
    git = "Projects/website"
    b.file(d, f"{git}/index.html", b"<html><body>Hello</body></html>\n")
    b.file(d, f"{git}/.git/HEAD", b"ref: refs/heads/main\n")
    b.file(d, f"{git}/.git/config", b"[core]\n\trepositoryformatversion = 0\n")
    b.file(d, f"{git}/.git/objects/ab/cdef0123456789", b.blob("gitobj", 300))

    # ── macbook: HFS+ macOS system drive. ──────────────────────────────────────────
    d = "macbook"
    b.file(d, "System/Library/CoreServices/SystemVersion.plist", b"<plist><dict/></plist>\n", "system")
    b.file(d, "Applications/TextEdit.app/Contents/Info.plist", b"<plist/>\n", "system")
    b.file(d, "Applications/TextEdit.app/Contents/MacOS/TextEdit", b.blob("textedit", 60_000), "system")
    b.file(d, "Library/Caches/com.apple.x/cache.db", b.blob("libcache", 30_000), "system")
    b.file(d, "private/var/vm/swapfile0", b.blob("swap", 200_000), "system")
    b.file(d, "Users/me/Documents/Recipes.txt", b.doc("Recipes.txt"))
    b.file(d, "Users/me/Pictures/IMG_0412.JPG", b.photo("xmas:IMG_0412.JPG"))
    b.file(d, "Users/me/Library/Caches/com.example/data", b.blob("usercache", 20_000), "system")
    b.file(d, ".DS_Store", b.blob("ds3", 6_000), "junk")

    # ── lexar / lexar2: FAT16 camera cards that share a serial. ────────────────────
    for i in range(1, 1 + 30 * n):
        b.file("lexar", f"DCIM/100MSDCF/DSC{i:05d}.JPG", b.photo(f"dcim:{i}"))
    b.dir("lexar", "MISC")
    for i in list(range(1, 11)) + list(range(31 * n, 31 * n + 10)):
        b.file("lexar2", f"DCIM/100MSDCF/DSC{i:05d}.JPG", b.photo(f"dcim:{i}"))
    b.dir("lexar2", "MISC")

    # ── kingston: FAT32 USB stick. Not plugged in at first. ────────────────────────
    d = "kingston"
    b.file(d, "photos for printing/DSCN0877.jpg", b.photo("print:DSCN0877"))
    b.file(d, "Thesis final.doc", b.doc("Thesis final.doc"))
    b.file(d, "notes.txt", b"call the bank\n")

    # ── ext4usb: ext4 on a slow port with a worn disk. All the awkward cases. ──────
    d = "ext4usb"
    b.file(d, "unicode/🎉 party.txt", b"party!\n")
    b.file(d, "unicode/" + unicodedata.normalize("NFC", "Résumé.txt"), b"resume nfc\n", note="NFC name")
    b.file(d, "unicode/" + unicodedata.normalize("NFD", "Résumé.txt"), b"resume nfd\n",
           note="NFD name in the same folder: different bytes, same display name")
    b.file(d, "case/Report.TXT", b"upper\n", note="differs from report.txt only in capitals")
    b.file(d, "case/report.txt", b"lower\n")
    for name in ("draft: v2?.txt", "what*.txt", "trailing dot.", "CON.txt", 'quote".txt'):
        b.file(d, f"illegal/{name}", f"{name}\n".encode(), note="name Windows would refuse")
    deep = "/".join(["a very long folder name that keeps going"] * 7)
    b.file(d, f"deep/{deep}/file at the bottom.txt", b"deep\n", note="path longer than 260 characters")
    b.file(d, "links/a.txt", b"hard linked content\n")
    b.hardlink(d, "links/a_hardlink.txt", "links/a.txt")
    b.symlink(d, "links/shortcut.txt", "../case/report.txt", "symlink to a file")
    b.symlink(d, "links/loop", ".", "symlink loop")
    b.symlink(d, "links/dangling", "does-not-exist", "dangling symlink")
    b.symlink(d, "links/outside", "/etc", "points outside the drive: must not be followed")
    b.fifo(d, "special/pipe")
    b.file(d, "traps/trap_a.bin", bytes(trap_a), note="partial-hash trap A")
    b.file(d, "traps/same_size_1.dat", same1)
    b.file(d, "empty.txt", b"", note="zero-byte file")
    b.dir(d, "empty folder")
    b.file(d, "big/Holiday video.mov", video)
    if media.available():
        _health_set(b, d, seed)
    if media.available():
        ds.duplicates = _duplicates_set(b, seed)

    ds.devices = [
        Device("wd2014", "sdb1", "sdb", "ntfs", "4A3C2B1D9E8F7A6B", "6f1e2d3c-01", "WD Passport", 2_000_398_934_016,
               "WX31A14H2T7L", "WDC WD20NMVW-11EDZS7", "WD", "usb", True, "6f1e2d3c", USB3, _smart(hours=27156, temp=41),
               True, description="Main photo and document drive"),
        Device("seagate2012", "sdc1", "sdc", "vfat", "5E2A-91C4", "0bb1d2e3-01", "BACKUP", 500_107_862_016,
               "5VMKX1AB", "ST3500418AS", "Seagate", "usb", True, "0bb1d2e3", USB3, _smart(hours=31000), False,
               description="FAT32 backup drive in a USB dock"),
        Device("oldlaptop", "sdd1", "sdd", "ntfs", "8C7E5B3A1F2D4E6C", "11aa22bb-01", "", 80_026_361_856,
               "WD-WXE408J12345", "WDC WD800BEVS-22RST0", "WD", "usb", True, "11aa22bb", USB3, _smart(hours=21000), False,
               profile="windows_system", description="Windows XP laptop disk"),
        Device("lacie", "sde2", "sde", "hfsplus", "a8c3e1f2-7b4d-3e9a-9c1b-5d6e7f8a9b0c", "c3d4e5f6-0000-4a1b-8c2d-3e4f5a6b7c8d",
               "LaCie", 1_000_204_886_016, "LCQ1A2B3C4D", "LaCie d2 Quadra", "LaCie", "usb", True,
               "9f8e7d6c-5b4a-3c2d-1e0f-a1b2c3d4e5f6", USB3, _smart(hours=19000), False, part_offset=209735680,
               description="Mac data drive"),
        Device("macbook", "sdf2", "sdf", "hfsplus", "d4e5f6a7-1b2c-3d4e-5f6a-7b8c9d0e1f2a", "e5f6a7b8-0000-4c1d-9e2f-3a4b5c6d7e8f",
               "Macintosh HD", 250_059_350_016, "S1ABNSAF123456", "Samsung SSD 840", "Samsung", "usb", False,
               "1a2b3c4d-5e6f-7a8b-9c0d-e1f2a3b4c5d6", USB3, _smart(hours=12000), False, part_offset=209735680,
               profile="macos_system", description="Old MacBook system disk"),
        Device("lexar", "sdg1", "sdg", "vfat", "3A7F-12C9", "", "NO NAME", 2_048_000_000,
               "000000000000", "CF Card Reader", "Generic", "usb", True, "", USB2, None, True,
               description="Camera card (FAT16)"),
        Device("lexar2", "sdh1", "sdh", "vfat", "3A7F-12C9", "", "NO NAME", 2_048_000_000,
               "000000000000", "CF Card Reader", "Generic", "usb", True, "", USB2, None, False,
               description="Second camera card with the same 8-digit serial"),
        Device("kingston", "sdi1", "sdi", "vfat", "7B21-0D3E", "", "KINGSTON", 8_004_304_896,
               "001CC0EC3456F1A0", "DataTraveler 2.0", "Kingston", "usb", False, "", USB2, None, False,
               description="USB stick"),
        Device("ext4usb", "sdj1", "sdj", "ext4", "2f1c9d7e-4b3a-4e5f-8a9b-0c1d2e3f4a5b", "7a6b5c4d-3e2f-4a1b-9c8d-7e6f5a4b3c2d",
               "linuxdata", 160_041_885_696, "6RA1BC2D", "Maxtor 6Y160P0", "Maxtor", "usb", True,
               "4d3c2b1a-0f9e-8d7c-6b5a-4938271605f4", USB2_CAPABLE3, _smart(reallocated=4, crc=12, hours=50808, temp=44), False,
               description="Worn disk on a slow port"),
    ]

    (root / "devices.json").write_text(json.dumps([asdict(x) for x in ds.devices], indent=2))
    (root / "manifest.json").write_text(json.dumps(
        {"seed": seed, "scale": scale, "entries": [asdict(e) for e in ds.entries], "duplicates": ds.duplicates},
        indent=1, ensure_ascii=False))
    return ds


def _health_set(b: _Builder, d: str, seed: int) -> None:
    """Damaged files (with a known grade) and traps that look damaged but are fine."""
    M = media
    xmas = lambda n: M.photo(seed, f"xmas:IMG_{n:04d}.JPG")  # noqa: E731
    lake = lambda n: M.photo(seed, f"lake:DSCN{n:04d}.JPG")  # noqa: E731
    h = "recovered/Christmas 2009"
    b.file(d, f"{h}/IMG_0405.JPG", M.truncated(xmas(405), 0.6), health="corrupt",
           note="copy cut off: healthy copies exist elsewhere")
    b.file(d, f"{h}/IMG_0406.JPG", M.truncated(xmas(406), 0.55, add_eoi=True), health="corrupt",
           note="cut off but still ends with an end marker: bottom shows flat gray")
    b.file(d, f"{h}/IMG_0407.JPG", M.zeroed(xmas(407), 0.5), health="corrupt", note="a 4 KB sector of zeros")
    b.file(d, f"{h}/IMG_0408.JPG", M.crosslinked(xmas(408), lake(880), 0.45), health="corrupt",
           note="a cluster of another photo's data (FAT cross-link)")
    b.file(d, f"{h}/IMG_0409.JPG", M.zeroed(xmas(409), 0.3, 512), health="corrupt", note="one 512-byte sector of zeros")
    b.file(d, "recovered/Lake 2011/DSCN0871.JPG", M.resaved_damaged(seed, "lake:DSCN0871.JPG"), health="corrupt",
           note="damaged, then opened and saved again: the camera thumbnail shows what's missing")
    dmg = "recovered/damaged"
    b.file(d, f"{dmg}/resaved no thumbnail.jpg", M.resaved_damaged(seed, "lake:DSCN0872.JPG", camera=False),
           health="suspect", note="flat gray bottom and nothing to compare with: worth a look")
    b.file(d, f"{dmg}/header gone.jpg", M.zeroed(xmas(410), 0.0), health="corrupt", note="first sector zeroed")
    b.file(d, f"{dmg}/all zeros.jpg", bytes(200_000), health="corrupt", note="nothing but zeros")
    b.file(d, f"{dmg}/cut off.png", M.truncated(M.png(seed, "png:cut"), 0.5), health="corrupt")
    song = M.track(seed, "dmg:song.mp3", "mp3", "Marta Reyes", "Night Trains", "Signal Box", 4)
    b.file(d, f"{dmg}/cut off song.mp3", M.truncated(song, 0.5), health="corrupt")
    b.file(d, f"{dmg}/cut off song.m4a", M.truncated(M.track(seed, "dmg:song.m4a", "m4a"), 0.7), health="corrupt",
           note="the index is at the end, so it won't open at all")
    b.file(d, f"{dmg}/damaged song.flac", M.zeroed(M.track(seed, "dmg:song.flac", "flac"), 0.5, 16384),
           health="corrupt", note="FLAC's built-in checksum catches it")
    b.file(d, f"{dmg}/cut off video.mov", M.truncated(M.video(seed, "holiday"), 0.8), health="corrupt")
    b.file(d, f"{dmg}/cut off.pdf", M.pdf(b.blob("pdfcut", 40_000), complete=False), health="suspect")
    b.file(d, f"{dmg}/cut off.docx", M.truncated(M.office_zip(b.blob("docxcut", 40_000)), 0.7), health="corrupt")
    b.file(d, f"{dmg}/zeros.doc", bytes(30_000), health="suspect", note="all zeros, but it isn't a decodable format")
    t = "recovered/traps"
    second = M.encode(M.scene(seed, "mpf", 160, 120))
    b.file(d, f"{t}/phone photo with second image.jpg", M.with_trailer(lake(873), second),
           note="a second picture after the end marker, as phones store them")
    b.file(d, f"{t}/stray bytes.jpg", M.stray_bytes_before_eoi(lake(874)), note="harmless encoder quirk")
    b.file(d, f"{t}/scan with white margin.jpg", M.flat_bottom(seed, "scan", 255))
    b.file(d, f"{t}/night sky.jpg", M.flat_bottom(seed, "night", 0))
    b.file(d, f"{t}/mostly black.jpg", M.flat_dark_optimised(seed, "dark"),
           note="long runs of zero bytes, legitimately")
    b.file(d, f"{t}/progressive.jpg", M.encode(M.scene(seed, "prog"), progressive=True))
    b.file(d, f"{t}/grayscale.jpg", M.encode(M.scene(seed, "gray"), mode="L"))
    b.file(d, f"{t}/cmyk.jpg", M.encode(M.scene(seed, "cmyk"), mode="CMYK"))
    b.file(d, f"{t}/no exif.jpg", M.photo(seed, "noexif", camera=False))
    b.file(d, f"{t}/screenshot.png", M.png(seed, "png:ok"))
    b.file(d, f"{t}/song.wav", M.track(seed, "trap:song.wav", "wav"))
    b.file(d, f"{t}/song.flac", M.track(seed, "trap:song.flac", "flac"))
    b.file(d, f"{t}/letter.pdf", M.pdf(b.blob("pdfok", 20_000)))
    b.file(d, f"{t}/budget.xlsx", M.office_zip(b.blob("xlsxok", 20_000), "xl/workbook.xml"))


def _duplicates_set(b: _Builder, seed: int) -> dict:
    """Versions of the same photo, bursts, edits, photo units, libraries and folders that
    exist in several places, with what Phase 3 should find (paths are drive, path)."""
    M = media
    xmas = lambda n: M.photo(seed, f"xmas:IMG_{n:04d}.JPG")  # noqa: E731
    lake = lambda n: M.photo(seed, f"lake:DSCN{n:04d}.JPG")  # noqa: E731
    wd_xmas = ["wd2014", "My Pictures/2009/Christmas 2009/IMG_{:04d}.JPG"]
    wd_lake = ["wd2014", "My Pictures/Lake 2011/DSCN{:04d}.JPG"]
    rel, never, folders, units, libraries = [], [], [], [], []

    def same(a, b, kinds, better=None, confidence=None):
        rel.append({"a": a, "b": b, "kinds": kinds, "better": better, "confidence": confidence})

    # Versions of the same photo.
    b.file("seagate2012", "Backup old/web/IMG_0415.jpg", M.resaved(seed, "xmas:IMG_0415.JPG", 60),
           note="saved again for the web: lower quality, no camera details")
    same([wd_xmas[0], wd_xmas[1].format(415)], ["seagate2012", "Backup old/web/IMG_0415.jpg"], ["resave"], "a", "high")
    b.file("kingston", "misc/holiday.jpg", M.scaled(seed, "lake:DSCN0878.JPG", 320), note="smaller copy, new name")
    same([wd_lake[0], wd_lake[1].format(878)], ["kingston", "misc/holiday.jpg"], ["downscaled"], "a", "medium")
    same([wd_xmas[0], wd_xmas[1].format(412)],
         ["oldlaptop", "Documents and Settings/Owner/Desktop/for email/IMG_0412.jpg"], ["downscaled"], "a", "high")
    for n in (405, 406, 407, 408, 409):
        same([wd_xmas[0], wd_xmas[1].format(n)], ["ext4usb", f"recovered/Christmas 2009/IMG_{n:04d}.JPG"],
             ["damaged_copy"], "a")
    same(["lacie", "Pictures/Lake 2011/DSCN0871.JPG"], ["ext4usb", "recovered/Lake 2011/DSCN0871.JPG"],
         ["damaged_copy", "resave"], "a")
    # Pixel-identical copies with different bytes (made by the health set's traps).
    same([wd_lake[0], wd_lake[1].format(874)], ["ext4usb", "recovered/traps/stray bytes.jpg"], ["resave"])
    same([wd_lake[0], wd_lake[1].format(873)], ["ext4usb", "recovered/traps/phone photo with second image.jpg"],
         ["resave"])
    # Edits and bursts: always kept, never "a worse copy".
    edits = "Pictures/Edited"
    b.file("lacie", f"{edits}/DSCN0880 warm.jpg", M.toned(seed, "lake:DSCN0880.JPG", "warm"))
    b.file("lacie", f"{edits}/DSCN0881 bright.jpg", M.toned(seed, "lake:DSCN0881.JPG", "bright"))
    b.file("lacie", f"{edits}/DSCN0882 square.jpg", M.cropped_square(seed, "lake:DSCN0882.JPG"))
    b.file("lacie", f"{edits}/DSCN0883 rotated.jpg", M.rotated(seed, "lake:DSCN0883.JPG"))
    same([wd_lake[0], wd_lake[1].format(880)], ["lacie", f"{edits}/DSCN0880 warm.jpg"], ["edit"])
    same([wd_lake[0], wd_lake[1].format(881)], ["lacie", f"{edits}/DSCN0881 bright.jpg"], ["edit"])
    for n, name in ((882, "square"), (883, "rotated")):
        never.append([[wd_lake[0], wd_lake[1].format(n)], ["lacie", f"{edits}/DSCN0{n} {name}.jpg"]])
    shots = [f"My Pictures/Soccer 2012/IMG_{2001 + i}.JPG" for i in range(4)]
    for i, rel_path in enumerate(shots):
        b.file("wd2014", rel_path, M.burst_shot(seed, "soccer", i))
    for x, y in zip(shots, shots[1:]):
        same(["wd2014", x], ["wd2014", y], ["burst"])
    # Same name, different picture; and look-alike flat pictures.
    never.append([[wd_lake[0], wd_lake[1].format(877)], ["kingston", "photos for printing/DSCN0877.jpg"]])
    never.append([["ext4usb", "recovered/traps/night sky.jpg"], ["ext4usb", "recovered/traps/mostly black.jpg"]])

    # Photo units.
    raw_dir = "My Pictures/RAW 2013"
    b.file("wd2014", f"{raw_dir}/IMG_3001.DNG", M.dng(seed, "IMG_3001"))
    b.file("wd2014", f"{raw_dir}/IMG_3001.JPG", M.photo(seed, "raw:IMG_3001"))
    b.file("wd2014", f"{raw_dir}/IMG_3001.xmp", M.xmp("IMG_3001"))
    b.file("seagate2012", "Backup/Pics/RAW 2013/IMG_3001.JPG", M.photo(seed, "raw:IMG_3001"), note="only the JPEG")
    units.append({"drive": "wd2014", "dir": raw_dir, "kind": "raw_jpeg",
                  "roles": {"IMG_3001.DNG": "raw", "IMG_3001.JPG": "jpeg", "IMG_3001.xmp": "sidecar"}})
    live = "Users/me/Pictures/Live"
    b.file("macbook", f"{live}/IMG_5001.JPG", M.photo(seed, "live:IMG_5001"))
    b.file("macbook", f"{live}/IMG_5001.MOV", M.video(seed, "live5001", 2.0))
    b.file("macbook", f"{live}/IMG_E5001.JPG", M.toned(seed, "live:IMG_5001", "warm"), note="iPhone edit")
    units.append({"drive": "macbook", "dir": live, "kind": "live_photo",
                  "roles": {"IMG_5001.JPG": "primary", "IMG_5001.MOV": "live_video", "IMG_E5001.JPG": "edited"}})

    # Libraries kept whole: a second, identical Photos library, and a Lightroom catalog.
    lib = "Pictures/iPhoto Library.photolibrary"
    for name in [f"DSCN{i:04d}.JPG" for i in range(870, 875)]:
        b.file("macbook", f"Users/me/{lib}/Masters/2011/08/14/{name}", M.photo(seed, "lake:" + name))
    b.file("macbook", f"Users/me/{lib}/AlbumData.xml", b"<plist/>\n")
    libraries.append([["lacie", lib], ["macbook", f"Users/me/{lib}"]])
    b.file("wd2014", "Lightroom/Lightroom Catalog.lrcat", b.blob("lrcat", 200_000))
    b.file("wd2014", "Lightroom/Lightroom Catalog Previews.lrdata/0/A1B2.lrprev", b.blob("lrprev", 30_000))

    # Folders in several places.
    flat = "Work backup 2012"
    for rel_path in [e.path for e in b.ds.entries if e.drive == "wd2014" and e.path.startswith("Work/")]:
        new_name = " ".join(rel_path.split("/")[1:])
        b.file("seagate2012", f"{flat}/{new_name}", b.doc(rel_path), note="the same files, renamed and flattened")
    holiday = [f"P{1000 + i}.JPG" for i in range(12)]
    for name in holiday:
        b.file("wd2014", f"My Pictures/Holiday 2010/{name}", M.photo(seed, "hol:" + name))
    for name in holiday[:10] + ["P1012.JPG"]:
        b.file("kingston", f"Holiday 2010/{name}", M.photo(seed, "hol:" + name))
    folders += [
        {"members": [["wd2014", "Work"], ["seagate2012", "Work"], ["seagate2012", flat]], "label": "renamed"},
        {"members": [["wd2014", "My Pictures/2009/Christmas 2009"], ["seagate2012", "Backup/Pics/Christmas 2009"]],
         "label": "identical"},
        {"members": [["wd2014", "My Pictures/Lake 2011"], ["lacie", "Pictures/Lake 2011"]], "label": "contained"},
        {"members": [["wd2014", "My Pictures/Holiday 2010"], ["kingston", "Holiday 2010"]], "label": "near"},
    ]

    # A video shrunk for sharing.
    b.file("oldlaptop", "Documents and Settings/Owner/My Documents/Holiday video small.mov",
           M.video(seed, "holiday", 8.0, "160x120"))
    same(["wd2014", "Videos/Holiday video.mov"],
         ["oldlaptop", "Documents and Settings/Owner/My Documents/Holiday video small.mov"], ["reencode"], "a")
    return {"relations": rel, "never_same": never, "folders": folders, "units": units, "libraries": libraries}


def load(root: str | os.PathLike) -> Dataset:
    root = Path(root)
    raw = json.loads((root / "manifest.json").read_text())
    ds = Dataset(root=root, seed=raw["seed"], scale=raw["scale"])
    ds.entries = [Entry(**e) for e in raw["entries"]]
    ds.duplicates = raw.get("duplicates") or {}
    ds.music = raw.get("music") or {}
    ds.devices = [Device(**d) for d in json.loads((root / "devices.json").read_text())]
    return ds


def checksum_tree(path: str | os.PathLike) -> str:
    """SHA-256 over every entry's path, type, size and content, used to prove a run wrote nothing."""
    h = hashlib.sha256()
    root = Path(path)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames + [x for x in dirnames if os.path.islink(os.path.join(dirpath, x))]):
            p = Path(dirpath) / name
            rel = os.fsencode(p.relative_to(root))
            st = p.lstat()
            h.update(rel + b"\0" + str(st.st_mode).encode() + b"\0" + str(st.st_mtime_ns).encode())
            if p.is_symlink():
                h.update(os.fsencode(os.readlink(p)))
            elif p.is_file():
                with open(p, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
    return h.hexdigest()
