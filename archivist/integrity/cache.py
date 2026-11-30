"""Thumbnails, previews and audio clips, stored on the SSD by content hash.

``cache/thumbs/ab/abcdef….jpg`` (256 px), ``cache/previews/ab/abcdef….jpg`` (1600 px) and
``cache/clips/ab/abcdef….mp3`` (30 s). Every copy of the same file shares them, and they
can all be recreated from the drives, so they're written without fsync.

The large previews are capped (a setting, 60 GB by default). When the cache is full,
previews of healthy files are removed first, oldest first; thumbnails, clips and the
previews of damaged or doubtful files are kept, since those are what you review.
"""

from __future__ import annotations

import os
from pathlib import Path

from archivist.config import Config
from archivist.safety.io import ConfinedWriter, ensure_dir

KINDS = {"thumb": ("thumbs", ".jpg", "image/jpeg"), "preview": ("previews", ".jpg", "image/jpeg"),
         "clip": ("clips", ".mp3", "audio/mpeg")}
FLAG = {"thumb": "has_thumb", "preview": "has_preview", "clip": "has_clip"}


class PreviewCache:
    def __init__(self, cfg: Config):
        self.root = ensure_dir(cfg.cache_dir, forbidden=[cfg.source_root])
        self.writer = ConfinedWriter(self.root, forbidden=[cfg.source_root])

    @staticmethod
    def rel(hexdigest: str, kind: str) -> str:
        folder, ext, _ = KINDS[kind]
        return f"{folder}/{hexdigest[:2]}/{hexdigest}{ext}"

    def path(self, hexdigest: str, kind: str) -> Path:
        return self.root / self.rel(hexdigest, kind)

    def put(self, hexdigest: str, kind: str, data: bytes) -> None:
        self.writer.write_atomic(self.rel(hexdigest, kind), data, sync=False)

    def store(self, hexdigest: str, result) -> dict:
        """Write a check result's previews; returns the content flags to set."""
        flags = {}
        for kind, data in (("thumb", result.thumb), ("preview", result.preview), ("clip", result.clip)):
            if data:
                self.put(hexdigest, kind, data)
                flags[FLAG[kind]] = 1
        return flags

    def usage(self, kind: str = "preview") -> tuple[int, list[tuple[float, int, Path]]]:
        folder = self.root / KINDS[kind][0]
        total, files = 0, []
        if not folder.is_dir():
            return 0, files
        for dirpath, _, names in os.walk(folder):
            for n in names:
                p = Path(dirpath) / n
                try:
                    st = p.stat()
                except OSError:
                    continue
                total += st.st_size
                files.append((st.st_mtime, st.st_size, p))
        return total, files

    def enforce_cap(self, conn, cap_bytes: int) -> int:
        """Remove previews until the cache is under its cap. Returns how many were removed."""
        total, files = self.usage("preview")
        if total <= cap_bytes:
            return 0
        target = int(cap_bytes * 0.9)
        digests = [_unhex(p.stem) for _, _, p in files]
        keep = set()
        for i in range(0, len(digests), 500):
            chunk = [d for d in digests[i:i + 500] if d]
            marks = ",".join("?" * len(chunk))
            for (d,) in conn.execute(f"SELECT blake3 FROM content WHERE health IN ('corrupt','suspect') "
                                     f"AND blake3 IN ({marks})", chunk):
                keep.add(d.hex())
        removed = []
        for _, size, p in sorted((f for f in files if f[2].stem not in keep), key=lambda f: f[0]):
            if total <= target:
                break
            self.writer.remove(p)
            total -= size
            removed.append(p.stem)
        for i in range(0, len(removed), 500):
            chunk = [d for d in map(_unhex, removed[i:i + 500]) if d]
            conn.execute(f"UPDATE content SET has_preview=0 WHERE blake3 IN ({','.join('?' * len(chunk))})", chunk)
        return len(removed)


def _unhex(h: str) -> bytes | None:
    try:
        return bytes.fromhex(h)
    except ValueError:
        return None
