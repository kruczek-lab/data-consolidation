"""Per-drive totals, including how much data exists only on that drive."""

from __future__ import annotations

import sqlite3

from archivist.catalog import NOT_CONTENT, NOT_HASHED, Flags

_NC = int(NOT_CONTENT)
_NH = int(NOT_HASHED)
_SKIPPED = int(Flags.JUNK | Flags.SYSTEM | Flags.TRASH)


def unique_bytes(conn: sqlite3.Connection, volume_id: int) -> tuple[int, bool]:
    """(bytes that exist on no other drive, is_estimate).

    Fully hashed files are compared by content. Files not hashed yet count as unique
    unless another drive has a file of the same size (and the same partial hash, when
    both have one), so the number is an estimate until hashing finishes.
    """
    hashed = conn.execute(
        "SELECT coalesce(sum(c.size), 0) FROM content c WHERE c.id IN ("
        "  SELECT DISTINCT content_id FROM file WHERE volume_id=:v AND content_id IS NOT NULL AND (flags & :nc)=0) "
        "AND NOT EXISTS (SELECT 1 FROM file f2 WHERE f2.content_id=c.id AND f2.volume_id<>:v AND (f2.flags & :nc)=0)",
        {"v": volume_id, "nc": _NC}).fetchone()[0]
    unhashed, n_unhashed = conn.execute(
        "SELECT coalesce(sum(f.size), 0), count(*) FROM file f WHERE f.volume_id=:v AND f.content_id IS NULL "
        "AND (f.flags & :nh)=0 AND f.size > 0 AND NOT EXISTS ("
        "  SELECT 1 FROM file f2 WHERE f2.size=f.size AND f2.volume_id<>:v AND (f2.flags & :nc)=0 "
        "  AND (f.partial_hash IS NULL OR f2.partial_hash IS NULL OR f2.partial_hash=f.partial_hash))",
        {"v": volume_id, "nh": _NH, "nc": _NC}).fetchone()
    any_unhashed = conn.execute(
        "SELECT 1 FROM file WHERE volume_id=? AND content_id IS NULL AND (flags & ?)=0 LIMIT 1",
        (volume_id, _NH)).fetchone() is not None
    return hashed + unhashed, any_unhashed


def refresh_volumes(conn: sqlite3.Connection, volume_ids: list[int] | None = None) -> None:
    if volume_ids is None:
        volume_ids = [r[0] for r in conn.execute("SELECT id FROM volume WHERE role='source'")]
    for vid in volume_ids:
        count, total = conn.execute(
            "SELECT count(*), coalesce(sum(size), 0) FROM file WHERE volume_id=? AND (flags & ?)=0",
            (vid, _NC | int(Flags.HARDLINK_DUP))).fetchone()
        skipped = conn.execute("SELECT coalesce(sum(size), 0) FROM file WHERE volume_id=? AND (flags & ?)<>0",
                               (vid, _SKIPPED)).fetchone()[0]
        pending = conn.execute("SELECT coalesce(sum(size), 0) FROM file WHERE volume_id=? AND hash_state='pending_reconnect'",
                               (vid,)).fetchone()[0]
        uniq, estimate = unique_bytes(conn, vid)
        conn.execute("UPDATE volume SET file_count=?, total_bytes=?, skipped_bytes=?, unique_bytes=?, unique_estimate=?, "
                     "pending_bytes=? WHERE id=?", (count, total, skipped, uniq, int(estimate), pending, vid))


def volumes_sharing_content(conn: sqlite3.Connection, volume_id: int) -> list[int]:
    """Other volumes whose 'only here' number may change when this one's hashes change."""
    rows = conn.execute(
        "SELECT DISTINCT f2.volume_id FROM file f JOIN file f2 ON f2.content_id=f.content_id "
        "WHERE f.volume_id=? AND f.content_id IS NOT NULL AND f2.volume_id<>?", (volume_id, volume_id)).fetchall()
    return [r[0] for r in rows]
