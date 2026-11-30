"""File access rules, enforced in one place.

* :class:`SourceReader` is the only way the app reads files on source drives. It can
  only open files read-only, refuses anything that isn't a regular file (so a FIFO can
  never block a scan), and tells the kernel the data won't be needed again so a scan
  doesn't flood the page cache.
* :class:`ConfinedWriter` is the only way the app writes files. Each writer is bound to
  one root (the catalog's data directory, or the destination) and refuses any path that
  resolves outside it, or any root that overlaps a source mount.

A test (``tests/test_safety_static.py``) fails the build if any other module opens a
file for writing.
"""

from __future__ import annotations

import errno
import os
import stat
import tempfile
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

from archivist.util import CHUNK, PARTIAL_SPAN

_HAS_FADVISE = hasattr(os, "posix_fadvise")


class UnsafePathError(PermissionError):
    pass


class NotRegularFileError(OSError):
    def __init__(self, path):
        super().__init__(errno.EINVAL, "not a regular file", path)


def _is_within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath([path, root]) == root
    except ValueError:
        return False


class SourceReader:
    """Read-only access to files under the given mount roots."""

    def __init__(self, roots: list[str | os.PathLike | bytes]):
        self.roots = [os.fsencode(os.path.normpath(os.fsdecode(r))) for r in roots]

    def _check(self, path: bytes) -> bytes:
        path = os.fsencode(path)
        norm = os.path.normpath(path)
        if not any(_is_within(norm, r) for r in self.roots):
            raise UnsafePathError(f"{os.fsdecode(path)!r} is outside the source mounts")
        return norm

    def open(self, path: bytes | str) -> int:
        """Open a regular file read-only and return the descriptor.

        ``O_NONBLOCK`` makes opening a FIFO return immediately instead of hanging,
        and the ``fstat`` check then refuses it.
        """
        norm = self._check(path)
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(norm, flags)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise NotRegularFileError(os.fsdecode(norm))
            os.set_blocking(fd, True)
            if _HAS_FADVISE:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_SEQUENTIAL)
        except BaseException:
            os.close(fd)
            raise
        return fd

    @staticmethod
    def done_with(fd: int) -> None:
        if _HAS_FADVISE:
            try:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            except OSError:
                pass
        os.close(fd)

    def read_chunks(self, path: bytes | str, chunk: int = CHUNK,
                    on_read: Callable[[int], None] | None = None) -> Iterator[bytes]:
        fd = self.open(path)
        try:
            while True:
                buf = os.read(fd, chunk)
                if not buf:
                    break
                if on_read:
                    on_read(len(buf))
                yield buf
        finally:
            self.done_with(fd)

    def read_head_tail(self, path: bytes | str, size: int) -> tuple[bytes, bytes]:
        """First min(size, 64 KiB) bytes and the last 64 KiB after that (see util.partial_hash)."""
        fd = self.open(path)
        try:
            head = os.pread(fd, min(size, PARTIAL_SPAN), 0)
            tail_len = min(max(size - len(head), 0), PARTIAL_SPAN)
            tail = os.pread(fd, tail_len, size - tail_len) if tail_len else b""
            return head, tail
        finally:
            self.done_with(fd)

    def read_small(self, path: bytes | str, limit: int = 1 << 20) -> bytes:
        fd = self.open(path)
        try:
            return os.read(fd, limit)
        finally:
            self.done_with(fd)


def ensure_dir(path: str | os.PathLike, forbidden: list[str | os.PathLike] = ()) -> Path:
    """Create one of the app's own folders (data, cache, backups), never inside a source area."""
    real = os.path.realpath(path)
    for f in forbidden:
        fr = os.path.realpath(f)
        if _is_within(real, fr):
            raise UnsafePathError(f"{real!r} is inside the source area {fr!r}")
    os.makedirs(real, exist_ok=True)
    return Path(real)


class ConfinedWriter:
    """Writes files only inside ``root``; refuses roots that overlap a source mount."""

    def __init__(self, root: str | os.PathLike, forbidden: list[str | os.PathLike] = ()):
        self.root = os.path.realpath(root)
        for f in forbidden:
            fr = os.path.realpath(f)
            if _is_within(self.root, fr) or _is_within(fr, self.root):
                raise UnsafePathError(f"writer root {self.root!r} overlaps source area {fr!r}")

    def resolve(self, path: str | os.PathLike) -> Path:
        p = Path(path)
        if not p.is_absolute():
            p = Path(self.root) / p
        parent = os.path.realpath(p.parent)
        full = os.path.join(parent, p.name)
        if not _is_within(full, self.root) or p.name in ("", ".", ".."):
            raise UnsafePathError(f"{str(path)!r} is outside {self.root!r}")
        return Path(full)

    def makedirs(self, path: str | os.PathLike) -> Path:
        p = Path(path) if Path(path).is_absolute() else Path(self.root) / path
        real = os.path.realpath(p)
        if not _is_within(real, self.root):
            raise UnsafePathError(f"{str(path)!r} is outside {self.root!r}")
        os.makedirs(real, exist_ok=True)
        return Path(real)

    def open_temp(self, final: str | os.PathLike) -> tuple[BinaryIO, Path]:
        """A temporary file next to ``final``; finish with :meth:`commit`."""
        target = self.resolve(final)
        self.makedirs(target.parent)
        fd, tmp = tempfile.mkstemp(prefix=".archivist-partial-", dir=target.parent)
        return os.fdopen(fd, "wb"), Path(tmp)

    def commit(self, fh: BinaryIO, tmp: Path, final: str | os.PathLike, sync: bool = True) -> Path:
        """fsync the data, rename into place, fsync the directory.

        ``sync=False`` skips the fsyncs, for files that can be recreated (previews, staging).
        """
        target = self.resolve(final)
        fh.flush()
        if sync:
            os.fsync(fh.fileno())
        fh.close()
        os.replace(tmp, target)
        if sync:
            dfd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        return target

    def write_with(self, final: str | os.PathLike, fill: Callable[[BinaryIO], None]) -> Path:
        """Write via ``fill(fh)`` to a temporary file, then commit; the temp file never lingers."""
        fh, tmp = self.open_temp(final)
        try:
            fill(fh)
            return self.commit(fh, tmp, final)
        except BaseException:
            fh.close()
            tmp.unlink(missing_ok=True)
            raise

    def write_atomic(self, final: str | os.PathLike, data: bytes, sync: bool = True) -> Path:
        fh, tmp = self.open_temp(final)
        try:
            fh.write(data)
            return self.commit(fh, tmp, final, sync=sync)
        except BaseException:
            fh.close()
            tmp.unlink(missing_ok=True)
            raise

    def copy_from(self, src: BinaryIO, final: str | os.PathLike, chunk: int = CHUNK) -> Path:
        fh, tmp = self.open_temp(final)
        try:
            while True:
                buf = src.read(chunk)
                if not buf:
                    break
                fh.write(buf)
            return self.commit(fh, tmp, final)
        except BaseException:
            fh.close()
            tmp.unlink(missing_ok=True)
            raise

    def remove(self, path: str | os.PathLike) -> None:
        self.resolve(path).unlink(missing_ok=True)

    def clear(self, sub: str = "", remove_root: bool = False) -> int:
        """Delete every file under ``sub`` (the app's own scratch folders only).

        ``remove_root`` also removes the writer's own (now empty) root folder.
        """
        top = Path(self.makedirs(sub)) if sub else Path(self.root)
        n = 0
        for dirpath, dirnames, filenames in os.walk(top, topdown=False):
            for name in filenames:
                self.remove(Path(dirpath) / name)
                n += 1
            for name in dirnames:
                full = self.resolve(Path(dirpath) / name)
                try:
                    full.rmdir()
                except OSError:
                    pass
        if remove_root and not sub:
            try:
                os.rmdir(self.root)
            except OSError:
                pass
        return n

    def list(self, sub: str = "") -> list[Path]:
        d = self.makedirs(sub) if sub else Path(self.root)
        return sorted(d.iterdir())
