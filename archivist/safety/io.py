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


PARTIAL_PREFIX = ".archivist-partial-"
# Filesystems that can't make hard links; there a plain rename after an existence check
# stands in for the atomic no-clobber link (Archivist is the only writer on the destination).
_NO_LINK = {errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EMLINK, errno.EXDEV}


def fs_space(path) -> tuple[int, int]:
    """(bytes free, size) of the filesystem at ``path``. Raises OSError."""
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize


class DestWriter(ConfinedWriter):
    """Writes the archive.

    Every file is written to a partial name in its folder first
    (``.archivist-partial-<tag>``), given its date and synced to disk; the copy job reads it
    back and only then gives it its real name. That never replaces anything: a file
    already at that name is left alone and :class:`FileExistsError` is raised. Reading
    back asks the kernel to drop its cached pages first, so the bytes come from the disk.
    Nothing is written once the archive's folder is no longer on the disk it was on.

    ``dev`` is the device the disk was mounted as (``attached_device.mount_dev``): a folder
    that isn't on it any more (a mount that went away leaves an empty folder on the system
    disk) gets no writer at all.
    """

    def __init__(self, root: str | os.PathLike, forbidden: list[str | os.PathLike] = (), dev: int | None = None):
        super().__init__(root, forbidden)
        self._made: set[str] = set()
        self.dev = os.stat(self.root).st_dev
        if dev is not None and self.dev != dev:
            raise OSError(errno.ENODEV, "the destination isn't mounted any more", self.root)

    def check_mounted(self) -> None:
        """The archive's folder is still on the disk it was on when the writer was made.

        When a drive is unplugged its mount folder can be left behind as an ordinary empty
        folder on the system disk; nothing is ever written there.
        """
        try:
            dev = os.stat(self.root).st_dev
        except OSError as e:
            raise OSError(errno.ENODEV, f"the destination isn't there any more ({e.strerror})", self.root) from None
        if dev != self.dev:
            raise OSError(errno.ENODEV, "the destination isn't mounted any more", self.root)

    def makedirs(self, path: str | os.PathLike) -> Path:
        self.check_mounted()
        return super().makedirs(path)

    def partial_path(self, final: str | os.PathLike, tag: str | int) -> Path:
        return self.resolve(final).parent / f"{PARTIAL_PREFIX}{tag}"

    def open_partial(self, final: str | os.PathLike, tag: str | int) -> tuple[int, Path]:
        self.check_mounted()
        target = self.resolve(final)
        parent = str(target.parent)
        if parent not in self._made:
            self.makedirs(target.parent)
            self._made.add(parent)
        tmp = target.parent / f"{PARTIAL_PREFIX}{tag}"
        try:
            os.unlink(tmp)                  # left over from a copy that was cut short
        except FileNotFoundError:
            pass
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC | os.O_NOFOLLOW, 0o644)
        return fd, tmp

    @staticmethod
    def write(fd: int, data: bytes | memoryview) -> None:
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            view = view[n:]

    @staticmethod
    def seal(fd: int, mtime_ns: int | None = None) -> None:
        """Date the partial file, sync it to disk and close it."""
        try:
            if mtime_ns:
                os.utime(fd, ns=(mtime_ns, mtime_ns))
            os.fsync(fd)
        finally:
            os.close(fd)

    def place(self, tmp: Path, final: str | os.PathLike) -> Path:
        """Give a sealed partial file its name. Never replaces anything: if the name is taken,
        :class:`FileExistsError` is raised and the partial file stays where it is."""
        target = self.resolve(final)
        src = self.resolve(tmp)
        if not src.name.startswith(PARTIAL_PREFIX):
            raise UnsafePathError(f"{tmp} isn't a partial file")
        self.check_mounted()
        if str(target.parent) not in self._made:        # a quarantined copy moves to another folder
            self.makedirs(target.parent)
            self._made.add(str(target.parent))
        try:
            os.link(src, target)
        except FileExistsError:
            raise
        except OSError as e:
            if e.errno not in _NO_LINK:
                raise
            if os.path.lexists(target):
                raise FileExistsError(errno.EEXIST, "already exists", str(target)) from None
            os.rename(src, target)
            return target
        os.unlink(src)
        return target

    def replace_with(self, tmp: Path, final: str | os.PathLike) -> Path:
        """Give a sealed partial file a name, replacing what's there. Only for files the
        archive writes about itself (the README, the manifest), never for archived files."""
        target = self.resolve(final)
        src = self.resolve(tmp)
        if not src.name.startswith(PARTIAL_PREFIX):
            raise UnsafePathError(f"{tmp} isn't a partial file")
        self.check_mounted()
        self.makedirs(target.parent)
        os.replace(src, target)
        return target

    def move(self, src: str | os.PathLike, dst: str | os.PathLike) -> Path:
        """Move a file to another place in the archive (into _Archivist/superseded/, say).

        Never replaces anything: if ``dst`` is taken, :class:`FileExistsError` is raised and
        the file stays where it was. The new name is made first and the old one removed
        after, so a move cut short leaves the file under both names, never under neither;
        doing it again finishes it.
        """
        s = self.resolve(src)
        t = self.resolve(dst)
        self.check_mounted()
        self.makedirs(t.parent)
        try:
            os.link(s, t, follow_symlinks=False)
        except FileExistsError:
            if os.path.lexists(s) and os.path.samefile(s, t):
                os.unlink(s)                # moved before, but the old name was still there
                return t
            raise
        except OSError as e:
            if e.errno not in _NO_LINK:
                raise
            if os.path.lexists(t):
                raise FileExistsError(errno.EEXIST, "already exists", str(t)) from None
            os.rename(s, t)
            return t
        os.unlink(s)
        return t

    def drop_extra_name(self, old: str | os.PathLike, new: str | os.PathLike) -> bool:
        """A move cut short left a file under its old and its new name: remove the old name.
        Only when both names are the very same file, so nothing's content is lost."""
        o, n = self.resolve(old), self.resolve(new)
        if os.path.lexists(o) and os.path.lexists(n) and os.path.samefile(o, n):
            self.check_mounted()
            os.unlink(o)
            return True
        return False

    def remove_empty_dirs(self, sub: str) -> int:
        """Remove the folders under ``sub`` that hold nothing (``sub`` itself stays)."""
        top = self.resolve(sub)
        n = 0
        for dirpath, _dirnames, _filenames in os.walk(top, topdown=False):
            real = os.path.realpath(dirpath)
            if real == str(top) or not _is_within(real, self.root):
                continue
            try:
                os.rmdir(real)
                n += 1
            except OSError:
                pass
        return n

    def abort(self, fd: int | None, tmp: Path | None) -> None:
        """Throw away a partial file (a copy that failed before it got its name)."""
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if tmp is not None and Path(tmp).name.startswith(PARTIAL_PREFIX):
            try:
                os.unlink(self.resolve(tmp))
            except OSError:
                pass

    def sync_dirs(self, dirs) -> None:
        for d in dirs:
            real = os.path.realpath(d)
            if not _is_within(real, self.root):
                raise UnsafePathError(f"{d!r} is outside {self.root!r}")
            dfd = os.open(real, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)

    def _open_read(self, path: str | os.PathLike) -> int:
        fd = os.open(self.resolve(path), os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise NotRegularFileError(str(path))
            os.set_blocking(fd, True)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def evict(self, path: str | os.PathLike) -> None:
        """Ask the kernel to forget its cached copy of the file, so the next read is from disk."""
        if not _HAS_FADVISE:
            return
        fd = self._open_read(path)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)

    def read_chunks(self, path: str | os.PathLike, chunk: int = CHUNK) -> Iterator[bytes]:
        fd = self._open_read(path)
        try:
            if _HAS_FADVISE:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_SEQUENTIAL)
            while True:
                buf = os.read(fd, chunk)
                if not buf:
                    break
                yield buf
        finally:
            if _HAS_FADVISE:
                try:
                    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                except OSError:
                    pass
            os.close(fd)

    def names_in(self, folder: str | os.PathLike) -> list[str]:
        """The names in a folder of the archive ([] if it doesn't exist yet)."""
        p = Path(folder) if Path(folder).is_absolute() else Path(self.root) / folder
        real = os.path.realpath(p)
        if not _is_within(real, self.root):
            raise UnsafePathError(f"{str(folder)!r} is outside {self.root!r}")
        try:
            return os.listdir(real)
        except (FileNotFoundError, NotADirectoryError):
            return []

    def free_space(self) -> tuple[int, int]:
        """(bytes free, size) of the destination's filesystem."""
        return fs_space(self.root)

    def sweep_partials(self) -> int:
        """Remove partial files left by copies that were cut short (power cut, unplugged disk)."""
        n = 0
        for dirpath, _dirnames, filenames in os.walk(self.root):
            for name in filenames:
                if name.startswith(PARTIAL_PREFIX):
                    try:
                        os.unlink(self.resolve(os.path.join(dirpath, name)))
                        n += 1
                    except OSError:
                        pass
        return n
