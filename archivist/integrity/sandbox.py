"""Decoders run without the worker's extra privilege.

The worker service holds CAP_DAC_READ_SEARCH so it can read any file on a source drive.
The decoders (Pillow, LibRaw, libheif, ffmpeg) parse damaged and untrusted data, and
need none of that: they get bytes in memory or a staged copy the worker made. So the
picture-decoding processes drop every capability when they start, and ffmpeg and flac
are started through ``setpriv`` with an empty ambient set. Where the worker holds no
capabilities (development, tests), there's nothing to drop and nothing changes.
"""

from __future__ import annotations

import ctypes
import shutil

_PR_CAP_AMBIENT = 47
_PR_CAP_AMBIENT_CLEAR_ALL = 4
_CAP_V3 = 0x20080522


def _caps(field: str) -> int:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith(field + ":"):
                    return int(line.split()[1], 16)
    except OSError:
        pass
    return 0


def holds_ambient() -> bool:
    return _caps("CapAmb") != 0


def drop_capabilities() -> bool:
    """Give up every capability in this process (only when it holds ambient ones)."""
    if not holds_ambient():
        return False

    class Header(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]

    class Data(ctypes.Structure):
        _fields_ = [("effective", ctypes.c_uint32), ("permitted", ctypes.c_uint32), ("inheritable", ctypes.c_uint32)]

    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl(_PR_CAP_AMBIENT, _PR_CAP_AMBIENT_CLEAR_ALL, 0, 0, 0)
    ok = libc.capset(ctypes.byref(Header(_CAP_V3, 0)), (Data * 2)()) == 0
    return ok and _caps("CapEff") == 0


def unprivileged(cmd: list[str]) -> list[str]:
    """``cmd`` started without the worker's ambient capabilities."""
    if holds_ambient():
        setpriv = shutil.which("setpriv")
        if setpriv:
            return [setpriv, "--ambient-caps=-all", "--inh-caps=-all", "--", *cmd]
    return cmd
