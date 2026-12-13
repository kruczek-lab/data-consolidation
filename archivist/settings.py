"""Settings you can change from the UI, stored as JSON in the catalog."""

from __future__ import annotations

import json
import sqlite3
from copy import deepcopy
from typing import Any

# Files that are system or app clutter. Cataloged by name and size, never hashed.
JUNK_FILES = [
    ".DS_Store", "Thumbs.db", "ehthumbs.db", "ehthumbs_vista.db", "desktop.ini", "Desktop.ini",
    "._*", ".localized", "Icon\r", ".directory", "~$*", ".~lock.*#",
]
# Folders that are pure system clutter. Not entered at all.
JUNK_DIRS = [
    "System Volume Information", ".Spotlight-V100", ".fseventsd", ".TemporaryItems",
    ".DocumentRevisions-V100", ".MobileBackups", ".PKInstallSandboxManager", "$Extend",
]
# Trash folders. Skipped by default; you can choose to include their contents.
TRASH_DIRS = ["$RECYCLE.BIN", "RECYCLER", "RECYCLED", ".Trashes", ".Trash", ".Trash-*"]

DEFAULTS: dict[str, Any] = {
    "dry_run": True,
    "hash_mode": "full",            # full | smart
    "include_trash": False,
    "junk_files": JUNK_FILES,
    "junk_dirs": JUNK_DIRS,
    "trash_dirs": TRASH_DIRS,
    "auto_resume": True,            # resume a paused job when its drive comes back
    "io_error_pause_threshold": 5,  # read errors within a minute before pausing a job
    "stall_seconds": 60,            # a read taking this long counts as a stall
    "home_tz": "",                  # time zone your old PCs used ('' = this computer's)
    "backup_hour": 2,               # nightly catalog backup, local time
    "backup_keep": 14,
    "health_checks": True,          # decode photos, videos and music while hashing
    "video_full_decode": False,     # decode every frame of long videos (slow); short ones always are
    "audio_clips": True,            # 30-second clips to listen to while reviewing
    "preview_cache_gb": 60,         # cap for the large previews on the SSD
    "check_workers": 0,             # processes decoding pictures (0 = one fewer than the CPU cores)
    "auto_analyze": True,           # look for duplicates after every scan
    "dup_folder_min_files": 3,      # folders smaller than this aren't reported as duplicates
    "dup_folder_min_bytes": 256_000,
    "spotcheck_off": [],            # spot-checks you've stopped, by rule (set from the Review screen)
    "music_templates": {},          # folder templates for albums and compilations ({} = the defaults)
    "music_keep_player_files": False,  # also archive old iTunes / Windows Media Player / Winamp databases
    "music_write_tags": False,      # write the tags a song lacked into its archived copy (the original is never changed)
    "photo_layout": "folder",       # folder | date | origin
    "dest_margin_percent": 5,       # space kept free on the destination: this much of its size...
    "dest_margin_gb": 10,           # ...plus this many GB
    "archive_disk_gb": 0,           # size of the archive disks still to add (0 = like the last one, or 1000 GB)
    "scrub_days": 30,               # check the archive disks this often, when they're connected (0 = never by itself)
    "ntfy_url": "",                 # e.g. https://ntfy.sh/your-random-topic
    "ntfy_token": "",
    "notify": {
        "scan_finished": True,
        "drive_disconnected": True,
        "drive_errors": True,
        "backup_failed": True,
        "copying": True,
        "archive": True,            # checks of the archive, the second copy, repairs
    },
}

PASSWORD_KEY = "auth.password_hash"


def get(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM setting WHERE key = ?", (key,)).fetchone()
    if row is None:
        if key in DEFAULTS:
            return deepcopy(DEFAULTS[key])
        return default
    value = json.loads(row[0])
    if isinstance(value, dict) and isinstance(DEFAULTS.get(key), dict):
        value = {**deepcopy(DEFAULTS[key]), **value}     # keys added in a later version get their default
    return value


def put(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute(
        "INSERT INTO setting (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, json.dumps(value)),
    )


def all_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    out = deepcopy(DEFAULTS)
    for row in conn.execute("SELECT key, value FROM setting WHERE key NOT LIKE 'auth.%'"):
        out[row[0]] = json.loads(row[1])
    return out


# Which settings the UI may change, and how to validate them.
def validate_update(key: str, value: Any) -> Any:
    if key == "dry_run":
        if value is not True:
            # The only way to switch it off is Start copying on the Plan page, which checks the plan is
            # approved and current, and asks you to confirm.
            raise ValueError("Dry run is switched off by Start copying on the Plan page, once you've approved a plan.")
        return True
    if key == "hash_mode":
        if value not in ("full", "smart"):
            raise ValueError("hash_mode must be 'full' or 'smart'")
        return value
    if key in ("include_trash", "auto_resume", "health_checks", "video_full_decode", "audio_clips", "auto_analyze",
               "music_keep_player_files", "music_write_tags"):
        return bool(value)
    if key in ("junk_files", "junk_dirs", "trash_dirs"):
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise ValueError(f"{key} must be a list of patterns")
        return value
    if key == "photo_layout":
        if value not in ("folder", "date", "origin"):
            raise ValueError("photo_layout must be 'folder', 'date' or 'origin'")
        return value
    if key in ("io_error_pause_threshold", "stall_seconds", "backup_hour", "backup_keep", "preview_cache_gb",
               "check_workers", "dup_folder_min_files", "dup_folder_min_bytes", "dest_margin_percent",
               "dest_margin_gb", "scrub_days", "archive_disk_gb"):
        value = int(value)
        limits = {"io_error_pause_threshold": (1, 1000), "stall_seconds": (10, 3600),
                  "backup_hour": (0, 23), "backup_keep": (1, 365), "preview_cache_gb": (1, 2000),
                  "check_workers": (0, 64), "dup_folder_min_files": (1, 100000),
                  "dup_folder_min_bytes": (0, 10 ** 13), "dest_margin_percent": (0, 50),
                  "dest_margin_gb": (0, 10000), "scrub_days": (0, 365), "archive_disk_gb": (0, 100000)}[key]
        if not limits[0] <= value <= limits[1]:
            raise ValueError(f"{key} must be between {limits[0]} and {limits[1]}")
        return value
    if key in ("home_tz", "ntfy_url", "ntfy_token"):
        value = str(value).strip()
        if key == "ntfy_url" and value and not value.startswith(("https://", "http://")):
            raise ValueError("The ntfy address must start with https:// or http://")
        if key == "home_tz" and value:
            from zoneinfo import ZoneInfo
            ZoneInfo(value)  # raises if unknown
        return value
    if key == "music_templates":
        from archivist.music.layout import DEFAULT_TEMPLATES, check_template
        if not isinstance(value, dict) or set(value) - set(DEFAULT_TEMPLATES):
            raise ValueError("music_templates must give 'album' and/or 'compilation'")
        out = {}
        for kind, t in value.items():
            if t in (None, "") or str(t).strip() == DEFAULT_TEMPLATES[kind]:
                continue                 # back to the default
            out[kind] = check_template(t, kind)
        return out
    if key == "notify":
        if not isinstance(value, dict):
            raise ValueError("notify must be an object")
        return {k: bool(v) for k, v in value.items() if k in DEFAULTS["notify"]}
    raise KeyError(key)
