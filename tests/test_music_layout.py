"""Phase 5, part 3: where songs are filed, and the playlists rebuilt to point at them."""

from __future__ import annotations

import hashlib
import json
import plistlib
from datetime import datetime

import pytest

from archivist import db, settings
from archivist.music import capture, layout, output, playlists as P


# ── a small catalog, built row by row ──────────────────────────────────────────
class Cat:
    def __init__(self, path):
        self.conn = db.connect(path / "catalog.db")
        db.migrate(self.conn)
        self.vols: dict[str, int] = {}
        self.dirs: dict[tuple, int] = {}

    def vol(self, label: str) -> int:
        if label not in self.vols:
            self.vols[label] = self.conn.execute(
                "INSERT INTO volume (label, created_at) VALUES (?, 'now')", (label,)).lastrowid
            self.dirs[(self.vols[label], "")] = self.conn.execute(
                "INSERT INTO dir (volume_id, parent_id, name_raw, name, path, path_raw, depth) "
                "VALUES (?, NULL, x'', '', '', x'', 0)", (self.vols[label],)).lastrowid
        return self.vols[label]

    def dir(self, vid: int, path: str) -> int:
        if (vid, path) not in self.dirs:
            parent, _, name = path.rpartition("/")
            self.dirs[(vid, path)] = self.conn.execute(
                "INSERT INTO dir (volume_id, parent_id, name_raw, name, path, path_raw, depth) VALUES (?,?,?,?,?,?,?)",
                (vid, self.dir(vid, parent), name.encode(), name, path, path.encode(), path.count("/") + 1)).lastrowid
        return self.dirs[(vid, path)]

    def file(self, label: str, rel: str, *, data: bytes | None = None, tags: dict | None = None,
             category: str | None = "music", kind: str = "audio", lossless: int = 0, bitrate: int = 192_000,
             width: int | None = None, height: int | None = None) -> tuple[int, int]:
        vid = self.vol(label)
        folder, _, name = rel.rpartition("/")
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        data = data if data is not None else f"{label}:{rel}".encode()
        digest = hashlib.sha256(data).digest()
        self.conn.execute("INSERT OR IGNORE INTO content (blake3, size, health) VALUES (?, ?, 'healthy')",
                          (digest, len(data)))
        cid = self.conn.execute("SELECT id FROM content WHERE blake3=?", (digest,)).fetchone()[0]
        fid = self.conn.execute(
            "INSERT INTO file (volume_id, dir_id, name_raw, name, ext, size, kind, content_id, hash_state, category) "
            "VALUES (?,?,?,?,?,?,?,?, 'full', ?)",
            (vid, self.dir(vid, folder), name.encode(), name, ext, len(data), kind, cid, category)).lastrowid
        if kind == "audio":
            t = tags or {}
            self.conn.execute(
                "INSERT OR IGNORE INTO audio_meta (content_id, codec, lossless, bitrate, duration_s, title, artist, "
                "album, album_artist, track, disc, date, genre, compilation) VALUES (?,?,?,?,200,?,?,?,?,?,?,?,?,?)",
                (cid, "flac" if lossless else "mp3", lossless, bitrate, t.get("title"), t.get("artist"),
                 t.get("album"), t.get("album_artist"), t.get("track"), t.get("disc"), t.get("date"),
                 t.get("genre"), t.get("compilation")))
        if width:
            self.conn.execute("INSERT OR IGNORE INTO image_meta (content_id, width, height) VALUES (?,?,?)",
                              (cid, width, height))
        return fid, cid

    def capture(self, label: str, rel: str, data: bytes, kind: str = "playlist") -> int:
        fid, cid = self.file(label, rel, data=data, category="files", kind="other")
        capture.store(self.conn, cid, kind, data)
        return cid

    def place(self, cid: int) -> dict | None:
        return db.fetch_one(self.conn, "SELECT * FROM music_place WHERE content_id=?", (cid,))

    def path(self, cid: int) -> str | None:
        p = self.place(cid)
        return f"{p['folder']}/{p['name']}" if p else None

    def build(self) -> dict:
        P.read_all(self.conn)
        return layout.build(self.conn)


@pytest.fixture
def cat(tmp_path):
    c = Cat(tmp_path)
    yield c
    c.conn.close()


def album(c: Cat, label: str, folder: str, artist: str, name: str, titles: list[str], **extra) -> list[int]:
    out = []
    for i, t in enumerate(titles, 1):
        tags = {"artist": artist, "album": name, "title": t, "track": f"{i}/{len(titles)}", **extra}
        out.append(c.file(label, f"{folder}/{i:02d} {t}.mp3", tags=tags)[1])
    return out


# ── reading playlists ──────────────────────────────────────────────────────────
def test_m3u_with_titles_in_the_windows_code_page():
    text = "#EXTM3U\r\n#EXTINF:215,Marta Reyes - Señal\r\nC:\\Música\\Señal.mp3\r\n\r\n# comment\r\nnext.mp3\r\n"
    p = P.parse(text.encode("cp1252"), "m3u")
    assert [e.raw for e in p.entries] == ["C:\\Música\\Señal.mp3", "next.mp3"]
    assert (p.entries[0].artist, p.entries[0].title) == ("Marta Reyes", "Señal")
    assert P.parse(b"\xef\xbb\xbf#EXTM3U\n#PLAYLIST:Road trip\na.mp3\n", "m3u8").title == "Road trip"


def test_pls_wpl_asx_and_xspf():
    pls = b"[playlist]\nFile2=b.mp3\nFile1=a.mp3\nTitle1=Artist - A\nNumberOfEntries=2\n"
    assert [e.raw for e in P.parse(pls, "pls").entries] == ["a.mp3", "b.mp3"]
    wpl = (b'<?wpl version="1.0"?><smil><head><title>Mix</title></head><body><seq>'
           b'<media src="..\\Music\\Tom &amp; Jerry\\01 Song.wma"/><media src="x.mp3"/></seq></body></smil>')
    p = P.parse(wpl, "wpl")
    assert p.title == "Mix" and p.entries[0].raw == "..\\Music\\Tom & Jerry\\01 Song.wma"
    asx = b'<ASX version="3.0"><ENTRY><TITLE>One</TITLE><REF HREF="C:\\a & b\\1.mp3"/></ENTRY></ASX>'
    assert [e.raw for e in P.parse(asx, "asx").entries] == ["C:\\a & b\\1.mp3"]       # not quite XML
    xspf = (b'<playlist xmlns="http://xspf.org/ns/0/"><title>X</title><trackList><track>'
            b'<location>file:///C:/Music/My%20Song.mp3</location><creator>A</creator><title>T</title>'
            b'</track></trackList></playlist>')
    p = P.parse(xspf, "xspf")
    assert p.title == "X" and p.entries[0].raw.endswith("My%20Song.mp3") and p.entries[0].hint == "A - T"


def test_xml_with_entities_is_not_read():
    bomb = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]><smil><media src="&a;"/></smil>'
    with pytest.raises(P.Unreadable):
        P.parse(bomb, "wpl")


def itunes_xml(tracks: list[dict], lists: list[dict]) -> bytes:
    return plistlib.dumps({"Major Version": 1, "Tracks": {str(t["Track ID"]): t for t in tracks},
                           "Playlists": lists}, fmt=plistlib.FMT_XML)


def test_itunes_library_songs_and_playlists():
    tracks = [{"Track ID": 10, "Name": "Song", "Artist": "A", "Album": "B", "Year": 1999, "Rating": 80,
               "Play Count": 12, "Date Added": datetime(2008, 1, 2, 3, 4, 5),
               "Location": "file://localhost/C:/Users/Bob/Music/iTunes/iTunes%20Music/A/B/01%20Song.wav"},
              {"Track ID": 11, "Name": "Other", "Rating": 60, "Rating Computed": True, "Location": ""}]
    lists = [{"Name": "Library", "Master": True, "Playlist Items": [{"Track ID": 10}]},
             {"Name": "Music", "Distinguished Kind": 4, "Playlist Items": [{"Track ID": 10}]},
             {"Name": "Folder", "Folder": True, "Playlist Items": [{"Track ID": 10}]},
             {"Name": "Empty", "Playlist Items": []},
             {"Name": "Top 25 Most Played", "Smart Info": b"x", "Playlist Items": [{"Track ID": 10}]},
             {"Name": "Mine", "Playlist Persistent ID": "ABC", "Playlist Items": [{"Track ID": 11}, {"Track ID": 10}]}]
    songs, pls = P.parse_itunes(itunes_xml(tracks, lists))
    s = next(t for t in songs if t.track_id == 10)
    assert (s.name, s.rating, s.play_count, s.year, s.date_added) == ("Song", 80, 12, 1999, "2008-01-02 03:04:05")
    assert next(t for t in songs if t.track_id == 11).rating is None        # worked out from the album, not given
    assert [(p.name, p.smart, p.track_ids) for p in pls] == [("Top 25 Most Played", True, [10]),
                                                              ("Mine", False, [11, 10])]
    with pytest.raises(P.Unreadable):
        P.parse_itunes(b"<plist><dict><key>Tracks</key>")


@pytest.mark.parametrize("raw, base, parts, relative", [
    ("C:\\Users\\Bob\\Music\\a.mp3", [], ["Users", "Bob", "Music", "a.mp3"], False),
    ("file://localhost/C:/My%20Music/a.mp3", [], ["My Music", "a.mp3"], False),
    ("file:///Users/bob/Music/a.m4a", [], ["Users", "bob", "Music", "a.m4a"], False),
    ("..\\Music\\a.mp3", ["Lists", "2010"], ["Lists", "Music", "a.mp3"], True),
    ("a.mp3", ["Lists"], ["Lists", "a.mp3"], True),
    ("\\\\server\\share\\Music\\a.mp3", [], ["Music", "a.mp3"], False),
    ("/Volumes/Backup/Music/a.mp3", [], ["Music", "a.mp3"], False),
    ("http://radio.example/stream", [], None, False),
])
def test_where_entries_point(raw, base, parts, relative):
    assert P.path_parts(raw, base) == (parts, relative)


def test_entries_are_found_by_path_then_by_the_end_of_their_path_then_by_tags(cat):
    _, here = cat.file("Old PC", "Music/Radiohead/OK Computer/01 Airbag.mp3", tags={"artist": "Radiohead",
                                                                                   "title": "Airbag"})
    _, other = cat.file("Backup", "Stuff/Music/Radiohead/OK Computer/01 Airbag.mp3", data=b"other",
                        tags={"artist": "Radiohead", "title": "Airbag"})
    _, track1 = cat.file("Backup", "Misc/Track 01.mp3", tags={})
    cat.file("Backup", "Other/Track 01.mp3", data=b"t1b", tags={})
    _, unique = cat.file("Backup", "Misc/Lucky Star.mp3", tags={"artist": "Madonna", "title": "Lucky Star"})
    f = P.Finder(cat.conn)
    vol = cat.vols["Old PC"]
    assert f.find("..\\Music\\Radiohead\\OK Computer\\01 Airbag.mp3", volume_id=vol, base=["Lists"]).content_id == here
    # On another drive, the copy on the playlist's own drive wins a tie.
    assert f.find("D:\\Music\\Radiohead\\OK Computer\\01 Airbag.mp3", volume_id=vol).how == "path"
    hit = f.find("D:\\Users\\Bob\\Music\\Radiohead\\OK Computer\\01 Airbag.mp3", volume_id=vol)
    assert (hit.content_id, hit.how, hit.status) == (here, "suffix", "found")
    # Two different files match equally well, neither on the playlist's drive.
    hit = f.find("E:\\Music\\Radiohead\\OK Computer\\01 Airbag.mp3", volume_id=None)
    assert hit.status == "ambiguous" and hit.content_id in (here, other)
    # A meaningless name alone isn't enough; a meaningful one that only one file has is.
    assert f.find("X:\\Elsewhere\\Track 01.mp3").status == "missing"
    assert f.find("X:\\Elsewhere\\Lucky Star.mp3").content_id == unique
    hit = f.find("gone.mp3", artist="Madonna", title="lucky star")
    assert (hit.content_id, hit.how) == (unique, "tags")
    assert f.find("http://example/stream.mp3").status == "stream"


# ── filing songs ───────────────────────────────────────────────────────────────
def test_albums_discs_and_years(cat):
    ids = album(cat, "Drive A", "Music/Radiohead/OK Computer", "Radiohead", "OK Computer", ["Airbag", "Paranoid Android"],
                date="1997-05-21")
    two = [cat.file("Drive A", f"Music/Wall/CD{d}/0{t} Song {d}{t}.mp3",
                    tags={"artist": "Pink Floyd", "album": "The Wall", "title": f"Song {d}{t}", "track": str(t),
                          "disc": f"{d}/2", "date": "1979"})[1] for d in (1, 2) for t in (1, 2)]
    s = cat.build()
    assert cat.path(ids[0]) == "Radiohead/OK Computer (1997)/01 - Airbag.mp3"
    assert cat.path(two[2]) == "Pink Floyd/The Wall (1979)/2-01 - Song 21.mp3"
    assert (s["songs"], s["albums"], s["artists"], s["unsorted"]) == (6, 2, 2, 0)


def test_the_same_album_from_two_drives_is_one_folder(cat):
    a = cat.file("A", "My Music/radiohead/ok computer/01.mp3",
                 tags={"artist": "radiohead", "album": "OK computer", "title": "Airbag", "track": "1"})[1]
    b = cat.file("B", "Music/Radiohead/OK Computer/02.mp3",
                 tags={"artist": "Radiohead", "album": "OK Computer", "title": "Paranoid Android", "track": "2",
                       "date": "1997"})[1]
    c = cat.file("B", "Music/Radiohead/OK Computer/03.mp3",
                 tags={"artist": "Radiohead", "album": "OK Computer", "title": "Subterranean", "track": "3",
                       "date": "1997"})[1]
    cat.build()
    assert {cat.place(x)["folder"] for x in (a, b, c)} == {"Radiohead/OK Computer (1997)"}


def test_two_editions_with_overlapping_tracks_get_a_folder_each(cat):
    old = album(cat, "A", "1997", "Radiohead", "OK Computer", ["Airbag", "Paranoid Android"], date="1997")
    new = album(cat, "A", "2009", "Radiohead", "OK Computer", ["Airbag", "Paranoid Android"], date="2009")
    cat.build()
    assert cat.place(old[0])["folder"] == "Radiohead/OK Computer (1997)"
    assert cat.place(new[0])["folder"] == "Radiohead/OK Computer (2009)"


def test_compilations(cat):
    flagged = cat.file("A", "Music/Now 45/01.mp3", tags={"artist": "X", "album": "Now 45", "title": "One",
                                                        "track": "1", "compilation": "1"})[1]
    va = cat.file("A", "Music/Hits/01.mp3", tags={"artist": "Y", "album_artist": "Various Artists",
                                                 "album": "Hits", "title": "Two", "track": "1"})[1]
    many = [cat.file("A", f"Music/Mix/{i}.mp3", tags={"artist": a, "album": "Summer Mix", "title": f"T{i}",
                                                     "track": str(i)})[1] for i, a in enumerate("PQRS", 1)]
    # One artist with guests isn't a compilation.
    feat = [cat.file("A", f"Music/Guests/{i}.mp3", tags={"artist": a, "album": "Guests", "title": f"G{i}",
                                                        "track": str(i)})[1]
            for i, a in enumerate(["Moby", "Moby feat. Gwen", "Moby ft. Ann", "Moby"], 1)]
    s = cat.build()
    assert cat.path(flagged) == "Compilations/Now 45/01 - X - One.mp3"
    assert cat.path(va) == "Compilations/Hits/01 - Y - Two.mp3"
    assert cat.path(many[2]) == "Compilations/Summer Mix/03 - R - T3.mp3"
    assert {cat.place(x)["folder"] for x in feat} == {"Moby/Guests"}
    assert cat.place(feat[1])["artist"] == "Moby feat. Gwen"
    assert s["compilations"] == 3


def test_songs_without_enough_tags(cat):
    loose = cat.file("A", "Misc/song.mp3", tags={"artist": "Madonna", "title": "Lucky Star"})[1]
    bare = cat.file("Old Laptop", "Downloads/Music stuff/track01.mp3", tags={})[1]
    unknown = cat.file("A", "WMP/Unknown Artist/Unknown Album (3-4-2008 10-22-01 PM)/01 Track 1.wma",
                       tags={"artist": "Unknown Artist", "album": "Unknown Album (3/4/2008 10:22:01 PM)",
                             "title": "Track 1"})[1]
    no_title = cat.file("A", "Music/Beck/Odelay/05 Where It's At.mp3",
                        tags={"artist": "Beck", "album": "Odelay", "track": "5"})[1]
    s = cat.build()
    assert cat.path(loose) == "Madonna/Unknown Album/Lucky Star.mp3"
    assert cat.path(bare) == "_Unsorted/Old Laptop/Downloads/Music stuff/track01.mp3"
    assert cat.place(bare)["note"] == "no tags"
    assert cat.path(unknown).startswith("_Unsorted/A/WMP/")
    assert cat.path(no_title) == "Beck/Odelay/05 - Where It's At.mp3"
    assert "title from its file name" in cat.place(no_title)["note"]
    assert (s["loose"], s["unsorted"], s["unsorted_folders"]) == (1, 2, 2)


def test_tags_from_an_old_itunes_library_and_from_itunes_folders(cat):
    wav = cat.file("Old PC", "Users/Bob/Music/iTunes/iTunes Music/Sade/Diamond Life/01 Smooth Operator.wav",
                   tags={})[1]
    folder_only = cat.file("Old PC", "Users/Bob/Music/iTunes/iTunes Music/Compilations/Now 12/1-03 Song.m4a",
                           tags={})[1]
    lib = itunes_xml([{"Track ID": 1, "Name": "Smooth Operator", "Artist": "Sade", "Album": "Diamond Life",
                       "Year": 1984, "Track Number": 1, "Play Count": 40, "Rating": 100,
                       "Location": "file://localhost/C:/Users/Bob/Music/iTunes/iTunes%20Music/Sade/Diamond%20Life/"
                                   "01%20Smooth%20Operator.wav"}],
                     [{"Name": "Best", "Playlist Items": [{"Track ID": 1}]}])
    cat.capture("Old PC", "Users/Bob/Music/iTunes/iTunes Music Library.xml", lib, "itunes_xml")
    s = cat.build()
    assert cat.path(wav) == "Sade/Diamond Life (1984)/01 - Smooth Operator.wav"
    assert cat.place(wav)["tags_from"] == "itunes"
    assert cat.path(folder_only) == "Compilations/Now 12/03 - Song.m4a"
    assert cat.place(folder_only)["tags_from"] == "itunes_folder"
    assert (s["tags_from_itunes"], s["tags_from_folders"]) == (1, 1)
    row = cat.conn.execute("SELECT content_id, play_count, rating FROM library_track").fetchone()
    assert tuple(row) == (wav, 40, 100)


def _versions(cat, kept: int, other: int, kind: str = "transcode", confidence: str = "high", drop: bool = True):
    """``other`` is another version of ``kept``'s recording (left out for it, unless ``drop`` is False)."""
    a, b = sorted((kept, other))
    cat.conn.execute("INSERT INTO relation (a, b, kind, better, confidence) VALUES (?,?,?,?,?)",
                     (a, b, kind, kept, confidence))
    if drop:
        cat.conn.execute("INSERT INTO outcome (content_id, action, better_id, rule) VALUES (?, 'drop', ?, 'x')",
                         (other, kept))


NT_TAGS = {"artist": "Marta Reyes", "album": "Night Trains", "date": "2009", "genre": "Jazz"}


def test_a_kept_song_takes_the_tags_it_lacks_from_another_version(cat):
    """A FLAC rip with no tags is kept over a well-tagged MP3 of it: it's filed and named by
    the MP3's tags."""
    flac = cat.file("Laptop", "Rips/CD1/Track03.flac", tags={}, lossless=1)[1]
    mp3 = cat.file("Old PC", "Music/Marta Reyes/Night Trains/03 Signal Box.mp3",
                   tags={**NT_TAGS, "title": "Signal Box", "track": "3/4"})[1]
    _versions(cat, flac, mp3)
    s = cat.build()
    p = cat.place(flac)
    assert cat.path(flac) == "Marta Reyes/Night Trains (2009)/03 - Signal Box.flac"
    assert (p["tags_from"], p["tags_donor"]) == ("version", mp3)
    assert json.loads(p["borrowed"]) == {"title": ["version", "Signal Box"], "artist": ["version", "Marta Reyes"],
                                         "album": ["version", "Night Trains"], "date": ["version", "2009"],
                                         "genre": ["version", "Jazz"], "track": ["version", "3/4"]}
    assert cat.place(mp3) is None
    assert s["tags_from_versions"] == 1


def test_only_missing_tags_are_taken_and_all_from_one_version(cat):
    own = {"artist": "Marta Reyes", "title": "Arrivals"}
    flac = cat.file("Laptop", "Rips/arrivals.flac", tags=own, lossless=1)[1]
    sparse = cat.file("A", "m/arrivals.mp3", tags={"artist": "Marta Reyes", "title": "Arrivals", "date": "2010"})[1]
    full = cat.file("B", "m/03 Arrivals.mp3", tags={**NT_TAGS, "title": "ARRIVALS", "track": "3"})[1]
    _versions(cat, flac, sparse, kind="same_audio")
    _versions(cat, flac, full)
    cat.build()
    p = cat.place(flac)
    # The most complete version gives everything missing (its year, not the other's 2010); the
    # song's own title and artist stay as they are.
    assert cat.path(flac) == "Marta Reyes/Night Trains (2009)/03 - Arrivals.flac"
    assert (p["tags_from"], p["tags_donor"]) == ("file", full)
    assert set(json.loads(p["borrowed"])) == {"album", "date", "genre", "track"}


def test_tags_are_not_taken_from_a_version_that_disagrees_or_is_not_certain(cat):
    flac = cat.file("Laptop", "Rips/a.flac", tags={"artist": "Marta Reyes", "title": "Blue Platform"}, lossless=1)[1]
    other = cat.file("A", "m/b.mp3", tags={**NT_TAGS, "title": "Night Ferry", "track": "2"})[1]
    _versions(cat, flac, other)
    bare = cat.file("Laptop", "Rips/Track09.flac", tags={}, lossless=1)[1]
    maybe = cat.file("A", "m/09 Salt Air.mp3", tags={"artist": "The Lanterns", "album": "Harbour Lights",
                                                     "title": "Salt Air"})[1]
    _versions(cat, bare, maybe, confidence="medium", drop=False)
    remaster = cat.file("Laptop", "Rips/Track10.flac", data=b"remaster", tags={}, lossless=1)[1]
    original = cat.file("A", "m/10 Paper Moon.mp3", tags={"artist": "The Lanterns", "title": "Paper Moon"})[1]
    _versions(cat, remaster, original, kind="remaster", drop=False)
    cat.build()
    assert cat.path(flac) == "Marta Reyes/Unknown Album/Blue Platform.flac"
    assert cat.place(flac)["borrowed"] is None and "disagree" in cat.place(flac)["note"]
    assert cat.path(bare) == "_Unsorted/Laptop/Rips/Track09.flac" and cat.place(bare)["tags_donor"] is None
    assert cat.path(remaster) == "_Unsorted/Laptop/Rips/Track10.flac"


def test_an_untagged_song_is_named_after_a_version_whose_file_name_says_what_it_is(cat):
    flac = cat.file("Laptop", "Rips/CD2/Track05.flac", tags={}, lossless=1)[1]
    mp3 = cat.file("A", "Downloads/Marta Reyes - Last Stop.mp3", tags={})[1]
    _versions(cat, flac, mp3)
    s = cat.build()
    p = cat.place(flac)
    assert cat.path(flac) == "_Unsorted/Laptop/Rips/CD2/Marta Reyes - Last Stop.flac"
    assert p["tags_donor"] == mp3 and json.loads(p["borrowed"]) == {"name": ["version", "Marta Reyes - Last Stop.mp3"]}
    assert s["names_from_versions"] == 1


def test_your_choice_of_version_for_the_tags_wins(cat):
    flac = cat.file("Laptop", "Rips/Track01.flac", tags={"title": "Blue Platfrom"}, lossless=1)[1]
    a = cat.file("A", "m/01.mp3", tags={**NT_TAGS, "title": "Blue Platform", "track": "1"})[1]
    b = cat.file("B", "m/01 Blue Platform.mp3", tags={"artist": "M. Reyes", "title": "Blue Platform"})[1]
    _versions(cat, flac, a)
    _versions(cat, flac, b)
    cat.build()
    assert cat.place(flac)["borrowed"] is None          # the misspelt title disagrees with both
    cat.conn.execute("INSERT INTO tag_source (content_id, donor_id, ts) VALUES (?, ?, 'now')", (flac, a))
    cat.build()
    assert cat.path(flac) == "Marta Reyes/Night Trains (2009)/01 - Blue Platform.flac"
    assert cat.place(flac)["tags_donor"] == a
    cat.conn.execute("UPDATE tag_source SET donor_id=0")
    cat.build()
    assert cat.path(flac) == "_Unsorted/Laptop/Rips/Track01.flac" and cat.place(flac)["tags_donor"] is None


def test_a_version_that_is_kept_too_gives_nothing(cat):
    mp3 = cat.file("A", "Music/x/05 Last Stop.mp3", tags={**NT_TAGS, "title": "Last Stop", "track": "5"})[1]
    flac = cat.file("B", "Music/y/05 Last Stop.flac", tags={**NT_TAGS, "title": "Last Stop", "track": "5",
                                                            "album_artist": "Marta Reyes"}, lossless=1)[1]
    _versions(cat, flac, mp3, drop=False)          # both archived: each keeps its own tags
    cat.build()
    assert cat.place(mp3)["borrowed"] is None and cat.place(flac)["borrowed"] is None


def test_a_version_only_probably_the_same_gives_its_tags_once_you_leave_it_out(cat):
    """'Track03.flac' and '03 Signal Box.mp3' share no name, so they're only probably the same
    recording. Leaving the MP3 out for the rip in Review settles it."""
    flac = cat.file("Laptop", "Music/Rips/Track03.flac", tags={}, lossless=1)[1]
    mp3 = cat.file("Old PC", "Music/Marta Reyes/Night Trains/03 Signal Box.mp3",
                   tags={**NT_TAGS, "title": "Signal Box", "track": "3"})[1]
    _versions(cat, flac, mp3, confidence="medium", drop=False)
    cat.build()
    assert cat.path(flac) == "_Unsorted/Laptop/Music/Rips/Track03.flac"
    cat.conn.execute("INSERT INTO outcome (content_id, action, better_id, rule) VALUES (?, 'drop', ?, 'x')", (mp3, flac))
    cat.build()
    assert cat.path(flac) == "_Unsorted/Laptop/Music/Rips/Track03.flac"      # the rules' guess isn't enough
    cat.conn.execute("UPDATE outcome SET rule='user'")
    cat.build()
    assert cat.path(flac) == "Marta Reyes/Night Trains (2009)/03 - Signal Box.flac"


def test_choosing_the_version_for_the_tags_in_review(cat):
    from archivist.web import music as web_music, review
    flac = cat.file("Laptop", "Rips/CD1/Track03.flac", tags={}, lossless=1)[1]
    mp3 = cat.file("Old PC", "Music/Marta Reyes/Night Trains/03 Signal Box.mp3",
                   tags={**NT_TAGS, "title": "Signal Box", "track": "3"})[1]
    stray = cat.file("Old PC", "Music/other.mp3", tags={"title": "Other"})[1]
    _versions(cat, flac, mp3)
    gid = cat.conn.execute("INSERT INTO dgroup (kind, key, n_members) VALUES ('music', 'k', 2)").lastrowid
    for cid, role in ((flac, "best"), (mp3, "lower_quality")):
        cat.conn.execute("INSERT INTO dgroup_member (group_id, ref_type, ref_id, role) VALUES (?, 'content', ?, ?)",
                         (gid, cid, role))
    layout.ensure(cat.conn)                                      # the worker keeps it worked out
    card = review.group_card(cat.conn, gid)
    t = next(m for m in card["members"] if m["ref"] == f"content:{flac}")["tags"]
    assert t["archive_path"] == "Music/Marta Reyes/Night Trains (2009)/03 - Signal Box.flac" and t["current"]
    assert t["donor"] == mp3 and t["pick"] is None and "artist" in t["taken"]
    assert t["from_version"].startswith("title, artist, album, year, genre, track number from another version: ")
    assert t["from_version"].endswith("on Old PC · Music/Marta Reyes/Night Trains/03 Signal Box.mp3")
    assert next(m for m in card["members"] if m["ref"] == f"content:{mp3}")["tags"] is None   # left out
    song = web_music.search(cat.conn, "Signal")["songs"][0]
    assert song["from_version"] == t["from_version"] and song["tags_from"] is None

    web_music.set_tag_source(cat.conn, flac, 0)                   # its own tags only
    # The card never waits for the layout to be worked out again: it shows the last one, and says so.
    saved = layout.saved_key(cat.conn)
    card = review.group_card(cat.conn, gid)
    assert layout.saved_key(cat.conn) == saved
    t = next(m for m in card["members"] if m["ref"] == f"content:{flac}")["tags"]
    assert t["pick"] == 0 and not t["current"] and t["archive_path"].endswith("03 - Signal Box.flac")
    assert review.group_tags(cat.conn, gid)["current"] is False
    layout.ensure(cat.conn)                                      # the worker, once your choices pause
    got = review.group_tags(cat.conn, gid)
    assert got["current"] and got["tags"][f"content:{mp3}"] is None
    t = got["tags"][f"content:{flac}"]
    assert t["pick"] == 0 and t["donor"] is None and t["archive_path"] == "Music/_Unsorted/Laptop/Rips/CD1/Track03.flac"
    assert t == next(m for m in review.group_card(cat.conn, gid)["members"] if m["ref"] == f"content:{flac}")["tags"]
    web_music.set_tag_source(cat.conn, flac, None)                # automatic again
    assert cat.conn.execute("SELECT count(*) FROM tag_source").fetchone()[0] == 0
    layout.ensure(cat.conn)
    assert cat.path(flac) == "Marta Reyes/Night Trains (2009)/03 - Signal Box.flac"
    with pytest.raises(web_music.TagSourceError):
        web_music.set_tag_source(cat.conn, flac, stray)            # not a version of this song
    with pytest.raises(web_music.TagSourceError):
        web_music.set_tag_source(cat.conn, stray, flac)            # has no versions


def test_a_layout_saved_by_older_rules_is_worked_out_again(cat, monkeypatch):
    conn = cat.conn
    layout.ensure(conn)
    first = conn.execute("SELECT value FROM meta WHERE key='music_layout'").fetchone()[0]
    calls = []
    real = layout.build
    monkeypatch.setattr(layout, "build", lambda c, **kw: calls.append(1) or real(c, **kw))
    layout.ensure(conn)
    assert calls == []
    monkeypatch.setattr(layout, "RULES", layout.RULES + 1)
    layout.ensure(conn)
    assert calls == [1]
    assert conn.execute("SELECT value FROM meta WHERE key='music_layout'").fetchone()[0] != first


def test_playlist_entries_are_shown_as_plain_paths():
    assert output.readable("file:///Users/ann/Music/Nora%20Quill/03%20Tin%20Roof.flac") == \
        "/Users/ann/Music/Nora Quill/03 Tin Roof.flac"
    assert output.readable("file://localhost/C:/My%20Music/a.mp3") == "C:/My Music/a.mp3"
    assert output.readable("file:///D:/a%20b.mp3") == "D:/a b.mp3"
    assert output.readable("file://nas/share/x.mp3") == "//nas/share/x.mp3"
    assert output.readable("http://radio.example/a%20b") == "http://radio.example/a%20b"
    assert output.readable("..\\Music\\a%20b.mp3") == "..\\Music\\a%20b.mp3"


def test_names_are_safe_on_windows(cat):
    a = cat.file("A", "m/1.mp3", tags={"artist": "AC/DC", "album": "Who Made Who?", "title": "D.T.",
                                      "track": "2"})[1]
    b = cat.file("A", "m/2.mp3", tags={"artist": "CON", "album": "Live: at <Home>  ", "title": "Song...",
                                      "track": "1"})[1]
    long = cat.file("A", "m/3.mp3", tags={"artist": "Z", "album": "A" * 300, "title": "B" * 300})[1]
    nul = cat.file("A", "Music/NUL.mp3")[1]             # no tags: kept as it's named, as far as Windows allows
    cat.build()
    assert cat.path(a) == "AC_DC/Who Made Who_/02 - D.T.mp3"
    assert cat.path(b) == "CON_/Live_ at _Home_/01 - Song.mp3"
    assert cat.path(nul) == "_Unsorted/A/Music/NUL_.mp3"
    assert layout.clean_name("com1.tar.gz") == "com1_.tar.gz" and layout.clean_name("Console.mp3") == "Console.mp3"
    p = cat.place(long)
    assert len(p["folder"].split("/")[1]) == 100 and len(p["name"]) <= 124


def test_clashing_names_are_numbered_better_sounding_first(cat):
    low = cat.file("A", "x/1.mp3", tags={"artist": "A", "album": "B", "title": "C", "track": "1"}, bitrate=128_000)[1]
    high = cat.file("B", "y/1.mp3", data=b"high", tags={"artist": "A", "album": "B", "title": "C", "track": "1"},
                    bitrate=320_000)[1]
    s = cat.build()
    assert cat.path(high) == "A/B/01 - C.mp3" and cat.path(low) == "A/B/01 - C (2).mp3"
    assert s["numbered"] == 1


def test_a_flac_made_from_an_mp3_does_not_win_on_bit_rate(cat):
    """Decoded MP3 noise makes a FLAC made from it bigger than the CD rip: what decides is
    the sound, as measured (the cut-off of the MP3 it came from)."""
    tags = {"artist": "A", "album": "B", "title": "C", "track": "1"}
    real = cat.file("A", "x/1.flac", tags=tags, lossless=1, bitrate=570_000)[1]
    fake = cat.file("B", "y/1.flac", data=b"fake", tags=tags, lossless=1, bitrate=1_150_000)[1]
    cat.conn.execute("INSERT INTO audio_analysis (content_id, version, cutoff_hz) VALUES (?, 1, 16750)", (fake,))
    cat.build()
    assert cat.path(real) == "A/B/01 - C.flac" and cat.path(fake) == "A/B/01 - C (2).flac"


def test_what_is_left_out_or_quarantined_has_no_place(cat):
    gone = cat.file("A", "m/a.mp3", tags={"artist": "A", "album": "B", "title": "C"})[1]
    kept = cat.file("A", "m/b.flac", tags={"artist": "A", "album": "B", "title": "C"}, lossless=1)[1]
    bad = cat.file("A", "m/c.mp3", tags={"artist": "A", "album": "B", "title": "D"})[1]
    flagged = cat.file("A", "m/d.mp3", tags={"artist": "A", "album": "B", "title": "E"})[1]
    cat.conn.executemany("INSERT INTO outcome (content_id, action, better_id, rule) VALUES (?,?,?, 'x')",
                         [(gone, "drop", kept), (bad, "quarantine", None), (flagged, "keep_flagged", None)])
    cat.build()
    assert cat.place(gone) is None and cat.place(bad) is None
    assert cat.place(kept) and cat.place(flagged)


def test_cue_sheets_and_covers_travel_with_the_album(cat):
    img = cat.file("A", "Rips/Album/CDImage.flac", tags={"artist": "A", "album": "Live", "title": "Live"},
                   lossless=1)[1]
    cue = cat.capture("A", "Rips/Album/CDImage.cue", b'PERFORMER "A"\nFILE "CDImage.wav" WAVE\n  TRACK 01 AUDIO\n', "cue")
    big = cat.file("A", "Rips/Album/Folder.jpg", data=b"big", category="files", kind="photo", width=600, height=600)[1]
    small = cat.file("A", "Rips/Album/cover.jpg", data=b"small", category="files", kind="photo", width=200,
                     height=200)[1]
    # A folder holding two albums: its cover could belong to either, so it stays where it is.
    album(cat, "A", "Mixed", "P", "One", ["a"])
    album(cat, "A", "Mixed", "Q", "Two", ["b"])
    shared = cat.file("A", "Mixed/folder.jpg", data=b"shared", category="files", kind="photo")[1]
    cat.file("A", "Mixed/AlbumArt_{1234-5678}_Large.jpg", data=b"wmp", category="files", kind="photo")
    cat.file("A", "Users/Bob/Music/iTunes/iTunes Library.itl", data=b"itl", category="files", kind="other")
    cat.build()
    assert cat.path(img) == "A/Live/CDImage.flac"
    extras = {r[0]: tuple(r[1:]) for r in cat.conn.execute(
        "SELECT content_id, role, folder, name, note FROM music_extra")}
    assert extras[cue][:3] == ("cue", "A/Live", "cdimage.cue".replace("cdimage", "CDImage"))
    assert extras[big] == ("cover", "A/Live", "folder.jpg", "600×600")
    assert extras[small][:3] == ("cover", "A/Live", "cover.jpg")
    assert shared not in extras
    roles = sorted(r[0] for r in cat.conn.execute("SELECT note FROM music_extra WHERE role LIKE 'player%'"))
    assert roles == ["Windows Media Player album art", "iTunes library"]


WMP_ART = "AlbumArt_{E0B5F6EB-9E7A-4290-A301-FD4994D78C20}_Large.jpg"


def _similar(cat, *pairs: tuple[int, int]) -> int:
    """A similar-pictures group, as the analysis finds them: (better, re-save of it) pairs."""
    rels = [{"a": min(b, o), "b": max(b, o), "kind": "resave", "better": b, "confidence": "high",
             "score": 0.97, "signals": ["the same name", "the same folder name"]} for b, o in pairs]
    ids = sorted({c for p in pairs for c in p})
    gid = cat.conn.execute(
        "INSERT INTO dgroup (kind, key, label, n_members, confidence, details, updated_at) "
        "VALUES ('near_photo', ?, 'resave', ?, 'high', ?, 'now')",
        ("|".join(map(str, ids)), len(ids), json.dumps({"relations": rels}))).lastrowid
    cat.conn.executemany("INSERT INTO dgroup_member (group_id, ref_type, ref_id, role) VALUES (?, 'content', ?, ?)",
                         [(gid, c, "member") for c in ids])
    return gid


def test_old_players_album_art_never_leaves_out_an_albums_cover(cat):
    """Windows Media Player saves an album's cover twice next to the songs (Folder.jpg and
    AlbumArt_{…}_Large.jpg, the same bytes). Its art on another drive, a different file of the
    same name, must not get that cover left out: the plan leaves the player's art out too."""
    from archivist.plan import build
    from archivist.resolve import engine
    alb = "Lenovo Laptop/Music/iTunes/iTunes Music/Daft Punk/Discovery"
    song = cat.file("Seagate", f"{alb}/01 One More Time.mp3", tags={"artist": "Daft Punk", "album": "Discovery",
                                                                    "title": "One More Time", "track": "1"})[1]
    art = dict(data=b"art-x" * 100, kind="image", category="photo", width=200, height=200)
    cover = cat.file("Seagate", f"{alb}/{WMP_ART}", **art)[1]
    cat.file("Seagate", f"{alb}/Folder.jpg", **art)
    cache = cat.file("Old PC", f"My Music/Daft Punk/Discovery/{WMP_ART}", data=b"art-y" * 150, kind="image",
                     category="photo", width=200, height=200)[1]
    # A real re-save of the cover elsewhere is still decided as before.
    resave = cat.file("Old PC", "Pictures/discovery.jpg", data=b"art-z" * 40, kind="image", category="photo",
                      width=100, height=100)[1]
    cat.conn.execute("UPDATE volume SET role='source'")
    gid = _similar(cat, (cache, cover), (cache, resave), (cover, resave))
    engine.resolve_all(cat.conn)
    outcome = dict(cat.conn.execute("SELECT content_id, action FROM outcome").fetchall())
    assert cover not in outcome and cache not in outcome
    assert outcome.get(resave) == "drop"
    members = {r[0]: r[1:] for r in cat.conn.execute(
        "SELECT ref_id, decision, reason_code FROM dgroup_member WHERE group_id=?", (gid,))}
    assert members[cache] == ("keep", "player_art") and members[cover][0] == "keep"
    assert cat.conn.execute("SELECT status FROM dgroup WHERE id=?", (gid,)).fetchone()[0] == "auto"
    cat.build()
    b = build.Builder(cat.conn).run()
    dests = {c.dest: c.content_id for c in b.cands}
    assert dests == {"Music/Daft Punk/Discovery/01 - One More Time.mp3": song,
                     "Music/Daft Punk/Discovery/folder.jpg": cover}
    assert cache in b.player_only and b.rescued == []
    assert build.unaccounted(cat.conn, b) == []


def test_a_copy_left_out_for_one_the_plan_leaves_out_is_archived_after_all(cat):
    """The plan's own safety net: whatever the decisions say, a copy is left out only for a
    better one that is in the plan."""
    from archivist.plan import build
    alb = "Music/Daft Punk/Discovery"
    cat.file("Seagate", f"{alb}/01 One More Time.mp3", tags={"artist": "Daft Punk", "album": "Discovery",
                                                             "title": "One More Time", "track": "1"})
    cache = cat.file("Old PC", f"{alb}/{WMP_ART}", data=b"cache", kind="image", category="photo")[1]
    first = cat.file("Old PC", "Pictures/Discovery.jpg", data=b"first", kind="image", category="photo")[1]
    second = cat.file("Old PC", "Pictures/Discovery copy.jpg", data=b"second", kind="image", category="photo")[1]
    cat.conn.execute("UPDATE volume SET role='source'")
    cat.build()
    # Decisions that shouldn't happen: `first` left out for the player's art, `second` for `first`.
    cat.conn.executemany("INSERT INTO outcome (content_id, action, better_id, rule) VALUES (?, 'drop', ?, 'test')",
                         [(first, cache), (second, first)])
    b = build.Builder(cat.conn).run()
    archived = {c.content_id: c.dest for c in b.cands}
    assert cache in b.player_only and cache not in archived
    assert archived[first].endswith("Discovery.jpg") and second not in archived
    assert b.rescued == ["Old PC: Pictures/Discovery.jpg"] and b.skipped["duplicate"] == 1
    assert build.unaccounted(cat.conn, b) == []


def test_rebuilt_playlists_point_at_the_kept_song(cat):
    mp3 = cat.file("A", "Music/A/B/01 C.mp3", tags={"artist": "A", "album": "B", "title": "C", "track": "1"})[1]
    flac = cat.file("B", "Music/A/B/01 C.flac", tags={"artist": "A", "album": "B", "title": "C", "track": "1"},
                    lossless=1)[1]
    cat.conn.execute("INSERT INTO outcome (content_id, action, better_id, rule) VALUES (?, 'drop', ?, 'x')",
                     (mp3, flac))
    m3u = b"#EXTM3U\n..\\Music\\A\\B\\01 C.mp3\nhttp://radio/x\nmissing.mp3\n"
    cat.capture("A", "Lists/Fav.m3u", m3u)
    cat.capture("B", "Lists/Fav.m3u", m3u + b"\n")          # the same playlist, saved again
    cat.capture("B", "Other/Fav.m3u", b"#EXTM3U\n#EXTINF:1,Nobody - Nothing\nnothing.mp3\n")
    cat.build()
    rows = cat.conn.execute("SELECT id, name, out_name, same_as FROM playlist ORDER BY id").fetchall()
    assert [(r[2], r[3]) for r in rows] == [("Fav.m3u8", None), (None, rows[0][0]), ("Fav (2).m3u8", None)]
    ent = cat.conn.execute("SELECT pos, content_id, status FROM playlist_entry WHERE playlist_id=? ORDER BY pos",
                           (rows[0][0],)).fetchall()
    assert [tuple(e) for e in ent] == [(0, mp3, "found"), (1, None, "stream"), (2, None, "missing")]
    assert layout.kept_content(cat.conn)[mp3] == flac


def test_winamp_names_its_playlists(cat):
    cat.capture("A", "Winamp/Plugins/ml/playlists.xml",
                b'<playlists playlists="1"><playlist filename="plf1A2B.m3u8" title="Sunday" songs="1"/></playlists>',
                "winamp_list")
    cat.capture("A", "Winamp/Plugins/ml/plf1A2B.m3u8", b"#EXTM3U\nC:\\Music\\a.mp3\n")
    cat.build()
    assert tuple(cat.conn.execute("SELECT name, out_name FROM playlist").fetchone()) == ("Sunday", "Sunday.m3u8")


# ── templates and settings ─────────────────────────────────────────────────────
@pytest.mark.parametrize("template, error", [
    ("", "can't be empty"),
    ("{albumartist}/{album}/{tracknumber} {title}", "{tracknumber} isn't a field"),
    ("{albumartist}/{album}/{track:02}", "needs {title}"),
    ("{albumartist}/[{album}/{title}", "isn't closed"),
    ("{albumartist}/{album}?/{title}", "can't contain"),
    ("_Mine/{albumartist}/{title}", "kept for the archive"),
    ("{album}/{title}", "needs {albumartist} or {artist}"),
])
def test_bad_templates_say_what_is_wrong(template, error):
    with pytest.raises(ValueError, match=error.replace("{", r"\{").replace("}", r"\}").replace("?", r"\?")):
        layout.check_template(template)


def test_templates_render_optional_parts():
    t = "{albumartist}/{album}[ ({year})]/[{disc}-][{track:02} - ]{title}"
    assert layout.render(t, {"albumartist": "A", "album": "B", "year": "", "disc": None, "track": 3,
                             "title": "C"}) == ["A", "B", "03 - C"]
    assert layout.render(t, {"albumartist": "A", "album": "B", "year": "1999", "disc": 2, "track": None,
                             "title": "C/D"}) == ["A", "B (1999)", "2-C_D"]


def test_a_changed_template_files_songs_again(cat):
    ids = album(cat, "A", "Music/X", "Radiohead", "Kid A", ["Idioteque"], date="2000")
    P.read_all(cat.conn)
    layout.ensure(cat.conn)
    assert cat.path(ids[0]) == "Radiohead/Kid A (2000)/01 - Idioteque.mp3"
    value = settings.validate_update("music_templates", {"album": "{albumartist} - {album}/{title}"})
    settings.put(cat.conn, "music_templates", value)
    layout.ensure(cat.conn)
    assert cat.path(ids[0]) == "Radiohead - Kid A/Idioteque.mp3"
    assert settings.validate_update("music_templates", {"album": layout.DEFAULT_TEMPLATES["album"]}) == {}
    with pytest.raises(ValueError):
        settings.validate_update("music_templates", {"other": "{title}"})


# ── the files written to Music/_Playlists/ ─────────────────────────────────────
def test_rebuilt_playlist_text_keeps_what_it_cannot_point_at(cat):
    from archivist.music import output
    mp3 = cat.file("A", "Music/A/B/01 C.mp3", tags={"artist": "A", "album": "B", "title": "C", "track": "1"})[1]
    flac = cat.file("B", "Music/A/B/01 C.flac", tags={"artist": "A", "album": "B", "title": "C", "track": "1"},
                    lossless=1)[1]
    bad = cat.file("A", "Music/A/B/02 D.mp3", tags={"artist": "A", "album": "B", "title": "D", "track": "2"})[1]
    other = cat.file("A", "Voice/memo 1.m4a", tags={}, category="files")[1]
    cat.conn.executemany("INSERT INTO outcome (content_id, action, better_id, rule) VALUES (?,?,?, 'x')",
                         [(mp3, "drop", flac), (bad, "quarantine", None)])
    cat.capture("A", "Lists/Mix.m3u", b"#EXTM3U\n#EXTINF:200,A - C\n..\\Music\\A\\B\\01 C.mp3\n..\\Music\\A\\B\\02 D.mp3\n"
                                      b"..\\Voice\\memo 1.m4a\nhttp://radio/x\n#EXTINF:1,Gone - Song\ngone.mp3\n")
    cat.build()
    pid = cat.conn.execute("SELECT id FROM playlist").fetchone()[0]
    text = output.playlist_m3u8(cat.conn, pid)
    assert text.split("\r\n")[:2] == ["#EXTM3U", "#PLAYLIST:Mix"]
    assert "#EXTINF:200,A - C\r\n../A/B/01 - C.flac\r\n" in text
    assert "# Left out (damaged, in _Quarantine): ..\\Music\\A\\B\\02 D.mp3" in text
    assert "../../Files/A/Voice/memo 1.m4a" in text
    assert "#EXTINF:-1,\r\nhttp://radio/x" in text
    assert "# Not found: gone.mp3 (Gone - Song)" in text


def test_play_history_counts_each_song_once(cat):
    from archivist.music import output
    song = cat.file("PC", "Music/iTunes/iTunes Music/Sade/Diamond Life/01 Smooth Operator.mp3",
                    tags={"artist": "Sade", "album": "Diamond Life", "title": "Smooth Operator", "track": "1"})[1]
    loc = "file://localhost/C:/Music/iTunes/iTunes%20Music/Sade/Diamond%20Life/01%20Smooth%20Operator.mp3"
    old = itunes_xml([{"Track ID": 1, "Name": "Smooth Operator", "Artist": "Sade", "Play Count": 10, "Rating": 60,
                       "Date Added": datetime(2005, 1, 1), "Location": loc}], [])
    new = itunes_xml([{"Track ID": 7, "Name": "Smooth Operator", "Artist": "Sade", "Play Count": 25, "Rating": 80,
                       "Date Added": datetime(2006, 1, 1), "Location": loc},
                      {"Track ID": 8, "Name": "Lost", "Artist": "Nobody", "Play Count": 2,
                       "Location": "file://localhost/C:/gone.mp3"}], [])
    cat.capture("PC", "Music/iTunes/iTunes Music Library.xml", old, "itunes_xml")
    cat.capture("Backup", "iTunes/iTunes Music Library.xml", new, "itunes_xml")
    cat.build()
    lines = output.history_csv(cat.conn).lstrip("\ufeff").strip().split("\r\n")
    assert lines[0].startswith("Artist,Title,Album,Rating (stars),Plays")
    assert lines[1].startswith("Sade,Smooth Operator,,4,25,,2005-01-01 00:00:00,,"
                               "Music/Sade/Diamond Life/01 - Smooth Operator.mp3,")
    assert lines[2].startswith("Nobody,Lost,,,2,,,,not found,")
    assert song


# ── no two files ever get the same place ───────────────────────────────────────
from hypothesis import HealthCheck, given, settings as hsettings, strategies as st  # noqa: E402

_WORDS = st.sampled_from(["Airbag", "airbag", "AIRBAG", "Air/bag", "Air:bag?", "CON", "Song.", " Song ", "Ünïcødé",
                          "Track 1", "Unknown Artist", "Various Artists", "", "Bjork", "Björk", "x" * 130, "A*B|C",
                          "Moby feat. X", "Moby", "Live", "1997", "Unknown Album (1/2/2003)"])
_SONG = st.fixed_dictionaries({
    "folder": st.sampled_from(["Music/A", "Music/a", "Music/B/C", "Misc", "iTunes Music/Moby/Play", "x/y/z"]),
    "name": st.sampled_from(["01 Airbag.mp3", "01 airbag.MP3", "Track 01.mp3", "song.flac", "a.wav", "CON.mp3"]),
    "drive": st.sampled_from(["A", "B", "a"]),
    "artist": _WORDS, "album_artist": _WORDS, "album": _WORDS, "title": _WORDS,
    "track": st.sampled_from([None, "1", "01/12", "2", "x"]), "disc": st.sampled_from([None, "1/2", "2/2", "1"]),
    "date": st.sampled_from([None, "1997", "2009-01-01", "0"]), "compilation": st.sampled_from([None, "1", "0"]),
    "lossless": st.integers(0, 1),
})


def _windows_safe(part: str) -> bool:
    return (part and part == part.strip() and not part.endswith(".") and not any(c in part for c in '<>:"\\|?*')
            and not layout._RESERVED.match(part) and len(part) <= layout.MAX_NAME + 30)


@hsettings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture,
                                                                   HealthCheck.too_slow])
@given(songs=st.lists(_SONG, min_size=1, max_size=25))
def test_every_kept_song_gets_its_own_safe_place(tmp_path_factory, songs):
    c = Cat(tmp_path_factory.mktemp("prop"))
    try:
        cids, seen = set(), set()
        for i, s in enumerate(songs):
            tags = {k: s[k] for k in ("artist", "album_artist", "album", "title", "track", "disc", "date",
                                      "compilation") if s[k]}
            rel = f"{s['folder']}/{i}/{s['name']}" if i % 3 else f"{s['folder']}/{s['name']}"
            if (s["drive"], rel) in seen:          # one file per place on a drive
                continue
            seen.add((s["drive"], rel))
            cids.add(c.file(s["drive"], rel, data=f"{i}".encode(), tags=tags, lossless=s["lossless"])[1])
        c.build()
        rows = c.conn.execute("SELECT content_id, folder, name FROM music_place").fetchall()
        extras = c.conn.execute("SELECT folder, name FROM music_extra WHERE folder IS NOT NULL").fetchall()
        assert {r[0] for r in rows} == cids                                  # each song once
        paths = [f"{r[1]}/{r[2]}".casefold() for r in rows] + [f"{r[0]}/{r[1]}".casefold() for r in extras]
        assert len(paths) == len(set(paths))                                 # no two in one place
        for r in rows:
            assert all(_windows_safe(p) for p in r[1].split("/") + [r[2]]), r
    finally:
        c.conn.close()
