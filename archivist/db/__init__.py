"""SQLite catalog: connections, transactions and migrations.

The catalog runs in WAL mode with ``synchronous=NORMAL``: a power cut can lose the
last second of work but never corrupts the database. Connections use autocommit
mode; group writes with :func:`tx` so they commit together.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import Iterator

_migrate_lock = threading.Lock()


def connect(path: str | Path, *, readonly: bool = False) -> sqlite3.Connection:
    path = str(path)
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30,
                               isolation_level=None, check_same_thread=False)
    else:
        conn = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    if not readonly:
        conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-131072")   # 128 MB per connection
    return conn


@contextmanager
def tx(conn: sqlite3.Connection, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
    """Run a block in one transaction. Nested use joins the outer transaction."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _migrations() -> list[tuple[int, str, str]]:
    out = []
    pkg = resources.files("archivist.db") / "migrations"
    for entry in pkg.iterdir():
        name = entry.name
        if name.endswith(".sql") and name[:4].isdigit():
            out.append((int(name[:4]), name, entry.read_text(encoding="utf-8")))
    return sorted(out)


def schema_version(conn: sqlite3.Connection) -> int:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
    row = conn.execute("SELECT max(version) FROM schema_version").fetchone()
    return row[0] or 0


MIGRATE_WAIT_MS = 300_000   # an upgrade waits up to 5 minutes for others to finish writing


def _statements(sql: str) -> Iterator[str]:
    """Split a migration into single statements (comments and triggers kept whole)."""
    buf = ""
    for piece in sql.split(";"):
        buf += piece + ";"
        if sqlite3.complete_statement(buf):
            if buf.strip(" \t\r\n;"):
                yield buf
            buf = ""
    rest = buf[:-1]
    if "".join(line.split("--", 1)[0] for line in rest.splitlines()).strip():
        raise ValueError("a statement is missing its closing semicolon")


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations. Each one runs in its own transaction.

    The version is read again after the write lock is taken, so when two processes upgrade
    at once (setup and a service starting), the second waits and then skips what the first
    applied instead of failing on it.
    """
    with _migrate_lock:
        current = schema_version(conn)
        pending = [m for m in _migrations() if m[0] > current]
        if not pending:
            return current
        wait = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        fks = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        conn.execute(f"PRAGMA busy_timeout={MIGRATE_WAIT_MS}")
        try:
            for version, name, sql in pending:
                rebuilds = rebuilds_tables(sql)
                try:
                    if rebuilds:
                        # SQLite's way to change a table: build a new one, copy the rows, drop the old
                        # one and rename. Dropping a table others point at needs foreign keys off, which
                        # can only be switched outside a transaction; they're checked before committing.
                        conn.execute("PRAGMA foreign_keys=OFF")
                    conn.execute("BEGIN IMMEDIATE")
                    current = schema_version(conn)
                    if version <= current:
                        conn.execute("ROLLBACK")
                        continue
                    for stmt in _statements(sql):
                        conn.execute(stmt)
                    if rebuilds:
                        bad = conn.execute("PRAGMA foreign_key_check").fetchall()
                        if bad:
                            raise RuntimeError(f"{len(bad)} rows would point at rows that aren't there")
                    conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))
                    conn.execute("COMMIT")
                except Exception as e:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise RuntimeError(f"migration {name} failed: {e}") from None
                finally:
                    if rebuilds:
                        conn.execute(f"PRAGMA foreign_keys={int(fks)}")
                current = version
        finally:
            conn.execute(f"PRAGMA busy_timeout={int(wait)}")
        return current


def rebuilds_tables(sql: str) -> bool:
    """The migration rebuilds a table others refer to (its first line says so)."""
    return sql.lstrip().startswith("-- archivist: rebuilds-tables")


def open_catalog(path: str | Path) -> sqlite3.Connection:
    from archivist.safety.io import ensure_dir
    ensure_dir(Path(path).parent)
    conn = connect(path)
    migrate(conn)
    return conn


def bump_catalog_rev(conn: sqlite3.Connection) -> None:
    """Plans built on an older revision are marked stale (Phase 6)."""
    conn.execute("UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'catalog_rev'")


def integrity_ok(conn: sqlite3.Connection) -> bool:
    row = conn.execute("PRAGMA quick_check").fetchone()
    return row is not None and row[0] == "ok"


def fetch_all(conn: sqlite3.Connection, sql: str, params=()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def fetch_one(conn: sqlite3.Connection, sql: str, params=()) -> dict | None:
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None
