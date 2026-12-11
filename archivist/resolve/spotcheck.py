"""Spot-checks: a random sample of automatic decisions, one rule at a time.

Each answer (correct, wrong, not sure) is counted against the rule that made the decision,
so you can see how far each rule can be trusted ("Smaller copies left out: 48 of 48
right"). Rules with the fewest checks for their size are asked about first. Once you trust
a rule you can stop its spot-checks.
"""

from __future__ import annotations

import random
import sqlite3

from archivist import db, settings
from archivist.resolve import rules as R
from archivist.util import now_iso

CHECKS: dict[str, dict] = {
    **{f"exact:{k}": {"label": f"Identical files: {R.RULES[k]['label'].lower()}",
                      "help": "Which of several identical copies is archived (its name, folder and date).",
                      "sql": "SELECT content_id FROM keeper WHERE main=1 AND rule=?", "args": (k,), "target": "exact"}
       for k in ("readable", "drive_health", "keep_together", "sensible_path", "oldest", "tiebreak")},
    "folder": {"label": "Duplicate folders", "help": "Which copy of a folder is kept; the others' extra files join it.",
               "sql": "SELECT id FROM dgroup WHERE kind='folder' AND status='auto'", "args": (), "target": "group"},
    "library": {"label": "Libraries", "help": "Which of several identical libraries is kept.",
                "sql": "SELECT id FROM dgroup WHERE kind='atomic' AND status='auto'", "args": (), "target": "group"},
    **{f"drop:{k}": {"label": f"{v['label']} left out", "help": v["help"],
                     "sql": "SELECT id FROM dgroup WHERE kind IN ('near_photo','near_video','music') AND status='auto' "
                            "AND decided_by=?", "args": (k,), "target": "group"}
       for k, v in R.DROP_KINDS.items()},
    "quarantine": {"label": "Damaged files sent to quarantine",
                   "help": "Damaged, and no copy is known to be good.",
                   "sql": "SELECT content_id FROM outcome WHERE action='quarantine'", "args": (), "target": "exact"},
}


def _target_key(conn, target: str, ident: int) -> str | None:
    if target == "group":
        row = conn.execute("SELECT kind, key FROM dgroup WHERE id=?", (ident,)).fetchone()
        return f"{row[0]}:{row[1]}" if row else None
    return str(ident)


def stats(conn: sqlite3.Connection) -> list[dict]:
    off = set(settings.get(conn, "spotcheck_off") or [])
    answers: dict[str, dict] = {}
    for rule, verdict, n in conn.execute("SELECT rule_key, verdict, count(*) FROM spot_check GROUP BY 1, 2"):
        answers.setdefault(rule, {})[verdict] = n
    out = []
    for key, c in CHECKS.items():
        total = conn.execute(f"SELECT count(*) FROM ({c['sql']})", c["args"]).fetchone()[0]
        a = answers.get(key, {})
        checked = sum(a.values())
        if not total and not checked:
            continue
        out.append({"key": key, "label": c["label"], "help": c["help"], "decisions": total, "checked": checked,
                    "correct": a.get("correct", 0), "wrong": a.get("wrong", 0), "unsure": a.get("unsure", 0),
                    "on": key not in off})
    return out


def next_check(conn: sqlite3.Connection, rule: str | None = None, *, rng: random.Random | None = None) -> dict | None:
    """The next decision to check: from ``rule``, or from the rule least checked for its size."""
    rng = rng or random.Random()
    st = [s for s in stats(conn) if s["decisions"] and (s["on"] or s["key"] == rule)]
    if rule:
        st = [s for s in st if s["key"] == rule]
    st.sort(key=lambda s: (s["checked"] / max(1, s["decisions"]), s["checked"]))
    for s in st:
        c = CHECKS[s["key"]]
        done = {r[0] for r in conn.execute("SELECT target_key FROM spot_check WHERE rule_key=?", (s["key"],))}
        ids = [r[0] for r in conn.execute(c["sql"], c["args"])]
        rng.shuffle(ids)
        for ident in ids:
            key = _target_key(conn, c["target"], ident)
            if key and key not in done:
                return {"rule": s["key"], "label": s["label"], "target": c["target"], "id": ident, "target_key": key,
                        "progress": s}
    return None


def answer(conn: sqlite3.Connection, rule: str, target: str, ident: int, verdict: str, title: str = "") -> None:
    if rule not in CHECKS or verdict not in ("correct", "wrong", "unsure"):
        raise ValueError("Unknown spot-check.")
    key = _target_key(conn, target, ident)
    if not key:
        raise ValueError("That decision no longer exists.")
    with db.tx(conn):
        conn.execute("INSERT INTO spot_check (target_kind, target_key, rule_key, title, verdict, answered_at) "
                     "VALUES (?,?,?,?,?,?)", (target, key, rule, title[:200], verdict, now_iso()))


def set_enabled(conn: sqlite3.Connection, rule: str, on: bool) -> None:
    if rule not in CHECKS:
        raise ValueError("Unknown spot-check.")
    off = set(settings.get(conn, "spotcheck_off") or [])
    (off.discard if on else off.add)(rule)
    settings.put(conn, "spotcheck_off", sorted(off))
