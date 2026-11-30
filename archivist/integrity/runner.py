"""Runs the checks alongside the hashing read, so each file is read from its drive once.

The hashing loop keeps a checkable file's bytes as it hashes them: pictures in memory,
videos and audio in a staging file in RAM (``/dev/shm``), or on the SSD when they're
large. The bytes checked are exactly the bytes hashed.

Pictures are decoded in a pool of worker processes (one fewer than the CPU cores, so
the web UI stays responsive); video and audio are checked by ffmpeg from a few threads.
Memory is bounded: once the files waiting to be checked add up to the budget, hashing
waits for the checks to catch up. A decoder that crashes on a file takes down only its
worker process; the files it had are retried one at a time, and the one that crashes
again is reported as suspect.
"""

from __future__ import annotations

import hashlib
import logging
import multiprocessing
import os
import shutil
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, ThreadPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from dataclasses import dataclass, field
from pathlib import Path

from archivist.config import Config
from archivist.integrity.cache import PreviewCache
from archivist.integrity.grades import SUSPECT, UNCHECKED, Result
from archivist.safety.io import ConfinedWriter, ensure_dir

log = logging.getLogger("archivist.integrity")

BUFFER_LIMIT = 512 << 20          # files up to this size are kept in RAM while hashing
BUDGET = 1536 << 20               # RAM for files waiting to be checked, per hashing job
SHM_MIN_FREE = 1 << 30
SSD_MARGIN = 4 << 30              # free space to leave on the SSD when staging a big video
SSD_SLOTS = 2                     # big videos staged on the SSD at once

IMAGE_FAMILIES = ("jpeg", "image", "raw")
AV_FAMILIES = ("video", "audio")


# ── worker processes ───────────────────────────────────────────────────────────
def _init_worker() -> None:
    from archivist.integrity.sandbox import drop_capabilities
    drop_capabilities()
    try:
        os.nice(5)
    except OSError:
        pass
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 300_000_000
    import archivist.integrity.images  # noqa: F401 - preload decoders


def _image_task(data, ext: str, family: str, want_previews: bool) -> Result:
    from PIL import Image
    from archivist.integrity.images import check_image
    try:
        return check_image(data, ext, family, want_previews)
    except Image.DecompressionBombError:
        return Result(family).add("TOO_BIG", "Too large to decode safely (over 300 megapixels); not checked.", UNCHECKED)


def _av_task(path: str, ext: str, family: str, opts: dict) -> Result:
    from archivist.integrity.av import check_audio, check_video
    if family == "video":
        return check_video(path, ext, full_decode=opts.get("video_full_decode", False),
                           want_previews=opts.get("previews", True))
    return check_audio(path, ext, want_clip=opts.get("audio_clips", True))


class _Pools:
    """Shared by every hashing job in this process, so two drives don't double the load."""

    def __init__(self):
        self._lock = threading.Lock()
        self._images: ProcessPoolExecutor | None = None
        self._av: ThreadPoolExecutor | None = None
        self.workers = 0

    def images(self, workers: int = 0) -> ProcessPoolExecutor:
        with self._lock:
            if self._images is None:
                n = workers or max(1, (os.cpu_count() or 2) - 1)
                self.workers = n
                self._images = ProcessPoolExecutor(max_workers=n, mp_context=multiprocessing.get_context("forkserver"),
                                                   initializer=_init_worker)
            return self._images

    def av(self) -> ThreadPoolExecutor:
        with self._lock:
            if self._av is None:
                self._av = ThreadPoolExecutor(max_workers=2, thread_name_prefix="av-check")
            return self._av

    def reset_images(self, broken: ProcessPoolExecutor) -> None:
        with self._lock:
            if self._images is broken:
                self._images = None
        broken.shutdown(wait=False, cancel_futures=True)

    def shutdown(self) -> None:
        with self._lock:
            imgs, av, self._images, self._av = self._images, self._av, None, None
        if imgs:
            imgs.shutdown(wait=True, cancel_futures=True)
        if av:
            av.shutdown(wait=True, cancel_futures=True)


POOLS = _Pools()

# Contents being checked by any job in this process: two drives hashed at once often hold
# copies of the same file, and it only needs checking once.
_CLAIMED: set[bytes] = set()
_CLAIM_LOCK = threading.Lock()


def busy(digest: bytes) -> bool:
    return digest in _CLAIMED


# ── staging ────────────────────────────────────────────────────────────────────
def staging_roots(cfg: Config) -> tuple[Path | None, Path]:
    """(RAM staging folder or None, SSD staging folder)."""
    ssd = cfg.data_dir / "staging"
    shm = Path("/dev/shm")
    if shm.is_dir() and os.access(shm, os.W_OK):
        try:
            st = os.statvfs(shm)
            if st.f_bavail * st.f_frsize >= SHM_MIN_FREE:
                tag = hashlib.blake2s(str(cfg.data_dir).encode(), digest_size=4).hexdigest()
                return shm / f"archivist-{os.getuid()}-{tag}", ssd
        except OSError:
            pass
    return None, ssd


def clear_staging(cfg: Config) -> None:
    """Remove leftovers from a run that was cut short (worker start-up only)."""
    for root in staging_roots(cfg):
        if root is not None and root.exists():
            ConfinedWriter(ensure_dir(root, forbidden=[cfg.source_root]), forbidden=[cfg.source_root]).clear()


@dataclass
class Item:
    digest: bytes
    family: str
    ext: str
    size: int
    data: bytearray | None = None
    path: Path | None = None
    writer: ConfinedWriter | None = None
    reserved: int = 0
    attempts: int = 0
    started: float = field(default_factory=time.monotonic)


class Stage:
    """A file being teed into staging while it's hashed."""

    def __init__(self, writer: ConfinedWriter, name: str):
        self.writer = writer
        self.name = name
        self.fh, self.tmp = writer.open_temp(name)

    def write(self, chunk: bytes) -> None:
        self.fh.write(chunk)

    def finish(self) -> Path:
        return self.writer.commit(self.fh, self.tmp, self.name, sync=False)

    def abort(self) -> None:
        try:
            self.fh.close()
        finally:
            self.writer.remove(self.tmp)


class CheckRunner:
    """One per hashing job. Not thread-safe: call it from the job's thread only."""

    def __init__(self, cfg: Config, job_id: int, opts: dict, budget: int = BUDGET):
        self.cfg = cfg
        self.opts = opts
        self.budget = budget
        self.used = 0
        self.cache = PreviewCache(cfg)
        shm, ssd = staging_roots(cfg)
        self._ram = self._writer(shm / f"job-{job_id}") if shm else None
        self._ssd_root = ssd
        self._ssd: ConfinedWriter | None = None
        self._job_id = job_id
        self.pending: dict[Future, Item] = {}
        self.in_flight: set[bytes] = set()
        self.submitted = 0
        self.finished = 0
        self._seq = 0

    def _writer(self, root: Path) -> ConfinedWriter:
        return ConfinedWriter(ensure_dir(root, forbidden=[self.cfg.source_root]), forbidden=[self.cfg.source_root])

    # ── what the hashing loop asks ──────────────────────────────────────────────
    @staticmethod
    def wants_bytes(family: str, size: int) -> bool:
        return family in IMAGE_FAMILIES and size <= BUFFER_LIMIT

    def stage_for(self, family: str, size: int, on_wait=None) -> Stage | None:
        """Somewhere to tee a video or audio file while hashing it, or None if there's no room."""
        if family not in AV_FAMILIES:
            return None
        self._seq += 1
        name = f"{self._seq}.bin"
        if size <= BUFFER_LIMIT and self._ram is not None:
            return Stage(self._ram, name)
        if self._ssd is None:
            self._ssd = self._writer(self._ssd_root / f"job-{self._job_id}")
        # Big files wait their turn, so staged copies don't pile up on the SSD.
        while sum(1 for i in self.pending.values() if i.writer is self._ssd) >= SSD_SLOTS:
            if on_wait:
                on_wait()
            self._wait(timeout=0.5)
        if shutil.disk_usage(self._ssd.root).free < size + SSD_MARGIN:
            return None
        return Stage(self._ssd, name)

    def reserve(self, size: int, on_wait=None) -> int:
        """Wait until there's room for ``size`` more bytes in flight. Returns the amount reserved."""
        amount = min(size, self.budget)
        while self.used and self.used + amount > self.budget:
            if on_wait:
                on_wait()
            self._wait(timeout=0.5)
        self.used += amount
        return amount

    def release(self, amount: int) -> None:
        self.used = max(0, self.used - amount)

    def claim(self, digest: bytes) -> bool:
        """Reserve a content for checking; False if this or another job already has it."""
        with _CLAIM_LOCK:
            if digest in _CLAIMED:
                return False
            _CLAIMED.add(digest)
        self.in_flight.add(digest)
        return True

    def submit(self, item: Item) -> None:
        """Check a claimed content."""
        self.in_flight.add(item.digest)
        self.submitted += 1
        self._submit(item)

    def _submit(self, item: Item) -> None:
        if item.family in IMAGE_FAMILIES:
            pool = POOLS.images(int(self.opts.get("check_workers") or 0))
            try:
                fut = pool.submit(_image_task, item.data, item.ext, item.family, self.opts.get("previews", True))
            except BrokenProcessPool:           # broken by an earlier crash: start a fresh pool
                POOLS.reset_images(pool)
                pool = POOLS.images(int(self.opts.get("check_workers") or 0))
                fut = pool.submit(_image_task, item.data, item.ext, item.family, self.opts.get("previews", True))
        else:
            fut = POOLS.av().submit(_av_task, str(item.path), item.ext, item.family, self.opts)
        self.pending[fut] = item

    # ── results ────────────────────────────────────────────────────────────────
    def _wait(self, timeout: float) -> None:
        if self.pending:
            wait(list(self.pending), timeout=timeout, return_when=FIRST_COMPLETED)
        else:
            time.sleep(min(timeout, 0.05))

    def collect(self, timeout: float = 0.0) -> list[tuple[bytes, Result, dict]]:
        """Finished checks as (digest, result, content flags). Previews are already cached."""
        if timeout and self.pending:
            self._wait(timeout)
        out = []
        for fut in [f for f in self.pending if f.done()]:
            item = self.pending.pop(fut)
            try:
                result = fut.result()
            except BrokenProcessPool:
                result = self._isolate(item, fut)
            except Exception as e:  # noqa: BLE001 - a checker bug must not stop the scan
                log.exception("checker failed on %s", item.digest.hex())
                result = Result(item.family).add("CHECKER_ERROR", f"The checker failed on this file ({e}); not checked.",
                                                 UNCHECKED)
            if result is None:
                continue
            out.append(self._done(item, result))
        return out

    def _done(self, item: Item, result: Result) -> tuple[bytes, Result, dict]:
        flags = {}
        try:
            flags = self.cache.store(item.digest.hex(), result)
        except OSError as e:
            log.warning("couldn't save previews: %s", e)
        self._cleanup(item)
        self.finished += 1
        result.thumb = result.preview = result.clip = None
        return item.digest, result, flags

    def _cleanup(self, item: Item) -> None:
        if item.digest in self.in_flight:
            self.in_flight.discard(item.digest)
            with _CLAIM_LOCK:
                _CLAIMED.discard(item.digest)
        self.release(item.reserved)
        item.reserved = 0
        item.data = None
        if item.path is not None and item.writer is not None:
            try:
                item.writer.remove(item.path)
            except OSError:
                pass
            item.path = None

    def _isolate(self, item: Item, fut: Future) -> Result | None:
        """A worker process died. Retry this file alone, so the culprit is certain."""
        pool = POOLS._images
        if pool is not None:
            POOLS.reset_images(pool)
        ctx = multiprocessing.get_context("forkserver")
        with ProcessPoolExecutor(max_workers=1, mp_context=ctx, initializer=_init_worker) as solo:
            try:
                return solo.submit(_image_task, item.data, item.ext, item.family, self.opts.get("previews", True)).result()
            except BrokenProcessPool:
                log.warning("decoder crashed on %s", item.digest.hex())
                return Result(item.family).add("DECODER_CRASH", "The picture decoder crashed on this file, which "
                                               "usually means it's damaged in an unusual way.", SUSPECT)
            except Exception as e:  # noqa: BLE001
                return Result(item.family).add("CHECKER_ERROR", f"The checker failed on this file ({e}); not checked.",
                                               UNCHECKED)

    def finish(self, on_wait=None, deadline: float | None = None) -> list[tuple[bytes, Result, dict]]:
        """Wait for the remaining checks (until ``deadline``, a monotonic time), then stop."""
        out = []
        while self.pending and (deadline is None or time.monotonic() < deadline):
            out += self.collect(timeout=0.5)
            if on_wait:
                on_wait()
        return out

    def abandon(self) -> None:
        """Drop the checks still running (on pause or cancel); their files stay unchecked."""
        for fut, item in list(self.pending.items()):
            fut.cancel()
            self._cleanup(item)
        self.pending.clear()
        for w in (self._ram, self._ssd):
            if w is not None:
                try:
                    w.clear(remove_root=True)
                except OSError:
                    pass

    def close(self) -> None:
        self.abandon()
