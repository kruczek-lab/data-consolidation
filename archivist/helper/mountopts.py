"""Mount commands per filesystem.

Sources are always read-only, and filesystems with a journal are told not to replay
it: a plain ``ro`` mount of a dirty ext4 volume still writes to the disk unless
``noload`` is given. The block device itself is already read-only in the kernel
before any of these run.
"""

from __future__ import annotations

BASE_RO = ["ro", "noatime", "nosuid", "nodev", "noexec"]

# Filesystems we can mount as sources, and how.
SOURCE_FS = {
    "ntfs": "ntfs-3g",
    "ntfs3": "ntfs-3g",
    "vfat": "kernel",
    "msdos": "kernel",
    "exfat": "kernel",
    "hfsplus": "kernel",
    "hfs": "kernel",
    "ext2": "kernel",
    "ext3": "kernel",
    "ext4": "kernel",
    "xfs": "kernel",
    "btrfs": "kernel",
    "iso9660": "kernel",
    "udf": "kernel",
    "apfs": "apfs-fuse",
}

DEST_FS = {"ntfs", "ntfs3", "ext4", "exfat", "xfs", "btrfs"}


class UnsupportedFilesystem(ValueError):
    pass


def _owner_opts(uid: int, gid: int) -> list[str]:
    return [f"uid={uid}", f"gid={gid}", "umask=0222"]


def source_mount_command(fstype: str, dev: str, target: str, *, uid: int, gid: int,
                         codepage: str | None = None) -> list[str]:
    """The exact command line used to mount a source volume read-only."""
    fstype = (fstype or "").lower()
    if fstype not in SOURCE_FS:
        raise UnsupportedFilesystem(fstype or "unknown")
    if fstype in ("ntfs", "ntfs3"):
        # ntfs-3g mounts hibernated ("Fast Startup") and dirty volumes read-only safely.
        opts = BASE_RO + _owner_opts(uid, gid) + ["allow_other"]
        return ["ntfs-3g", "-o", ",".join(opts), dev, target]
    if fstype == "apfs":
        return ["apfs-fuse", "-o", "ro,allow_other", dev, target]
    opts = list(BASE_RO)
    kfs = fstype
    if fstype in ("vfat", "msdos"):
        kfs = "vfat"
        cp = str(codepage or "437")
        if not cp.isdigit():
            raise ValueError("codepage must be a number such as 437 or 850")
        # tz=UTC: read FAT's local-time stamps raw; the app applies your home time zone.
        opts += ["utf8", "shortname=mixed", "tz=UTC", f"codepage={cp}"] + _owner_opts(uid, gid)
    elif fstype == "exfat":
        opts += ["iocharset=utf8"] + _owner_opts(uid, gid)
    elif fstype in ("ext2", "ext3", "ext4"):
        kfs = "ext4" if fstype != "ext2" else "ext2"
        if fstype != "ext2":
            opts.append("noload")          # never replay the journal
    elif fstype == "xfs":
        opts.append("norecovery")
    elif fstype == "btrfs":
        opts.append("rescue=nologreplay")
    elif fstype in ("hfsplus", "hfs", "iso9660", "udf"):
        pass
    return ["mount", "-t", kfs, "-o", ",".join(opts), dev, target]


def dest_mount_command(fstype: str, dev: str, target: str, *, uid: int, gid: int) -> list[str]:
    fstype = (fstype or "").lower()
    if fstype not in DEST_FS:
        raise UnsupportedFilesystem(fstype or "unknown")
    if fstype in ("ntfs", "ntfs3"):
        # windows_names: refuse any name Windows couldn't open.
        opts = ["rw", "noatime", "nosuid", "nodev", "noexec", "windows_names", f"uid={uid}", f"gid={gid}",
                "umask=0022", "allow_other"]
        return ["ntfs-3g", "-o", ",".join(opts), dev, target]
    if fstype == "exfat":
        return ["mount", "-t", "exfat", "-o", f"rw,noatime,nosuid,nodev,noexec,uid={uid},gid={gid},umask=0022", dev, target]
    return ["mount", "-t", fstype, "-o", "rw,noatime,nosuid,nodev,noexec", dev, target]


def is_read_only_mount(options: str) -> bool:
    return "ro" in options.split(",")
