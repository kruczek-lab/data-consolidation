"""Writing the tags a song lacked into its copy on the archive (Settings → Music → Write missing
tags into the archived songs): only the tags change, never the sound, and the same tags written
into the same bytes always give the same bytes."""

from __future__ import annotations

import io
import json
import subprocess

import pytest

from archivist import db
from archivist.archive import supersede
from archivist.integrity import av
from archivist.music import retag
from archivist.testdata import media

needs_ffmpeg = pytest.mark.skipif(not media.available() or not retag.available(), reason="needs ffmpeg and mutagen")

TAGS = {"title": "Quiet Harbour", "artist": "Lia Fenn", "album_artist": "Lia Fenn", "album": "Dusk Songs",
        "date": "2004", "genre": "Folk", "track": "3/10", "disc": "1/2", "compilation": "1"}


def _ogg(tmp_path, codec: str, ext: str) -> bytes:
    out = tmp_path / f"enc.{ext}"
    r = subprocess.run([av.FFMPEG, "-nostdin", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
                        "-c:a", codec, "-metadata", "title=Quiet Harbour", str(out)], capture_output=True)
    if r.returncode != 0:
        pytest.skip(f"ffmpeg can't encode {codec} here")
    return out.read_bytes()


@needs_ffmpeg
@pytest.mark.parametrize("enc,ext,lossless", [
    ("mp3", "mp3", False), ("m4a", "m4a", False), ("alac", "m4a", True), ("flac", "flac", True),
    ("libvorbis", "ogg", False), ("libopus", "opus", False)])
def test_only_the_tags_change(tmp_path, enc, ext, lossless):
    import mutagen
    if enc.startswith("lib"):
        data = _ogg(tmp_path, enc, ext)
    else:
        data = media.song(5, "retag", enc, seconds=4.0, tags=(("title", "Quiet Harbour"),))
    before = tmp_path / f"before.{ext}"
    before.write_bytes(data)
    out = retag.apply(data, ext, TAGS)
    assert out != data and retag.apply(data, ext, TAGS) == out        # the same every time
    after = tmp_path / f"after.{ext}"
    after.write_bytes(out)
    sound = av.sound_checksum(str(before), lossless)
    assert sound and av.sound_checksum(str(after), lossless) == sound
    f = mutagen.File(after, easy=True)
    assert f["title"] == ["Quiet Harbour"] and f["artist"] == ["Lia Fenn"] and f["album"] == ["Dusk Songs"]
    assert f["date"] == ["2004"] and f["genre"] == ["Folk"]
    assert f["tracknumber"][0] in ("3/10", "3")
    assert before.read_bytes() == data                                 # what it was given is never changed


@needs_ffmpeg
def test_an_mp3_keeps_its_kind_of_tags(tmp_path):
    """Old players read ID3 version 2.3, newer ones 2.4: a file keeps the version it had, and a
    file with none gets 2.3, which every player reads."""
    from mutagen import id3
    data = media.song(5, "retag-v23", "mp3", seconds=3.0)
    assert data[:3] == b"ID3"                       # ffmpeg writes a tag of its own: cut it off
    size = 10 + sum((b & 0x7F) << (7 * (3 - i)) for i, b in enumerate(data[6:10]))
    plain = data[size:]
    with pytest.raises(id3.ID3NoHeaderError):
        id3.ID3(io.BytesIO(plain))
    assert id3.ID3(io.BytesIO(retag.apply(plain, "mp3", {"artist": "Lia Fenn"}))).version[:2] == (2, 3)
    buf = io.BytesIO(plain)
    t = id3.ID3()
    t.add(id3.TIT2(encoding=3, text=["Quiet Harbour"]))
    t.save(buf, v2_version=4)
    v24 = buf.getvalue()
    got = id3.ID3(io.BytesIO(retag.apply(v24, "mp3", {"artist": "Lia Fenn"})))
    assert got.version[:2] == (2, 4) and str(got["TIT2"]) == "Quiet Harbour" and str(got["TPE1"]) == "Lia Fenn"


def test_what_it_wont_tag():
    with pytest.raises(retag.RetagError):
        retag.apply(b"RIFF....WAVEfmt ", "wav", TAGS)
    with pytest.raises(retag.RetagError):
        retag.apply(b"not really a song", "flac", TAGS)
    with pytest.raises(retag.RetagError):
        retag.apply(b"OggS but not really", "ogg", TAGS)
    assert retag.can_tag("FLAC", 10) and not retag.can_tag("wav", 10) and not retag.can_tag("mp3", 0)
    assert not retag.can_tag("mp3", retag.MAX_BYTES + 1) and not retag.can_tag(None, 10)


def test_only_tags_are_written_not_a_file_name():
    borrowed = json.dumps({"artist": ["version", "Lia Fenn"], "name": ["version", "Lia Fenn - Low Lamps"],
                           "album": ["itunes", " "], "date": ["itunes_folder", 2004]})
    assert retag.tags_to_write(borrowed) == {"artist": "Lia Fenn", "date": "2004"}
    assert retag.tags_to_write(json.dumps({"name": ["version", "x"]})) is None
    assert retag.tags_to_write("not json") is None and retag.tags_to_write(None) is None
    assert retag.describe({"artist": "a", "date": "b", "track": "c"}) == "artist, year, track number"


def test_a_tagged_copy_counts_as_its_song_when_files_are_replaced(tmp_path):
    """A later plan moves a song elsewhere in the archive. Its new copy has tags written in, so
    its bytes differ from the old copy's: it's still the same song, so the old copy is set
    aside as a duplicate; and a song it replaces is set aside too."""
    conn = db.connect(tmp_path / "catalog.db")
    db.migrate(conn)
    conn.execute("PRAGMA foreign_keys=OFF")
    vid = conn.execute("INSERT INTO volume (label, role, fs_type, set_no, size_bytes, fs_bytes, created_at) "
                       "VALUES ('Archive', 'destination', 'ntfs', 1, 1000, 1000, 'now')").lastrowid
    song, worse = b"\x01" * 32, b"\x02" * 32
    for cid, blake in ((1, song), (2, worse)):
        conn.execute("INSERT INTO content (id, blake3, size, health) VALUES (?, ?, 10, 'healthy')", (cid, blake))
    conn.execute("INSERT INTO outcome (content_id, action, better_id, rule) VALUES (2, 'drop', 1, 'user')")
    pid = conn.execute("INSERT INTO plan (created_at, state, basis, settings) VALUES ('now', 'approved', '{}', '{}')"
                       ).lastrowid
    conn.execute("INSERT INTO plan_item (plan_id, dest_path, dest_dir, content_id, file_id, size, section, copy_state) "
                 "VALUES (?, 'Music/Lia Fenn/Dusk Songs/03 Quiet Harbour.mp3', 'Music/Lia Fenn/Dusk Songs', 1, 1, 12, "
                 "'music', 'done')", (pid,))

    def row(path, cid, blake, tags=None):
        return conn.execute("INSERT INTO archive_file (volume_id, dest_path, content_id, blake3, size, kind, copied_at, "
                            "verified_at, tags) VALUES (?, ?, ?, ?, 10, 'copy', 'now', 'now', ?)",
                            (vid, path, cid, blake, tags)).lastrowid

    new = row("Music/Lia Fenn/Dusk Songs/03 Quiet Harbour.mp3", 1, b"\x09" * 32, json.dumps({"album": "Dusk Songs"}))
    old = row("Music/Unsorted/Track03.mp3", 1, song)
    replaced = row("Music/Unsorted/Quiet Harbour (low).mp3", 2, worse)
    found = {r["id"]: (why, by) for r, why, by in supersede.find(conn, vid, pid)}
    assert found == {old: ("duplicate", new), replaced: ("replaced", new)}
    conn.close()
