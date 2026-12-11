"""The rules that decide what to keep, as you see them in Settings.

A rule chain works like a sort key: each rule either picks a winner or reports a tie and
passes to the next. The last word is always a deterministic tie-break, so the same catalog
and the same rules give the same decisions every time.

Rule sets are versioned: saving a change adds a version and the newest is used. Your own
choices are stored separately and always win.
"""

from __future__ import annotations

import json
import re
import sqlite3
from copy import deepcopy

from archivist import db
from archivist.util import now_iso

# ── what each rule does, in plain words ────────────────────────────────────────
RULES: dict[str, dict] = {
    "readable": {"label": "Readable",
                 "help": "Prefer a copy that was read without errors."},
    "drive_health": {"label": "Healthiest drive",
                     "help": "Prefer a copy on a drive in good health: no warnings from SMART and no read errors "
                             "during its scan."},
    "keep_together": {"label": "Keep folders and photo sets together",
                      "help": "Prefer the copy whose folder is being kept anyway, and the copy that sits with its "
                              "RAW file, sidecar or Live Photo video."},
    "most_complete": {"label": "Most complete",
                      "help": "Prefer the copy that lacks the fewest files. Files that only the other copies have are "
                              "added to it, so nothing is lost either way."},
    "sensible_path": {"label": "Most sensible place",
                      "help": "Prefer meaningful folders (dates, events, the camera's own folders) over backups, "
                              "copies, “old”, temporary, recovered, export, Downloads, cache and hidden folders, and "
                              "over names like “Copy of” or “ (1)”."},
    "oldest": {"label": "Oldest date",
               "help": "Prefer the copy with the oldest modification date, the likeliest original. Dates a whole "
                       "number of hours apart count as the same: FAT drives store local time."},
    "health": {"label": "Undamaged",
               "help": "Healthy over not yet checked, over suspect, over damaged."},
    "resolution": {"label": "Larger picture", "help": "More pixels."},
    "camera_info": {"label": "Has camera details", "help": "Keeps the date, camera and settings."},
    "file_size": {"label": "Larger file", "help": "Usually less compression."},
    "audio_quality": {"label": "Best sound",
                      "help": "Genuine lossless (FLAC, Apple Lossless, WAV) first, then the highest bit rate. A file "
                              "made from a lower-quality one counts as that lower quality: a FLAC made from an MP3 "
                              "is no better than the MP3."},
    "tags": {"label": "Most complete tags",
             "help": "Title, artist, album, track number, year, genre and cover art."},
    "tiebreak": {"label": "Tie-break",
                 "help": "When everything else is equal: the drive registered first, then the path in "
                         "alphabetical order. Always last."},
}

CHAINS: dict[str, dict] = {
    "exact": {"label": "Identical files",
              "help": "Which of several identical copies is archived. The bytes are the same, so this only "
                      "decides the name, folder and date it's archived under. Never needs your review.",
              "rules": ["readable", "drive_health", "keep_together", "sensible_path", "oldest"]},
    "folder": {"label": "Duplicate folders",
               "help": "Which copy of a folder is kept. The files only the other copies have are added to it, "
                       "so nothing is lost.",
               "rules": ["drive_health", "keep_together", "most_complete", "sensible_path"]},
    "library": {"label": "Libraries",
                "help": "Which of several identical photo libraries (or other items kept whole) is kept.",
                "rules": ["drive_health", "sensible_path"]},
    "photo": {"label": "Versions of the same photo",
              "help": "Which version of a photo is the best. Another version is only left out when it's certainly "
                      "a worse copy of the best one; otherwise both are kept.",
              "rules": ["health", "resolution", "camera_info", "file_size"]},
    "music": {"label": "Versions of the same song",
              "help": "Which file of a song is the best. Another file is only left out when it's certainly the same "
                      "recording in no better quality; remasters, live versions, edits and remixes are always kept.",
              "rules": ["health", "audio_quality", "tags"]},
}

DROP_KINDS = {
    "resave": {"label": "Re-saved copies",
               "help": "The same picture saved again, at lower quality or without the camera details."},
    "downscaled": {"label": "Smaller copies", "help": "The same picture at a lower resolution, like an email or web "
                                                      "export."},
    "damaged_copy": {"label": "Damaged copies", "help": "A damaged copy of a photo whose healthy copy is kept."},
    "same_audio": {"label": "Songs with identical sound",
                   "help": "The same song, with exactly the same sound, in another file: only the tags differ, or "
                           "it's the same lossless sound in another format (FLAC, Apple Lossless, WAV). The copy "
                           "with the fullest tags is kept."},
    "transcode": {"label": "Songs in lower quality",
                  "help": "The same recording in lower quality, like an MP3 next to the FLAC it was made from. Only "
                          "when the sound, length and loudness match and the title, file name or album and track "
                          "agree too. A lossless file is never left out this way without asking you."},
    "damaged_audio": {"label": "Damaged songs",
                      "help": "A damaged copy of a song whose healthy copy, in at least as good quality, is kept."},
}
MUSIC_DROP_KINDS = ("same_audio", "transcode", "damaged_audio")

DEFAULT_RULES: dict = {
    "chains": {k: [{"key": r, "on": True} for r in v["rules"]] for k, v in CHAINS.items()},
    # Which "certainly a worse copy" findings may leave a version out without asking.
    "auto_drop": {k: True for k in DROP_KINDS},
    # Suggestions smaller than this aren't worth your time: both versions are simply kept.
    "review_min_bytes": 5_000_000,
}


def validate(rules: dict) -> dict:
    """Check a rule set from the UI; returns a clean copy or raises ValueError."""
    if not isinstance(rules, dict):
        raise ValueError("Rules must be an object.")
    out = deepcopy(DEFAULT_RULES)
    chains = rules.get("chains", {})
    if not isinstance(chains, dict):
        raise ValueError("chains must be an object.")
    for name, spec in CHAINS.items():
        given = chains.get(name)
        if given is None:
            continue
        if not isinstance(given, list):
            raise ValueError(f"The {spec['label']} chain must be a list.")
        keys = [g.get("key") if isinstance(g, dict) else None for g in given]
        if sorted(k for k in keys if k) != sorted(spec["rules"]) or len(keys) != len(spec["rules"]):
            raise ValueError(f"The {spec['label']} chain must list each of its rules once.")
        out["chains"][name] = [{"key": g["key"], "on": bool(g.get("on", True))} for g in given]
    drops = rules.get("auto_drop", {})
    if not isinstance(drops, dict):
        raise ValueError("auto_drop must be an object.")
    for k in DROP_KINDS:
        if k in drops:
            out["auto_drop"][k] = bool(drops[k])
    if "review_min_bytes" in rules:
        v = int(rules["review_min_bytes"])
        if not 0 <= v <= 10 ** 12:
            raise ValueError("The review threshold must be between 0 and 1 TB.")
        out["review_min_bytes"] = v
    return out


def current(conn: sqlite3.Connection) -> tuple[int, dict]:
    """The rule set in use and its version (0 = the built-in defaults, never changed)."""
    row = conn.execute("SELECT id, rules FROM rule_set ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return 0, deepcopy(DEFAULT_RULES)
    try:
        return row[0], validate(json.loads(row[1]))
    except (ValueError, TypeError):
        return row[0], deepcopy(DEFAULT_RULES)


def save(conn: sqlite3.Connection, rules: dict, note: str = "") -> int:
    clean = validate(rules)
    with db.tx(conn):
        return conn.execute("INSERT INTO rule_set (created_at, rules, note) VALUES (?, ?, ?)",
                            (now_iso(), json.dumps(clean), note[:200])).lastrowid


def enabled(rules: dict, chain: str) -> list[str]:
    return [r["key"] for r in rules["chains"][chain] if r["on"]]


def describe(rules: dict, version: int) -> dict:
    """The rule set with labels and explanations, for Settings."""
    return {
        "version": version,
        "chains": [{"key": name, "label": spec["label"], "help": spec["help"],
                    "rules": [{**r, "label": RULES[r["key"]]["label"], "help": RULES[r["key"]]["help"]}
                              for r in rules["chains"][name]]}
                   for name, spec in CHAINS.items()],
        "tiebreak": RULES["tiebreak"],
        "auto_drop": [{"key": k, "on": rules["auto_drop"][k], **v} for k, v in DROP_KINDS.items()],
        "review_min_bytes": rules["review_min_bytes"],
        "rules": rules,
        "defaults": deepcopy(DEFAULT_RULES),
    }


# ── the most sensible place ────────────────────────────────────────────────────
# Each folder in a path can cost or earn points. The scores are small whole numbers so
# that the explanation can say exactly why one place beat another.
_PENALTIES: list[tuple[re.Pattern, int, str]] = [
    (re.compile(r"recovered|recup_dir|^found\.\d{3}$|^lost\+found$|^file\d{4}\.chk$|^restored"), -4,
     "it's among recovered files"),
    (re.compile(r"\bbackups?\b|\bback[ _-]?up\b|\bbak\b|sicherung|sauvegarde|^backup"), -3,
     "its folder looks like a backup"),
    (re.compile(r"^copy of\b|\bcopy\b|\bkopie\b|\bcopie\b|\bduplicates?\b"), -3, "its folder looks like a copy"),
    (re.compile(r"^(tmp|temp|temporary)\b|\btmp\b|\btemp\b"), -3, "it's in a temporary folder"),
    (re.compile(r"\bcaches?\b|^thumbnails?$|^\.?thumbs?$|^previews?$"), -3, "it's in a cache folder"),
    (re.compile(r"for e-?mail|\be-?mail\b|\bweb\b|\bfb\b|facebook|\bexports?\b|\bexported\b|\buploads?\b|resized|"
                r"\bsmall\b|\bwhatsapp\b"), -2, "it's in an export folder"),
    (re.compile(r"\bold\b|\bolder\b|\balt\b|\balte\b|\bvieux\b|\barchived?\b"), -2, "its folder is named “old”"),
    (re.compile(r"^new folder( ?\(\d+\))?$|^untitled folder( \d+)?$|^neuer ordner|^nouveau dossier|^new folder \d+$"),
     -2, "it's in an unnamed folder"),
    (re.compile(r"^downloads?$|^my downloads$"), -1, "it's in Downloads"),
    (re.compile(r"\(\d+\)$"), -1, "its folder is numbered like a duplicate"),
]
_NAME_PENALTIES: list[tuple[re.Pattern, int, str]] = [
    (re.compile(r"^copy of |^copy \(\d+\) of |[ _-]copy( \(?\d+\)?)?$|^kopie von "), -2, "it's named “Copy of”"),
    (re.compile(r" \(\d+\)$|_\(\d+\)$"), -1, "its name is numbered like a duplicate"),
]
CREDIT_WORDS = {"dated": "its folder name has a date", "named": "its folder has a meaningful name",
                "camera": "it's in the camera's own folder"}
GENERIC = {"", "pictures", "my pictures", "photos", "my photos", "images", "dcim", "desktop", "documents",
           "my documents", "documents and settings", "users", "user", "home", "owner", "me", "admin", "my music",
           "music", "videos", "my videos", "movies", "files", "data", "misc", "stuff", "media", "public",
           "shared", "volumes", "mnt", "media files", "camera", "camera roll", "new", "various", "docs", "doc", "pics",
           "pic", "my pics", "img", "imgs", "photo", "picture", "video", "audio", "personal", "private"}
_YEAR = re.compile(r"(?<!\d)(19[5-9]\d|20[0-4]\d)(?!\d)")
_DCF = re.compile(r"^\d{3}[a-z0-9_]{5}$")
_LETTERS = re.compile(r"[^\W\d_]{2}", re.UNICODE)


def path_score(path: str) -> tuple[int, tuple[str, ...]]:
    """Score a folder path (relative to its drive root). Returns (score, reasons): phrases
    like "its folder looks like a backup", and credits marked with a leading "+"."""
    parts = [p for p in path.lower().split("/") if p]
    score = 0
    reasons: list[str] = []
    for p in parts:
        if p.startswith("."):
            score -= 2
            if "it's in a hidden folder" not in reasons:
                reasons.append("it's in a hidden folder")
        for rx, pts, why in _PENALTIES:
            if rx.search(p.lstrip(".")):
                score += pts
                if why not in reasons:
                    reasons.append(why)
                break
    if len(parts) > 7:
        score -= 1
        reasons.append("it's deeply nested")
    tail = parts[-3:]
    if any(_YEAR.search(p) for p in tail):
        score += 1
        reasons.append("+" + CREDIT_WORDS["dated"])
    last = parts[-1] if parts else ""
    if last not in GENERIC and not last.startswith(".") and _LETTERS.search(last) and not _DCF.match(last) \
            and not any(rx.search(last) for rx, _, _ in _PENALTIES):
        score += 1
        reasons.append("+" + CREDIT_WORDS["named"])
    if any(p == "dcim" for p in parts) or (parts and _DCF.match(parts[-1])):
        score += 1
        reasons.append("+" + CREDIT_WORDS["camera"])
    return score, tuple(reasons)


def name_score(name: str) -> tuple[int, tuple[str, ...]]:
    stem = name.rsplit(".", 1)[0].lower() if "." in name[1:] else name.lower()
    for rx, pts, why in _NAME_PENALTIES:
        if rx.search(stem):
            return pts, (why,)
    return 0, ()


# ── drive health, as the rules see it ─────────────────────────────────────────
TIER_WORDS = {3: "in good health", 2: "showing wear", 1: "at risk"}


def drive_tiers(conn: sqlite3.Connection) -> dict[int, dict]:
    """Per volume: tier 3 (good, or no health data), 2 (caution, or read errors during a
    scan), 1 (at risk), with the words to explain it."""
    out = {}
    latest = {r["volume_id"]: r for r in db.fetch_all(
        conn, "SELECT s.volume_id, s.verdict, s.summary FROM smart_snapshot s JOIN (SELECT volume_id, max(id) AS id "
              "FROM smart_snapshot GROUP BY volume_id) m ON m.id=s.id")}
    errors = dict(conn.execute("SELECT volume_id, count(*) FROM io_error WHERE op='read' GROUP BY volume_id").fetchall())
    for v in db.fetch_all(conn, "SELECT id, label FROM volume"):
        s = latest.get(v["id"]) or {}
        verdict = s.get("verdict") or "unknown"
        tier = {"at_risk": 1, "caution": 2}.get(verdict, 3)
        why = (s.get("summary") or "").split(": ", 1)[-1] if verdict in ("at_risk", "caution") else ""
        if errors.get(v["id"]) and tier > 2:
            tier = 2
            why = f"{errors[v['id']]:,} read error{'s' if errors[v['id']] != 1 else ''} during its scan"
        out[v["id"]] = {"tier": tier, "why": why, "label": v["label"]}
    return out
