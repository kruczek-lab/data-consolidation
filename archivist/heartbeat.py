"""The worker's sign of life: a small file next to the catalog, not a row in it.

It used to be a row in the catalog, written at the end of each pass of the worker's loop.
While a job held the catalog for a long step (the duplicate search on a big catalog), the
loop waited and that write failed, so the web page said the worker wasn't running while it
was busy, and restarting it only started the search over. Now a thread of its own writes
this file every few seconds, and the file also says when the loop last got round and what
stopped it, so the page can tell "stopped" from "busy" from "keeps failing".
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone

from archivist.config import Config
from archivist.safety.io import ConfinedWriter, ensure_dir
from archivist.util import now_iso, parse_iso

log = logging.getLogger(__name__)

NAME = "worker-alive.json"
EVERY_S = 5          # how often the thread writes it
FRESH_S = 30         # older than this: the worker isn't running
STUCK_S = 120        # the loop hasn't got round for this long: it's busy or failing


class Heartbeat:
    def __init__(self, cfg: Config):
        self.writer = ConfinedWriter(ensure_dir(cfg.data_dir, forbidden=[cfg.source_root]), forbidden=[cfg.source_root])
        self.loop_at: str | None = None
        self.error: str | None = None
        self._written = 0.0
        self._lock = threading.Lock()

    def write(self) -> None:
        data = {"at": now_iso(), "pid": os.getpid(), "loop_at": self.loop_at, "error": self.error}
        with self._lock:
            try:
                self.writer.write_atomic(NAME, json.dumps(data).encode(), sync=False)
                self._written = time.monotonic()
            except OSError as e:
                log.warning("couldn't write the heartbeat: %s", e)

    def loop_done(self) -> None:
        """A pass of the worker's loop finished."""
        self.loop_at, self.error = now_iso(), None
        if time.monotonic() - self._written >= 1:
            self.write()

    def loop_failed(self, e: BaseException) -> None:
        self.error = (str(e) or type(e).__name__)[:300]
        self.write()

    def start(self, stopping: threading.Event) -> threading.Thread:
        def run():
            while not stopping.wait(EVERY_S):
                self.write()
        self.write()
        t = threading.Thread(target=run, name="heartbeat", daemon=True)
        t.start()
        return t


def read(cfg: Config) -> dict:
    """What the page shows: alive (the process is there), stuck (its loop isn't getting round)."""
    try:
        data = json.loads((cfg.data_dir / NAME).read_text())
    except (OSError, ValueError):
        data = {}
    now = datetime.now(timezone.utc)
    at, loop_at = parse_iso(data.get("at")), parse_iso(data.get("loop_at"))
    alive = bool(at and (now - at).total_seconds() < FRESH_S)
    error = data.get("error") if alive else None
    if not alive:
        stuck = False
    elif loop_at:
        stuck = (now - loop_at).total_seconds() > STUCK_S
    else:
        stuck = bool(error)      # failing since it started
    return {"alive": alive, "heartbeat": data.get("at"), "loop_at": data.get("loop_at"), "stuck": stuck, "error": error}
