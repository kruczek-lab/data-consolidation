"""Versions of the same song: which file is kept, and when another is left out.

The safety rules mirror those for photos, with two more of their own:

* the best file is always kept, and a file is only left out by the rules when a
  high-confidence finding of an allowed kind says it's the same recording in no better
  quality than the best one, and the best one is in at least as good a condition;
* a lossless file is never left out by the rules in favour of a lossy one, even a "FLAC"
  that was made from an MP3: it's offered to you instead;
* a song inside something kept whole (an app, a project, a library) is never left out;
* remasters, live versions, edits and remixes are never in the same group at all.
"""

from __future__ import annotations

from archivist.analysis.music import DROP_RELATIONS, HEALTH_RANK, Track
from archivist.resolve import rules as R
from archivist.resolve.engine import (KEPT, Decision, Edge, Member, _health_decision, _ref, _safety_net, _trace_words,
                                      _weaker)
from archivist.util import human_bytes

CORROBORATING = ("the same title", "the same file name", "the same album and track number")


def _health(t: Track) -> int:
    return HEALTH_RANK.get(t.health, 2)


def _key(t: Track, keys: list[str]) -> tuple:
    vals = {"health": _health(t), "audio_quality": t.quality(), "tags": t.tag_score()}
    return tuple(vals[k] for k in keys) + (t.place, -t.id)


def kind_words(kind: str, better: int | None, t: Track | None = None, of: str | None = None) -> str:
    """What a file is, compared with the best one (``of``, its number, when it's named)."""
    to = f" to {of}" if of else ""
    if kind == "same_audio":
        other_format = bool(t and t.pcm_md5 and not t.audio_md5)
        return f"identical sound{to}{',' if of else ''} " + ("in another format" if other_format else "with other tags")
    if kind == "transcode":
        if t is not None and t.fake_lossless:
            return "a lossless file made from a lossy one" + (f", no better than {of}" if of else "")
        if better:
            return "a lower-quality copy" + (f" of {of}" if of else "")
        return "another copy" + (f" of {of}" if of else "") + " in the same quality"
    if kind == "damaged_audio":
        return "a damaged copy" + (f" of {of}" if of else "") + ("" if better else ", but better-sounding")
    if kind == "remaster":
        return "another mastering" + (f" of {of}" if of else "")
    return "a worse copy" + (f" of {of}" if of else "")


def decide_music(tracks: list[Track], edges: list[Edge], rules: dict, *, choice: dict | None = None,
                 partial: bool = False, gid: int = 0, key: str = "") -> Decision:
    keys = R.enabled(rules, "music")
    by_id = {t.id: t for t in tracks}
    order = sorted(tracks, key=lambda t: _key(t, keys), reverse=True)
    best = order[0]
    rank = {t.id: i for i, t in enumerate(order)}
    dec = Decision(gid=gid, kind="music", key=key)
    decided = "tiebreak"
    if len(order) > 1:
        runner = order[1]
        trace = []
        for k in keys:
            if _key(best, [k])[0] == _key(runner, [k])[0]:
                trace.append({"rule": k, "result": "tie"})
                continue
            trace.append({"rule": k, "result": "decided"})
            decided = k
            break
        else:
            decided = "sensible_path" if best.place != runner.place else "tiebreak"
            trace.append({"rule": decided, "result": "decided"})
        dec.trace = _trace_words(trace)

    def edge(x: int, y: int) -> Edge | None:
        for e in edges:
            if {e.a, e.b} == {x, y} and e.kind in DROP_RELATIONS:
                return e
        return None

    # A conflict: the rules prefer one file, but another sounds better and is damaged, or
    # a finding says another one is the better copy (after you reordered the rules, say).
    finest = max(tracks, key=lambda t: (t.quality(), _health(t), -rank[t.id]))
    conflict = finest.id != best.id and finest.quality() > best.quality() and _health(finest) < _health(best)
    for t in order[1:]:
        e = edge(t.id, best.id)
        if e and e.better == t.id:
            conflict = True
            if finest.id == best.id:
                finest = t
    allowed = {k for k, on in rules["auto_drop"].items() if on}
    weakest = "high"
    for t in order:
        m = Member(ref=("content", t.id), rank=rank[t.id])
        dec.members[m.ref] = m
        if t is best:
            m.reason_code = "best"
            m.reason = "The best version: " + best.quality_words() + (_best_words(best, order) if len(order) > 1 else "")
            continue
        e = edge(t.id, best.id)
        if t.in_library:
            m.reason_code = "never_drop"
            m.reason = "Kept: it's part of something kept whole (an app, a project or a library)"
        elif e and e.kind == "damaged_audio" and e.better is None:
            m.reason_code = "better_in_part"
            m.reason = f"Kept: damaged, but it sounds better than {rank[best.id] + 1}"
        elif e and e.better in (best.id, None):
            m.suggested = "drop"
            m.reason_code = e.kind
            words = kind_words(e.kind, e.better, t, str(rank[best.id] + 1))
            sure = (e.confidence == "high" and e.kind in allowed and not conflict and _health(best) >= _health(t)
                    and not (t.lossless and not best.lossless)
                    and (e.better == best.id or e.kind in ("same_audio", "transcode")))
            if sure:
                m.decision = "drop"
                m.reason = f"Left out: {words}"
            else:
                m.reason = f"Kept for now: probably {words}"
                weakest = _weaker(weakest, e.confidence if not conflict else "medium")
        elif e and e.better == t.id:
            m.reason_code = "better_in_part"
            m.reason = f"Kept: it sounds better than {rank[best.id] + 1}"
        else:
            m.reason_code = "different"
            m.reason = "Kept: not certainly the same recording as the best one"

    if choice:
        for ref, d in choice.items():
            m = dec.members.get(_ref(ref))
            if m and d in ("keep", "drop"):
                m.decision = d
                m.reason = "You chose to keep it" if d == "keep" else "You chose to leave it out"
                m.reason_code = "user"
    _safety_net(dec, by_id)
    for m in dec.members.values():
        m.decision = _health_decision(m.decision, by_id[m.ref[1]].health)

    sizes = {t.id: t.size for t in tracks}
    dec.saves = sum(sizes[m.ref[1]] for m in dec.members.values() if m.decision == "drop")
    dec.could_save = sum(sizes[m.ref[1]] for m in dec.members.values()
                         if m.suggested == "drop" and m.decision != "drop")
    drops = [m for m in dec.members.values() if m.decision == "drop"]
    pending = [m for m in dec.members.values() if m.suggested == "drop" and m.decision != "drop"]
    if choice and not partial:
        dec.status, dec.decided_by, dec.confidence = "user", "user", "high"
    else:
        dec.confidence = "medium" if conflict else (weakest if pending else "high")
        dec.decided_by = drops[0].reason_code if drops else ("keep_all" if pending or conflict else decided)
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
    dec.text, dec.suggestion = _words(order, rank, dec, edges, conflict, best, finest, allowed)
    return dec


def _best_words(best: Track, order: list[Track]) -> str:
    words = []
    if any(_health(t) < _health(best) for t in order):
        words.append("undamaged")
    if best.tag_score() > max(t.tag_score() for t in order if t is not best):
        words.append("with the fullest tags")
    return (", " + ", ".join(words)) if words else ""


def _words(order: list[Track], rank: dict, dec: Decision, edges: list[Edge], conflict: bool, best: Track,
           finest: Track, allowed: set) -> tuple[str, str | None]:
    n = lambda t: str(rank[t.id] + 1)  # noqa: E731
    if dec.status == "user":
        kept = [t for t in order if dec.members[("content", t.id)].decision in KEPT]
        if len(kept) == len(order):
            return f"You chose to keep all {len(order)} files.", None
        return (f"You chose to keep {', '.join(n(t) for t in kept)} and leave out the rest "
                f"(saves {human_bytes(dec.saves)}).", None)

    def edge_of(t: Track) -> Edge | None:
        return next((e for e in edges if {e.a, e.b} == {t.id, best.id} and e.kind in DROP_RELATIONS), None)

    parts = []
    dropped = [t for t in order if dec.members[("content", t.id)].decision == "drop"]
    pending = [t for t in order if dec.members[("content", t.id)].suggested == "drop"
               and dec.members[("content", t.id)].decision != "drop"]
    if dropped:
        bits = []
        for t in dropped:
            e = edge_of(t)
            sig = [s for s in (e.signals if e else []) if s in CORROBORATING]
            bits.append(f"{n(t)}, {kind_words(e.kind if e else '', e.better if e else None, t)} "
                        f"({t.quality_words()})" + (f", which has {sig[0]}" if sig else ""))
        parts.append(f"Keeping {n(best)} ({best.quality_words()}). Leaving out " + "; ".join(bits) + ".")
    elif not pending and not conflict:
        parts.append("Both files are kept." if len(order) == 2 else f"All {len(order)} files are kept.")
    suggestion = None
    if conflict and _health(finest) < _health(best):
        parts.append(f"All kept: the best-sounding file ({n(finest)}, {finest.quality_words()}) is "
                     f"{'damaged' if finest.health == 'corrupt' else 'possibly damaged'}, and the undamaged one "
                     f"({n(best)}, {best.quality_words()}) sounds worse.")
        suggestion = (f"Keep both, or only {n(best)}, the undamaged one, if the damage in {n(finest)} is "
                      f"audible to you.")
    elif conflict:
        parts.append(f"All kept: {n(best)} comes first by your rules, but {n(finest)} sounds better "
                     f"({finest.quality_words()}).")
        suggestion = "Choose which to keep, or keep both."
    elif pending:
        t = pending[0]
        e = edge_of(t)
        k = kind_words(e.kind if e else "", e.better if e else None, t)
        if t.lossless and not best.lossless and not (e and e.kind not in allowed):
            if not dropped:
                parts.append("Both kept for now." if len(order) == 2 else "All kept for now.")
            what = (f"a {t.quality_words().split(',')[0]} made from a {t.source_kbps()} kbit/s lossy file"
                    if t.fake_lossless else "a lossless file")
            dec.doubt = "lossless"
            return " ".join(parts), (
                f"Keep {n(best)}. {n(t)} is {what}, so it sounds no better than {n(best)} while taking more space. "
                f"Lossless files are only left out when you say so. Leaving it out saves {human_bytes(dec.could_save)}.")
        if e and e.kind not in allowed:
            dec.doubt, doubt = "your_rule", "you've asked to be asked about these"
        elif e and e.kind == "same_audio":
            dec.doubt, doubt = ("tags_differ", "the sound is identical but their tags disagree, so you may want the "
                                               "other one's tags")
        elif e and not any(s in CORROBORATING for s in e.signals):
            dec.doubt, doubt = ("no_match", "nothing else says it's the same song (a matching title, file name, or "
                                            "album and track)")
        else:
            dec.doubt, doubt = ("not_close", "they don't match closely enough to be certain (length, loudness or "
                                             "channels differ a little)")
        if not dropped:
            parts.append("Both kept for now." if len(order) == 2 else "All kept for now.")
        others = ", ".join(n(x) for x in pending)
        suggestion = (f"Keep {n(best)}. {others} {'looks' if len(pending) == 1 else 'look'} like {k} of it, but "
                      f"{doubt}, so I'm asking. Leaving {'it' if len(pending) == 1 else 'them'} out saves "
                      f"{human_bytes(dec.could_save)}.")
    return " ".join(parts) or ("Both files are kept." if len(order) == 2 else f"All {len(order)} files are kept."), \
        suggestion
