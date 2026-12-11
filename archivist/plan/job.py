"""The 'plan' job: works out the copy plan in the background (it reads the whole catalog)."""

from __future__ import annotations

import json

from archivist.jobs.context import JobContext
from archivist.plan import build
from archivist.util import human_bytes


def run_plan(ctx: JobContext) -> str:
    ctx.report(force=True, phase="Working out where every file goes", step=1, steps=1)
    pid = build.build_plan(ctx.conn, check=ctx.check_stop)
    s = json.loads(ctx.conn.execute("SELECT summary FROM plan WHERE id=?", (pid,)).fetchone()[0])
    text = f"Plan ready: {s['files']:,} files ({human_bytes(s['bytes'])}) in the archive"
    if s["files"] != s["new_files"]:
        text += f", {s['new_files']:,} of them new ({human_bytes(s['new_bytes'])})"
    return text + ". Look it over on the Plan page and approve it there."


def stale(conn) -> bool:
    """A plan has been made before, and the latest one no longer matches the catalog."""
    row = conn.execute("SELECT basis, state FROM plan ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return False
    return build.is_stale(json.loads(row[0]), build.basis(conn), approved=row[1] == "approved")
