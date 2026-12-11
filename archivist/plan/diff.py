"""What changed between the approved plan and a newer one.

A file is matched by its content (or, for a file only partly hashed, by the file itself):
*added* is in the new plan and nowhere in the old one, *removed* the reverse, and *moved*
is in both but at a place the old plan didn't have.
"""

from __future__ import annotations

import sqlite3

def has(t: str, plan: str, extra: str = "") -> str:
    """SQL: the plan ``plan`` holds the file of row ``t`` (by its content, or the file
    itself when it's only partly hashed). Each branch is one index lookup."""
    return (f"(CASE WHEN {t}.content_id IS NOT NULL THEN EXISTS (SELECT 1 FROM plan_item x WHERE "
            f"x.content_id={t}.content_id AND x.plan_id={plan}{extra}) ELSE EXISTS (SELECT 1 FROM plan_item x WHERE "
            f"x.file_id={t}.file_id AND x.content_id IS NULL AND x.plan_id={plan}{extra}) END)")


def condition(kind: str, t: str = "p") -> tuple[str, str]:
    """(plan parameter, SQL condition on row ``t``) for one kind of change, given :new and :old:
    rows of that plan which are changes of that kind."""
    if kind == "added":       # in the new plan, and nothing of it in the old one
        return ":new", f"NOT {has(t, ':old')}"
    if kind == "moved":       # in both, at a place the old plan didn't have
        return ":new", f"{has(t, ':old')} AND NOT {has(t, ':old', f' AND x.dest_path={t}.dest_path')}"
    if kind == "removed":     # in the old plan, and nothing of it in the new one
        return ":old", f"NOT {has(t, ':new')}"
    raise LookupError("No such list.")


def changes_sql(kind: str) -> str:
    """SQL selecting the plan_item ids of one kind of change, given :new and :old."""
    plan, cond = condition(kind, "n")
    return f"SELECT n.id FROM plan_item n WHERE n.plan_id={plan} AND {cond}"


def was(conn: sqlite3.Connection, item_id: int, old: int) -> str | None:
    """Where the old plan had a moved file."""
    me = conn.execute("SELECT content_id, file_id FROM plan_item WHERE id=?", (item_id,)).fetchone()
    if not me:
        return None
    if me[0] is not None:
        row = conn.execute("SELECT dest_path FROM plan_item WHERE content_id=? AND plan_id=? ORDER BY dest_path "
                           "LIMIT 1", (me[0], old)).fetchone()
    else:
        row = conn.execute("SELECT dest_path FROM plan_item WHERE file_id=? AND content_id IS NULL AND plan_id=? "
                           "ORDER BY dest_path LIMIT 1", (me[1], old)).fetchone()
    return row[0] if row else None


def change_counts(conn: sqlite3.Connection, new: int, old: int) -> dict:
    out = {}
    for kind in ("added", "moved", "removed"):
        n, b = conn.execute(f"SELECT count(*), coalesce(sum(size), 0) FROM plan_item WHERE id IN "
                            f"({changes_sql(kind)})", {"new": new, "old": old}).fetchone()
        out[kind], out[kind + "_bytes"] = n, b
    return out
