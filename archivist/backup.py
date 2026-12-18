"""Catalog backups: nightly to the SSD, and to the destination drive when it's connected.

Uses SQLite's online backup API, so it's safe while scans are writing. Every copy is
checked with ``PRAGMA integrity_check`` before it's kept.
"""

from __future__ import annotations

import gzip
import sqlite3
from datetime import datetime
from pathlib import Path

from archivist import db, settings
from archivist.config import Config
from archivist.devices import mounts
from archivist.safety.io import ConfinedWriter, ensure_dir
from archivist.util import human_bytes, now_iso

DEST_SUBDIR = "_Archivist/catalog-backups"


def _rotate(writer: ConfinedWriter, sub: str, keep: int, keep_monthly: int = 0) -> None:
    files = sorted((p for p in writer.list(sub) if p.name.startswith("catalog-") and p.name.endswith(".db.gz")), reverse=True)
    keepers = set(files[:keep])
    if keep_monthly:
        months: dict[str, Path] = {}
        for p in sorted(files):              # oldest first: the first backup of each month
            months.setdefault(p.name[8:14], p)
        keepers |= set(sorted(months.values(), reverse=True)[:keep_monthly])
    for p in files:
        if p not in keepers:
            writer.remove(p)


def backup_catalog(cfg: Config, conn: sqlite3.Connection) -> str:
    ensure_dir(cfg.backup_dir, forbidden=[cfg.source_root])
    local = ConfinedWriter(cfg.backup_dir, forbidden=[cfg.source_root])
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"catalog-{stamp}.db.gz"
    raw = local.resolve(f".catalog-{stamp}.partial.db")
    # A separate, short-lived source connection: after the backup API runs, the source
    # connection's next write can fail with "database is locked" (it keeps a stale snapshot).
    src = db.connect(cfg.db_path, readonly=True)
    dst = sqlite3.connect(raw)
    try:
        src.backup(dst)
        ok = dst.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        dst.close()
        src.close()
    if not ok:
        local.remove(raw)
        raise RuntimeError("the backup copy failed its integrity check")
    def compress(fh) -> None:
        with open(raw, "rb") as src, gzip.GzipFile(fileobj=fh, mode="wb", mtime=0) as gz:
            while chunk := src.read(1 << 20):
                gz.write(chunk)

    try:
        final = local.write_with(name, compress)
    finally:
        local.remove(raw)
    keep = int(settings.get(conn, "backup_keep"))
    _rotate(local, "", keep)
    size = final.stat().st_size
    conn.execute("INSERT INTO catalog_backup (ts, path, location, size, integrity_ok) VALUES (?,?,?,?,1)",
                 (now_iso(), str(final), "local", size))
    where = ["the SSD"]
    dest = db.fetch_one(conn, "SELECT mount_path, mount_dev FROM attached_device WHERE match_state='destination' "
                              "AND mount_path IS NOT NULL")
    if mounts.live(dest):
        try:
            remote = ConfinedWriter(dest["mount_path"], forbidden=[cfg.source_root])
            remote.makedirs(DEST_SUBDIR)
            with open(final, "rb") as src:
                copied = remote.copy_from(src, f"{DEST_SUBDIR}/{name}")
            _rotate(remote, DEST_SUBDIR, keep, keep_monthly=12)
            conn.execute("INSERT INTO catalog_backup (ts, path, location, size, integrity_ok) VALUES (?,?,?,?,1)",
                         (now_iso(), str(copied), "destination", size))
            where.append("the destination drive")
        except OSError as e:
            where.append(f"not the destination ({e.strerror or e})")
    conn.execute("INSERT INTO meta (key, value) VALUES ('last_backup_at', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (now_iso(),))
    return f"Catalog backed up ({human_bytes(size)}) to " + " and ".join(where) + "."


def restore_hint(cfg: Config) -> str:
    return (f"To restore: stop the services, then gunzip a file from {cfg.backup_dir} over {cfg.db_path} "
            "and start them again.")
