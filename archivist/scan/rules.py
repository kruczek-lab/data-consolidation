"""What to skip: junk, trash, and the OS and program folders of old system drives.

Nothing here hides data silently. Junk and system files are still cataloged (name and
size) and listed in the plan; only the contents of junk and trash *folders* are left
unread, and including trash is a setting.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from fnmatch import fnmatchcase

from archivist.catalog import Flags

WINDOWS_SYSTEM_DIRS = [
    "windows", "winnt", "program files", "program files (x86)", "programdata", "$windows.~bt", "$windows.~ws",
    "$winreagent", "$sysreset", "$getcurrent", "windows.old/windows", "windows.old/program files",
    "windows.old/program files (x86)", "windows.old/programdata", "msocache", "intel", "amd", "nvidia",
    "perflogs", "recovery", "boot", "config.msi", "drivers", "i386", "onedrivetemp", "esd",
    "documents and settings/*/local settings/temp",
    "documents and settings/*/local settings/temporary internet files",
    "documents and settings/*/local settings/history",
    "users/*/appdata/local/temp",
    "users/*/appdata/local/microsoft/windows/inetcache",
    "users/*/appdata/local/microsoft/windows/temporary internet files",
    "users/*/appdata/local/microsoft/windows/explorer",
    "users/*/appdata/local/packages",
    "users/*/appdata/local/crashdumps",
    "windows.old/users/*/appdata/local/temp",
]
WINDOWS_SYSTEM_FILES = {"pagefile.sys", "hiberfil.sys", "swapfile.sys", "bootmgr", "bootnxt", "ntldr",
                        "ntdetect.com", "io.sys", "msdos.sys", "boot.ini", "config.sys", "autoexec.bat",
                        "dumpstack.log", "dumpstack.log.tmp"}
MACOS_SYSTEM_DIRS = [
    "system", "library", "applications", "private", "usr", "bin", "sbin", "cores", "opt", ".vol", "dev",
    "network", "volumes", ".documentrevisions-v100", ".mobilebackups",
    "users/*/library/caches", "users/*/library/logs", "users/*/library/containers/*/data/library/caches",
]
MACOS_SYSTEM_FILES = {"mach_kernel", ".hotfiles.btree", ".vol"}

ICLOUD_RE = re.compile(r"^\..+\.icloud$", re.IGNORECASE)

# NTFS attribute bits (from the system.ntfs_attrib extended attribute)
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_ENCRYPTED = 0x4000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000


def _split(pattern: str) -> list[str]:
    return [p for p in pattern.lower().split("/") if p]


@dataclass
class Rules:
    junk_files: list[str]
    junk_dirs: list[str]
    trash_dirs: list[str]
    include_trash: bool = False
    profile: str | None = None      # windows_system | macos_system | None
    include_system: bool = False
    fstype: str = ""

    def __post_init__(self):
        self._junk_files = [p.lower() for p in self.junk_files]
        self._junk_dirs = [p.lower() for p in self.junk_dirs]
        self._trash_dirs = [p.lower() for p in self.trash_dirs]
        if self.profile == "windows_system":
            self._sys_dirs = [_split(p) for p in WINDOWS_SYSTEM_DIRS]
            self._sys_files = WINDOWS_SYSTEM_FILES
        elif self.profile == "macos_system":
            self._sys_dirs = [_split(p) for p in MACOS_SYSTEM_DIRS]
            self._sys_files = MACOS_SYSTEM_FILES
        else:
            self._sys_dirs, self._sys_files = [], set()
        self.check_ntfs_attrs = self.fstype in ("ntfs", "ntfs3", "fuseblk")
        self.check_decmpfs = self.fstype in ("hfsplus", "hfs")

    @classmethod
    def from_settings(cls, s: dict, *, profile: str | None, include_system: bool, fstype: str) -> "Rules":
        return cls(s["junk_files"], s["junk_dirs"], s["trash_dirs"], bool(s.get("include_trash")),
                   profile, include_system, fstype or "")

    def dir_class(self, rel_parts_lower: list[str], parent_flags: int) -> tuple[str, int]:
        """(scan_state, flags) for a folder at this relative path."""
        name = rel_parts_lower[-1]
        flags = parent_flags & (Flags.SYSTEM | Flags.TRASH)
        if any(fnmatchcase(name, p) for p in self._junk_dirs):
            return "junk", flags | Flags.JUNK
        if any(fnmatchcase(name, p) for p in self._trash_dirs):
            if not self.include_trash:
                return "trash", flags | Flags.TRASH
            flags |= Flags.TRASH
        if not flags & Flags.SYSTEM and self._sys_dirs:
            for pat in self._sys_dirs:
                if len(pat) == len(rel_parts_lower) and all(fnmatchcase(a, b) for a, b in zip(rel_parts_lower, pat)):
                    flags |= Flags.SYSTEM
                    break
        return "pending", flags

    def file_flags(self, name: str, depth: int, dir_flags: int) -> int:
        lower = name.lower()
        flags = dir_flags & (Flags.SYSTEM | Flags.TRASH)
        if any(fnmatchcase(lower, p) for p in self._junk_files):
            flags |= Flags.JUNK
        if depth == 0 and lower in self._sys_files:
            flags |= Flags.SYSTEM
        if ICLOUD_RE.match(name):
            flags |= Flags.PLACEHOLDER
        if self.include_system:
            flags &= ~Flags.SYSTEM
        return flags

    def xattr_flags(self, path: bytes) -> int:
        """Placeholders, EFS and macOS compression, read from extended attributes."""
        flags = 0
        if self.check_ntfs_attrs:
            try:
                raw = os.getxattr(path, "system.ntfs_attrib", follow_symlinks=False)
                attrib = int.from_bytes(raw[:4], "little")
                if attrib & FILE_ATTRIBUTE_ENCRYPTED:
                    flags |= Flags.EFS
                if attrib & (FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS):
                    flags |= Flags.PLACEHOLDER
            except OSError:
                pass
        if self.check_decmpfs:
            try:
                if any(b"decmpfs" in os.fsencode(a) for a in os.listxattr(path, follow_symlinks=False)):
                    flags |= Flags.DECMPFS
            except OSError:
                pass
        return flags


def detect_profile(mount_path: str) -> str | None:
    """Spot an old Windows or macOS install at the top of a volume."""
    def find(base: str, name: str) -> str | None:
        try:
            with os.scandir(base) as it:
                for e in it:
                    if e.name.lower() == name and e.is_dir(follow_symlinks=False):
                        return e.path
        except OSError:
            return None
        return None

    win = find(mount_path, "windows") or find(mount_path, "winnt")
    if win and find(win, "system32"):
        return "windows_system"
    sysdir = find(mount_path, "system")
    if sysdir:
        lib = find(sysdir, "library")
        if lib and find(lib, "coreservices"):
            return "macos_system"
    return None
