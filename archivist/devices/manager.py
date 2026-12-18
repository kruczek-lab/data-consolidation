"""Attach and detach: mounting, identifying and health-checking drives as they come and go.

Runs inside the worker. The web UI never touches hardware: to register a drive it
writes a request into ``attached_device`` and this manager carries it out on its
next refresh (within a couple of seconds).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import sqlite3
import threading
from typing import Callable

from archivist import db, settings
from archivist.catalog import log_event
from archivist.config import Config
from archivist.devices import erase, identity, linkspeed, mounts, signatures, smart
from archivist.devices.probe import VolumeInfo, disk_allowlisted, read_allowlist
from archivist.helper import mountopts
from archivist.helper.service import HelperError
from archivist.jobs.queue import queue_job
from archivist.util import fs_name, human_bytes, now_iso

log = logging.getLogger("archivist.devices")

SYSTEM_MOUNTPOINTS = {"/", "/boot", "/boot/efi", "/usr", "/var", "/home", "[SWAP]"}
# Partition types that hold nothing of yours.
IGNORED_PARTTYPES = {
    "c12a7328-f81f-11d2-ba4b-00a0c93ec93b": "EFI system partition (boot files only)",
    "e3c9e316-0b5c-4db8-817d-f92df00215ae": "Microsoft reserved partition (empty by design)",
    "de94bba4-06d1-4d40-a16a-bfd50179d6ac": "Windows recovery partition",
    "426f6f74-0000-11aa-aa11-00306543ecac": "Apple boot partition",
    "52637672-7900-11aa-aa11-00306543ecac": "Apple recovery partition",
    "0xef": "EFI system partition (boot files only)",
    "0x27": "Windows recovery partition",
}


class DeviceManager:
    def __init__(self, cfg: Config, conn: sqlite3.Connection, probe, helper,
                 notify: Callable[[str, str, str], None] | None = None):
        self.cfg = cfg
        self.conn = conn
        self.probe = probe
        self.helper = helper
        self.notify = notify or (lambda kind, title, msg: None)
        self._erasers: dict[str, threading.Thread] = {}     # disk -> the thread erasing it

    # ── main loop entry ─────────────────────────────────────────────────────────
    def refresh(self) -> dict:
        changes = {"attached": [], "detached": [], "linked": []}
        try:
            current = {v.kname: v for v in self.probe.list_volumes()}
        except Exception as e:  # noqa: BLE001 - a probe failure must not stop the worker
            log.warning("device probe failed: %s", e)
            return changes
        allow = read_allowlist(self.cfg.writable_disks_file)
        rows = {r["kname"]: r for r in db.fetch_all(self.conn, "SELECT * FROM attached_device")}
        busy = self._erasing_disks()      # left alone while they're erased: partitions come and go
        for kname in set(rows) - set(current):
            if rows[kname]["disk_kname"] in busy:
                continue
            self._detached(rows[kname])
            changes["detached"].append(kname)
        for kname, info in current.items():
            if info.disk_kname in busy:
                continue
            row = rows.get(kname)
            if (row and row["match_state"] not in ("erasing", "erased") and self._same_device(row, info)
                    and not self._learned_more(row, info)):
                if row["mount_path"] and not self._still_mounted(row):
                    self._mount_again(row, info)
                    continue
                # A system partition first seen before its type was known: set it aside now.
                if row["match_state"] == "new" and self._ignore_reason(info, json.loads(row["info"])):
                    self._ignore(info, json.loads(row["info"]))
                continue
            if row:
                self._detached(row)
            if self._attached(info, allow):
                changes["attached"].append(kname)
        for row in db.fetch_all(self.conn, "SELECT * FROM attached_device WHERE match_state='erase_requested'"):
            self._erase(row, current)
        for row in db.fetch_all(self.conn, "SELECT * FROM attached_device WHERE match_state IN ('link_requested', 'dest_requested')"):
            if row["match_state"] == "link_requested":
                self._link(row["kname"], row["volume_id"], identity_state="confirmed")
            else:
                self._make_destination(row)
            changes["linked"].append(row["kname"])
        return changes

    @staticmethod
    def _ignore_reason(info: VolumeInfo, stored: dict | None = None) -> str:
        """Why this partition holds nothing of yours (EFI, recovery, ...), or ''."""
        parttype = (info.parttype or (stored or {}).get("parttype") or "").lower()
        return IGNORED_PARTTYPES.get(parttype, "")

    def _ignore(self, info: VolumeInfo, stored: dict | None = None) -> None:
        if not info.parttype and stored:
            info.parttype = stored.get("parttype") or ""
        self._upsert_row(info, "ignored",
                         extra={"explanation": self._ignore_reason(info) + ": nothing of yours is stored here."})

    @staticmethod
    def _learned_more(row: dict, info: VolumeInfo) -> bool:
        """A drive set aside as unreadable while the probe didn't yet know its filesystem (udev
        still busy with it, or a format just finishing): look at it again once it does."""
        if row["match_state"] not in ("unsupported", "erase_failed"):
            return False
        old = json.loads(row["info"])
        return bool((info.fstype and not old.get("fstype")) or (info.uuid and not old.get("uuid")))

    @staticmethod
    def _same_device(row: dict, info: VolumeInfo) -> bool:
        """Same device as last time? Fields the probe didn't report (lsblk without udev data) don't count."""
        old = json.loads(row["info"])
        for k in ("uuid", "size", "fstype", "serial", "disk_kname"):
            now = getattr(info, k)
            if now not in ("", None, 0) and old.get(k) not in ("", None, 0) and old.get(k) != now:
                return False
        return True

    # ── attach ──────────────────────────────────────────────────────────────────
    def _upsert_row(self, info: VolumeInfo, state: str, **cols) -> None:
        now = now_iso()
        payload = info.to_dict()
        payload.update(cols.pop("extra", {}))
        self.conn.execute(
            "INSERT INTO attached_device (kname, dev_path, disk_kname, info, encryption, match_state, match_candidates, "
            "volume_id, mount_path, mount_dev, mount_error, first_seen, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(kname) DO UPDATE SET dev_path=excluded.dev_path, disk_kname=excluded.disk_kname, info=excluded.info, "
            "encryption=excluded.encryption, match_state=excluded.match_state, match_candidates=excluded.match_candidates, "
            "volume_id=excluded.volume_id, mount_path=excluded.mount_path, mount_dev=excluded.mount_dev, "
            "mount_error=excluded.mount_error, updated_at=excluded.updated_at",
            (info.kname, info.dev_path, info.disk_kname, json.dumps(payload), cols.get("encryption"), state,
             json.dumps(cols.get("candidates") or []), cols.get("volume_id"), cols.get("mount_path"),
             mounts.device_of(cols.get("mount_path")), cols.get("mount_error"), now, now),
        )

    def _attached(self, info: VolumeInfo, allow) -> bool:
        if any(mp in SYSTEM_MOUNTPOINTS for mp in info.mountpoints):
            return False
        if disk_allowlisted(info, allow):
            dest = self._destination_for(info)
            if dest:
                self._mount_destination(info, dest)
                return True
            return False  # the system disk or an allowlisted disk we don't manage
        if self._ignore_reason(info):
            self._ignore(info)
            return True
        foreign = [m for m in info.mountpoints if not m.startswith(str(self.cfg.source_root))]
        if foreign and info.link.get("bus") == "loop":
            return False  # a disk image the system itself is using, not one attached for Archivist
        if foreign:
            self._upsert_row(info, "error", mount_error=f"Already mounted at {foreign[0]} by something else. "
                             "Unmount it there, then unplug and replug the drive.")
            return True
        if not info.fstype or not info.uuid:
            # lsblk has nothing when udev hasn't probed the device yet (or there's no udev):
            # ask the helper, which reads the first sectors and runs blkid itself.
            try:
                sig = self.helper.read_signature(info.dev_path)
                b = sig.get("blkid") or {}
                info.fstype = info.fstype or b.get("TYPE", "")
                info.uuid = info.uuid or b.get("UUID", "")
                info.label = info.label or b.get("LABEL", "")
                info.partuuid = info.partuuid or b.get("PART_ENTRY_UUID", "")
                info.parttype = info.parttype or b.get("PART_ENTRY_TYPE", "")
                if not info.fstype:
                    head = base64.b64decode(sig.get("head_b64") or "")
                    info.fstype = signatures.classify("", info.parttype, head, sig.get("entropy"))["fstype"] or ""
                    if not info.fstype:
                        cls = signatures.classify("", info.parttype, head, sig.get("entropy"))
                        if cls["encryption"]:
                            self._upsert_row(info, "encrypted", encryption=cls["encryption"],
                                             extra={"explanation": cls["explanation"]})
                            return True
            except HelperError as e:
                log.info("signature read failed for %s: %s", info.kname, e)
            if self._ignore_reason(info):      # the partition type is known only now
                self._ignore(info)
                return True
        cls = signatures.classify(info.fstype, info.parttype)
        if cls["encryption"]:
            self._upsert_row(info, "encrypted", encryption=cls["encryption"], extra={"explanation": cls["explanation"]})
            log_event(self.conn, "warn", "drive_encrypted", f"{self._describe(info)} is encrypted. {cls['explanation']}",
                      dedup_key=f"encrypted:{info.uuid or info.kname}")
            return True
        fstype = cls["fstype"]
        if fstype not in mountopts.SOURCE_FS:
            attempt = None if fstype else self._erase_attempt(info)
            if attempt:
                # Erasing it from the Drives page didn't finish: say so, and offer to finish it.
                self._upsert_row(info, "erase_failed", extra={"erase_attempt": attempt})
                return True
            why = cls["explanation"] or f"Archivist can't read {fstype} volumes."
            self._upsert_row(info, "unsupported", extra={"explanation": why, "fstype": fstype})
            return True
        info.fstype = fstype
        known = self._volume_by_uuid(info.uuid)
        codepage = (known or {}).get("codepage") or "437"
        try:
            mount_path = self.helper.mount_source(info.dev_path, fstype, codepage)
        except HelperError as e:
            attempt = self._erase_attempt(info)
            if attempt:
                # What an erase stopped partway left (a format that can't be opened): offer to finish it.
                why = attempt.get("error") or f"what it left can't be opened ({e})"
                self._upsert_row(info, "erase_failed", extra={"erase_attempt": {**attempt, "error": why}})
                return True
            self._upsert_row(info, "error", mount_error=str(e))
            log_event(self.conn, "error", "mount_failed", f"Couldn't open {self._describe(info)} read-only: {e}",
                      dedup_key=f"mount:{info.uuid or info.kname}")
            return True
        listing = identity.root_listing(mount_path)
        fp = identity.fingerprint(info, listing)
        attached_ids = {r["volume_id"] for r in db.fetch_all(
            self.conn, "SELECT volume_id FROM attached_device WHERE volume_id IS NOT NULL AND match_state = 'matched'")}
        cands = [{"volume_id": v["id"], "label": v["label"], "fingerprint": json.loads(v["fingerprint"] or "{}")}
                 for v in db.fetch_all(self.conn, "SELECT id, label, fingerprint FROM volume WHERE role = 'source'")
                 if v["id"] not in attached_ids]
        res = identity.match(fp, cands)
        used = self.probe.used_bytes(mount_path)
        attempt = self._erase_attempt(info)
        note = {}
        if attempt:
            # It has a readable filesystem, so it isn't left half-erased (or it was never touched).
            self._meta_del(self.conn, self._attempt_key(info))
            if attempt.get("error"):
                note = {"erase_error": attempt["error"]}
        wanted = self._erased_for(info.uuid) if res["state"] == "new" else None
        if wanted:
            # Erased from the Drives page a moment ago: it becomes the archive disk asked for.
            self._upsert_row(info, "dest_requested", mount_path=mount_path,
                             extra={"fingerprint": fp, "used_bytes": used, "requested_label": wanted["label"],
                                    "requested_role": wanted["role"]})
            return True
        self._upsert_row(info, res["state"] if res["state"] != "matched" else "matching",
                         candidates=res["candidates"], mount_path=mount_path,
                         extra={"fingerprint": fp, "used_bytes": used, **note})
        if res["state"] == "matched":
            self._link(info.kname, res["volume_id"], identity_state="auto")
        elif res["state"] == "ambiguous":
            log_event(self.conn, "info", "drive_ambiguous",
                      f"{self._describe(info)} looks like a drive you registered before. Please confirm which one.",
                      dedup_key=f"ask:{info.uuid or info.kname}")
        else:
            log_event(self.conn, "info", "drive_new", f"New drive connected: {self._describe(info)}. Give it a name to start.",
                      dedup_key=f"new:{info.uuid or info.kname}")
        return True

    @staticmethod
    def _describe(info: VolumeInfo) -> str:
        bits = [info.label or info.model or info.kname, fs_name(info.fstype), human_bytes(info.size)]
        return " · ".join(b for b in bits if b)

    def _volume_by_uuid(self, uuid: str) -> dict | None:
        if not uuid:
            return None
        return db.fetch_one(self.conn, "SELECT * FROM volume WHERE fs_uuid = ? AND role = 'source' ORDER BY id LIMIT 1", (uuid,))

    def _upsert_disk(self, info: VolumeInfo) -> int:
        now = now_iso()
        row = None
        if info.ptuuid:
            row = db.fetch_one(self.conn, "SELECT id FROM disk WHERE ptuuid = ? AND size_bytes = ?", (info.ptuuid, info.disk_size))
        trusted = identity.serial_trusted(info.serial)
        if row is None and trusted:
            row = db.fetch_one(self.conn, "SELECT id FROM disk WHERE serial = ? AND model = ? AND size_bytes = ?",
                               (info.serial, info.model, info.disk_size))
        if row:
            self.conn.execute("UPDATE disk SET last_seen = ? WHERE id = ?", (now, row["id"]))
            return row["id"]
        cur = self.conn.execute(
            "INSERT INTO disk (serial, serial_trusted, wwn, ptuuid, model, vendor, size_bytes, rotational, first_seen, last_seen) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (info.serial, int(trusted), info.wwn, info.ptuuid, info.model, info.vendor, info.disk_size, int(info.rota), now, now))
        return cur.lastrowid

    def _link(self, kname: str, volume_id: int, identity_state: str) -> None:
        row = db.fetch_one(self.conn, "SELECT * FROM attached_device WHERE kname = ?", (kname,))
        vol = db.fetch_one(self.conn, "SELECT * FROM volume WHERE id = ?", (volume_id,))
        if not row or not vol:
            return
        payload = json.loads(row["info"])
        fp = payload.pop("fingerprint", None) or json.loads(vol["fingerprint"] or "{}")
        payload.pop("explanation", None)
        info = VolumeInfo(**{k: v for k, v in payload.items() if k in VolumeInfo.__dataclass_fields__})
        now = now_iso()
        with db.tx(self.conn):
            disk_id = self._upsert_disk(info)
            self.conn.execute(
                "UPDATE volume SET disk_id=?, fingerprint=?, fs_type=?, fs_uuid=?, fs_label=?, part_uuid=?, part_number=?, "
                "part_offset=?, size_bytes=?, identity_state=? WHERE id=?",
                (disk_id, json.dumps(fp), info.fstype, info.uuid, info.label, info.partuuid, info.part_number,
                 info.part_offset, info.size, identity_state, volume_id))
            slow, reason = linkspeed.assess(info.link, self.probe.usb3_ports_available())
            cur = self.conn.execute(
                "INSERT INTO connection (volume_id, kname, dev_path, mount_path, attached_at, bus, link_mbps, usb_driver, "
                "device_usb_version, slow_port, slow_reason) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (volume_id, kname, info.dev_path, row["mount_path"], now, info.link.get("bus"), info.link.get("mbps"),
                 info.link.get("driver"), info.link.get("device_version"), int(slow), reason))
            self.conn.execute("UPDATE attached_device SET volume_id=?, connection_id=?, match_state='matched', updated_at=? "
                              "WHERE kname=?", (volume_id, cur.lastrowid, now, kname))
        health = self._smart_snapshot(info, disk_id, volume_id)
        label = vol["label"]
        msg = f"“{label}” connected ({linkspeed.describe(info.link)}). Health: {health['summary']}."
        log_event(self.conn, "info", "drive_connected", msg, volume_id=volume_id)
        if slow:
            log_event(self.conn, "warn", "slow_port", f"“{label}”: {reason}", volume_id=volume_id,
                      dedup_key=f"slow:{volume_id}", window_minutes=24 * 60)
        if smart.needs_imaging(health["verdict"]):
            text = (f"“{label}”: {health['summary']}. Consider imaging it with ddrescue before a deep scan, "
                    "so it's read only once.")
            log_event(self.conn, "warn", "drive_health", text, volume_id=volume_id,
                      dedup_key=f"health:{volume_id}", window_minutes=24 * 60)
            self.notify("drive_errors", f"{label}: health warning", text)
        pending = self.conn.execute("SELECT count(*) FROM file WHERE volume_id=? AND hash_state='pending_reconnect'",
                                    (volume_id,)).fetchone()[0]
        if pending:
            queue_job(self.conn, "hash", volume_id)
            log_event(self.conn, "info", "confirming", f"Reading {pending} files on “{label}” to confirm possible "
                      "duplicates found on other drives.", volume_id=volume_id)
        if settings.get(self.conn, "auto_resume"):
            resumed = self.conn.execute(
                "UPDATE job SET state='queued', pause_reason=NULL WHERE volume_id=? AND state='waiting_for_drive'",
                (volume_id,)).rowcount
            if resumed:
                log_event(self.conn, "info", "job_resumed", f"“{label}” is back. Resuming where the scan left off.",
                          volume_id=volume_id)

    def _smart_snapshot(self, info: VolumeInfo, disk_id: int, volume_id: int) -> dict:
        available, data = smart.read(self.helper, info.dev_path, info.tran)
        a = smart.assess(data if available else None)
        prev = db.fetch_one(self.conn, "SELECT reallocated, taken_at FROM smart_snapshot WHERE volume_id=? AND available=1 "
                                       "ORDER BY id DESC LIMIT 1", (volume_id,))
        summary = a["summary"]
        if prev and a["reallocated"] is not None and prev["reallocated"] is not None and a["reallocated"] > prev["reallocated"]:
            summary += f" (was {prev['reallocated']} on {prev['taken_at'][:10]})"
            a["summary"] = summary
        self.conn.execute(
            "INSERT INTO smart_snapshot (disk_id, volume_id, taken_at, available, verdict, summary, passed, reallocated, pending, "
            "uncorrectable, crc_errors, power_on_hours, temp_c, raw_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (disk_id, volume_id, now_iso(), int(a["available"]), a["verdict"], summary,
             None if a["passed"] is None else int(a["passed"]), a["reallocated"], a["pending"], a["uncorrectable"],
             a["crc_errors"], a["power_on_hours"], a["temp_c"], json.dumps(data)[:200_000] if data else None))
        return a

    # ── erasing a new disk ──────────────────────────────────────────────────────
    def _erased_for(self, uuid: str) -> dict | None:
        """What an erased disk was asked to become, by its new filesystem's ID (made at random by the
        format, so it names that disk only)."""
        if not uuid:
            return None
        row = self.conn.execute("SELECT value FROM meta WHERE key=?", (f"erased:{uuid}",)).fetchone()
        if not row:
            return None
        self.conn.execute("DELETE FROM meta WHERE key=?", (f"erased:{uuid}",))
        return json.loads(row[0])

    # ── erasing a new disk ──────────────────────────────────────────────────────
    def _erasing_disks(self) -> set[str]:
        for disk in [d for d, t in self._erasers.items() if not t.is_alive()]:
            del self._erasers[disk]
        return set(self._erasers)

    @staticmethod
    def _attempt_key(info: VolumeInfo) -> str:
        """Where an erase of this disk is remembered until it's done: by its serial number (the
        same before and after), else by where it's connected."""
        return f"erase_attempt:{info.serial or info.disk_kname}:{info.disk_size}"

    def _erase_attempt(self, info: VolumeInfo) -> dict | None:
        return self._meta_get(self.conn, self._attempt_key(info))

    @staticmethod
    def _meta_get(conn, key: str) -> dict | None:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _meta_put(conn, key: str, value: dict) -> None:
        conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (key, json.dumps(value)))

    @staticmethod
    def _meta_del(conn, key: str) -> None:
        conn.execute("DELETE FROM meta WHERE key=?", (key,))

    def _erase(self, row: dict, current: dict) -> None:
        """Erase a new disk that holds nothing of yours, asked for on the Drives page. Checked
        again first, on what it holds now; the root helper checks it once more itself. Or
        finish erasing one whose erasing didn't finish, which the helper allows only for a disk
        it started erasing itself."""
        payload = json.loads(row["info"])
        role = payload.get("requested_role") or "destination"
        label = payload.get("requested_label") or ""
        finish = bool(payload.pop("finish", False))
        info = current.get(row["kname"])
        if info is not None and info.disk_kname in self._erasing_disks():
            return                                     # still at it
        payload.pop("requested_role", None)
        payload.pop("requested_label", None)
        stored = VolumeInfo(**{k: v for k, v in payload.items() if k in VolumeInfo.__dataclass_fields__})
        extras = {k: payload[k] for k in ("fingerprint", "used_bytes", "erase_attempt") if k in payload}

        def refuse(why: str) -> None:
            self._upsert_row(info or stored, "error", mount_path=row["mount_path"], extra=extras,
                             mount_error=f"Not erased: {why}")
            log_event(self.conn, "warn", "erase_refused", f"{self._describe(stored)} was not erased: {why}")

        if info is None or not self._same_device(row, info):
            return refuse("it was unplugged or changed before it could be erased.")
        if finish:
            if info.fstype and info.fstype != "ntfs":       # (a format stopped partway may leave NTFS)
                return refuse("it has a filesystem on it now, so it isn't as Archivist left it.")
            if not self._erase_attempt(info):
                return refuse("Archivist has no record of starting to erase it.")
            disk, size = f"/dev/{info.disk_kname}", info.disk_size
            return self._start_erase(info, label, role, lambda h: h.finish_erase(disk, size, label))
        info.fstype, info.uuid = info.fstype or stored.fstype, info.uuid or stored.uuid
        mount = row["mount_path"]
        fp = identity.fingerprint(info, identity.root_listing(mount)) if mount else {}
        if not fp.get("listing_hash") or fp["listing_hash"] != (payload.get("fingerprint") or {}).get("listing_hash"):
            return refuse("what's on it changed since you looked. Look at it again on the Drives page.")
        known = erase.registered_on_disk(self.conn, info.to_dict())
        if known:
            return refuse(f"it's the disk of “{known}”, a drive you've registered.")
        sides = [{"kname": v.kname, "parttype": v.parttype, "label": v.label, "size": v.size}
                 for v in current.values() if v.disk_kname == info.disk_kname and v.kname != info.kname]
        verdict = erase.check(fp, self.probe.used_bytes(mount), sides)
        if not verdict["ok"]:
            return refuse(verdict["why"])
        args = (f"/dev/{info.disk_kname}", info.dev_path, info.uuid, info.disk_size, fp["listing_hash"], label)
        self._start_erase(info, label, role, lambda h: h.erase_disk(*args))

    def _start_erase(self, info: VolumeInfo, label: str, role: str, call) -> None:
        """Erasing takes from seconds to many minutes (formatting a slow drive): it runs in its
        own thread, and the disk is left alone meanwhile. It's remembered until it's done, so
        if it doesn't finish the drive's card says so and offers to finish it."""
        key = self._attempt_key(info)
        self._meta_put(self.conn, key, {"label": label, "role": role, "at": now_iso(), "error": "",
                                        "serial": info.serial, "disk_size": info.disk_size})
        self._upsert_row(info, "erasing", extra={"requested_label": label, "requested_role": role})
        t = threading.Thread(target=self._run_erase, args=(call, key, label, role, self._describe(info)),
                             name=f"erase-{info.disk_kname}", daemon=True)
        self._erasers[info.disk_kname] = t
        t.start()

    def _run_erase(self, call, key: str, label: str, role: str, describe: str) -> None:
        conn = db.connect(self.cfg.db_path)
        try:
            try:
                made = call(self.helper)
            except Exception as e:  # noqa: BLE001 - whatever went wrong is said on the drive's card
                why = str(e) or type(e).__name__
                rec = self._meta_get(conn, key) or {"label": label, "role": role}
                rec.update(error=why, failed_at=now_iso())
                self._meta_put(conn, key, rec)
                log_event(conn, "error", "erase_failed", f"Erasing {describe} failed: {why}")
                return
            self._meta_put(conn, f"erased:{made['fs_uuid']}", {"label": label, "role": role, "at": now_iso()})
            self._meta_del(conn, key)
            what = "the archive" if role == "destination" else "the second copy"
            log_event(conn, "info", "disk_erased", f"Erased {describe} and formatted it as NTFS. "
                      f"Setting it up as “{label}”, for {what}.")
        finally:
            conn.close()

    # ── destination ─────────────────────────────────────────────────────────────
    def _destination_for(self, info: VolumeInfo) -> dict | None:
        if not info.uuid:
            return None
        return db.fetch_one(self.conn, "SELECT * FROM volume WHERE role IN ('destination', 'mirror') AND fs_uuid=?",
                            (info.uuid,))

    def _mount_destination(self, info: VolumeInfo, vol: dict) -> None:
        """Mount an archive disk (of the archive, or of its second copy) at its number."""
        role = vol.get("role") or "destination"
        slot = vol.get("set_no") or 1
        what = f"Archive disk {slot}" if role == "destination" else f"Second-copy disk {slot}"
        try:
            path = self.helper.mount_destination(info.dev_path, info.fstype, role=role, slot=slot)
            self._upsert_row(info, role, volume_id=vol["id"], mount_path=path)
            from archivist.archive.disks import note_free     # (it imports the job context, which imports this)
            note_free(self.conn, vol["id"], path, mounts.device_of(path))
            log_event(self.conn, "info", f"{role}_connected", f"{what} “{vol['label']}” connected.", volume_id=vol["id"])
        except HelperError as e:
            self._upsert_row(info, "error", volume_id=vol["id"], mount_error=str(e))
            log_event(self.conn, "error", f"{role}_mount_failed", f"Couldn't open {what.lower()} “{vol['label']}”: {e}",
                      volume_id=vol["id"])

    def _make_destination(self, row: dict) -> None:
        payload = json.loads(row["info"])
        role = payload.get("requested_role") or "destination"
        what = "an archive disk" if role == "destination" else "a second-copy disk"
        slot = (self.conn.execute("SELECT max(set_no) FROM volume WHERE role=?", (role,)).fetchone()[0] or 0) + 1
        label = payload.get("requested_label") or ("Archive" if role == "destination" else "Archive copy") + (
            f" {slot}" if slot > 1 else "")
        fp = payload.get("fingerprint") or {}
        info = VolumeInfo(**{k: v for k, v in payload.items() if k in VolumeInfo.__dataclass_fields__})
        has_data = db.fetch_one(self.conn, "SELECT id, label FROM volume WHERE role='source' AND fs_uuid=? AND "
                                           "coalesce(file_count, 0) > 0", (info.uuid,)) if info.uuid else None
        if has_data:
            self._upsert_row(info, "error", mount_error=f"This is your source drive “{has_data['label']}”. "
                             f"A source drive can't become {what}.")
            return
        why = identity.not_blank(fp, what)
        if why:
            self._upsert_row(info, "error", mount_error=why)
            return
        if info.fstype not in mountopts.DEST_FS:
            self._upsert_row(info, "error", mount_error=f"An archive disk must be NTFS (recommended) or ext4, "
                             f"not {info.fstype or 'unformatted'}.")
            return
        have = {r[0] for r in self.conn.execute("SELECT role FROM volume WHERE role IN ('destination', 'mirror')")}
        if role == "mirror" and "destination" not in have:
            self._upsert_row(info, "error", mount_error="Register an archive disk first: the second copy is a copy "
                             "of the archive.")
            return
        try:
            if row.get("mount_path"):
                self.helper.unmount(row["mount_path"])
            if role == "destination":
                self.helper.register_destination(info.dev_path, label)
            else:
                self.helper.register_destination(info.dev_path, label, role=role)
        except HelperError as e:
            self._upsert_row(info, "error", mount_error=str(e))
            return
        now = now_iso()
        disk_id = self._upsert_disk(info)
        cur = self.conn.execute(
            "INSERT INTO volume (label, role, disk_id, fs_type, fs_uuid, fs_label, part_uuid, size_bytes, fingerprint, "
            "created_at, set_no) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (label, role, disk_id, info.fstype, info.uuid, info.label, info.partuuid, info.size, json.dumps(fp), now,
             slot))
        noun = "archive disk" if role == "destination" else "second-copy disk"
        log_event(self.conn, "info", f"{role}_registered", f"“{label}” is now {noun} {slot}.", volume_id=cur.lastrowid)
        self._mount_destination(info, {"id": cur.lastrowid, "label": label, "role": role, "set_no": slot})

    # ── a mount that went away ──────────────────────────────────────────────────
    def _still_mounted(self, row: dict) -> bool:
        """The drive is still mounted at its folder (see devices/mounts.py)."""
        if row["mount_dev"] is not None:
            return mounts.live(row)
        # Mounted before Archivist noted the mount's device: note it now, if it's still mounted.
        path = row["mount_path"]
        try:
            os.listdir(path)
        except OSError:
            return False
        if not os.path.ismount(path):
            return False
        self.conn.execute("UPDATE attached_device SET mount_dev=? WHERE kname=?", (mounts.device_of(path), row["kname"]))
        return True

    def _mount_again(self, row: dict, info: VolumeInfo) -> None:
        """The drive is still connected but its mount went away (the program behind an NTFS mount
        stopped, or it was unmounted by hand): mount it again at its folder. Jobs that stopped
        meanwhile carry on as they do when a drive comes back."""
        kname, path, role = row["kname"], row["mount_path"], row["match_state"]
        try:
            self.helper.unmount(path, lazy=True)        # whatever is left of it
        except HelperError as e:
            log.info("unmounting what was left at %s failed: %s", path, e)
        vol = db.fetch_one(self.conn, "SELECT * FROM volume WHERE id=?", (row["volume_id"],)) if row["volume_id"] else None
        label = f"“{vol['label']}”" if vol else self._describe(info)
        now = now_iso()
        try:
            if role in ("destination", "mirror") and vol:
                new = self.helper.mount_destination(info.dev_path, info.fstype, role=role, slot=vol["set_no"] or 1)
            else:
                fstype = json.loads(row["info"]).get("fstype") or info.fstype
                new = self.helper.mount_source(info.dev_path, fstype, (vol or {}).get("codepage") or "437")
        except HelperError as e:
            self.conn.execute("UPDATE attached_device SET match_state='error', mount_path=NULL, mount_dev=NULL, "
                              "mount_error=?, updated_at=? WHERE kname=?",
                              (f"It was open, then closed unexpectedly, and opening it again failed: {e}. Unplug it "
                               "and plug it back in.", now, kname))
            log_event(self.conn, "error", "mount_lost", f"{label} was closed unexpectedly and couldn't be opened "
                      f"again: {e}. Unplug it and plug it back in.", volume_id=row["volume_id"],
                      dedup_key=f"mountlost:{kname}")
            return
        self.conn.execute("UPDATE attached_device SET mount_path=?, mount_dev=?, mount_error=NULL, updated_at=? "
                          "WHERE kname=?", (new, mounts.device_of(new), now, kname))
        if row["connection_id"]:
            self.conn.execute("UPDATE connection SET mount_path=? WHERE id=?", (new, row["connection_id"]))
        log_event(self.conn, "warn", "mount_restored", f"{label} had been closed while it was connected (its mount "
                  "went away). It's open again, and nothing on it was changed.", volume_id=row["volume_id"],
                  dedup_key=f"remount:{kname}", window_minutes=10)

    # ── detach ──────────────────────────────────────────────────────────────────
    def _detached(self, row: dict) -> None:
        now = now_iso()
        if row.get("connection_id"):
            self.conn.execute("UPDATE connection SET detached_at=? WHERE id=? AND detached_at IS NULL", (now, row["connection_id"]))
        if row.get("mount_path"):
            try:
                self.helper.unmount(row["mount_path"], lazy=True)
            except HelperError as e:
                log.info("unmount after detach failed: %s", e)
        self.conn.execute("DELETE FROM attached_device WHERE kname=?", (row["kname"],))
        if row.get("volume_id"):
            vol = db.fetch_one(self.conn, "SELECT label FROM volume WHERE id=?", (row["volume_id"],))
            busy = db.fetch_one(self.conn, "SELECT id FROM job WHERE volume_id=? AND state='running'", (row["volume_id"],))
            label = vol["label"] if vol else row["kname"]
            if busy:
                text = f"“{label}” was unplugged during a scan. The scan is paused and continues when you plug it back in."
                log_event(self.conn, "warn", "drive_disconnected", text, volume_id=row["volume_id"],
                          dedup_key=f"unplug:{row['volume_id']}", window_minutes=5)
            else:
                log_event(self.conn, "info", "drive_disconnected", f"“{label}” unplugged.", volume_id=row["volume_id"])

    # ── for jobs ────────────────────────────────────────────────────────────────
    @staticmethod
    def mount_of(conn: sqlite3.Connection, volume_id: int) -> dict | None:
        return db.fetch_one(conn, "SELECT kname, mount_path, mount_dev, connection_id FROM attached_device "
                                  "WHERE volume_id=? AND match_state IN ('matched', 'destination', 'mirror')",
                            (volume_id,))
