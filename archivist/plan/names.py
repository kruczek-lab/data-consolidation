"""Names in the archive: safe on NTFS and in Windows, and never two the same.

The destination is NTFS, written by ntfs-3g with ``windows_names``, and opened later on
Windows and Macs, both of which ignore capitals in names. So:

* every folder and file name is made Windows-safe (``: ? * " < > | \\``, control
  characters, trailing dots and spaces, and reserved names like ``CON``);
* a name longer than NTFS allows (255 UTF-16 units) is shortened, keeping its extension;
* two names that differ only in capitals are one name: folders are joined (the first
  spelling stays), files get `` (2)``, and a photo's companions (its RAW, its sidecar)
  get the same number so they still match.

Files already in the archive keep their names: they're registered first, as they are.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

MAX_UNITS = 255
_FORBIDDEN = re.compile(r'[<>:"/\\|?*]')
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_RESERVED = re.compile(r"^(con|prn|aux|nul|conin\$|conout\$|com[0-9¹²³]|lpt[0-9¹²³])(\..*)?$", re.I)
MAX_EXT = 16


def units(s: str) -> int:
    """Length in UTF-16 code units, which is how NTFS counts."""
    return len(s.encode("utf-16-le")) // 2


def split_ext(name: str) -> tuple[str, str]:
    """('IMG_0001', '.JPG'); a leading dot isn't an extension, nor is a long or spaced one."""
    i = name.rfind(".")
    if i <= 0 or len(name) - i > MAX_EXT + 1 or " " in name[i:]:
        return name, ""
    return name[:i], name[i:]


def _cut(s: str, limit: int) -> str:
    out, n = [], 0
    for ch in s:
        w = units(ch)
        if n + w > limit:
            break
        out.append(ch)
        n += w
    return "".join(out)


def safe_name(name: str, limit: int = MAX_UNITS) -> tuple[str, str | None]:
    """The name made safe for the archive, and why it changed (None, 'windows' or 'long')."""
    orig = unicodedata.normalize("NFC", str(name))
    s = _CONTROL.sub("_", _FORBIDDEN.sub("_", orig))
    s = s.rstrip(" .")
    if not s or s in (".", ".."):
        s = "_"
    if _RESERVED.match(s):
        stem, dot, rest = s.partition(".")
        s = f"{stem}_{dot}{rest}"           # CON.txt -> CON_.txt: the extension stays
    reason = "windows" if s != orig else None
    if units(s) > limit:
        stem, ext = split_ext(s)
        s = _cut(stem, limit - units(ext)).rstrip(" .") + ext
        reason = "long"
    return s, reason


def with_number(name: str, n: int) -> str:
    """'IMG_0001.JPG', 2 -> 'IMG_0001 (2).JPG'"""
    stem, ext = split_ext(name)
    tag = f" ({n})"
    if units(stem) + units(tag) + units(ext) > MAX_UNITS:
        stem = _cut(stem, MAX_UNITS - units(tag) - units(ext)).rstrip(" .")
    return f"{stem}{tag}{ext}"


def stem_key(name: str) -> str:
    """Companions share this: 'IMG_0001.CR2', 'IMG_0001.JPG' and 'IMG_0001.JPG.xmp'."""
    return name.split(".", 1)[0].casefold() if not name.startswith(".") else name.casefold()


@dataclass
class _Dir:
    names: dict = field(default_factory=dict)     # casefold name -> 'dir' | 'file'
    dirs: dict = field(default_factory=dict)      # casefold wanted name -> (actual name, _Dir)


class Namer:
    """Hands out unique, Windows-safe paths. Register what's already there first."""

    def __init__(self):
        self.root = _Dir()

    def _child(self, node: _Dir, want: str, *, exact: bool = False) -> tuple[str, _Dir]:
        key = want.casefold()
        if key in node.dirs:
            return node.dirs[key]
        name = want
        if node.names.get(name.casefold()) == "file":
            if exact:
                raise ValueError(f"{want!r} is already a file")
            n = 2
            while node.names.get(with_number(want, n).casefold()):
                n += 1
            name = with_number(want, n)
        child = _Dir()
        node.dirs[key] = (name, child)
        if name.casefold() != key:
            node.dirs.setdefault(name.casefold(), (name, child))
        node.names[name.casefold()] = "dir"
        return name, child

    def folder(self, parts: list[str], *, exact: bool = False) -> tuple[list[str], _Dir]:
        """The actual folder names for ``parts`` (already made safe), joining case variants."""
        node, out = self.root, []
        for p in parts:
            name, node = self._child(node, p, exact=exact)
            out.append(name)
        return out, node

    def register(self, path: str) -> None:
        """A file that's already in the archive: its path is taken, exactly as it is."""
        *parts, name = path.split("/")
        _, node = self.folder(parts, exact=True)
        node.names[name.casefold()] = "file"

    def taken(self, node: _Dir, name: str) -> bool:
        return name.casefold() in node.names

    def claim(self, node: _Dir, names: list[str]) -> list[str]:
        """Unique names for files that belong together (a photo and its companions): when
        one of them is taken, all of them get the same number."""
        if len({n.casefold() for n in names}) != len(names):
            # Names that differ only in capitals can't share a number: one at a time.
            return [self.claim(node, [n])[0] for n in names]
        if not any(self.taken(node, n) for n in names):
            for n in names:
                node.names[n.casefold()] = "file"
            return list(names)
        k = 2
        while True:
            cand = [with_number(n, k) for n in names]
            if len({c.casefold() for c in cand}) != len(cand):
                # Shortening long names made two of them the same: one at a time.
                return [self.claim(node, [n])[0] for n in names]
            if not any(self.taken(node, c) for c in cand):
                for c in cand:
                    node.names[c.casefold()] = "file"
                return cand
            k += 1
