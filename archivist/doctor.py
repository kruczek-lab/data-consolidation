"""``archivist doctor``: a live check of every safety layer, in plain words.

Each check returns ok, warn, fail or info, with what it means and how to fix it.
Runs unprivileged (it only reads /sys, /proc and config files).
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from archivist import db
from archivist.config import Config
from archivist.helper import mountopts
from archivist.util import parse_iso


@dataclass
class Check:
    id: str
    status: str          # ok | warn | fail | info
    title: str
    detail: str
    fix: str = ""


class Doctor:
    def __init__(self, cfg: Config, conn: sqlite3.Connection | None = None, *, root: str = "/",
                 helper=None, fake: bool = False):
        self.cfg = cfg
        self.conn = conn
        self.root = Path(root)
        self.helper = helper
        self.fake = fake or cfg.fake_devices is not None

    def p(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def run(self) -> list[dict]:
        checks = [self.udev_rule(), self.allowlist(), self.source_devices_ro(), self.source_mounts_ro(),
                  self.automount(), self.raid(), self.indexers(), self.updatedb(), self.usb_power(),
                  self.shares(), self.helper_running(), self.worker_running(), self.checkers(), self.preview_space(),
                  self.destination(), self.backups()]
        return [asdict(c) for c in checks if c is not None]

    # ── checks ──────────────────────────────────────────────────────────────────
    def udev_rule(self) -> Check:
        rule = self.p("/etc/udev/rules.d/61-archivist-readonly.rules")
        script = self.p("/usr/local/lib/archivist/archivist-ro")
        if self.fake:
            return Check("udev_rule", "info", "Kernel read-only rule", "Simulated drives: the udev rule isn't used in dev mode.")
        if rule.is_file() and script.is_file() and os.access(script, os.X_OK):
            return Check("udev_rule", "ok", "Kernel read-only rule installed",
                         "Every new disk is set read-only in the kernel before anything can mount it.")
        return Check("udev_rule", "fail", "Kernel read-only rule missing",
                     "New disks are not automatically protected at the kernel level.",
                     "Run the setup script again: sudo ./deploy/setup.sh")

    def allowlist(self) -> Check:
        path = self.cfg.writable_disks_file
        try:
            lines = [ln for ln in path.read_text().splitlines() if ln.split("#")[0].strip()]
        except OSError:
            lines = []
        if self.fake:
            return Check("allowlist", "info", "Writable-disk list", "Simulated drives: not used in dev mode.")
        if lines:
            return Check("allowlist", "ok", "Writable-disk list in place",
                         f"{len(lines)} disk(s) may be writable: the system disk, and the destination and second copy "
                         "if you registered them.")
        return Check("allowlist", "fail", "No writable-disk list",
                     "Without it, the read-only rule can't tell the system disk apart and leaves every in-use disk alone.",
                     "Run the setup script again: it records the system disk.")

    def _attached_sources(self) -> list[dict]:
        if not self.conn:
            return []
        return db.fetch_all(self.conn, "SELECT kname, disk_kname, mount_path, match_state FROM attached_device "
                                       "WHERE match_state NOT IN ('destination', 'mirror', 'ignored')")

    def source_devices_ro(self) -> Check:
        rows = self._attached_sources()
        if self.fake:
            return Check("source_ro", "info", "Source disks read-only", "Simulated drives in dev mode.")
        if not rows:
            return Check("source_ro", "info", "Source disks read-only", "No source drives connected right now.")
        bad = []
        for r in rows:
            for k in {r["kname"], r["disk_kname"]}:
                if not k:
                    continue
                flag = self.p(f"/sys/class/block/{k}/ro")
                try:
                    if flag.read_text().strip() != "1":
                        bad.append(k)
                except OSError:
                    pass
        if bad:
            return Check("source_ro", "fail", "A source disk is writable",
                         "These devices are not read-only in the kernel: " + ", ".join(sorted(set(bad))) + ".",
                         "Unplug and replug the drive, and check the udev rule is installed.")
        return Check("source_ro", "ok", f"All {len(rows)} connected source volume(s) are read-only in the kernel",
                     "Writes to them are refused before they reach the disk.")

    def _mountinfo(self) -> list[tuple[str, str, str, str]]:
        out = []
        try:
            text = self.p("/proc/self/mountinfo").read_text()
        except OSError:
            return out
        for line in text.splitlines():
            parts = line.split(" ")
            try:
                sep = parts.index("-")
            except ValueError:
                continue
            out.append((parts[4].replace("\\040", " "), parts[5], parts[sep + 1], parts[sep + 3] if len(parts) > sep + 3 else ""))
        return out

    def source_mounts_ro(self) -> Check:
        if self.fake:
            return Check("mounts_ro", "info", "Source mounts", "Simulated drives in dev mode.")
        src = str(self.cfg.source_root)
        mine = [m for m in self._mountinfo() if m[0].startswith(src + "/")]
        if not mine:
            return Check("mounts_ro", "info", "Source mounts", "No source drives mounted right now.")
        bad = [m[0] for m in mine if not mountopts.is_read_only_mount(m[1])]
        replay = [m[0] for m in mine if m[2] in ("ext3", "ext4") and not any(o in m[3].split(",") for o in ("noload", "norecovery"))]
        if bad:
            return Check("mounts_ro", "fail", "A source is mounted writable", "Writable mounts: " + ", ".join(bad),
                         "Unplug the drive now. Then report this: the helper should have refused.")
        if replay:
            return Check("mounts_ro", "warn", "An ext4 source may replay its journal", ", ".join(replay),
                         "Unplug and replug it so it's remounted with noload.")
        return Check("mounts_ro", "ok", f"{len(mine)} source mount(s) are read-only", "Mounted read-only, without journal replay.")

    def _unit_state(self, unit: str) -> str:
        if not shutil.which("systemctl") or self.root != Path("/"):
            return "unknown"
        res = subprocess.run(["systemctl", "is-enabled", unit], capture_output=True, text=True)
        return (res.stdout or res.stderr).strip() or "unknown"

    def automount(self) -> Check:
        state = self._unit_state("udisks2.service")
        if state in ("masked", "not-found", "disabled") or "No such file" in state or "not found" in state.lower():
            return Check("automount", "ok", "No automounter", "Nothing else will mount drives behind Archivist's back.")
        if state == "unknown":
            return Check("automount", "info", "Automounter", "Couldn't check udisks2 from here.")
        return Check("automount", "warn", "udisks2 is enabled",
                     "A desktop session could automount drives read-write. The kernel read-only rule still protects them.",
                     "sudo systemctl mask --now udisks2")

    def raid(self) -> Check:
        conf = self.p("/etc/mdadm/mdadm.conf")
        if not conf.exists():
            return Check("raid", "ok", "No RAID auto-assembly", "mdadm isn't configured on this system.")
        text = conf.read_text(errors="replace")
        if any(ln.split("#")[0].split() == ["AUTO", "-all"] for ln in text.splitlines()):
            return Check("raid", "ok", "RAID auto-assembly is off", "Old NAS disks won't be assembled and resynced.")
        return Check("raid", "warn", "RAID auto-assembly is on",
                     "An old NAS disk could be assembled into an array, and a resync writes to the disk.",
                     "Add 'AUTO -all' to /etc/mdadm/mdadm.conf (the setup script does this).")

    def indexers(self) -> Check:
        found = [n for n in ("tracker-miner-fs-3", "tracker-miner-fs", "baloo_file") if shutil.which(n)]
        if not found:
            return Check("indexers", "ok", "No desktop file indexers", "Nothing will crawl the drives in the background.")
        return Check("indexers", "warn", "Desktop file indexer installed", ", ".join(found) + " could read the drives in the background.",
                     "The setup script masks these; run it again, or remove the desktop packages.")

    def updatedb(self) -> Check:
        conf = self.p("/etc/updatedb.conf")
        if not conf.exists():
            return Check("updatedb", "ok", "locate database", "updatedb isn't installed.")
        text = conf.read_text(errors="replace")
        if "/srv/archivist" in text:
            return Check("updatedb", "ok", "locate skips the drives", "The nightly updatedb run skips /srv/archivist.")
        return Check("updatedb", "warn", "locate indexes the drives", "updatedb would read every connected drive each night.",
                     "Add /srv/archivist to PRUNEPATHS in /etc/updatedb.conf (the setup script does this).")

    def usb_power(self) -> Check:
        rule = self.p("/etc/udev/rules.d/62-archivist-usb-power.rules")
        param = self.p("/sys/module/usbcore/parameters/autosuspend")
        try:
            off = param.read_text().strip() == "-1"
        except OSError:
            off = False
        if rule.exists() or off or self.fake:
            return Check("usb_power", "ok", "USB autosuspend is off", "Drives won't be powered down in the middle of a scan.")
        return Check("usb_power", "warn", "USB autosuspend may be on", "The kernel can power down a quiet USB drive, which looks like an unplug.",
                     "Run the setup script again: it installs a rule that keeps USB devices powered.")

    def shares(self) -> Check:
        hits = []
        for f in ("/etc/exports", "/etc/samba/smb.conf"):
            path = self.p(f)
            if path.exists() and "/srv/archivist/src" in path.read_text(errors="replace"):
                hits.append(f)
        if hits:
            return Check("shares", "fail", "A source folder is shared on the network", "Shared in " + ", ".join(hits) + ".",
                         "Remove /srv/archivist/src from those files: other computers could write to it.")
        return Check("shares", "ok", "Source folders aren't shared", "No NFS or Samba share points at the source drives.")

    def helper_running(self) -> Check | None:
        if self.fake:
            return Check("helper", "info", "Root helper", "Simulated in dev mode.")
        if self.helper is None:
            return None
        try:
            self.helper.status()
            return Check("helper", "ok", "Root helper running", "It mounts drives read-only and reads health data.")
        except Exception as e:  # noqa: BLE001
            return Check("helper", "fail", "Root helper not reachable", str(e), "sudo systemctl restart archivist-helper")

    def worker_running(self) -> Check | None:
        if not self.conn:
            return None
        from archivist import heartbeat
        w = heartbeat.read(self.cfg)
        if w["alive"] and w["stuck"] and w["error"] and "locked" not in w["error"]:
            return Check("worker", "fail", "Background worker keeps hitting an error", w["error"],
                         "journalctl -u archivist-worker -n 40")
        if w["alive"] and w["stuck"]:
            return Check("worker", "warn", "Background worker busy", "A long step is using the catalog; it carries "
                         "on by itself.")
        if w["alive"]:
            return Check("worker", "ok", "Background worker running", "Scans continue even with the browser closed.")
        return Check("worker", "fail", "Background worker not running", "Scans won't start or continue.",
                     "sudo systemctl restart archivist-worker, then check: journalctl -u archivist-worker")

    def checkers(self) -> Check:
        """The tools and libraries that check files for damage."""
        missing = [t for t in ("ffmpeg", "ffprobe", "flac", "djpeg") if not shutil.which(t)]
        for mod, what in (("PIL", "Pillow"), ("pillow_heif", "pillow-heif (iPhone HEIC photos)"), ("rawpy", "rawpy (camera RAW)")):
            try:
                __import__(mod)
            except ImportError:
                missing.append(what)
        from archivist.integrity.av import has_chromaprint
        if shutil.which("ffmpeg") and not has_chromaprint():
            missing.append("ffmpeg's Chromaprint support (music fingerprints)")
        if not missing:
            return Check("checkers", "ok", "File checks ready", "Photos, RAW, HEIC, video and music can all be decoded and checked.")
        return Check("checkers", "warn", "Some file checks can't run", "Missing: " + ", ".join(missing) + ". Those files are "
                     "hashed and kept, but marked “couldn't check”.",
                     "sudo apt install ffmpeg flac libjpeg-turbo-progs, and run the setup script again for the Python parts.")

    def preview_space(self) -> Check | None:
        try:
            free = shutil.disk_usage(self.cfg.data_dir).free
        except OSError:
            return None
        cap = 60
        if self.conn:
            from archivist import settings
            cap = float(settings.get(self.conn, "preview_cache_gb"))
        if free < 10e9:
            return Check("ssd_space", "warn", "The SSD is nearly full", f"{free / 1e9:.0f} GB free where the catalog and previews live.",
                         "Free some space, or lower the preview space in Settings.")
        return Check("ssd_space", "ok", "Space for the catalog and previews",
                     f"{free / 1e9:.0f} GB free; previews may use up to {cap:.0f} GB.")

    def destination(self) -> Check | None:
        if not self.conn:
            return None
        reg = db.fetch_one(self.conn, "SELECT label, fs_type FROM volume WHERE role='destination' ORDER BY id LIMIT 1")
        if not reg:
            return Check("destination", "info", "Destination", "No destination drive registered yet. You'll need one in Phase 6, "
                         "and for copying catalog backups off this PC.")
        att = db.fetch_one(self.conn, "SELECT mount_path FROM attached_device WHERE match_state='destination'")
        if not att:
            return Check("destination", "info", f"Destination “{reg['label']}”", "Not connected right now.")
        mirror = db.fetch_one(self.conn, "SELECT a.mount_path, v.label FROM attached_device a JOIN volume v "
                                         "ON v.id=a.volume_id WHERE a.match_state='mirror'")
        if mirror:
            return Check("destination", "ok", f"Destination “{reg['label']}” connected",
                         f"{(reg['fs_type'] or '').upper()}, mounted writable at {att['mount_path']}. The second copy "
                         f"“{mirror['label']}” is mounted writable at {mirror['mount_path']}. No other disk is writable.")
        return Check("destination", "ok", f"Destination “{reg['label']}” connected",
                     f"{(reg['fs_type'] or '').upper()}, mounted writable at {att['mount_path']}. It's the only writable disk.")

    def backups(self) -> Check | None:
        if not self.conn:
            return None
        row = self.conn.execute("SELECT value FROM meta WHERE key='last_backup_at'").fetchone()
        t = parse_iso(row[0]) if row else None
        if t and (datetime.now(timezone.utc) - t).total_seconds() < 48 * 3600:
            return Check("backups", "ok", "Catalog backed up", f"Last backup {t.astimezone():%d %b %H:%M}.")
        if t:
            return Check("backups", "warn", "Catalog backup is old", f"Last backup {t.astimezone():%d %b %H:%M}.",
                         "Check the worker log; a backup runs every night.")
        return Check("backups", "info", "Catalog backups", "No backup yet. The first one runs tonight, or press Back up now.")


def summarize(results: list[dict]) -> str:
    worst = "ok"
    order = {"ok": 0, "info": 0, "warn": 1, "fail": 2}
    for r in results:
        if order[r["status"]] > order[worst]:
            worst = r["status"]
    return worst
