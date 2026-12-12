"""Copying onto an archive disk the way the second copy and repairs do (archive/transfer.py):
what happens when the disk goes away, or a file's bytes can't be read again, mid-batch."""

import os

import pytest
from blake3 import blake3

from archivist import db
from archivist.archive import disks, transfer
from archivist.archive.transfer import NotSame, Piece, Transfer
from archivist.jobs.context import JobContext, JobStopped
from archivist.jobs.queue import queue_job
from archivist.safety import io as safe_io
from archivist.util import now_iso


class Disk:
    def __init__(self, cfg, tmp_path):
        self.conn = db.open_catalog(cfg.db_path)
        self.root = tmp_path / "mirror-1"
        self.root.mkdir()
        now = now_iso()
        self.vid = self.conn.execute("INSERT INTO volume (label, role, created_at, set_no) "
                                     "VALUES ('Archive copy', 'mirror', ?, 1)", (now,)).lastrowid
        self.conn.execute("INSERT INTO attached_device (kname, dev_path, info, match_state, volume_id, mount_path, "
                          "first_seen, updated_at) VALUES ('sdy1', '/dev/sdy1', '{}', 'mirror', ?, ?, ?, ?)",
                          (self.vid, str(self.root), now, now))
        jid = queue_job(self.conn, "mirror", self.vid)
        self.ctx = JobContext(self.conn, db.fetch_one(self.conn, "SELECT * FROM job WHERE id=?", (jid,)), cfg, None)
        self.ctx.sleep = lambda s: None
        self.writer = safe_io.DestWriter(self.root)
        self.t = Transfer(self.ctx, disks.by_volume(self.conn, self.vid), self.writer)
        self.recorded: list[str] = []

    def piece(self, name: str, data: bytes, read=None) -> Piece:
        return Piece(target=f"Files/{name}", size=len(data), expect=blake3(data).digest(), mtime_ns=None,
                     read=read or (lambda: iter([data])), shown=name,
                     on_done=lambda p, where: self.recorded.append(where))


@pytest.fixture
def disk(cfg, tmp_path, monkeypatch):
    monkeypatch.setattr(Transfer, "_check_space", lambda self, size: None)
    d = Disk(cfg, tmp_path)
    yield d
    d.conn.close()


def _reads_back(monkeypatch, on_read):
    """Call ``on_read(n, path)`` before the n-th read-back of a partial file."""
    real = safe_io.DestWriter.read_chunks
    n = {"reads": 0}

    def read_chunks(self, path, chunk=safe_io.CHUNK):
        if safe_io.PARTIAL_PREFIX in str(path):
            n["reads"] += 1
            on_read(n["reads"], path)
        return real(self, path, chunk)

    monkeypatch.setattr(safe_io.DestWriter, "read_chunks", read_chunks)


def test_a_disk_unplugged_while_reading_back_is_a_disconnect_not_bad_copies(disk, monkeypatch):
    monkeypatch.setattr(transfer, "BATCH_FILES", 5)

    def unplug(n, path):
        if n == 2:
            os.rename(disk.root, disk.root.with_name("gone"))     # the mount folder is gone with the disk

    _reads_back(monkeypatch, unplug)
    with pytest.raises(JobStopped) as stop:
        for i in range(5):
            disk.t.write(disk.piece(f"{i}.jpg", b"photo %d" % i))
    assert stop.value.reason == "archive_disconnected", stop.value
    assert disk.t.verify_failures == 0
    assert not disk.conn.execute("SELECT 1 FROM event WHERE code='verify_failed'").fetchone()


def test_a_retry_that_fails_is_about_that_file_not_the_one_being_written(disk, monkeypatch):
    """A file that read back wrong is copied again when the batch is done. If its bytes can't be
    read right this time, that mustn't surface from the write of the file that filled the batch:
    its caller would blame (and mark as damaged) a file that was copied fine."""
    monkeypatch.setattr(transfer, "BATCH_FILES", 3)

    def corrupt(n, path):
        if n == 1:                              # the first file of the batch reads back wrong
            with open(path, "r+b") as fh:
                fh.write(b"X")

    _reads_back(monkeypatch, corrupt)
    tries = {"a": 0}

    def a_bytes():
        tries["a"] += 1
        return iter([b"song a" if tries["a"] == 1 else b"song ?"])  # its source changed since

    disk.t.write(disk.piece("a.mp3", b"song a", read=a_bytes))
    disk.t.write(disk.piece("b.mp3", b"song b"))
    disk.t.write(disk.piece("c.mp3", b"song c"))        # fills the batch: read back, a copied again
    disk.t.flush()
    assert tries["a"] == 2
    assert disk.recorded == ["Files/b.mp3", "Files/c.mp3"]
    assert sorted(os.listdir(disk.root / "Files")) == ["b.mp3", "c.mp3"]
    ev = disk.conn.execute("SELECT message FROM event WHERE code='copy_again_failed'").fetchone()
    assert ev and ev[0].startswith("a.mp3 didn't read back") and "tried again next time" in ev[0]
    # A file whose bytes aren't the recorded ones on its first write is still reported to its caller.
    with pytest.raises(NotSame):
        disk.t.write(disk.piece("d.mp3", b"song d", read=lambda: iter([b"song ?"])))
