"""Grades, reasons and the result every checker returns."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

CHECKER_VERSION = 2          # 2: music fingerprints and measurements (Phase 5)

HEALTHY = "healthy"
SUSPECT = "suspect"
CORRUPT = "corrupt"
UNCHECKED = "unchecked"
_ORDER = {UNCHECKED: 0, HEALTHY: 1, SUSPECT: 2, CORRUPT: 3}

# How deep a check went, shown next to the grade.
DECODED = "decoded"        # every byte decoded (images, audio) or the whole file demuxed (video)
STRUCTURE = "structure"    # format markers checked (PDF end marker, ZIP directory)
BASIC = "basic"            # only: not empty, not all zeros


@dataclass
class Reason:
    code: str
    text: str
    grade: str = HEALTHY       # the grade this reason implies on its own


@dataclass
class Result:
    family: str                         # jpeg | image | raw | video | audio | pdf | zip | generic
    grade: str = HEALTHY
    level: str = DECODED
    reasons: list[Reason] = field(default_factory=list)
    meta: dict = field(default_factory=dict)
    thumb: bytes | None = None          # small JPEG (256 px)
    preview: bytes | None = None        # large JPEG (1600 px)
    clip: bytes | None = None           # 30-second MP3 for audio

    def add(self, code: str, text: str, grade: str) -> "Result":
        self.reasons.append(Reason(code, text, grade))
        if grade == UNCHECKED:
            if self.grade == HEALTHY:       # "couldn't check" beats "fine", never a finding
                self.grade = UNCHECKED
        elif _ORDER[grade] > _ORDER[self.grade]:
            self.grade = grade
        return self

    def note(self, code: str, text: str) -> "Result":
        """Informational: doesn't change the grade."""
        self.reasons.append(Reason(code, text, HEALTHY))
        return self

    def reasons_json(self) -> list[dict]:
        return [asdict(r) for r in self.reasons]

    @property
    def summary(self) -> str:
        bad = sorted((r for r in self.reasons if r.grade != HEALTHY), key=lambda r: -_ORDER[r.grade])
        return bad[0].text if bad else (self.reasons[0].text if self.reasons else "")


def worst(*grades: str) -> str:
    return max(grades, key=lambda g: _ORDER[g])
