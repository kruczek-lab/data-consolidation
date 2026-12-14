"""The resolver: from what was found to what is kept.

It works in this order, because later steps lean on earlier ones:

1. **Folders**, largest first. One copy is kept and the files only the other copies have
   are added to it, so nothing is lost; the choice only decides the folder's name and
   place.
2. **Libraries** and other items kept whole: identical copies are kept once.
3. **Versions of the same photo, video or song.** The best version is always kept.
   Another is left out only when it's *certainly* a worse copy of the best one (a
   high-confidence finding of a kind you allow); otherwise both are kept, and if leaving
   one out would save enough space, you're offered the suggestion. Bursts, edits,
   remasters and live versions are always kept (see ``resolve/music.py`` for songs).
4. **Identical files**: which copy gives the archived file its path, name and date.
   The bytes are the same, so this never needs you.
5. **Damaged files with no good copy** go to quarantine; suspect ones are archived and
   flagged.

Your own choices win over the rules at every step. Everything is computed in memory and
written in one transaction, so a re-run never leaves half-made decisions; the same code
computes a preview of a rule change without writing anything.
"""

from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field

from archivist import db
from archivist.catalog import NOT_CONTENT
from archivist.resolve import rules as R
from archivist.util import human_bytes, now_iso

NC = int(NOT_CONTENT)
SAME_PICTURE = ("resave", "downscaled", "damaged_copy")
VERSION_KINDS = ("near_photo", "near_video", "music")
KEPT = ("keep", "keep_flagged", "quarantine")
HEALTH_RANK = {"healthy": 3, "unchecked": 2, "suspect": 1, "corrupt": 0}
KIND_WORDS = {"downscaled": "a smaller copy", "resave": "a re-saved copy", "damaged_copy": "a damaged copy",
              "reencode": "a smaller re-encoded copy", "same_audio": "the same song with identical sound",
              "transcode": "the same song in lower quality", "damaged_audio": "a damaged copy of a song",
              "remaster": "another mastering of the song"}
CORROBORATING = ("the same name", "the same folder name", "the same camera time", "the lesser copy")
# Why a suggestion asks you rather than leaving the copy out by itself.
DOUBTS = ("no_match", "not_close", "neither_better", "tags_differ", "lossless", "your_rule", "always_ask")


# ── results ────────────────────────────────────────────────────────────────────
@dataclass
class Member:
    ref: tuple[str, int]
    decision: str = "keep"
    suggested: str = "keep"
    reason_code: str = ""
    reason: str = ""
    rank: int = 0
    merge_into: int | None = None


@dataclass
class Decision:
    gid: int
    kind: str
    key: str
    status: str = "auto"
    review_reason: str | None = None
    confidence: str = "high"
    decided_by: str = ""
    text: str = ""
    suggestion: str | None = None
    trace: list = field(default_factory=list)
    saves: int = 0
    could_save: int = 0
    priority: float = 0.0
    members: dict = field(default_factory=dict)        # ref -> Member
    doubt: str | None = None                           # why a suggestion asks (DOUBTS)

    def kept(self) -> list[Member]:
        return [m for m in self.members.values() if m.decision in KEPT]


# ── the chain ──────────────────────────────────────────────────────────────────
class Cand:
    """One candidate copy: a file, a folder or a library."""
    __slots__ = ("id", "vol", "path", "name", "mtime", "unit_n", "state", "root", "missing", "score", "errors", "lost")

    def __init__(self, id, vol, path, name="", mtime=None, unit_n=0, state=1, root=None, missing=0,
                 score=(0, ()), errors=False):
        self.id, self.vol, self.path, self.name, self.mtime = id, vol, path, name, mtime
        self.unit_n, self.state, self.root, self.missing, self.score, self.errors = unit_n, state, root, missing, score, errors
        self.lost = None

    @property
    def where(self) -> str:
        return f"{self.path}/{self.name}".strip("/") if self.name else self.path


def _same_time(a: int, b: int) -> bool:
    d = abs(a - b) / 1e9
    return d <= 2 or (d <= 14 * 3600 + 2 and abs(d - round(d / 1800) * 1800) <= 2)


def run_chain(cands: list[Cand], keys: list[str], tiers: dict) -> tuple[Cand, list[dict], str]:
    """Narrow the candidates rule by rule; the deterministic tie-break settles the rest.
    Each loser's ``lost`` names the rule that ruled it out."""
    fns = {
        "readable": lambda c: not c.errors,
        "drive_health": lambda c: tiers.get(c.vol, {}).get("tier", 3),
        "keep_together": lambda c: (c.state, c.unit_n),
        "most_complete": lambda c: -c.missing,
        "sensible_path": lambda c: c.score[0],
    }
    alive = list(cands)
    trace: list[dict] = []
    decided = "tiebreak"
    for key in keys:
        if len(alive) == 1:
            break
        if key == "oldest":
            times = [c.mtime for c in alive if c.mtime is not None]
            if not times:
                kept = alive
            else:
                first = min(times)
                kept = [c for c in alive if c.mtime is not None and _same_time(c.mtime, first)]
        else:
            vals = [fns[key](c) for c in alive]
            best = max(vals)
            kept = [c for c, v in zip(alive, vals) if v == best]
        if len(kept) < len(alive):
            ids = {id(c) for c in kept}
            for c in alive:
                if id(c) not in ids:
                    c.lost = key
            trace.append({"rule": key, "result": "decided" if len(kept) == 1 else "narrowed"})
            if len(kept) == 1:
                decided = key
        else:
            trace.append({"rule": key, "result": "tie"})
        alive = kept
    if len(alive) > 1:
        alive.sort(key=lambda c: (c.vol, c.path, c.name, c.id))
        for c in alive[1:]:
            c.lost = "tiebreak"
        trace.append({"rule": "tiebreak", "result": "decided"})
        decided = "tiebreak"
    return alive[0], trace, decided


def ranked(cands: list[Cand], winner: Cand, keys: list[str]) -> list[Cand]:
    """Winner first, then the others by how long they lasted in the chain."""
    order = {k: i for i, k in enumerate(keys + ["tiebreak"])}
    rest = [c for c in cands if c is not winner]
    rest.sort(key=lambda c: (-order.get(c.lost or "tiebreak", 99), c.vol, c.path, c.name, c.id))
    return [winner] + rest


def why_lost(c: Cand, w: Cand, tiers: dict, labels: dict) -> str:
    """Why ``c`` lost to the kept copy ``w``, as a clause about ``c``: "its folder looks
    like a backup". Empty when it was only the tie-break."""
    rule = c.lost
    if rule == "readable":
        return "it had read errors"
    if rule == "drive_health":
        t = tiers.get(c.vol, {})
        return f"its drive “{labels.get(c.vol, '?')}” is {R.TIER_WORDS.get(t.get('tier', 3))}" + \
            (f" ({t['why']})" if t.get("why") else "")
    if rule == "keep_together":
        if c.state < w.state:
            return ("its folder is merged into another copy" if c.state == 0
                    else "the kept copy's folder is being kept anyway")
        return "the kept copy sits with its RAW file or companions"
    if rule == "most_complete":
        return f"it lacks {c.missing:,} file{'s' if c.missing != 1 else ''} the kept copy has"
    if rule == "sensible_path":
        mine = [r for r in c.score[1] if not r.startswith("+") and r not in w.score[1]]
        if mine:
            return " and ".join(mine[:2])
        theirs = [r[1:] for r in w.score[1] if r.startswith("+") and r not in c.score[1]]
        if theirs:
            return "the kept copy is better placed: " + theirs[0]
        return "the kept copy is in a more sensible place"
    if rule == "oldest":
        return "the kept copy has the older date"
    return ""


def _trace_words(trace: list[dict]) -> list[dict]:
    return [{**t, "label": R.RULES.get(t["rule"], {}).get("label", t["rule"])} for t in trace]


# ── versions of the same photo ─────────────────────────────────────────────────
@dataclass
class Pic:
    id: int
    health: str = "unchecked"
    w: int = 0
    h: int = 0
    exif: bool = False
    size: int = 0
    place: tuple = (3, 0)           # its best copy's drive tier and path score: settles otherwise equal versions

    @property
    def pixels(self) -> int:
        return (self.w or 0) * (self.h or 0)

    @property
    def dims(self) -> str:
        return f"{self.w}×{self.h}" if self.w and self.h else human_bytes(self.size)


@dataclass
class Edge:
    a: int
    b: int
    kind: str
    better: int | None
    confidence: str
    signals: list = field(default_factory=list)


def _pic_key(p: Pic, keys: list[str]) -> tuple:
    vals = {"health": HEALTH_RANK.get(p.health, 2), "resolution": p.pixels, "camera_info": bool(p.exif),
            "file_size": p.size}
    return tuple(vals[k] for k in keys) + (p.place, -p.id)


def _health_decision(decision: str, health: str) -> str:
    if decision == "drop":
        return "drop"
    return {"corrupt": "quarantine", "suspect": "keep_flagged"}.get(health, "keep")


def decide_versions(kind: str, pics: list[Pic], edges: list[Edge], rules: dict, *, never_drop=frozenset(),
                    choice: dict | None = None, partial: bool = False, gid: int = 0, key: str = "") -> Decision:
    """Decide a group of versions of the same picture (or video).

    Safety rules that hold whatever the rule set says:
    * at least one version is kept;
    * the rules only leave a version out when a high-confidence finding of an allowed kind
      says it's a worse copy of the best one, and the best one is in at least as good a
      condition; a version that's also a burst shot or an edit is never left out by the rules;
    * whoever decided, a version is only left out while a version in at least as good a
      condition is kept.
    """
    keys = R.enabled(rules, "photo")
    by_id = {p.id: p for p in pics}
    order = sorted(pics, key=lambda p: _pic_key(p, keys), reverse=True)
    best = order[0]
    rank = {p.id: i for i, p in enumerate(order)}
    dec = Decision(gid=gid, kind=kind, key=key)
    # Which rule put the best one first (against the runner-up).
    if len(order) > 1:
        runner = order[1]
        decided = "tiebreak"
        trace = []
        for k in keys:
            a, b = _pic_key(best, [k])[0], _pic_key(runner, [k])[0]
            if a == b:
                trace.append({"rule": k, "result": "tie"})
                continue
            trace.append({"rule": k, "result": "decided"})
            decided = k
            break
        else:
            decided = "sensible_path" if best.place != runner.place else "tiebreak"
            trace.append({"rule": decided, "result": "decided"})
        dec.trace = _trace_words(trace)
    else:
        decided = "tiebreak"

    def edge(x: int, y: int) -> Edge | None:
        for e in edges:
            if {e.a, e.b} == {x, y} and e.kind in SAME_PICTURE + ("reencode",):
                return e
        return None

    largest = max(pics, key=lambda p: (p.pixels, p.size))
    # A conflict: the rules prefer one version, but another is better in a way that matters
    # (the largest is damaged, or a finding says the other one is the better copy).
    conflict = (largest.id != best.id and largest.pixels > best.pixels * 1.05
                and HEALTH_RANK.get(largest.health, 2) < HEALTH_RANK.get(best.health, 2))
    for p in order[1:]:
        e = edge(p.id, best.id)
        if e and e.better == p.id:
            conflict = True
            if largest.id == best.id or largest.pixels <= best.pixels:
                largest = p
    allowed = {k for k, on in rules["auto_drop"].items() if on}
    weakest = "high"
    for p in order:
        m = Member(ref=("content", p.id), rank=rank[p.id])
        dec.members[m.ref] = m
        if p is best:
            m.reason_code = "best"
            m.reason = "The best version" + (f": {_best_words(best, order)}" if len(order) > 1 else "")
            continue
        e = edge(p.id, best.id)
        if e and e.better in (best.id, None) and p.id not in never_drop:
            m.suggested = "drop"
            m.reason_code = e.kind
            sure = (e.confidence == "high" and e.better == best.id and e.kind in allowed and not conflict
                    and HEALTH_RANK.get(best.health, 2) >= HEALTH_RANK.get(p.health, 2))
            if sure:
                m.decision = "drop"
                m.reason = f"Left out: {KIND_WORDS.get(e.kind, 'a worse copy')} of {rank[best.id] + 1}"
            else:
                m.reason = f"Kept for now: probably {KIND_WORDS.get(e.kind, 'a worse copy')} of {rank[best.id] + 1}"
                weakest = _weaker(weakest, e.confidence if not conflict else "medium")
        elif e and e.better == p.id:
            m.reason_code = "better_in_part"
            m.reason = f"Kept: in some ways better than {rank[best.id] + 1}"
        elif p.id in never_drop:
            m.reason_code = "never_drop"
            m.reason = "Kept: it's also a burst shot or an edit, and those are never left out"
        else:
            m.reason_code = "different"
            m.reason = "Kept: not certainly the same picture as the best one"

    # Your choice replaces the rules' decisions for the versions it names.
    if choice:
        for ref, d in choice.items():
            m = dec.members.get(_ref(ref))
            if m and d in ("keep", "drop"):
                m.decision = d
                m.reason = ("You chose to keep it" if d == "keep" else "You chose to leave it out")
                m.reason_code = "user"
    _safety_net(dec, by_id)
    for m in dec.members.values():
        m.decision = _health_decision(m.decision, by_id[m.ref[1]].health)

    sizes = {p.id: p.size for p in pics}
    dec.saves = sum(sizes[m.ref[1]] for m in dec.members.values() if m.decision == "drop")
    dec.could_save = sum(sizes[m.ref[1]] for m in dec.members.values()
                         if m.suggested == "drop" and m.decision != "drop")
    drops = [m for m in dec.members.values() if m.decision == "drop"]
    pending = [m for m in dec.members.values() if m.suggested == "drop" and m.decision != "drop"]
    if choice and not partial:
        dec.status, dec.decided_by, dec.confidence = "user", "user", "high"
    else:
        dec.confidence = "medium" if conflict else (weakest if pending else "high")
        dec.decided_by = (drops[0].reason_code if drops else ("keep_all" if pending or conflict else decided))
        if partial:
            dec.status, dec.review_reason = "review", "changed"
        elif conflict:
            dec.status, dec.review_reason = "review", "conflict"
            if not dec.could_save:
                dec.could_save = sum(sizes[m.ref[1]] for m in dec.members.values()
                                     if m.rank > 0 and m.decision != "drop" and m.reason_code != "different")
        elif pending and dec.could_save >= rules["review_min_bytes"]:
            dec.status, dec.review_reason = "review", "savings"
    weight = {"medium": 1.0, "low": 0.6}.get(dec.confidence, 0.8)
    dec.priority = (1e15 if dec.review_reason == "changed" else
                    max(dec.could_save, rules["review_min_bytes"]) * 1.5 if dec.review_reason == "conflict" else
                    dec.could_save * weight)
    dec.text, dec.suggestion = _version_words(kind, order, rank, dec, edges, conflict, best, largest, allowed)
    return dec


def _weaker(a: str, b: str) -> str:
    order = {"high": 2, "medium": 1, "low": 0}
    return a if order.get(a, 0) <= order.get(b, 0) else b


def _best_words(best: Pic, order: list[Pic]) -> str:
    words = []
    if HEALTH_RANK.get(best.health, 2) >= max(HEALTH_RANK.get(p.health, 2) for p in order) and \
            any(HEALTH_RANK.get(p.health, 2) < HEALTH_RANK.get(best.health, 2) for p in order):
        words.append("undamaged")
    if best.pixels and best.pixels >= max(p.pixels for p in order) and any(p.pixels < best.pixels for p in order):
        words.append("the largest")
    if best.exif and any(not p.exif for p in order):
        words.append("with camera details")
    return ", ".join(words) or "as good as any"


def _ref(s: str) -> tuple[str, int]:
    t, _, i = s.partition(":")
    return (t, int(i))


def _safety_net(dec: Decision, by_id: dict | None = None) -> None:
    """Keep at least one member; never leave out a version while only worse-conditioned
    ones are kept."""
    members = list(dec.members.values())
    if not any(m.decision != "drop" for m in members):
        first = min(members, key=lambda m: m.rank)
        first.decision = "keep"
        first.reason = "Kept: at least one copy is always kept"
        first.reason_code = "safety"
    if by_id:
        best_kept = max((HEALTH_RANK.get(by_id[m.ref[1]].health, 2) for m in members if m.decision != "drop"),
                        default=-1)
        for m in members:
            if m.decision == "drop" and HEALTH_RANK.get(by_id[m.ref[1]].health, 2) > best_kept:
                m.decision = "keep"
                m.reason = "Kept anyway: no version in as good a condition is kept"
                m.reason_code = "safety"


def _version_words(kind: str, order: list[Pic], rank: dict, dec: Decision, edges: list[Edge], conflict: bool,
                   best: Pic, largest: Pic, allowed: set | frozenset = frozenset()) -> tuple[str, str | None]:
    n = lambda p: str(rank[p.id] + 1)  # noqa: E731
    what = "video" if kind == "near_video" else "photo"
    if dec.status == "user":
        kept = [p for p in order if dec.members[("content", p.id)].decision in KEPT]
        if len(kept) == len(order):
            return f"You chose to keep all {len(order)} versions.", None
        return (f"You chose to keep {', '.join(n(p) for p in kept)} and leave out the rest "
                f"(saves {human_bytes(dec.saves)}).", None)
    parts = []
    dropped = [p for p in order if dec.members[("content", p.id)].decision == "drop"]
    pending = [p for p in order if dec.members[("content", p.id)].suggested == "drop"
               and dec.members[("content", p.id)].decision != "drop"]
    if dropped:
        bits = []
        for p in dropped:
            e = next((e for e in edges if {e.a, e.b} == {p.id, best.id}), None)
            sig = [s for s in (e.signals if e else []) if any(s.startswith(c) for c in CORROBORATING)]
            because = ""
            if sig:
                because = (", whose " + sig[0][len("the lesser copy's "):] if sig[0].startswith("the lesser copy's ")
                           else ", which has " + sig[0])
            bits.append(f"{n(p)}, {KIND_WORDS.get(e.kind if e else '', 'a worse copy')}"
                        + (f" ({p.dims})" if e and e.kind == "downscaled" else "") + because)
        parts.append(f"Keeping {n(best)} ({best.dims}). Leaving out " + "; ".join(bits) + ".")
    elif not pending and not conflict:
        parts.append(f"All {len(order)} versions are kept.")
    suggestion = None
    if conflict and HEALTH_RANK.get(largest.health, 2) < HEALTH_RANK.get(best.health, 2):
        parts.append(f"All kept: the largest version ({n(largest)}, {largest.dims}) is "
                     f"{'damaged' if largest.health == 'corrupt' else 'possibly damaged'}, and the undamaged one "
                     f"({n(best)}, {best.dims}) is smaller.")
        suggestion = f"Keep {n(best)}, the undamaged one, unless the damage in {n(largest)} doesn't matter to you."
    elif conflict:
        parts.append(f"All kept: {n(best)} comes first by your rules, but {n(largest)} is better in another way "
                     f"({largest.dims}{', with camera details' if largest.exif else ''}).")
        suggestion = "Choose which to keep, or keep both."
    elif pending:
        p = pending[0]
        e = next((e for e in edges if {e.a, e.b} == {p.id, best.id}), None)
        k = KIND_WORDS.get(e.kind if e else "", "a worse copy")
        if e and e.better is None:
            dec.doubt, doubt = "neither_better", "both have the same picture and neither is clearly better"
        elif e and e.kind not in R.DROP_KINDS:
            dec.doubt, doubt = "always_ask", "copies like this are never left out without asking"
        elif e and e.kind not in allowed:
            dec.doubt, doubt = "your_rule", "you've asked to be asked about these"
        elif e and any(any(s.startswith(c) for c in CORROBORATING) for s in e.signals):
            dec.doubt, doubt = "not_close", "the pictures don't match closely enough to be certain"
        else:
            dec.doubt, doubt = "no_match", "nothing else says it's a copy (a matching name, folder or camera time)"
        if not dropped:
            parts.append("Both kept for now." if len(order) == 2 else "All kept for now.")
        others = ", ".join(n(x) for x in pending)
        suggestion = (f"Keep {n(best)}. {others} {'looks' if len(pending) == 1 else 'look'} like {k} of it, but "
                      f"{doubt}, so I'm asking. Leaving {'it' if len(pending) == 1 else 'them'} out saves "
                      f"{human_bytes(dec.could_save)}.")
    return " ".join(parts) or f"All {len(order)} versions are kept.", suggestion


# ── the resolver ───────────────────────────────────────────────────────────────
class Resolver:
    """Computes every decision (``run``) and writes them (``write``). With ``only`` set to
    a group id, or a set of them, it re-decides just those groups from the stored decisions
    around them (used right after you make a choice, before the full re-run catches up)."""

    def __init__(self, conn: sqlite3.Connection, rule_set: tuple[int, dict] | None = None, *,
                 only: int | Iterable[int] | None = None):
        self.conn = conn
        self.version, self.rules = rule_set or R.current(conn)
        self.only: frozenset[int] | None = (None if only is None else frozenset([only]) if isinstance(only, int)
                                            else frozenset(int(g) for g in only))
        self.tiers = R.drive_tiers(conn)
        self.labels = {vid: t["label"] for vid, t in self.tiers.items()}
        self.groups: dict[int, Decision] = {}
        self.keepers: list[tuple] = []
        self.outcomes: dict[int, tuple] = {}
        self._parent: dict[int, int | None] = {}
        self._dir_path: dict[int, tuple[int, str]] = {}
        self._dir_decision: dict[int, tuple[str, int]] = {}    # dir id -> (keep|drop, group id)
        self._multi_kept: set[int] = set()                     # kept roots of groups you kept twice
        self._state_memo: dict[int, tuple] = {}
        self._load_choices()

    # ── your choices ───────────────────────────────────────────────────────────
    def _load_choices(self) -> None:
        self.group_choice: dict[tuple[str, str], dict] = {}
        self.member_choice: dict[tuple[str, tuple], tuple[str, str]] = {}
        self.content_choice: dict[int, list[int]] = {}
        for c in db.fetch_all(self.conn, "SELECT * FROM choice WHERE undone_at IS NULL ORDER BY id"):
            d = json.loads(c["decisions"])
            if c["scope"] == "content":
                self.content_choice[int(c["group_key"])] = [int(x) for x in d.get("keep", [])]
                continue
            self.group_choice[(c["group_kind"], c["group_key"])] = d
            for ref, v in d.items():
                self.member_choice[(c["group_kind"], _ref(ref))] = (v, c["group_key"])

    def choice_for(self, kind: str, key: str, refs: list[tuple]) -> tuple[dict | None, bool]:
        """Your choice for a group, and whether it was made for a different set of copies
        (a copy found later, say): then it applies to the copies it names and the group is
        offered to you again."""
        exact = self.group_choice.get((kind, key))
        if exact is not None:
            return exact, False
        found = {f"{r[0]}:{r[1]}": self.member_choice[(kind, r)][0] for r in refs if (kind, r) in self.member_choice}
        return (found, True) if found else (None, False)

    # ── folders: ancestors and their decisions ─────────────────────────────────
    def _load_dirs(self) -> None:
        for i, p, path, vol in self.conn.execute("SELECT id, parent_id, path, volume_id FROM dir"):
            self._parent[i] = p
            self._dir_path[i] = (vol, path)

    def parent(self, d: int) -> int | None:
        if d not in self._parent:
            row = self.conn.execute("SELECT parent_id, path, volume_id FROM dir WHERE id=?", (d,)).fetchone()
            self._parent[d] = row[0] if row else None
            if row:
                self._dir_path[d] = (row[2], row[1])
        return self._parent[d]

    def dir_state(self, d: int | None, *, self_included: bool = True) -> tuple[int, int | None]:
        """(2, root) inside a kept copy of a duplicate folder, (0, root) inside one merged
        into another copy, (1, None) otherwise. The nearest such folder counts."""
        start = d if self_included else self.parent(d)
        chain = []
        x = start
        res = (1, None)
        while x is not None:
            if x in self._state_memo:
                res = self._state_memo[x]
                break
            if x in self._dir_decision:
                res = (2 if self._dir_decision[x][0] == "keep" else 0, x)
                break
            chain.append(x)
            x = self.parent(x)
        for y in chain:
            self._state_memo[y] = res
        return res

    def _stored_dir_decisions(self) -> None:
        for ref_id, decision, gid in self.conn.execute(
                "SELECT m.ref_id, m.decision, m.group_id FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
                "WHERE g.kind='folder' AND m.decision IS NOT NULL"):
            self._dir_decision[ref_id] = ("keep" if decision in KEPT else "drop", gid)

    def _only_sql(self) -> tuple[str, tuple]:
        if self.only is None:
            return "", ()
        return "AND g.id IN (SELECT value FROM json_each(?))", (json.dumps(sorted(self.only)),)

    # ── 1. folders ─────────────────────────────────────────────────────────────
    def folders(self) -> None:
        where, args = self._only_sql()
        groups = db.fetch_all(self.conn, f"SELECT g.id, g.key, g.label, g.details, g.size_bytes, g.savings_bytes "
                                         f"FROM dgroup g WHERE g.kind='folder' {where} ORDER BY g.size_bytes DESC, g.id",
                              args)
        members = defaultdict(list)
        for r in db.fetch_all(self.conn, f"SELECT m.group_id, m.ref_id, m.details, d.volume_id, d.path, d.name "
                                         f"FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id JOIN dir d ON d.id=m.ref_id "
                                         f"WHERE g.kind='folder' {where}", args):
            members[r["group_id"]].append(r)
        keys = R.enabled(self.rules, "folder")
        for g in groups:
            rows = members[g["id"]]
            if not rows:
                continue
            cands = []
            for r in rows:
                det = json.loads(r["details"] or "{}")
                state, _ = self.dir_state(r["ref_id"], self_included=False)
                cands.append(Cand(r["ref_id"], r["volume_id"], r["path"], state=state,
                                  missing=det.get("missing", {}).get("files", 0), score=R.path_score(r["path"])))
            info = {r["ref_id"]: json.loads(r["details"] or "{}") for r in rows}
            dec = self._decide_copies("folder", g, cands, keys, info)
            self.groups[g["id"]] = dec
            kept = [m for m in dec.members.values() if m.decision == "keep"]
            for m in dec.members.values():
                self._dir_decision[m.ref[1]] = (m.decision, g["id"])
            if len(kept) > 1:
                self._multi_kept.update(m.ref[1] for m in kept)
            self._state_memo.clear()

    # ── 2. libraries ───────────────────────────────────────────────────────────
    def libraries(self) -> None:
        where, args = self._only_sql()
        groups = db.fetch_all(self.conn, f"SELECT g.id, g.key, g.label, g.size_bytes, g.savings_bytes FROM dgroup g "
                                         f"WHERE g.kind='atomic' {where} ORDER BY g.size_bytes DESC, g.id", args)
        rows = defaultdict(list)
        for r in db.fetch_all(self.conn, f"SELECT m.group_id, a.id, a.name, a.volume_id, d.path FROM dgroup_member m "
                                         f"JOIN dgroup g ON g.id=m.group_id JOIN atomic_item a ON a.id=m.ref_id "
                                         f"JOIN dir d ON d.id=a.root_dir_id WHERE g.kind='atomic' {where}", args):
            rows[r["group_id"]].append(r)
        keys = R.enabled(self.rules, "library")
        for g in groups:
            cands = [Cand(r["id"], r["volume_id"], r["path"], score=R.path_score(r["path"])) for r in rows[g["id"]]]
            if cands:
                self.groups[g["id"]] = self._decide_copies("atomic", g, cands, keys, {})

    def _decide_copies(self, kind: str, g: dict, cands: list[Cand], keys: list[str], info: dict) -> Decision:
        """Folders and libraries: one copy is kept; the others are merged into it (folders)
        or are identical to it (libraries). Nothing is lost either way."""
        ref_type = "dir" if kind == "folder" else "atomic"
        dec = Decision(gid=g["id"], kind=kind, key=g["key"])
        winner, trace, decided = run_chain(cands, keys, self.tiers)
        order = ranked(cands, winner, keys)
        refs = [(ref_type, c.id) for c in order]
        choice, partial = self.choice_for(kind, g["key"], refs)
        keep = {winner.id}
        if choice:
            mine = {_ref(k)[1]: v for k, v in choice.items()}
            chosen = {c.id for c in order if mine.get(c.id) == "keep"}
            if chosen:
                keep = chosen
            elif not partial and all(mine.get(c.id) == "drop" for c in order):
                keep = {winner.id}
        lead = next(c for c in order if c.id in keep)
        for i, c in enumerate(order):
            m = Member(ref=(ref_type, c.id), rank=i)
            if c.id in keep:
                m.decision = "keep"
                m.reason_code = "user" if choice and not partial else "kept"
                m.reason = ("You chose to keep this copy" if m.reason_code == "user" else
                            "Kept" + (": the only copy that has everything" if kind == "folder" and
                                      g.get("label") == "contained" and not c.missing else ""))
            else:
                m.decision = "drop"
                m.merge_into = lead.id if kind == "folder" else None
                extra = (info.get(c.id) or {}).get("only_here", {}).get("files", 0)
                if kind == "folder":
                    m.reason_code = "merged"
                    m.reason = (f"Not copied again; its {extra:,} file{'s' if extra != 1 else ''} the kept copy "
                                f"lacks {'are' if extra != 1 else 'is'} added to it" if extra else
                                "Not copied again: everything in it is in the kept copy")
                else:
                    m.reason_code = "identical"
                    m.reason = "Not copied again: it's identical to the kept copy"
                why = why_lost(c, winner, self.tiers, self.labels) if c.lost and not (choice and not partial) else ""
                if why:
                    m.reason += f" ({why})"
            dec.members[m.ref] = m
        dec.trace = _trace_words(trace)
        dec.saves = (g.get("savings_bytes") or 0) if len(keep) == 1 else 0
        if choice and not partial:
            dec.status, dec.decided_by = "user", "user"
        else:
            dec.decided_by = decided
            if partial:
                dec.status, dec.review_reason, dec.priority = "review", "changed", 1e15
        dec.text = self._copies_words(kind, g, order, keep, info, winner, decided)
        return dec

    def _copies_words(self, kind: str, g: dict, order: list[Cand], keep: set, info: dict, winner: Cand,
                      decided: str) -> str:
        def place(c: Cand) -> str:
            return f"“{c.path or '(the whole drive)'}” on “{self.labels.get(c.vol, '?')}”"
        kept = [c for c in order if c.id in keep]
        rest = [c for c in order if c.id not in keep]
        mine = (self.group_choice.get((kind, g["key"])) is not None)
        if mine and len(kept) == 1:
            lead = kept[0]
            where = "the copy at " + place(lead)
            return (f"As you chose: keeping {where}" +
                    ("; the files only the other copies have are added to it." if kind == "folder" else "."))
        if len(kept) > 1:
            return f"Keeping all {len(kept)} copies separately" + (" (your choice)." if len(kept) == len(order) else ".")
        lead = kept[0]
        if kind == "atomic":
            text = f"Keeping the copy at {place(lead)}. The other{' is' if len(rest) == 1 else 's are'} identical."
        else:
            extra = sum((info.get(c.id) or {}).get("only_here", {}).get("files", 0) for c in rest)
            text = f"Keeping the copy at {place(lead)}"
            if extra:
                text += (f" and adding the {extra:,} file{'s' if extra != 1 else ''} only the other "
                         f"cop{'y has' if len(rest) == 1 else 'ies have'}. Nothing is lost.")
            else:
                text += f"; the other cop{'y adds' if len(rest) == 1 else 'ies add'} nothing to it."
        why = why_lost(rest[0], winner, self.tiers, self.labels) if lead is winner and rest else ""
        if why:
            text += f" Chosen over the copy on “{self.labels.get(rest[0].vol, '?')}” because {why}."
        return text

    # ── 3. versions of the same photo or video; bursts and edits ──────────────
    def versions(self) -> None:
        kinds = ("near_photo", "near_video", "burst", "edit")
        where, args = self._only_sql()
        groups = db.fetch_all(self.conn, f"SELECT g.id, g.kind, g.key, g.details, g.explanation FROM dgroup g "
                                         f"WHERE g.kind IN ({','.join('?' * len(kinds))}) {where}", (*kinds, *args))
        if not groups:
            return
        members = defaultdict(list)
        for gid, cid in self.conn.execute(
                f"SELECT m.group_id, m.ref_id FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id "
                f"WHERE g.kind IN ({','.join('?' * len(kinds))}) {where}", (*kinds, *args)):
            members[gid].append(cid)
        ids = {c for v in members.values() for c in v}
        info = self._pics(ids)
        never = {r[0] for r in self.conn.execute(
            "SELECT m.ref_id FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id WHERE g.kind IN ('burst','edit')")}
        from archivist.music.layout import player_art_only
        caches = player_art_only(self.conn, ids)
        for g in groups:
            pics = [info.get(c) or Pic(c) for c in members[g["id"]]]
            if len(pics) < 2:
                continue
            if g["kind"] in ("burst", "edit"):
                dec = Decision(gid=g["id"], kind=g["kind"], key=g["key"], decided_by="never_drop",
                               text=g["explanation"] or "They're all kept.")
                for i, p in enumerate(pics):
                    dec.members[("content", p.id)] = Member(
                        ("content", p.id), decision=_health_decision("keep", p.health), rank=i, reason_code="never_drop",
                        reason="Burst shot: always kept" if g["kind"] == "burst" else "Always kept")
                self.groups[g["id"]] = dec
                continue
            edges = [Edge(r["a"], r["b"], r["kind"], r["better"], r["confidence"], r.get("signals") or [])
                     for r in json.loads(g["details"] or "{}").get("relations", [])]
            refs = [("content", p.id) for p in pics]
            choice, partial = self.choice_for(g["kind"], g["key"], refs)
            cached = [p for p in pics if p.id in caches]
            if cached:
                dec = self._with_player_art(g, [p for p in pics if p.id not in caches], cached, edges, never,
                                            choice, partial)
            else:
                dec = decide_versions(g["kind"], pics, edges, self.rules, never_drop=never, choice=choice,
                                      partial=partial, gid=g["id"], key=g["key"])
            self.groups[g["id"]] = dec
            self._drop_outcomes(dec, g["id"])

    def _with_player_art(self, g: dict, pics: list[Pic], cached: list[Pic], edges: list[Edge], never, choice,
                         partial) -> Decision:
        """A group with old media players' copies of album art in it. Those caches are left out of
        the archive (unless you keep old players' files), so another version is never left out
        for one of them: the versions are decided without them, and they're kept as they are."""
        ids = {p.id for p in pics}
        if len(pics) >= 2:
            mine = {r: v for r, v in (choice or {}).items() if _ref(r)[1] in ids} or None
            dec = decide_versions(g["kind"], pics, [e for e in edges if e.a in ids and e.b in ids], self.rules,
                                  never_drop=never, choice=mine, partial=partial, gid=g["id"], key=g["key"])
        else:
            dec = Decision(gid=g["id"], kind=g["kind"], key=g["key"], decided_by="player_art")
            for i, p in enumerate(pics):
                dec.members[("content", p.id)] = Member(("content", p.id), decision=_health_decision("keep", p.health),
                                                        rank=i, reason_code="best", reason="Kept")
            dec.text = ("Kept. The other versions are only old media players' copies of the album art, archived only "
                        "if you keep old players' files (Settings → Music)." if pics else
                        "These are only old media players' copies of album art, archived only if you keep old "
                        "players' files (Settings → Music).")
        for i, p in enumerate(cached, len(pics)):
            dec.members[("content", p.id)] = Member(
                ("content", p.id), decision=_health_decision("keep", p.health), rank=i, reason_code="player_art",
                reason="An old media player's copy of the album art: archived only if you keep old players' files")
        if not pics:
            dec.members[("content", cached[0].id)].reason_code = "best"
        elif len(pics) >= 2:
            dec.text += (" The old media players' copies of the album art are archived only if you keep old players' "
                         "files (Settings → Music).")
        return dec

    def _pics(self, ids: set[int]) -> dict[int, Pic]:
        out = {}
        id_list = list(ids)
        for i in range(0, len(id_list), 900):
            chunk = id_list[i:i + 900]
            for r in self.conn.execute(
                    f"SELECT c.id, c.size, c.health, im.width, im.height, im.orientation, im.has_exif, "
                    f"vm.width AS vw, vm.height AS vh FROM content c LEFT JOIN image_meta im ON im.content_id=c.id "
                    f"LEFT JOIN video_meta vm ON vm.content_id=c.id WHERE c.id IN ({','.join('?' * len(chunk))})", chunk):
                w, h = (r["width"], r["height"]) if r["width"] else (r["vw"], r["vh"])
                if r["width"] and (r["orientation"] or 1) in (5, 6, 7, 8):
                    w, h = h, w
                out[r["id"]] = Pic(r["id"], r["health"], w or 0, h or 0, bool(r["has_exif"]), r["size"] or 0)
        for cid, place in self._places(ids).items():
            if cid in out:
                out[cid].place = place
        return out

    def _places(self, ids) -> dict[int, tuple]:
        """Each content's best copy, as (drive tier, path score): settles otherwise equal versions."""
        out: dict[int, tuple] = {}
        id_list = list(ids)
        for i in range(0, len(id_list), 900):
            chunk = id_list[i:i + 900]
            for cid, vol, path, name in self.conn.execute(
                    f"SELECT f.content_id, f.volume_id, d.path, f.name FROM file f JOIN dir d ON d.id=f.dir_id "
                    f"WHERE f.content_id IN ({','.join('?' * len(chunk))}) AND (f.flags & ?)=0", (*chunk, NC)):
                place = (self.tiers.get(vol, {}).get("tier", 3), R.path_score(path)[0] + R.name_score(name)[0])
                if cid not in out or place > out[cid]:
                    out[cid] = place
        return out

    # ── 3b. versions of the same song ──────────────────────────────────────────
    def music(self) -> None:
        from archivist.analysis import music as AM
        from archivist.resolve.music import decide_music
        where, args = self._only_sql()
        groups = db.fetch_all(self.conn, f"SELECT g.id, g.key, g.details FROM dgroup g WHERE g.kind='music' {where}",
                              args)
        if not groups:
            return
        members = defaultdict(list)
        for gid, cid in self.conn.execute(f"SELECT m.group_id, m.ref_id FROM dgroup_member m JOIN dgroup g "
                                          f"ON g.id=m.group_id WHERE g.kind='music' {where}", args):
            members[gid].append(cid)
        ids = sorted({c for v in members.values() for c in v})
        tracks = AM.load_tracks(self.conn, ids, with_fp=False)
        for cid, place in self._places(ids).items():
            if cid in tracks:
                tracks[cid].place = place
        for g in groups:
            ts = [tracks.get(c) or AM.Track(c) for c in members[g["id"]]]
            if len(ts) < 2:
                continue
            edges = [Edge(r["a"], r["b"], r["kind"], r["better"], r["confidence"], r.get("signals") or [])
                     for r in json.loads(g["details"] or "{}").get("relations", [])]
            refs = [("content", t.id) for t in ts]
            choice, partial = self.choice_for("music", g["key"], refs)
            dec = decide_music(ts, edges, self.rules, choice=choice, partial=partial, gid=g["id"], key=g["key"])
            self.groups[g["id"]] = dec
            self._drop_outcomes(dec, g["id"])

    def _drop_outcomes(self, dec: Decision, gid: int) -> None:
        best = min(dec.members.values(), key=lambda m: m.rank).ref[1]
        for m in dec.members.values():
            if m.decision == "drop":
                kept_best = best if dec.members[("content", best)].decision in KEPT else \
                    next(x.ref[1] for x in dec.members.values() if x.decision in KEPT)
                self.outcomes[m.ref[1]] = ("drop", gid, kept_best, "user" if m.reason_code == "user" else m.reason_code,
                                           m.reason)

    # ── 4. identical files ─────────────────────────────────────────────────────
    def exact(self, content_ids: list[int] | None = None, *, explain: bool = False) -> dict | None:
        """Choose the archived copy of every content with two or more loose copies. With
        ``content_ids`` and ``explain``, returns the full reasoning for those contents."""
        conn = self.conn
        errors = {r[0] for r in conn.execute("SELECT DISTINCT file_id FROM io_error WHERE file_id IS NOT NULL "
                                             "AND op='read'")}
        units = dict(conn.execute("SELECT unit_id, count(*) FROM unit_member GROUP BY unit_id").fetchall())
        keys = R.enabled(self.rules, "exact")
        if content_ids is None:
            sql = ("SELECT f.content_id, f.id, f.volume_id, f.dir_id, f.name, f.mtime_ns, f.unit_id FROM file f "
                   "JOIN (SELECT content_id FROM file WHERE (flags & ?)=0 AND atomic_item_id IS NULL AND content_id "
                   "IS NOT NULL GROUP BY content_id HAVING count(*) > 1) m ON m.content_id=f.content_id "
                   "JOIN content c ON c.id=f.content_id "
                   "WHERE (f.flags & ?)=0 AND f.atomic_item_id IS NULL AND c.size > 0 ORDER BY f.content_id, f.id")
            args: tuple = (NC, NC)
        else:
            sql = (f"SELECT f.content_id, f.id, f.volume_id, f.dir_id, f.name, f.mtime_ns, f.unit_id FROM file f "
                   f"WHERE f.content_id IN ({','.join('?' * len(content_ids))}) AND (f.flags & ?)=0 "
                   f"AND f.atomic_item_id IS NULL ORDER BY f.content_id, f.id")
            args = (*content_ids, NC)
        path_memo: dict[int, tuple] = {}
        name_memo: dict[str, tuple] = {}
        explained = {}

        def score(dir_id: int, name: str) -> tuple:
            if dir_id not in path_memo:
                path_memo[dir_id] = R.path_score(self.dir_path(dir_id)[1])
            if name not in name_memo:
                name_memo[name] = R.name_score(name)
            p, n = path_memo[dir_id], name_memo[name]
            return (p[0] + n[0], p[1] + n[1])

        def flush(cid: int, rows: list) -> None:
            if len(rows) < 2:
                if explain and rows:
                    explained[cid] = {"single": True}
                return
            cands = []
            for _, fid, vol, did, name, mtime, unit in rows:
                state, root = self.dir_state(did)
                cands.append(Cand(fid, vol, self.dir_path(did)[1], name, mtime, units.get(unit, 0) if unit else 0,
                                  state, root, score=score(did, name), errors=fid in errors))
            mine = self.content_choice.get(cid)
            if mine and all(any(c.id == f for c in cands) for f in mine):
                for i, f in enumerate(mine):
                    self.keepers.append((cid, f, 1 if i == 0 else 0, "user", len(cands)))
                if explain:
                    explained[cid] = {"user": True, "keep": mine, "cands": cands}
                return
            winner, trace, decided = run_chain(cands, keys, self.tiers)
            self.keepers.append((cid, winner.id, 1, decided, len(cands)))
            # A folder you chose to keep twice keeps its own copy too.
            if self._multi_kept:
                roots = {winner.root}
                for c in cands:
                    if c.root in self._multi_kept and c.root not in roots:
                        roots.add(c.root)
                        self.keepers.append((cid, c.id, 0, "keep_together", len(cands)))
            if explain:
                explained[cid] = {"winner": winner, "cands": ranked(cands, winner, keys), "trace": trace,
                                  "decided": decided}

        cur_id, rows = None, []
        for row in conn.execute(sql, args):
            if row[0] != cur_id:
                if cur_id is not None:
                    flush(cur_id, rows)
                cur_id, rows = row[0], []
            rows.append(tuple(row))
        if cur_id is not None:
            flush(cur_id, rows)
        return explained if explain else None

    def dir_path(self, d: int) -> tuple[int, str]:
        if d not in self._dir_path:
            self.parent(d)
        return self._dir_path.get(d, (0, ""))

    # ── 5. damaged files with no good copy ─────────────────────────────────────
    def health(self) -> None:
        for cid, health, reasons in self.conn.execute(
                "SELECT c.id, c.health, c.health_reasons FROM content c WHERE c.health IN ('corrupt','suspect') "
                "AND EXISTS (SELECT 1 FROM file f WHERE f.content_id=c.id AND (f.flags & ?)=0 "
                "AND f.atomic_item_id IS NULL)", (NC,)):
            if cid not in self.outcomes:
                self.outcomes[cid] = _health_outcome(health, reasons)

    # ── run and write ──────────────────────────────────────────────────────────
    def run(self, check=None) -> "Resolver":
        if self.only is not None:
            where, args = self._only_sql()
            kinds = {r[0] for r in self.conn.execute(f"SELECT DISTINCT g.kind FROM dgroup g WHERE 1=1 {where}", args)}
            if not kinds:
                return self
            self._stored_dir_decisions()
            if "folder" in kinds:
                self._dir_decision = {k: v for k, v in self._dir_decision.items() if v[1] not in self.only}
                self.folders()
            if "atomic" in kinds:
                self.libraries()
            if kinds & {"near_photo", "near_video", "burst", "edit"}:
                self.versions()
            if "music" in kinds:
                self.music()
            return self
        self._load_dirs()
        self.folders()
        if check:
            check()
        self.libraries()
        self.versions()
        self.music()
        if check:
            check()
        self.exact()
        if check:
            check()
        self.health()
        return self

    def write(self) -> dict:
        conn = self.conn
        with db.tx(conn):
            conn.executemany(
                "UPDATE dgroup SET status=?, review_reason=?, decision_confidence=?, decided_by=?, decision=?, "
                "suggestion=?, rule_trace=?, saves_bytes=?, could_save=?, priority=?, rules_version=?, doubt=? "
                "WHERE id=?",
                [(d.status, d.review_reason, d.confidence, d.decided_by, d.text, d.suggestion, json.dumps(d.trace),
                  d.saves, d.could_save, d.priority, self.version, d.doubt, d.gid) for d in self.groups.values()])
            conn.executemany(
                "UPDATE dgroup_member SET decision=?, suggested=?, reason_code=?, reason=?, rank=?, merge_into=? "
                "WHERE group_id=? AND ref_type=? AND ref_id=?",
                [(m.decision, m.suggested, m.reason_code, m.reason, m.rank, m.merge_into, d.gid, m.ref[0], m.ref[1])
                 for d in self.groups.values() for m in d.members.values()])
            if self.only is not None:
                cids = sorted({m.ref[1] for d in self.groups.values() if d.kind in VERSION_KINDS
                               for m in d.members.values()})
                if cids:
                    conn.execute("DELETE FROM outcome WHERE content_id IN (SELECT value FROM json_each(?))",
                                 (json.dumps(cids),))
                    self.health_for(cids)
                    conn.executemany("INSERT OR REPLACE INTO outcome (content_id, action, group_id, better_id, rule, "
                                     "reason) VALUES (?,?,?,?,?,?)", [(c, *o) for c, o in self.outcomes.items()])
            else:
                conn.execute("DELETE FROM keeper")
                conn.executemany("INSERT OR IGNORE INTO keeper (content_id, file_id, main, rule, copies) "
                                 "VALUES (?,?,?,?,?)", self.keepers)
                conn.execute("DELETE FROM outcome")
                conn.executemany("INSERT INTO outcome (content_id, action, group_id, better_id, rule, reason) "
                                 "VALUES (?,?,?,?,?,?)", [(c, *o) for c, o in self.outcomes.items()])
                rev = conn.execute("SELECT value FROM meta WHERE key='analyzed_rev'").fetchone()
                _meta(conn, "resolved_rev", rev[0] if rev else "0")
                _meta(conn, "resolved_at", now_iso())
                # Checked before anything is committed: decisions that could lose a file are never saved.
                problems = check_no_loss(conn)
                if problems:
                    raise RuntimeError("The decisions failed the no-loss check, so none were saved: "
                                       + "; ".join(problems[:5]))
            conn.execute("INSERT INTO meta (key, value) VALUES ('decisions_rev', '1') ON CONFLICT(key) "
                         "DO UPDATE SET value=CAST(value AS INTEGER) + 1")
        return self.totals()

    def health_for(self, cids: list[int]) -> None:
        """Quarantine and flags for a few contents (after one group changed)."""
        wanted = set(cids)
        self.outcomes = {c: o for c, o in self.outcomes.items() if c in wanted and o[0] == "drop"}
        rows = self.conn.execute(
            "SELECT c.id, c.health, c.health_reasons FROM content c WHERE c.id IN (SELECT value FROM json_each(?)) "
            "AND c.health IN ('corrupt','suspect')", (json.dumps(sorted(wanted)),)).fetchall()
        for cid, health, reasons in rows:
            if cid not in self.outcomes:
                self.outcomes[cid] = _health_outcome(health, reasons)

    def totals(self) -> dict:
        by_status = defaultdict(int)
        for d in self.groups.values():
            by_status[d.status] += 1
        return {"groups": len(self.groups), "auto": by_status["auto"], "review": by_status["review"],
                "user": by_status["user"], "exact": sum(1 for k in self.keepers if k[2] == 1),
                "could_save": sum(d.could_save for d in self.groups.values() if d.status == "review"),
                "quarantine": sum(1 for o in self.outcomes.values() if o[0] == "quarantine"),
                "flagged": sum(1 for o in self.outcomes.values() if o[0] == "keep_flagged"),
                "dropped": sum(1 for o in self.outcomes.values() if o[0] == "drop")}


def _health_outcome(health: str, reasons: str | None) -> tuple:
    detail = ""
    try:
        first = (json.loads(reasons or "[]") or [{}])[0]
        detail = (first.get("text") or first.get("detail") or "").rstrip(".")
    except (ValueError, AttributeError, IndexError, TypeError):
        pass
    if health == "corrupt":
        return ("quarantine", None, None, "quarantine",
                "Damaged, and there's no copy known to be good, so it goes to the quarantine folder"
                + (f" ({detail})" if detail else "") + ".")
    return ("keep_flagged", None, None, "flagged",
            "Possibly damaged, and there's no better copy, so it's archived and flagged"
            + (f" ({detail})" if detail else "") + ".")


def _meta(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))


def resolve_all(conn: sqlite3.Connection, check=None) -> dict:
    return Resolver(conn).run(check).write()


def resolve_group(conn: sqlite3.Connection, gid: int) -> Decision | None:
    return resolve_groups(conn, [gid]).get(gid)


def resolve_groups(conn: sqlite3.Connection, gids: Iterable[int]) -> dict[int, Decision]:
    """Re-decide these groups (after your choices for them) in one go."""
    gids = list(gids)
    if not gids:
        return {}
    r = Resolver(conn, only=gids).run()
    if r.groups:
        r.write()
    return r.groups


def summary_line(t: dict) -> str:
    parts = [f"{t['auto'] + t['exact']:,} decided automatically"]
    if t["review"]:
        parts.append(f"{t['review']:,} suggestion{'s' if t['review'] != 1 else ''} for you "
                     f"(would save {human_bytes(t['could_save'])})")
    if t["quarantine"]:
        parts.append(f"{t['quarantine']:,} damaged file{'s' if t['quarantine'] != 1 else ''} to quarantine")
    return "; ".join(parts) + "."


# ── the no-loss check ──────────────────────────────────────────────────────────
def check_no_loss(conn: sqlite3.Connection) -> list[str]:
    """Every content found ends up archived (maybe flagged), quarantined, or left out only
    because a better copy of the same picture is archived. Returns what's wrong, if anything."""
    problems = []
    # Left out for a better copy that is itself archived somewhere.
    for cid, better in conn.execute(
            "SELECT o.content_id, o.better_id FROM outcome o LEFT JOIN outcome b ON b.content_id=o.better_id "
            "WHERE o.action='drop' AND (o.better_id IS NULL OR b.action='drop')"):
        problems.append(f"content {cid} is left out but its better copy {better} isn't archived")
    for cid, better in conn.execute(
            "SELECT o.content_id, o.better_id FROM outcome o WHERE o.action='drop' AND NOT EXISTS "
            "(SELECT 1 FROM file f WHERE f.content_id=o.better_id AND (f.flags & ?)=0)", (NC,)):
        problems.append(f"content {cid} is left out but its better copy {better} no longer exists")
    # Every content with several loose copies has one archived copy, among its own.
    for (cid,) in conn.execute(
            "SELECT f.content_id FROM file f JOIN content c ON c.id=f.content_id WHERE (f.flags & ?)=0 "
            "AND f.atomic_item_id IS NULL AND c.size > 0 GROUP BY f.content_id HAVING count(*) > 1 "
            "AND (SELECT count(*) FROM keeper k JOIN file kf ON kf.id=k.file_id WHERE k.content_id=f.content_id "
            "AND k.main=1 AND kf.content_id=f.content_id) <> 1", (NC,)):
        problems.append(f"content {cid} has no single archived copy")
    # Every decided group keeps something.
    for gid, kind in conn.execute(
            "SELECT g.id, g.kind FROM dgroup g WHERE g.status IS NOT NULL AND NOT EXISTS (SELECT 1 FROM dgroup_member m "
            "WHERE m.group_id=g.id AND m.decision IN ('keep','keep_flagged','quarantine'))"):
        problems.append(f"{kind} group {gid} keeps nothing")
    # Bursts and edits are never left out.
    for (cid,) in conn.execute(
            "SELECT m.ref_id FROM dgroup_member m JOIN dgroup g ON g.id=m.group_id JOIN outcome o "
            "ON o.content_id=m.ref_id WHERE g.kind IN ('burst','edit') AND o.action='drop' AND o.rule <> 'user'"):
        problems.append(f"burst shot or edit {cid} is left out")
    return problems


# ── explanations on demand ─────────────────────────────────────────────────────
def explain_content(conn: sqlite3.Connection, cid: int) -> dict | None:
    """Why a content is archived from the copy it is: each other copy and what ruled it
    out, plus the rule trace. Computed afresh (it's cheap for one content)."""
    r = Resolver(conn)
    r._stored_dir_decisions()
    got = (r.exact([cid], explain=True) or {}).get(cid)
    if not got or got.get("single"):
        return None
    labels = r.labels

    def place(c: Cand) -> dict:
        return {"file_id": c.id, "volume_id": c.vol, "drive": labels.get(c.vol, "?"), "path": c.where}

    if got.get("user"):
        keep = got["keep"]
        cands = {c.id: c for c in got["cands"]}
        return {"by_user": True, "archived": [place(cands[f]) for f in keep if f in cands],
                "others": [{**place(c), "why": "You chose another copy"} for c in got["cands"] if c.id not in keep],
                "text": "You chose which copy is archived.", "trace": []}
    w = got["winner"]
    others = []
    for c in got["cands"][1:]:
        others.append({**place(c), "rule": c.lost, "why": why_lost(c, w, r.tiers, labels) or "all else being equal"})
    n = len(others)
    text = (f"Archived from “{w.where}” on “{labels.get(w.vol, '?')}”. "
            + ("The other copy is identical, byte for byte, so it isn't copied again." if n == 1 else
               f"The other {n} copies are identical, byte for byte, so they aren't copied again."))
    if others and others[0]["rule"] != "tiebreak":
        text += f" Chosen over the copy on “{others[0]['drive']}” because {others[0]['why']}."
    return {"by_user": False, "archived": [place(w)], "others": others, "text": text,
            "decided_by": got["decided"], "trace": _trace_words(got["trace"])}


# ── what a rule change would do ────────────────────────────────────────────────
def preview(conn: sqlite3.Connection, candidate: dict) -> dict:
    """Decide everything with the candidate rules, without saving, and compare."""
    clean = R.validate(candidate)
    version, _ = R.current(conn)
    new = Resolver(conn, (version + 1, clean)).run()
    before = defaultdict(dict)
    for gid, rt, rid, d in conn.execute("SELECT group_id, ref_type, ref_id, decision FROM dgroup_member"):
        before[gid][(rt, rid)] = d
    old_status = dict(conn.execute("SELECT id, status FROM dgroup").fetchall())
    changed_groups, examples = [], []
    for gid, d in new.groups.items():
        now = {ref: m.decision for ref, m in d.members.items()}
        if before.get(gid) != now or old_status.get(gid) != d.status:
            changed_groups.append(gid)
    old_keep = dict(conn.execute("SELECT content_id, file_id FROM keeper WHERE main=1").fetchall())
    new_keep = {k[0]: k[1] for k in new.keepers if k[2] == 1}
    moved = [c for c, f in new_keep.items() if old_keep.get(c) != f]
    old_out = {r[0]: r[1] for r in conn.execute("SELECT content_id, action FROM outcome")}
    new_out = {c: o[0] for c, o in new.outcomes.items()}
    flips = [c for c in set(old_out) | set(new_out) if (old_out.get(c) == "drop") != (new_out.get(c) == "drop")]
    sizes = {}
    for i in range(0, len(flips), 900):
        chunk = flips[i:i + 900]
        sizes.update(conn.execute(f"SELECT id, size FROM content WHERE id IN ({','.join('?' * len(chunk))})",
                                  chunk).fetchall())
    delta = sum((sizes.get(c, 0) if new_out.get(c) == "drop" else -sizes.get(c, 0)) for c in flips)
    for gid in changed_groups[:6]:
        d = new.groups[gid]
        after = d.text + (f" Offered to you: {d.suggestion}" if d.status == "review" and d.suggestion else "")
        examples.append({"group_id": gid, "kind": d.kind, "before": _stored_text(conn, gid), "after": after,
                         "status": d.status})
    for cid in moved[:4]:
        f_old = db.fetch_one(conn, "SELECT f.name, d.path, v.label FROM file f JOIN dir d ON d.id=f.dir_id "
                                   "JOIN volume v ON v.id=f.volume_id WHERE f.id=?", (old_keep.get(cid),))
        f_new = db.fetch_one(conn, "SELECT f.name, d.path, v.label FROM file f JOIN dir d ON d.id=f.dir_id "
                                   "JOIN volume v ON v.id=f.volume_id WHERE f.id=?", (new_keep[cid],))
        if f_new:
            examples.append({"content_id": cid, "kind": "exact",
                             "before": f"{f_old['label']}: {f_old['path']}/{f_old['name']}".replace(": /", ": ")
                             if f_old else None,
                             "after": f"{f_new['label']}: {f_new['path']}/{f_new['name']}".replace(": /", ": ")})
    t = new.totals()
    n = len(changed_groups) + len(moved)
    text = ("This change wouldn't alter any decision." if not n else
            f"This change would alter {n:,} decision{'s' if n != 1 else ''}"
            + (f" ({len(moved):,} only change which identical copy is archived)" if moved and changed_groups else
               f", all of them only which identical copy is archived: the same files, under another folder or name"
               if moved else "")
            + (f" and save {human_bytes(delta)} more" if delta > 0 else
               f" and save {human_bytes(-delta)} less" if delta < 0 else "") + ".")
    return {"text": text, "changed_groups": len(changed_groups), "moved_files": len(moved), "saves_delta": delta,
            "suggestions": t["review"], "examples": examples}


def _stored_text(conn, gid: int) -> str | None:
    row = conn.execute("SELECT decision, status, suggestion FROM dgroup WHERE id=?", (gid,)).fetchone()
    if not row:
        return None
    return (row[0] or "") + (f" Offered to you: {row[2]}" if row[1] == "review" and row[2] else "")
