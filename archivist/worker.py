"""The background worker (``archivist worker``): devices, jobs, schedules.

Every second (or immediately when udev reports a device change) it refreshes the
device list, starts queued jobs whose drive is connected, runs the nightly catalog
backup, watches for stalled reads and writes a heartbeat. Jobs run in their own
threads with their own catalog connections; at most one job per drive at a time,
because parallel reads on one spinning disk make it seek and slow down.

After a reboot or crash, jobs that were running are queued again and continue from
their last checkpoint.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from archivist import db, settings
from archivist.backup import backup_catalog
from archivist.catalog import log_event
from archivist.config import Config
from archivist.devices import mounts
from archivist.devices.manager import DeviceManager
from archivist.heartbeat import Heartbeat
from archivist.jobs.context import JobContext, JobStopped
from archivist.jobs.queue import queue_job
from archivist.notify import Notifier
from archivist.analysis.run import analyzed_rev, catalog_rev, run_analyze, run_resolve
from archivist.archive import disks as archive_disks, mirror as archive_mirror, status as archive_status
from archivist.archive.mirror import run_mirror
from archivist.archive.purge import run_purge
from archivist.archive.repair import run_repair
from archivist.archive.verify import run_verify
from archivist.copy import control as copy_control, cover as copy_cover, finish as copy_finish
from archivist.copy.engine import destination as copy_destination, disk_needed, disk_words, run_copy
from archivist.copy.finish import run_finish
from archivist.integrity.runner import POOLS, clear_staging
from archivist.music import layout as music_layout
from archivist.plan import build as plan_build
from archivist.plan.job import run_plan, stale as plan_stale
from archivist.scan.hashing import run_hash
from archivist.scan.inventory import run_inventory
from archivist.util import now_iso, parse_iso

log = logging.getLogger("archivist.worker")


def run_backup(ctx: JobContext) -> str:
    return backup_catalog(ctx.cfg, ctx.conn)


CATALOG_JOBS = ("analyze", "resolve", "plan")
LAYOUT_QUIET_S = 2.0          # the Music folder's layout is worked out again once your choices pause this long
CRASH_LIMIT = 4               # restarts mid-job within the window before the job is paused instead
CRASH_WINDOW_S = 2 * 3600
JOB_NOUNS = {"inventory": "scan", "hash": "scan", "analyze": "search for duplicates", "resolve": "deciding what to keep",
             "plan": "copy plan", "copy": "copying", "finish": "finishing the archive", "backup": "catalog backup",
             "verify": "check of the archive", "mirror": "second copy", "repair": "repair", "purge": "removal"}
COPY_JOBS = ("copy", "finish")
# Jobs that read or write the archive disks run one at a time, copying included.
ARCHIVE_JOBS = ("verify", "mirror", "repair", "purge")
DISK_JOBS = COPY_JOBS + ARCHIVE_JOBS
JOB_FUNCS = {"inventory": run_inventory, "hash": run_hash, "backup": run_backup, "analyze": run_analyze,
             "resolve": run_resolve, "plan": run_plan, "copy": run_copy, "finish": run_finish,
             "verify": run_verify, "mirror": run_mirror, "repair": run_repair, "purge": run_purge}
ARCHIVE_CHECK_EVERY_S = 60     # how often the worker looks whether a check or the second copy is due


class Worker:
    def __init__(self, cfg: Config, *, probe=None, helper=None, poll: float = 1.0, notifier=None):
        self.cfg = cfg
        cfg.ensure_dirs()
        self.conn = db.open_catalog(cfg.db_path)
        if cfg.fake_devices is not None and probe is None:
            from archivist.devices.fake import FakeHardware, FakeHelper, FakeProbe
            hw = FakeHardware(cfg.fake_devices)
            probe, helper = FakeProbe(hw), FakeHelper(hw, allowlist=cfg.writable_disks_file)
        if probe is None:
            from archivist.devices.probe import Probe
            probe = Probe()
        if helper is None:
            from archivist.helper.client import HelperClient
            helper = HelperClient(str(cfg.helper_socket))
        self.probe = probe
        self.helper = helper
        self.notify = notifier if notifier is not None else Notifier(cfg.db_path)
        self.devices = DeviceManager(cfg, self.conn, probe, helper, notify=self.notify)
        self.poll = poll
        self.threads: dict[int, threading.Thread] = {}
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self._observer = None
        self._stall_noted: set[int] = set()
        self._archive_looked = 0.0
        self._layout_thread: threading.Thread | None = None
        self._layout_wait: tuple[str, float] | None = None
        self.beat = Heartbeat(cfg)

    # ── lifecycle ───────────────────────────────────────────────────────────────
    def recover(self) -> int:
        """Requeue jobs that were running when the worker stopped (reboot, power cut, crash)."""
        try:
            clear_staging(self.cfg)            # copies of files from checks that were cut short
        except OSError as e:
            log.warning("couldn't clear the staging folder: %s", e)
        rows = db.fetch_all(self.conn, "SELECT j.id, j.kind, j.volume_id, v.label FROM job j "
                                       "LEFT JOIN volume v ON v.id=j.volume_id WHERE j.state='running'")
        since = (datetime.now(timezone.utc) - timedelta(seconds=CRASH_WINDOW_S)).isoformat(timespec="seconds")
        for r in rows:
            before = self.conn.execute("SELECT count(*) FROM event WHERE code='job_recovered' AND job_id=? "
                                       "AND first_ts>?", (r["id"], since)).fetchone()[0]
            if before + 1 >= CRASH_LIMIT:
                # The worker keeps dying during this job (most likely the PC running out of memory):
                # starting it again would only do the same, so it waits for you instead.
                self.conn.execute("UPDATE job SET state='paused', pause_reason='crashed', requested=NULL WHERE id=?",
                                  (r["id"],))
                what = JOB_NOUNS.get(r["kind"], r["kind"])
                of = f" of “{r['label']}”" if r["label"] else ""
                text = (f"Archivist stopped unexpectedly {before + 1} times in {CRASH_WINDOW_S // 3600} hours during the "
                        f"{what}{of}, so it's paused rather than started again. This usually means the PC ran out of "
                        "memory. Press Resume to try again, and please report it.")
                log_event(self.conn, "error", "job_crash_loop", text, job_id=r["id"], volume_id=r["volume_id"])
                self.notify("drive_errors", f"{r['label'] or 'Archivist'}: {what} paused", text)
                continue
            self.conn.execute("UPDATE job SET state='queued', pause_reason='restart', requested=NULL WHERE id=?", (r["id"],))
            what = JOB_NOUNS.get(r["kind"], "job")
            of = f" of “{r['label']}”" if r["label"] and r["kind"] in ("inventory", "hash") else ""
            log_event(self.conn, "info", "job_recovered", f"Going on with the {what}{of} where a restart interrupted it.",
                      job_id=r["id"], volume_id=r["volume_id"])
        return len(rows)

    def start_device_monitor(self) -> None:
        if self.cfg.fake_devices is not None:
            return
        try:
            import pyudev
            context = pyudev.Context()
            monitor = pyudev.Monitor.from_netlink(context)
            monitor.filter_by(subsystem="block")
            self._observer = pyudev.MonitorObserver(monitor, callback=lambda device: self.wake.set(), name="udev-monitor")
            self._observer.daemon = True
            self._observer.start()
        except Exception as e:  # noqa: BLE001 - polling still works without udev
            log.info("udev monitor unavailable (%s); polling every %.0fs", e, self.poll)

    def run_forever(self) -> None:
        self.beat.start(self.stopping)   # its own thread: it says "alive" even while a job holds the catalog
        self.recover()
        self.start_device_monitor()
        log.info("worker started")
        while not self.stopping.is_set():
            try:
                self.tick()
            except Exception as e:  # noqa: BLE001
                log.exception("worker tick failed")
                self.beat.loop_failed(e)
            self.wake.wait(self.poll)
            self.wake.clear()
        self.shutdown()

    def shutdown(self, timeout: float = 10) -> None:
        self.stopping.set()
        for jid in list(self.threads):
            self.conn.execute("UPDATE job SET requested='pause' WHERE id=? AND state='running'", (jid,))
        deadline = time.monotonic() + timeout
        for t in list(self.threads.values()):
            t.join(max(0.1, deadline - time.monotonic()))
        # Paused by shutdown, not by you: make them resume on the next start.
        self.conn.execute("UPDATE job SET state='queued', pause_reason='restart' WHERE state='paused' AND pause_reason='shutdown'")
        if not self.threads:
            POOLS.shutdown()

    def tick(self) -> None:
        self.devices.refresh()
        self.dispatch()
        self.schedule()
        self.watch_stalls()
        self.refresh_music_layout()
        self.beat.loop_done()

    # ── the Music folder's layout ───────────────────────────────────────────────
    def refresh_music_layout(self) -> None:
        """Work the Music folder's layout out again in the background once your choices pause, so
        Review never waits for it (it reads the layout as last worked out) and the Music screen
        and the plan rarely do."""
        t = self._layout_thread
        if t is not None and t.is_alive():
            return
        saved = music_layout.saved_key(self.conn)
        key = music_layout.state_key(self.conn)
        if saved is None or saved == key:
            self._layout_wait = None            # never worked out (finding duplicates does that first), or current
            return
        if any(self._job_kind(j) in CATALOG_JOBS for j in list(self.threads)):
            return                              # they work it out themselves
        now = time.monotonic()
        if self._layout_wait is None or self._layout_wait[0] != key:
            self._layout_wait = (key, now)      # another choice: wait for the next pause
            return
        if now - self._layout_wait[1] < LAYOUT_QUIET_S:
            return
        self._layout_wait = None
        self._layout_thread = threading.Thread(target=self._work_out_layout, name="music-layout", daemon=True)
        self._layout_thread.start()

    def _work_out_layout(self) -> None:
        conn = db.connect(self.cfg.db_path)
        try:
            music_layout.ensure(conn)
        except Exception:  # noqa: BLE001
            log.exception("working out the music layout failed")    # it's worked out again when next needed
        finally:
            conn.close()

    # ── jobs ────────────────────────────────────────────────────────────────────
    def dispatch(self) -> None:
        # Job threads remove themselves from self.threads when they finish, so work on a copy.
        running = list(self.threads)
        busy_volumes = {self._job_volume(j) for j in running}
        auto = settings.get(self.conn, "auto_resume")
        for job in db.fetch_all(self.conn, "SELECT * FROM job WHERE state IN ('queued', 'waiting_for_drive') ORDER BY id"):
            if job["id"] in self.threads:
                continue
            if job["kind"] in DISK_JOBS and any(self._job_kind(j) in DISK_JOBS for j in running):
                continue            # one job at a time on the archive disks
            if job["kind"] == "mirror" and not archive_mirror.sources_connected(self.conn, job["volume_id"]):
                # The second copy is made from the archive disks it holds: wait for one of them.
                if job["state"] == "queued" or job.get("pause_reason") != "destination":
                    self.conn.execute("UPDATE job SET state='waiting_for_drive', pause_reason='destination' WHERE id=?",
                                      (job["id"],))
                continue
            if job["kind"] in COPY_JOBS:
                # Copying fills one archive disk at a time: one copy job at a time, and only with that disk connected.
                if any(self._job_kind(j) in COPY_JOBS for j in running):
                    continue
                if self.conn.execute(
                        "SELECT 1 FROM job WHERE kind IN ('copy','finish') AND state='paused' AND pause_reason IN "
                        "('destination_full','destination_errors','destination_denied','dry_run','user')").fetchone():
                    continue        # copying is paused as a whole, not just one drive
                if job["kind"] == "copy" and disk_needed(self.conn) is not None and not copy_destination(self.conn):
                    if job["state"] == "queued" or job.get("pause_reason") != "destination":
                        self.conn.execute("UPDATE job SET state='waiting_for_drive', pause_reason='destination' "
                                          "WHERE id=?", (job["id"],))
                    continue
                if job["kind"] == "copy" and job["state"] == "waiting_for_drive" \
                        and job.get("pause_reason") == "destination" \
                        and job["volume_id"] is not None and not self._mounted(job["volume_id"]):
                    self.conn.execute("UPDATE job SET pause_reason=NULL WHERE id=?", (job["id"],))
                    continue
            vid = job["volume_id"]
            if vid is not None:
                if vid in busy_volumes:
                    continue
                if not self._mounted(vid):
                    if job["state"] == "queued":
                        self.conn.execute("UPDATE job SET state='waiting_for_drive' WHERE id=?", (job["id"],))
                    continue
                if job["state"] == "waiting_for_drive" and not auto and job.get("pause_reason") == "drive_disconnected" \
                        and job["kind"] not in COPY_JOBS:
                    continue
                busy_volumes.add(vid)
            elif any(self._job_kind(j) == job["kind"] for j in running):
                continue
            elif job["kind"] in CATALOG_JOBS and any(self._job_kind(j) in CATALOG_JOBS for j in running):
                continue           # finding duplicates and deciding take turns: one rebuilds what the other reads
            self._start(job)
            running.append(job["id"])

    def _mounted(self, vid: int) -> bool:
        """The drive is connected and its folder is there (what a job checks first, so a job
        that would stop at once isn't started again and again)."""
        m = DeviceManager.mount_of(self.conn, vid)
        return mounts.live(m)

    def _job_volume(self, job_id: int):
        row = self.conn.execute("SELECT volume_id FROM job WHERE id=?", (job_id,)).fetchone()
        return row[0] if row else None

    def _job_kind(self, job_id: int):
        row = self.conn.execute("SELECT kind FROM job WHERE id=?", (job_id,)).fetchone()
        return row[0] if row else None

    def _start(self, job: dict) -> None:
        # Its progress as the last run left it, but dated now: the stall watch counts from the
        # last report, and a job going on after a pause hasn't reported anything yet.
        row = self.conn.execute("SELECT progress FROM job WHERE id=?", (job["id"],)).fetchone()
        prog = json.loads((row[0] if row else None) or "{}")
        prog.pop("stop_message", None)
        prog["updated_at"] = now_iso()
        self.conn.execute("UPDATE job SET state='running', started_at=coalesce(started_at, ?), heartbeat_at=?, "
                          "requested=NULL, pause_reason=NULL, progress=? WHERE id=?",
                          (now_iso(), now_iso(), json.dumps(prog), job["id"]))
        t = threading.Thread(target=self._run, args=(job["id"],), name=f"job-{job['id']}", daemon=True)
        self.threads[job["id"]] = t
        t.start()

    def _run(self, job_id: int) -> None:
        conn = db.connect(self.cfg.db_path)
        try:
            job = db.fetch_one(conn, "SELECT * FROM job WHERE id=?", (job_id,))
            ctx = JobContext(conn, job, self.cfg, self.probe, self.notify, helper=self.helper)
            label = ""
            if job["volume_id"]:
                v = db.fetch_one(conn, "SELECT label FROM volume WHERE id=?", (job["volume_id"],))
                label = v["label"] if v else ""
            try:
                summary = JOB_FUNCS[job["kind"]](ctx)
            except JobStopped as stop:
                self._stopped(conn, job, ctx, stop, label)
                return
            except Exception as e:  # noqa: BLE001
                log.exception("job %s failed", job_id)
                conn.execute("UPDATE job SET state='failed', error=?, finished_at=? WHERE id=?", (str(e), now_iso(), job_id))
                log_event(conn, "error", "job_failed", f"{job['kind'].title()} of “{label}” stopped with an error: {e}",
                          job_id=job_id, volume_id=job["volume_id"])
                return
            ctx.report(force=True, phase="Done")
            conn.execute("UPDATE job SET state='done', summary=?, finished_at=?, requested=NULL WHERE id=?",
                         (summary, now_iso(), job_id))
            log_event(conn, "info", "job_done", f"“{label}”: {summary}" if label else summary, job_id=job_id,
                      volume_id=job["volume_id"])
            if job["then_kind"]:
                queue_job(conn, job["then_kind"], job["volume_id"])
            elif job["kind"] in ("inventory", "hash"):
                self.notify("scan_finished", f"{label}: scan finished", summary + " You can unplug the drive.")
            elif job["kind"] == "copy":
                self._copy_next(conn, label, summary)
        finally:
            conn.close()
            self.threads.pop(job_id, None)
            self.wake.set()

    def _copy_next(self, conn, label: str, summary: str) -> None:
        """A drive is done: say which one to connect next, and which archive disk."""
        plan = conn.execute("SELECT id FROM plan WHERE state='approved' ORDER BY id DESC LIMIT 1").fetchone()
        nxt = copy_cover.needed(conn, plan[0]) if plan else []
        no = disk_needed(conn)
        if not nxt:
            return
        first = nxt[0]
        more = f" ({len(nxt)} drives still needed)" if len(nxt) > 1 else ""
        disk = ""
        if no is not None and not copy_destination(conn, no):
            disk = f" Copying has moved on to {disk_words(conn, no)}: connect it too (the Drives page registers a new one)."
        ask = (f"“{first['label']}” is connected and copying goes on." if first["connected"]
               else f"Unplug it and connect “{first['label']}”{more}.") + disk
        log_event(conn, "info", "copy_next", f"Done with “{label}”. {ask}")
        self.notify("copying", f"{label}: copying done", f"{summary} {ask}")

    def _stopped(self, conn, job: dict, ctx: JobContext, stop: JobStopped, label: str) -> None:
        jid = job["id"]
        ctx.report(force=True, stop_message=stop.message or None)
        if job["kind"] in COPY_JOBS and self._copy_stopped(conn, job, stop, label):
            return
        if job["kind"] in ARCHIVE_JOBS and self._archive_stopped(conn, job, stop, label):
            return
        if stop.reason == "pause":
            reason = "shutdown" if self.stopping.is_set() else "user"
            conn.execute("UPDATE job SET state='paused', pause_reason=?, requested=NULL WHERE id=?", (reason, jid))
        elif stop.reason == "cancel":
            conn.execute("UPDATE job SET state='cancelled', requested=NULL, finished_at=? WHERE id=?", (now_iso(), jid))
            log_event(conn, "info", "job_cancelled", f"Cancelled the {job['kind']} of “{label}”.", job_id=jid,
                      volume_id=job["volume_id"])
        elif stop.reason == "drive_disconnected":
            conn.execute("UPDATE job SET state='waiting_for_drive', pause_reason='drive_disconnected', requested=NULL "
                         "WHERE id=?", (jid,))
            text = (f"“{label}” disconnected. The scan is paused and continues when you plug the drive back in. "
                    "Nothing was lost.")
            log_event(conn, "warn", "job_waiting", text, job_id=jid, volume_id=job["volume_id"], dedup_key=f"waiting:{jid}")
            self.notify("drive_disconnected", f"{label} unplugged", text)
        elif stop.reason == "io_errors":
            conn.execute("UPDATE job SET state='paused', pause_reason='io_errors', requested=NULL WHERE id=?", (jid,))
            text = (f"Paused scanning “{label}”: {stop.message} Consider imaging the drive with ddrescue before "
                    "going on; resuming will keep trying file by file.")
            log_event(conn, "error", "job_io_errors", text, job_id=jid, volume_id=job["volume_id"])
            self.notify("drive_errors", f"{label}: read errors", text)

    def _copy_stopped(self, conn, job: dict, stop: JobStopped, label: str) -> bool:
        """Copy-specific stops. False for the ones handled like any job's (pause, cancel, unplugged source)."""
        jid = job["id"]
        no = disk_needed(conn)
        if job["kind"] == "finish" and job["volume_id"]:
            v = conn.execute("SELECT set_no FROM volume WHERE id=?", (job["volume_id"],)).fetchone()
            no = v[0] if v else no
        dname = disk_words(conn, no) if no is not None else "the archive disk"
        if stop.reason == "drive_disconnected":
            conn.execute("UPDATE job SET state='waiting_for_drive', pause_reason='drive_disconnected', requested=NULL "
                         "WHERE id=?", (jid,))
            text = (f"“{label}” was unplugged while copying. Copying goes on when you plug it back in; what was "
                    "copied and checked is kept, and nothing half-written counts.")
            log_event(conn, "warn", "job_waiting", text, job_id=jid, volume_id=job["volume_id"], dedup_key=f"waiting:{jid}")
            self.notify("copying", f"{label} unplugged", text)
            return True
        if stop.reason == "destination_disconnected":
            conn.execute("UPDATE job SET state='waiting_for_drive', pause_reason='destination', requested=NULL "
                         "WHERE id=?", (jid,))
            text = (f"{dname[0].upper()}{dname[1:]} isn't connected. Copying goes on when you plug it in; nothing "
                    "half-written counts as copied.")
            log_event(conn, "warn", "destination_unplugged", text, job_id=jid, dedup_key=f"destgone:{jid}")
            self.notify("copying", "Archive disk not connected", text)
            return True
        reasons = {
            "destination_full": ("Archive disk full", "{msg} Copying is paused: make room on it, then press Resume on "
                                 "the Plan page."),
            "destination_errors": ("Copying stopped", "{msg} Copying is paused. Check the disk (chkdsk in "
                                   "Windows) before resuming."),
            "destination_denied": ("Copying stopped", "{msg} Copying is paused. This isn't damage to the disk: "
                                   "something on it is set so Archivist can't write there. “Writing on an archive "
                                   "disk is refused” in the setup guide shows what to check; then press Resume on the "
                                   "Plan page."),
            "dry_run": ("Copying paused", "Copying is paused because dry run is on."),
        }
        if stop.reason in reasons:
            title, text = reasons[stop.reason]
            text = text.format(msg=stop.message)
            conn.execute("UPDATE job SET state='paused', pause_reason=?, error=?, requested=NULL WHERE id=?",
                         (stop.reason, text, jid))
            if stop.reason != "dry_run":
                log_event(conn, "error", "copy_" + stop.reason, text, job_id=jid, volume_id=job["volume_id"])
                self.notify("copying", title, text)
            return True
        if stop.reason == "io_errors":
            conn.execute("UPDATE job SET state='paused', pause_reason='io_errors', requested=NULL WHERE id=?", (jid,))
            text = (f"Paused copying from “{label}”: {stop.message} What was copied is kept. Resuming tries file by file; "
                    "files it can't read are taken from another drive where one has them.")
            log_event(conn, "error", "job_io_errors", text, job_id=jid, volume_id=job["volume_id"])
            self.notify("drive_errors", f"{label}: read errors", text)
            return True
        return False

    def _archive_stopped(self, conn, job: dict, stop: JobStopped, label: str) -> bool:
        """Stops of the jobs on the archive disks. False for the ones handled like any job's."""
        jid = job["id"]
        noun = JOB_NOUNS[job["kind"]]
        if stop.reason in ("archive_disconnected", "drive_disconnected", "destination_disconnected"):
            why = "destination" if stop.reason == "destination_disconnected" else "drive_disconnected"
            conn.execute("UPDATE job SET state='waiting_for_drive', pause_reason=?, requested=NULL WHERE id=?", (why, jid))
            text = f"The {noun} of “{label}” is waiting: {stop.message} It goes on when the disk is back."
            log_event(conn, "warn", "job_waiting", text, job_id=jid, volume_id=job["volume_id"], dedup_key=f"waiting:{jid}")
            return True
        if stop.reason in ("archive_full", "archive_errors", "archive_denied", "io_errors", "dry_run"):
            advice = {"archive_full": "Make room on it (removing replaced files on the Archive page may help), or use "
                                      "a larger disk, then press Resume.",
                      "archive_errors": "Check the disk (chkdsk in Windows) before resuming.",
                      "archive_denied": "This isn't damage to the disk: something on it is set so Archivist can't "
                                        "write there. “Writing on an archive disk is refused” in the setup guide "
                                        "shows what to check; then press Resume.",
                      "io_errors": "The disk may be failing: check it before resuming.",
                      "dry_run": "Nothing is written while dry run is on."}[stop.reason]
            text = f"Paused the {noun} of “{label}”: {stop.message} {advice}"
            conn.execute("UPDATE job SET state='paused', pause_reason=?, error=?, requested=NULL WHERE id=?",
                         (stop.reason, text, jid))
            if stop.reason != "dry_run":
                log_event(conn, "error", f"{job['kind']}_{stop.reason}", text, job_id=jid, volume_id=job["volume_id"])
                self.notify("archive", f"{label}: {noun} paused", text)
            return True
        return False

    def schedule_archive(self) -> None:
        """The monthly check of each archive disk that's connected, keeping the second copy up
        to date when it's plugged in, and writing a disk's own files (README, manifest, report)
        again when they're out of date. Looked at once a minute."""
        now = time.monotonic()
        if now - self._archive_looked < ARCHIVE_CHECK_EVERY_S:
            return
        self._archive_looked = now
        conn = self.conn
        busy = conn.execute(f"SELECT 1 FROM job WHERE kind IN ({','.join('?' * len(DISK_JOBS))}) AND state IN "
                            "('queued','running','waiting_for_drive') LIMIT 1", DISK_JOBS).fetchone()
        if busy:
            return                  # copying or another archive job first
        held = {r[0]: r[1] for r in conn.execute(
            "SELECT volume_id, state FROM job WHERE kind IN ('verify','mirror','finish') AND state IN ('paused','failed') "
            "AND volume_id IS NOT NULL")}
        dests = [d for d in archive_disks.of_role(conn, "destination") if archive_disks.connected(d)]
        writing = not settings.get(conn, "dry_run")
        if writing:
            # A disk's own files first: writing them queues its second copy's update too.
            if dests and copy_control.copying_plan(conn) and not copy_control.active_jobs(conn):
                mark = None
                for d in dests:
                    if d["volume_id"] in held:
                        continue
                    if not conn.execute("SELECT 1 FROM archive_file WHERE volume_id=? AND kind='copy' AND state='ok' "
                                        "LIMIT 1", (d["volume_id"],)).fetchone():
                        continue
                    mark = mark or copy_finish.set_mark(conn)
                    had = conn.execute("SELECT value FROM meta WHERE key=?", (f"disk_files:{d['volume_id']}",)).fetchone()
                    if (had[0] if had else None) != mark:
                        queue_job(conn, "finish", d["volume_id"], params={"refresh": True})
                        return
            archive_mirror.assign(conn)
            for mir in archive_disks.of_role(conn, "mirror"):
                if not archive_disks.connected(mir) or mir["volume_id"] in held:
                    continue
                for d in archive_mirror.dests_of(conn, mir["volume_id"]):
                    if not archive_disks.connected(d):
                        continue
                    if archive_mirror.synced(conn, d["volume_id"])[0] != archive_mirror.fingerprint(conn, d["volume_id"]):
                        queue_job(conn, "mirror", mir["volume_id"])
                        return
        days = int(settings.get(conn, "scrub_days"))
        if not days:
            return
        for d in archive_disks.all_disks(conn):
            if not archive_disks.connected(d) or d["volume_id"] in held:
                continue
            base = parse_iso(archive_status.due_base(conn, d["volume_id"]))
            if base and (datetime.now(timezone.utc) - base).total_seconds() > days * 86400:
                queue_job(conn, "verify", d["volume_id"], params={"scheduled": True})
                return

    # ── schedules ───────────────────────────────────────────────────────────────
    def schedule(self) -> None:
        row = self.conn.execute("SELECT value FROM meta WHERE key='last_backup_at'").fetchone()
        last = parse_iso(row[0]) if row else None
        now = datetime.now(timezone.utc)
        hour = int(settings.get(self.conn, "backup_hour"))
        local = datetime.now().astimezone()
        due = False
        if last is None:
            first = self.conn.execute("SELECT min(created_at) FROM volume").fetchone()[0]
            due = bool(first)  # back up as soon as there's something to back up
        elif (now - last).total_seconds() > 26 * 3600:
            due = True          # missed a night (PC was off): catch up
        elif local.hour == hour and last.astimezone().date() != local.date():
            due = True
        if due:
            queue_job(self.conn, "backup")
        self.schedule_archive()
        # Look for duplicates whenever the catalog has changed (after a scan, or after an update).
        if settings.get(self.conn, "auto_analyze") and analyzed_rev(self.conn) != catalog_rev(self.conn):
            busy = self.conn.execute("SELECT 1 FROM job WHERE kind='analyze' AND state IN "
                                     "('queued','running','paused','failed') LIMIT 1").fetchone()
            scanned = self.conn.execute("SELECT 1 FROM volume WHERE role='source' AND scan_state IN "
                                        "('scanned','hashing','inventoried') LIMIT 1").fetchone()
            # Wait for scans to finish, so it runs once at the end rather than after every batch. Scans paused or
            # waiting for an unplugged drive don't hold it back.
            scanning = self.conn.execute("SELECT 1 FROM job WHERE kind IN ('inventory','hash') AND state IN "
                                         "('queued','running') LIMIT 1").fetchone()
            if not busy and scanned and not scanning:
                queue_job(self.conn, "analyze")
        # Decide what to keep for an analysis that hasn't been decided yet (after an update).
        done = analyzed_rev(self.conn)
        resolved = self.conn.execute("SELECT value FROM meta WHERE key='resolved_rev'").fetchone()
        if done is not None and (resolved is None or resolved[0] != done):
            busy = self.conn.execute("SELECT 1 FROM job WHERE kind IN ('analyze','resolve') AND state IN "
                                     "('queued','running','paused','failed') LIMIT 1").fetchone()
            if not busy:
                queue_job(self.conn, "resolve")
        # Keep the copy plan up to date once you've made one: a stale plan is rebuilt (it needs approving again).
        if plan_stale(self.conn) and plan_build.ready(self.conn) is None:
            busy = self.conn.execute("SELECT 1 FROM job WHERE (kind IN ('analyze','resolve','plan') AND state IN "
                                     "('queued','running','paused','failed')) OR (kind IN ('copy','finish') "
                                     "AND state='running') LIMIT 1").fetchone()
            if not busy:
                queue_job(self.conn, "plan")
        # An approved plan follows the archive disks: register a bigger one, or change their size in Settings,
        # and what's still to copy is laid out on them again (a running copy does that itself, disk by disk).
        if not any(self._job_kind(j) in COPY_JOBS for j in list(self.threads)) and not self.conn.execute(
                "SELECT 1 FROM job WHERE kind IN ('copy','finish') AND state='running' LIMIT 1").fetchone():
            copy_control.recheck_tries(self.conn)
            copy_control.reclaim(self.conn)
            copy_control.refit(self.conn)

    def watch_stalls(self) -> None:
        limit = int(settings.get(self.conn, "stall_seconds"))
        for job in db.fetch_all(self.conn, "SELECT j.id, j.progress, j.volume_id, v.label FROM job j "
                                           "LEFT JOIN volume v ON v.id=j.volume_id WHERE j.state='running'"):
            prog = json.loads(job["progress"] or "{}")
            t = parse_iso(prog.get("updated_at"))
            if not t:
                continue
            idle = (datetime.now(timezone.utc) - t).total_seconds()
            if idle > limit and job["id"] not in self._stall_noted:
                self._stall_noted.add(job["id"])
                text = (f"Reading from “{job['label']}” has stalled for {int(idle)} s. The drive may be struggling "
                        "with a damaged spot; it will either recover or report an error.")
                log_event(self.conn, "warn", "read_stall", text, job_id=job["id"], volume_id=job["volume_id"],
                          dedup_key=f"stall:{job['id']}")
                self.notify("drive_errors", f"{job['label']}: reading stalled", text)
            elif idle < limit:
                self._stall_noted.discard(job["id"])
