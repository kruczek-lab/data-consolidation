"""Is a drive's folder still the drive?

A drive is opened (mounted) at a folder such as /srv/archivist/dest/1. When the mount goes
away (the drive is unplugged, or the program behind an NTFS mount stops), the folder stays
behind as an ordinary empty folder on the system disk. Nothing may treat that folder as the
drive: a scan would find it empty, copying would find every file missing, and writing there
would put the archive on the system disk (the helper creates these folders as root, so
writing is refused, and that's the "Permission denied" you'd see).

So the device number of each mount is noted when it's made (``attached_device.mount_dev``),
and a folder counts as the drive only while it's still on that device.
"""

from __future__ import annotations

import os
import stat


def device_of(path: str | os.PathLike | None) -> int | None:
    """The device a folder is on now, or None if it can't be looked at."""
    if not path:
        return None
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev if stat.S_ISDIR(st.st_mode) else None


def live(m: dict | None) -> bool:
    """The drive is mounted at its folder, as it was when Archivist mounted it.

    ``m`` is a row with ``mount_path`` and ``mount_dev``. A row from before the device was noted
    (``mount_dev`` NULL) is taken on trust as long as the folder is there; the worker notes the
    device, or mounts the drive again, the first time it looks at its drives."""
    if not m or not m.get("mount_path"):
        return False
    dev = device_of(m["mount_path"])
    if dev is None:
        return False
    # (An NTFS mount whose program stopped can't even be looked at: "Transport endpoint is not
    # connected", so device_of gave None.) Nothing is read from the drive itself, so a check every
    # few seconds doesn't keep a sleeping disk awake.
    want = m.get("mount_dev")
    return want is None or dev == want
