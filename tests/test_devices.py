import json
import os
from pathlib import Path

import pytest

from archivist.devices import identity, linkspeed, signatures, smart
from archivist.devices.probe import Probe, VolumeInfo, disk_allowlisted, read_allowlist


# ── link speed ─────────────────────────────────────────────────────────────────
def usb_sysfs(tmp: Path, speed: str, version: str, driver: str) -> str:
    sysfs = tmp / "sys"
    dev = sysfs / "devices/pci0000:00/0000:00:14.0/usb2/2-1"
    iface = dev / "2-1:1.0"
    block = iface / "host6/target6:0:0/6:0:0:0/block/sdb"
    block.mkdir(parents=True)
    (dev / "speed").write_text(speed + "\n")
    (dev / "idVendor").write_text("1058\n")
    (dev / "version").write_text(f" {version}\n")
    (iface / "bInterfaceClass").write_text("08\n")
    drv = sysfs / "bus/usb/drivers" / driver
    drv.mkdir(parents=True)
    (iface / "driver").symlink_to(drv)
    (sysfs / "class/block").mkdir(parents=True)
    (sysfs / "class/block/sdb").symlink_to(block)
    for hub, sp in (("usb1", "480"), ("usb2", "5000")):
        (sysfs / "bus/usb/devices" / hub).mkdir(parents=True)
        (sysfs / "bus/usb/devices" / hub / "speed").write_text(sp)
    return str(sysfs)


def test_usb3_uas(tmp_path):
    info = linkspeed.link_info("sdb", usb_sysfs(tmp_path, "5000", "3.10", "uas"))
    assert info["bus"] == "usb" and info["mbps"] == 5000 and info["driver"] == "uas"
    assert linkspeed.describe(info) == "USB 3 (5 Gb/s), UAS"
    assert linkspeed.assess(info, True) == (False, "")


def test_usb3_drive_on_usb2_port(tmp_path):
    sysfs = usb_sysfs(tmp_path, "480", "2.10", "usb-storage")
    info = linkspeed.link_info("sdb", sysfs)
    slow, why = linkspeed.assess(info, linkspeed.has_usb3_root_hub(sysfs))
    assert slow and "USB 3-capable" in why and "4×" in why


def test_usb2_only_drive_with_usb3_ports_available():
    slow, why = linkspeed.assess({"bus": "usb", "mbps": 480, "device_version": "2.00"}, True)
    assert slow and "This PC has USB 3 ports" in why
    slow, why = linkspeed.assess({"bus": "usb", "mbps": 480, "device_version": "2.00"}, False)
    assert slow and "no USB 3 ports" in why


def test_sata_link(tmp_path):
    sysfs = tmp_path / "sys"
    block = sysfs / "devices/pci0000:00/0000:00:1f.2/ata3/host2/target2:0:0/2:0:0:0/block/sdc"
    block.mkdir(parents=True)
    (sysfs / "class/block").mkdir(parents=True)
    (sysfs / "class/block/sdc").symlink_to(block)
    (sysfs / "class/ata_link/link3").mkdir(parents=True)
    (sysfs / "class/ata_link/link3/sata_spd").write_text("6.0 Gbps\n")
    info = linkspeed.link_info("sdc", str(sysfs))
    assert info == {"bus": "sata", "mbps": 6000, "sata_spd": "6.0 Gbps"}


# ── SMART ──────────────────────────────────────────────────────────────────────
def ata(**raw):
    ids = {"reallocated": 5, "pending": 197, "uncorrectable": 198, "crc": 199}
    return {"smart_status": {"passed": raw.pop("passed", True)}, "power_on_time": {"hours": 26298},
            "temperature": {"current": 40},
            "ata_smart_attributes": {"table": [{"id": ids[k], "raw": {"value": v}} for k, v in raw.items()]}}


def test_smart_verdicts():
    assert smart.assess(ata(reallocated=0, pending=0))["verdict"] == "good"
    good = smart.assess(ata(reallocated=0))
    assert good["summary"].startswith("Good: SMART passed, 0 bad sectors, 3.0 years")
    c = smart.assess(ata(reallocated=4))
    assert c["verdict"] == "caution" and c["summary"] == "Caution: 4 reallocated sectors"
    r = smart.assess(ata(reallocated=0, pending=3))
    assert r["verdict"] == "at_risk" and "3 sectors are unreadable" in r["summary"]
    assert smart.assess(ata(passed=False))["verdict"] == "at_risk"
    assert smart.needs_imaging("caution") and not smart.needs_imaging("good")


def test_smart_unavailable_and_nvme():
    assert smart.assess({})["verdict"] == "unknown"
    nv = smart.assess({"smart_status": {"passed": True},
                       "nvme_smart_health_information_log": {"media_errors": 0, "percentage_used": 3, "power_on_hours": 100}})
    assert nv["verdict"] == "good"
    assert smart.assess({"smart_status": {"passed": True},
                         "nvme_smart_health_information_log": {"media_errors": 2}})["verdict"] == "at_risk"


def test_smart_tries_usb_bridge_types():
    class H:
        def __init__(self):
            self.tried = []

        def smart(self, dev, dtype=None):
            self.tried.append(dtype)
            return {"data": ata(reallocated=0) if dtype == "sat" else {}}

    h = H()
    ok, data = smart.read(h, "/dev/sdb", "usb")
    assert ok and h.tried == [None, "sat"]


# ── signatures ─────────────────────────────────────────────────────────────────
def test_signature_detection():
    sector = bytearray(4096)
    sector[3:11] = b"-FVE-FS-"
    assert signatures.detect(bytes(sector)) == "bitlocker"
    sector[3:11] = b"NTFS    "
    assert signatures.detect(bytes(sector)) == "ntfs"
    fat = bytearray(4096)
    fat[82:90] = b"FAT32   "
    assert signatures.detect(bytes(fat)) == "vfat"
    hfs = bytearray(4096)
    hfs[1024:1026] = b"H+"
    assert signatures.detect(bytes(hfs)) == "hfsplus"
    assert signatures.detect(b"LUKS\xba\xbe" + bytes(100)) == "crypto_LUKS"


def test_classify_encryption():
    assert signatures.classify("BitLocker", "")["encryption"] == "bitlocker"
    assert signatures.classify("crypto_LUKS", "")["encryption"] == "luks"
    assert signatures.classify("", signatures.CORESTORAGE_GUID)["encryption"] == "filevault"
    noise = os.urandom(65536)
    assert signatures.classify("", "", noise)["encryption"] == "unknown"
    assert signatures.classify("", "", bytes(65536))["encryption"] is None
    assert signatures.classify("ntfs", "")["encryption"] is None


# ── identity ───────────────────────────────────────────────────────────────────
def fp(**kw):
    base = {"fstype": "ntfs", "fs_uuid": "4A3C2B1D9E8F7A6B", "part_uuid": "6f1e-01", "fs_label": "WD", "size": 2000,
            "part_offset": 1048576, "disk_serial": "WX31A14H2T7L", "listing_hash": "h1",
            "listing_names": [f"n{i}" for i in range(20)], "listing_count": 20}
    base.update(kw)
    return base


def test_serial_trust():
    assert identity.serial_trusted("WX31A14H2T7L")
    for s in ("", "000000000000", "123456789", "AAAAAAAAAAAA", "11111"):
        assert not identity.serial_trusted(s)


def test_same_ntfs_drive_matches_even_if_contents_changed():
    res = identity.match(fp(listing_hash="other", listing_names=["x"]), [{"volume_id": 1, "label": "WD", "fingerprint": fp()}])
    assert res["state"] == "matched" and res["volume_id"] == 1


def test_clone_with_same_uuid_asks():
    cands = [{"volume_id": 1, "label": "A", "fingerprint": fp()}, {"volume_id": 2, "label": "B", "fingerprint": fp()}]
    res = identity.match(fp(), cands)
    assert res["state"] == "ambiguous" and {c["volume_id"] for c in res["candidates"]} == {1, 2}


def test_fat_serial_alone_is_not_enough():
    fat = dict(fstype="vfat", fs_uuid="3A7F-12C9", part_uuid="", disk_serial="000000000000")
    old = fp(**fat)
    same = identity.match(fp(**fat), [{"volume_id": 1, "label": "card", "fingerprint": old}])
    assert same["state"] == "matched"            # identical deep listing
    other = identity.match(fp(**fat, listing_hash="x", listing_names=["DCIM/", "other"]),
                           [{"volume_id": 1, "label": "card", "fingerprint": old}])
    assert other["state"] == "ambiguous"         # same serial and size: never silently new


def test_different_drive_is_new():
    res = identity.match(fp(fs_uuid="0000111122223333", size=500, listing_hash="z", listing_names=["a"], disk_serial="ZZZ999888"),
                         [{"volume_id": 1, "label": "WD", "fingerprint": fp()}])
    assert res["state"] == "new"


def test_blank_disk_is_told_from_one_with_files(tmp_path):
    def listed(*paths):
        for p in paths:
            f = tmp_path / p
            (f if p.endswith("/") else f.parent).mkdir(parents=True, exist_ok=True)
            if not p.endswith("/"):
                f.write_bytes(b"x" * 3)
        return identity.fingerprint(_Info(), identity.root_listing(str(tmp_path)))

    class _Info:
        fstype = uuid = partuuid = label = serial = model = ptuuid = ""
        size = part_offset = part_number = disk_size = 0

    # What Windows, mkfs and file managers leave on a newly formatted disk doesn't count.
    blank = listed("System Volume Information/IndexerVolumeGuid", "$RECYCLE.BIN/S-1-5-21/desktop.ini", "lost+found/",
                   ".Trash-1000/files/", "Thumbs.db", ".DS_Store")
    assert identity.contents(blank) == [] and identity.not_blank(blank, "an archive disk") == ""
    used = listed("Photos/2009/a.jpg", "notes: draft.txt", "Music/", "b.doc", "c.doc")
    assert identity.contents(used) == ["Music/", "Photos/", "b.doc", "c.doc", "notes: draft.txt"]
    why = identity.not_blank(used, "an archive disk")
    assert why.startswith("This drive isn't blank: it has Music/, Photos/, b.doc and 2 more.")
    # A listing that stopped early, or never happened, can't show a disk is blank.
    assert identity.contents({**blank, "listing_count": len(blank["listing_names"]) + 1}) == ["…"]
    assert identity.contents({**blank, "listing_hash": ""}) is None
    assert "couldn't look inside" in identity.not_blank({}, "a second-copy disk")


# ── lsblk parsing and the allowlist ────────────────────────────────────────────
LSBLK = {"blockdevices": [
    {"name": "nvme0n1", "kname": "nvme0n1", "type": "disk", "size": 500107862016, "tran": "nvme", "rota": False,
     "ptuuid": "11111111-aaaa", "serial": "S5GXNX0R", "model": "Samsung SSD 970",
     "children": [{"name": "nvme0n1p2", "kname": "nvme0n1p2", "type": "part", "fstype": "ext4", "mountpoints": ["/"],
                   "size": 499000000000, "uuid": "root-uuid"}]},
    {"name": "sdb", "kname": "sdb", "type": "disk", "size": 2000398934016, "tran": "usb", "rota": True,
     "ptuuid": "6f1e2d3c", "serial": "WX31A14H2T7L", "model": "WDC WD20NMVW", "vendor": "WD",
     "children": [
         {"name": "sdb1", "kname": "sdb1", "path": "/dev/sdb1", "type": "part", "fstype": "ntfs", "uuid": "4A3C",
          "label": "WD Passport", "size": 2000397885440, "partuuid": "6f1e2d3c-01", "mountpoints": [None]},
         {"name": "sdb2", "kname": "sdb2", "type": "part", "fstype": "crypto_LUKS", "size": 1048576,
          "children": [{"name": "secret", "kname": "dm-3", "path": "/dev/mapper/secret", "type": "crypt",
                        "fstype": "ext4", "size": 1000000}]}]},
    {"name": "sdc", "kname": "sdc", "type": "disk", "size": 2048000000, "tran": "usb", "fstype": "vfat", "uuid": "3A7F-12C9"},
    {"name": "loop0", "kname": "loop0", "type": "loop", "size": 100},
    {"name": "loop1", "kname": "loop1", "type": "loop", "size": 160041885696, "ro": True,
     "children": [{"name": "loop1p1", "kname": "loop1p1", "type": "part", "fstype": "ntfs", "uuid": "8C7E", "size": 160000000000}]},
]}


def test_probe_parses_lsblk(tmp_path):
    vols = Probe(sysfs=str(tmp_path), lsblk_json=json.dumps(LSBLK)).list_volumes()
    by = {v.kname: v for v in vols}
    assert set(by) == {"nvme0n1p2", "sdb1", "sdb2", "dm-3", "sdc", "loop1p1"}   # writable loop0 is ignored
    assert by["loop1p1"].link == {"bus": "loop"}
    assert by["sdb1"].serial == "WX31A14H2T7L" and by["sdb1"].disk_kname == "sdb" and by["sdb1"].tran == "usb"
    assert by["dm-3"].crypt_parent == "sdb2" and by["dm-3"].dev_path == "/dev/mapper/secret"
    assert by["sdc"].fstype == "vfat"            # superfloppy: filesystem on the whole disk
    assert by["nvme0n1p2"].mountpoints == ["/"]


def test_allowlist(tmp_path):
    f = tmp_path / "writable-disks"
    f.write_text("# system disk\nptuuid=6F1E2D3C size=3907029168 # destination\n\nnot a line\n")
    allow = read_allowlist(f)
    v = VolumeInfo(kname="sdb1", dev_path="/dev/sdb1", disk_kname="sdb", ptuuid="6f1e2d3c", disk_size=3907029168 * 512)
    assert disk_allowlisted(v, allow)
    v.disk_size = 1000 * 512
    assert not disk_allowlisted(v, allow)


# ── what isn't a drive: the system's own disk images, and system partitions ────
SNAP_LSBLK = {"blockdevices": [
    {"name": "loop0", "kname": "loop0", "type": "loop", "size": 1638400, "ro": True, "fstype": "squashfs",
     "mountpoints": ["/snap/hwctl/123"]},
    {"name": "loop1", "kname": "loop1", "type": "loop", "size": 73400320, "ro": True,
     "mountpoints": ["/snap/core24/1643"]},                      # no fstype yet: udev hasn't probed it
    {"name": "loop2", "kname": "loop2", "type": "loop", "size": 160041885696, "ro": True,
     "children": [{"name": "loop2p1", "kname": "loop2p1", "type": "part", "fstype": "ntfs", "uuid": "8C7E",
                   "size": 160000000000}]},                        # a ddrescue image: kept
]}


def test_probe_skips_snap_images(tmp_path):
    loop1 = tmp_path / "class/block/loop1/loop"
    loop1.mkdir(parents=True)
    (loop1 / "backing_file").write_text("/var/lib/snapd/snaps/core24_1643.snap\n")
    vols = Probe(sysfs=str(tmp_path), lsblk_json=json.dumps(SNAP_LSBLK)).list_volumes()
    assert [v.kname for v in vols] == ["loop2p1"]


class _StubProbe:
    def __init__(self, vols):
        self.vols = vols

    def list_volumes(self):
        return list(self.vols)

    def present(self, kname):
        return True


class _StubHelper:
    def __init__(self, blkid=None):
        self.blkid = blkid or {}
        self.calls = []

    def read_signature(self, dev):
        self.calls.append(("read_signature", dev))
        return {"blkid": self.blkid.get(dev, {}), "entropy": 4.0}

    def mount_source(self, dev, fstype, codepage=None):
        self.calls.append(("mount_source", dev))
        from archivist.helper.service import HelperError
        raise HelperError("not in this test")

    def unmount(self, path, lazy=False):
        self.calls.append(("unmount", path))


def _manager(tmp_path, vols, helper):
    from archivist.config import Config
    from archivist.db import open_catalog
    from archivist.devices.manager import DeviceManager
    cfg = Config(data_dir=tmp_path / "data", etc_dir=tmp_path / "etc", source_root=tmp_path / "src")
    cfg.ensure_dirs()
    conn = open_catalog(cfg.db_path)
    return DeviceManager(cfg, conn, _StubProbe(vols), helper), conn


ESP = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"


def _mac_esp(**kw):
    """The 200 MB EFI partition every Mac-formatted disk has, as lsblk sees it before udev has probed it."""
    base = dict(kname="sdb1", dev_path="/dev/sdb1", disk_kname="sdb", size=209715200, serial="00000000NAB5WTYN",
                tran="usb", link={"bus": "usb", "mbps": 5000})
    base.update(kw)
    return VolumeInfo(**base)


def _states(conn):
    return {r[0]: r[1] for r in conn.execute("SELECT kname, match_state FROM attached_device")}


def test_efi_partition_is_set_aside_when_its_type_is_only_known_later(tmp_path):
    helper = _StubHelper({"/dev/sdb1": {"TYPE": "vfat", "UUID": "67E3-17ED", "LABEL": "EFI", "PART_ENTRY_TYPE": ESP}})
    mgr, conn = _manager(tmp_path, [_mac_esp()], helper)
    mgr.refresh()
    assert _states(conn) == {"sdb1": "ignored"}
    assert not [c for c in helper.calls if c[0] == "mount_source"]


def test_an_efi_partition_already_offered_as_new_is_set_aside(tmp_path):
    helper = _StubHelper()
    mgr, conn = _manager(tmp_path, [], helper)
    mgr._upsert_row(_mac_esp(fstype="vfat", uuid="67E3-17ED", label="EFI"), "new")   # as an earlier version left it
    mgr.probe = _StubProbe([_mac_esp(fstype="vfat", uuid="67E3-17ED", label="EFI", parttype=ESP)])
    mgr.refresh()
    assert _states(conn) == {"sdb1": "ignored"}


def test_disk_images_the_system_uses_are_not_offered(tmp_path):
    snap = VolumeInfo(kname="loop5", dev_path="/dev/loop5", disk_kname="loop5", fstype="ext4", uuid="u1", size=10 ** 8,
                      read_only=True, mountpoints=["/mnt/something"], link={"bus": "loop"})
    usb = _mac_esp(kname="sdc1", dev_path="/dev/sdc1", disk_kname="sdc", fstype="exfat", uuid="u2",
                   parttype="ebd0a0a2-b9e5-4433-87c0-68b6b72699c7", mountpoints=["/media/stick"])
    helper = _StubHelper()
    mgr, conn = _manager(tmp_path, [snap, usb], helper)
    mgr.refresh()
    # A real drive mounted elsewhere still says so; a system disk image doesn't appear at all.
    assert _states(conn) == {"sdc1": "error"}


def test_a_partition_first_seen_without_a_filesystem_is_looked_at_again_once_it_has_one(tmp_path):
    """Seen while its format was still being written (no filesystem yet), it was set aside as not
    readable, and stayed so for good. Once the probe reports a filesystem, it's looked at again."""
    part = dict(kname="sdc1", dev_path="/dev/sdc1", disk_kname="sdc", size=4 * 10 ** 12, serial="WD-WXD2D36NFZZY",
                tran="usb", link={"bus": "usb", "mbps": 5000})
    helper = _StubHelper()
    mgr, conn = _manager(tmp_path, [VolumeInfo(**part)], helper)
    mgr.refresh()
    assert _states(conn) == {"sdc1": "unsupported"}
    mgr.refresh()                                  # nothing new known: left as it is
    assert [c[0] for c in helper.calls] == ["read_signature"]
    mgr.probe = _StubProbe([VolumeInfo(**part, fstype="ntfs", uuid="2A1B3C4D5E6F7081")])
    mgr.refresh()
    assert ("mount_source", "/dev/sdc1") in helper.calls          # looked at again
    assert _states(conn) == {"sdc1": "error"}                      # (this stub helper can't mount)


def test_a_half_made_format_that_cannot_be_opened_offers_to_finish_the_erase(tmp_path):
    part = dict(kname="sdc1", dev_path="/dev/sdc1", disk_kname="sdc", size=4 * 10 ** 12, disk_size=4 * 10 ** 12,
                serial="WD-WXD2D36NFZZY", fstype="ntfs", uuid="2A1B3C4D5E6F7081", tran="usb",
                link={"bus": "usb", "mbps": 5000})
    helper = _StubHelper()                         # its mount_source always fails
    mgr, conn = _manager(tmp_path, [VolumeInfo(**part)], helper)
    mgr.refresh()
    assert _states(conn) == {"sdc1": "error"}      # any other drive that can't be opened
    conn.execute("DELETE FROM attached_device")
    mgr._meta_put(conn, mgr._attempt_key(VolumeInfo(**part)), {"label": "Archive 1", "role": "destination",
                                                              "error": "", "at": "2026-12-16T21:17:04"})
    mgr.refresh()
    assert _states(conn) == {"sdc1": "erase_failed"}
    info = json.loads(conn.execute("SELECT info FROM attached_device").fetchone()[0])
    assert info["erase_attempt"]["label"] == "Archive 1" and "can't be opened" in info["erase_attempt"]["error"]


def test_blkid_names_lose_their_escaping():
    """``blkid -o export`` writes ``LABEL=Backup\\ Plus``: the drive is called "Backup Plus"."""
    from archivist.helper.service import blkid_value
    assert blkid_value(r"Backup\ Plus") == "Backup Plus"
    assert blkid_value(r"Tom\'s \$stuff \<2009\>") == "Tom's $stuff <2009>"
    assert blkid_value(r"C:\\Data") == "C:\\Data"
    assert blkid_value("NO NAME") == "NO NAME"


# ── what may be erased ─────────────────────────────────────────────────────────
def _fp(names, count=None):
    return {"listing_hash": "h", "listing_names": names, "listing_count": len(names) if count is None else count}


@pytest.mark.parametrize("name, is_dir, makers", [
    ("Start_Here_Mac.app", True, True), ("Start_Here_Win.exe", False, True), ("WD Discovery", True, True),
    ("Install WD Discovery for Windows.exe", False, True), ("Seagate Toolkit Installer.exe", False, True),
    ("LaCie Setup Assistant.app", True, True), ("SamsungPortableSSD_Setup_Win_1.7.exe", False, True),
    ("SanDiskSecureAccessV3_win.exe", False, True), ("User Manual.pdf", False, True), ("Warranty.pdf", False, True),
    ("Register Your Drive.url", False, True), ("autorun.inf", False, True), ("._.DS_Store", False, True),
    ("System Volume Information", True, True),
    # What a WD Elements drive came with in 2026, and other makers' current installers.
    ("Install Western Digital Software for Mac.dmg", False, True),
    ("Install Western Digital Software for Windows.exe", False, True), ("WD Apps for Windows", True, True),
    ("SeagateToolkit.exe", False, True), ("Seagate Backup Plus Software.dmg", False, True),
    ("Paragon NTFS for Mac.dmg", False, True), ("Toshiba Storage Utilities", True, True),
    # Names a person might give their own things are never a maker's.
    ("Samsung Galaxy S9 photos", True, False), ("SanDiskSecureAccess Vault", True, False), ("Seagate", True, False),
    ("WD backup of laptop", True, False), ("Toolkit", True, False), ("Photos", True, False), ("Install", True, False),
    ("manual.docx", False, False), ("Readme for Grandma.txt", False, False),
    # Backup software keeps your files in a folder named for it.
    ("WD Backup", True, False), ("Seagate Backup Plus Software", True, False), ("Samsung Photos", True, False),
    ("Western Digital", True, False), ("Lexar card photos", True, False),
])
def test_names_a_maker_puts_on_a_new_drive(name, is_dir, makers):
    from archivist.devices import erase
    assert erase.is_makers(name, is_dir) is makers


def test_only_a_drive_with_nothing_of_yours_may_be_erased():
    from archivist.devices import erase
    makers = ["Autorun.inf:120", "WD Discovery/", "WD Discovery/setup.exe:9000", "System Volume Information/",
              "System Volume Information/IndexerVolumeGuid:76", "$RECYCLE.BIN/", "$RECYCLE.BIN/S-1-5-21-1/",
              "$RECYCLE.BIN/S-1-5-21-1/desktop.ini:129"]
    ok = erase.check(_fp(makers), 200_000_000)
    assert ok["ok"] and ok["found"] == ["WD Discovery/", "Autorun.inf"]
    assert erase.check(_fp([]), 0)["ok"]                                  # empty, but formatted wrongly
    refused = {
        "couldn't look inside": erase.check({"listing_hash": "", "listing_names": []}, 0),
        "files of its own": erase.check(_fp(makers + ["Photos/"]), 0),
        "more on it than a new drive": erase.check(_fp(makers, count=900), 0),
        "trash has files": erase.check(_fp(makers + ["$RECYCLE.BIN/S-1-5-21-1/$IAB12CD.jpg:544"]), 0),
        "trash has files ": erase.check(_fp(makers + [".Trashes/", ".Trashes/501/", ".Trashes/501/Old/"]), 0),
        "lost+found has files": erase.check(_fp(["lost+found/", "lost+found/#12345:4096"]), 0),
        "couldn't be read": erase.check(_fp(makers + ["Secret?"]), 0),
        "more than a maker's software": erase.check(_fp(makers), 3 * 1024 ** 3),
        "couldn't tell how much": erase.check(_fp(makers), None),
        "another part": erase.check(_fp(makers), 0, [{"kname": "sdb2", "parttype": "0x07", "size": 10 ** 9}]),
    }
    for words, verdict in refused.items():
        assert not verdict["ok"] and words.strip() in verdict["why"], (words, verdict)
    assert refused["files of its own"]["theirs"] == ["Photos/"]
    # An EFI or Microsoft reserved partition next to it holds nothing of yours.
    efi = {"kname": "sdb1", "parttype": "c12a7328-f81f-11d2-ba4b-00a0c93ec93b", "size": 200 * 2 ** 20}
    assert erase.check(_fp(makers), 0, [efi])["ok"]
    assert not erase.check(_fp(makers), 0, [{**efi, "size": 50 * 2 ** 30}])["ok"]


def test_a_wd_elements_drive_as_it_comes_may_be_erased():
    """The listing of a new 4 TB WD Elements drive, as a user's card showed it."""
    from archivist.devices import erase
    names = ["Install Western Digital Software for Mac.dmg:41943040",
             "Install Western Digital Software for Windows.exe:52428800", "System Volume Information/",
             "System Volume Information/IndexerVolumeGuid:76", "System Volume Information/WPSettings.dat:12"]
    verdict = erase.check(_fp(names), 300_000_000)
    assert verdict["ok"], verdict
    assert verdict["found"] == ["Install Western Digital Software for Mac.dmg",
                                "Install Western Digital Software for Windows.exe"]


def test_a_photo_or_document_in_the_makers_folder_is_yours():
    from archivist.devices import erase
    base = ["WD Discovery/", "WD Discovery/WD Discovery for Windows.exe:9000"]
    assert erase.check(_fp(base), 0)["ok"]
    for extra in ("WD Discovery/IMG_0042.JPG:3500000", "WD Discovery/old/taxes 2019.xlsx:20000"):
        verdict = erase.check(_fp(base + [extra]), 0)
        assert not verdict["ok"] and verdict["theirs"] == [extra.rpartition(":")[0]], verdict
    # A photo in a folder that's already yours is named once, by its folder.
    assert erase.check(_fp(base + ["Photos/", "Photos/a.jpg:10"]), 0)["theirs"] == ["Photos/"]
