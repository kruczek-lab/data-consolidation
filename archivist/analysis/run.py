"""The 'analyze' job: finds what's duplicated across the whole catalog.

It needs no drive: everything comes from the catalog and the cached thumbnails. The
worker queues it after every scan, and once after an update, whenever the catalog has
changed since the last run. Each step rebuilds its own results, so a run that's paused
or cut short simply starts again.
"""

from __future__ import annotations

import time

from archivist import db
from archivist.analysis import folders, music, photos, structure
from archivist.resolve import engine
from archivist.integrity.cache import PreviewCache
from archivist.jobs.context import JobContext
from archivist.music import layout, playlists

STEPS = ["Looking at folder structure", "Summarising folders", "Finding duplicate folders",
         "Fingerprinting pictures", "Comparing similar pictures", "Matching songs", "Reading playlists",
         "Deciding what to keep", "Filing music"]


def catalog_rev(conn) -> str:
    row = conn.execute("SELECT value FROM meta WHERE key='catalog_rev'").fetchone()
    return str(row[0]) if row else "0"


def analyzed_rev(conn) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key='analyzed_rev'").fetchone()
    return row[0] if row else None


def run_analyze(ctx: JobContext) -> str:
    conn = ctx.conn
    rev = catalog_rev(conn)
    cache = PreviewCache(ctx.cfg)
    volumes = [r[0] for r in conn.execute("SELECT id FROM volume WHERE role='source' ORDER BY id")]
    totals: dict[str, int] = {}
    t0 = time.monotonic()

    def step(i: int, done: int | None = None, total: int | None = None) -> None:
        ctx.check_stop()
        ctx.report(phase=STEPS[i], step=i + 1, steps=len(STEPS),
                   **({"items_done": done, "items_total": total} if total else {}))

    step(0)
    units = atomic = 0
    for vid in volumes:
        with db.tx(conn):
            atomic += structure.find_atomic_items(conn, vid)
            units += structure.find_units(conn, vid)
            structure.categorise(conn, vid)
        ctx.check_stop()
    totals.update(atomic_items=atomic, units=units)

    step(1)
    cat = folders.Catalog(conn)
    cat.summarise(progress=lambda n, of: step(1, n, of))
    with db.tx(conn):
        cat.save(conn, min_files=3)

    step(2)
    with db.tx(conn):
        totals["folder_groups"] = folders.find_groups(conn, cat, check=lambda: step(2))
        totals["library_groups"] = folders.atomic_groups(conn)
    del cat

    # The slow steps below read and compare without holding the catalog, and write their
    # results in short transactions of their own: a step that held it for minutes stopped
    # everything else from writing (new drives, logins, the worker's own bookkeeping).
    step(3)
    totals["hashed_pictures"] = photos.compute_hashes(conn, cache, check=lambda n, of: step(3, n, of))

    step(4)
    photos.find_relations(conn, cache, check=lambda n, of: step(4, n, of))
    with db.tx(conn):
        groups = photos.build_groups(conn)

    step(5)
    music.find_relations(conn, check=lambda n, of: step(5, n, of))
    with db.tx(conn):
        totals["songs"] = music.build_groups(conn)
        conn.execute("INSERT INTO meta (key, value) VALUES ('analyzed_rev', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (rev,))

    step(6)
    with db.tx(conn):
        lists = playlists.read_all(conn, check=lambda n, of: step(6, n, of))

    step(7)
    decided = engine.resolve_all(conn, check=lambda: step(7))

    step(8)
    filed = layout.ensure(conn, force=True)
    ctx.report(force=True, phase="Done", seconds=round(time.monotonic() - t0, 1))

    parts = []
    if totals["folder_groups"]:
        parts.append(f"{totals['folder_groups']:,} folder{'s' if totals['folder_groups'] != 1 else ''} in more than one place")
    if groups.get("near_photo"):
        parts.append(f"{groups['near_photo']:,} photo{'s' if groups['near_photo'] != 1 else ''} in several versions")
    if groups.get("burst"):
        parts.append(f"{groups['burst']:,} burst{'s' if groups['burst'] != 1 else ''}")
    if groups.get("edit"):
        parts.append(f"{groups['edit']:,} edited photo{'s' if groups['edit'] != 1 else ''}")
    if totals["songs"]:
        parts.append(f"{totals['songs']:,} song{'s' if totals['songs'] != 1 else ''} in several files")
    if totals["library_groups"]:
        parts.append(f"{totals['library_groups']:,} duplicated librar{'ies' if totals['library_groups'] != 1 else 'y'}")
    found = ("Found " + ", ".join(parts) + ".") if parts else "No duplicate folders, similar photos or songs found yet."
    return f"{found} {engine.summary_line(decided)}{layout.summary_line(filed, lists)}"


def run_resolve(ctx: JobContext) -> str:
    """Re-decide everything from the catalog (after a rule change or one of your choices)."""
    ctx.report(force=True, phase="Deciding what to keep", step=1, steps=1)
    totals = engine.resolve_all(ctx.conn, check=ctx.check_stop)
    layout.ensure(ctx.conn)
    return engine.summary_line(totals)
