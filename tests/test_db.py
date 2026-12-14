"""Catalog upgrades: from any earlier version, two at once, and failures that change nothing."""

import sqlite3
import threading
import time

import pytest

from archivist import db


def _apply_upto(path, last):
    """A catalog as an older Archivist left it: migrations up to `last`, the old way."""
    conn = db.connect(path)
    db.schema_version(conn)
    for version, _name, sql in db._migrations():
        if version > last:
            break
        if db.rebuilds_tables(sql):
            conn.execute("PRAGMA foreign_keys=OFF")
        conn.executescript(f"BEGIN IMMEDIATE;\n{sql}\nINSERT INTO schema_version (version) VALUES ({version});\nCOMMIT;")
        conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _schema(conn):
    return sorted(r[0] for r in conn.execute(
        "SELECT sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"))


def test_a_catalog_from_any_earlier_version_upgrades(tmp_path):
    latest = db._migrations()[-1][0]
    fresh = db.connect(tmp_path / "fresh.db")
    assert db.migrate(fresh) == latest
    for last in range(latest):
        conn = _apply_upto(tmp_path / f"v{last}.db", last)
        assert db.migrate(conn) == latest
        assert _schema(conn) == _schema(fresh), f"upgrading from version {last}"
        conn.close()


def test_suggestions_decided_before_the_update_get_their_reason(tmp_path):
    """0014: the Review filter "why it's asking" works for suggestions made before it existed."""
    conn = _apply_upto(tmp_path / "c.db", 13)
    asks = {
        1: ("near_photo", "savings", "Keep 1. 2 looks like a smaller copy of it, but both have the same picture and "
                                     "neither is clearly better, so I'm asking."),
        2: ("near_photo", "savings", "Keep 1. 2 looks like a re-saved copy of it, but the pictures don't match "
                                     "closely enough to be certain, so I'm asking."),
        3: ("music", "savings", "Keep 1. 2 looks like the same song, but nothing else says it's the same song "
                                "(a matching title), so I'm asking."),
        4: ("music", "savings", "Keep 1. 2 is a lossless file, so it sounds no better than 1. Lossless files are "
                                "only left out when you say so. Leaving it out saves 25.0 MB."),
        5: ("music", "savings", "Keep 1. 2 looks like the same song with identical sound of it, but the sound is "
                                "identical but their tags disagree, so I'm asking."),
        6: ("music", "savings", "Keep 1. 2 looks like the same song in lower quality of it, but you've asked to be "
                                "asked about these, so I'm asking."),
        7: ("near_video", "savings", "Keep 1. 2 looks like a smaller re-encoded copy of it, but nothing else says "
                                     "it's a copy (a matching name), so I'm asking."),
        8: ("near_photo", "conflict", "Choose which to keep, or keep both."),
    }
    for gid, (kind, reason, text) in asks.items():
        conn.execute("INSERT INTO dgroup (id, kind, key, n_members, status, review_reason, suggestion) "
                     "VALUES (?,?,?,2,'review',?,?)", (gid, kind, f"k{gid}", reason, text))
    conn.execute("INSERT INTO dgroup_member (group_id, ref_type, ref_id, suggested, decision, reason_code) "
                 "VALUES (7, 'content', 70, 'drop', 'keep', 'reencode')")
    db.migrate(conn)
    got = dict(conn.execute("SELECT id, doubt FROM dgroup").fetchall())
    assert got == {1: "neither_better", 2: "not_close", 3: "no_match", 4: "lossless", 5: "tags_differ",
                   6: "your_rule", 7: "always_ask", 8: None}


def test_the_update_decides_again(tmp_path):
    """0015: decisions made by older rules are made again (the worker sees analysis not yet decided)."""
    conn = _apply_upto(tmp_path / "c.db", 14)
    conn.execute("INSERT INTO meta (key, value) VALUES ('analyzed_rev', '7'), ('resolved_rev', '7')")
    db.migrate(conn)
    assert conn.execute("SELECT value FROM meta WHERE key='resolved_rev'").fetchone()[0] != "7"


def test_two_upgrades_at_once_do_not_trip_over_each_other(tmp_path):
    """Setup upgrading while a service starts: the second waits, then skips what's done."""
    path = tmp_path / "c.db"
    other = _apply_upto(path, 5)
    mine = db.connect(path)
    assert db.schema_version(mine) == 5

    # The other process has started applying 0006 and holds the write lock.
    other.execute("BEGIN IMMEDIATE")
    six = next(sql for v, _n, sql in db._migrations() if v == 6)
    for stmt in db._statements(six):
        other.execute(stmt)
    other.execute("INSERT INTO schema_version (version) VALUES (6)")

    result = {}
    t = threading.Thread(target=lambda: result.update(v=db.migrate(mine)))
    t.start()
    time.sleep(0.5)                 # mine has read version 5 and is waiting for the lock
    assert t.is_alive()
    other.execute("COMMIT")
    t.join(30)
    assert result["v"] == db._migrations()[-1][0]
    assert [r[0] for r in mine.execute("SELECT version FROM schema_version WHERE version=6")] == [6]


def test_a_failed_upgrade_says_why_and_changes_nothing(tmp_path, monkeypatch):
    path = tmp_path / "c.db"
    other = _apply_upto(path, 5)
    mine = db.connect(path)
    monkeypatch.setattr(db, "MIGRATE_WAIT_MS", 300)
    other.execute("BEGIN IMMEDIATE")
    with pytest.raises(RuntimeError, match=r"migration 0006_music_layout\.sql failed: database is locked"):
        db.migrate(mine)
    other.execute("ROLLBACK")
    assert db.schema_version(mine) == 5
    assert mine.execute("PRAGMA busy_timeout").fetchone()[0] == 30000

    # A statement that fails halfway through a migration leaves none of it behind.
    broken = "CREATE TABLE half_done (x);\nINSERT INTO no_such_table VALUES (1);"
    monkeypatch.setattr(db, "_migrations", lambda: [(99, "0099_broken.sql", broken)])
    with pytest.raises(RuntimeError, match="0099_broken.sql failed: no such table: no_such_table"):
        db.migrate(mine)
    assert mine.execute("SELECT count(*) FROM sqlite_master WHERE name='half_done'").fetchone()[0] == 0
    assert db.schema_version(mine) == 5


def test_migrations_split_into_statements_correctly():
    sql = """-- a comment; with a semicolon
CREATE TABLE t (a TEXT DEFAULT 'x;y', -- note; here
  b INTEGER);
CREATE TRIGGER tr AFTER INSERT ON t BEGIN
  UPDATE t SET b = 1;
  UPDATE t SET b = 2;
END;
INSERT INTO t (a) VALUES ('semi;colon');
-- the end"""
    stmts = list(db._statements(sql))
    assert len(stmts) == 3
    assert "".join(stmts) + "\n-- the end" == sql
    conn = sqlite3.connect(":memory:", isolation_level=None)
    for s in stmts:
        conn.execute(s)
    assert conn.execute("SELECT a, b FROM t").fetchall() == [("semi;colon", 2)]
    with pytest.raises(ValueError):
        list(db._statements("CREATE TABLE u (a TEXT DEFAULT 'unclosed;"))


def test_rebuilding_the_drive_table_keeps_every_drive_and_what_points_at_it(tmp_path):
    """0010 rebuilds the volume table to allow a mirror disk: same rows, same ids, the files
    still on their drives, and foreign keys back on afterwards."""
    conn = _apply_upto(tmp_path / "c.db", 9)
    conn.execute("INSERT INTO volume (id, label, role, created_at) VALUES (3, 'Old laptop', 'source', 'x'), "
                 "(7, 'Archive', 'destination', 'y')")
    conn.execute("INSERT INTO dir (id, volume_id, parent_id, name_raw, name, path, path_raw, depth) "
                 "VALUES (1, 3, NULL, x'', '', '', x'', 0)")
    before = [tuple(r) for r in conn.execute("SELECT * FROM volume ORDER BY id")]
    assert db.migrate(conn) == db._migrations()[-1][0]
    assert [tuple(r)[:len(before[0])] for r in conn.execute("SELECT * FROM volume ORDER BY id")] == before
    # 0011: the destination from before is archive disk 1.
    assert [tuple(r) for r in conn.execute("SELECT id, set_no FROM volume WHERE set_no IS NOT NULL")] == [(7, 1)]
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.execute("INSERT INTO volume (label, role, created_at) VALUES ('Second copy', 'mirror', 'z')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO volume (label, role, created_at) VALUES ('Nope', 'other', 'z')")
    with pytest.raises(sqlite3.IntegrityError):        # still enforced: no dir on a drive that isn't there
        conn.execute("INSERT INTO dir (volume_id, parent_id, name_raw, name, path, path_raw, depth) "
                     "VALUES (99, NULL, x'', '', '', x'', 0)")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM volume WHERE id=3")
