"""Three fake drives of messy music, with the expected archive for every song and playlist.

What a music collection looks like after fifteen years of iTunes, Windows Media Player,
Winamp and a Mac, in miniature:

* ``annpc``: an old Windows XP system disk. iTunes' own ``iTunes Music/Artist/Album``
  folders with MP3s, an untagged WAV that only the iTunes library knows and another that
  only its folder names describe, a various-artists compilation, a library XML with
  ratings, play counts and playlists, Winamp and Windows Media Player databases and album
  art, playlists with ``C:\\`` and ``E:\\`` paths in the Windows code page, one that refers
  to files by relative paths, one that declares XML entities, untagged songs, names Windows
  forbids, and a voice memo that isn't music.
* ``laptop``: the drive that was ``E:``. FLAC rips of albums the PC has as MP3, disc 2 of
  an album whose disc 1 is on the PC, an album and its louder remaster, a single-file rip
  with its cue sheet, a folder of different artists with no album artist, a retagged copy
  of an MP3, FLACs made from MP3s (one next to the CD rip, one with only the MP3 to go
  on), a backup of a playlist saved again as UTF-8.
* ``macbackup``: a Mac's music, an AAC copy of a song the PC has as WAV, a damaged FLAC
  with no other copy, and an XSPF playlist with ``file:///Users/...`` addresses.

The manifest's ``music`` section is the ground truth: where each song goes in the
archive's Music folder (or which better copy replaces it), what each playlist points at,
the play history, covers, cue sheets and old player files. It's written by hand, not
worked out by the code under test.
"""

from __future__ import annotations

import json
import plistlib
import shutil
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from archivist.testdata import media
from archivist.testdata.generator import (CATALOG, USB2, USB3, Dataset, Device, _Builder, _smart)

H = "Documents and Settings/Ann"
MM = f"{H}/My Documents/My Music"
IT = f"{MM}/iTunes"
ITM = f"{IT}/iTunes Music"
WIN = "C:\\Documents and Settings\\Ann\\My Documents\\My Music"
SECONDS = 20.0

NT = ("Marta Reyes", "Night Trains", "2009", ["Blue Platform", "Night Ferry", "Arrivals", "Signal Box"])
HL = ("The Lanterns", "Harbour Lights", ["Harbour Lights", "Paper Moon", "Salt Air"])
EV = ("Ivo Lind", "Echo Valley", "2006", {1: ["Grey Morning", "Low Tide", "Stone Bridge"], 2: ["Far Shore", "Last Light"]})
SUMMER = [("Kai Moreno feat. Lia Fenn", "Sunburn"), ("Dee Arden", "Tidal"), ("Lia Fenn", "Night Swim")]
ROAD = [("Kai Moreno", "Open Road"), ("Dee Arden", "Dust"), ("Lia Fenn", "Mile Marker")]


def _t(**kw) -> tuple:
    return tuple((k, str(v)) for k, v in kw.items() if v not in (None, ""))


class _Music(_Builder):
    def __init__(self, ds: Dataset):
        super().__init__(ds)
        self.truth = {"songs": [], "dropped": [], "not_music": [], "playlists": [], "unreadable": [],
                      "history": [], "covers": [], "cues": [], "player_files": [], "suggestions": []}

    def song(self, drive: str, rel: str, key: str, enc: str, tags: tuple = (), *, expect: str | None = None,
             gain_db: float = 0.0, via: str | None = None, tags_from: str = "file", note: str = "") -> None:
        """A song file. ``expect`` is where it goes in Music/, or None when another file
        replaces it (see :meth:`dropped`)."""
        data = media.song(self.seed, key, enc, SECONDS, tags, gain_db, via)
        self.file(drive, rel, data, note=note)
        if expect:
            self.truth["songs"].append({"drive": drive, "path": rel, "archive": expect, "tags_from": tags_from})

    def dropped(self, drive: str, rel: str, for_drive: str, for_rel: str, why: str) -> None:
        self.truth["dropped"].append({"drive": drive, "path": rel, "for": [for_drive, for_rel], "why": why})


def _itunes_xml(seed: int) -> bytes:
    """iTunes' library on Ann's PC: songs with their tags, ratings and play counts, and playlists."""
    def loc(*parts: str) -> str:
        return "file://localhost/C:/" + quote(f"{ITM}/" + "/".join(parts))

    artist, album, year, titles = NT
    tracks, n = {}, 1000
    ids = {}

    def add(key: str, **t) -> None:
        nonlocal n
        n += 2
        t["Track ID"] = n
        t.setdefault("Kind", "MPEG audio file")
        t.setdefault("Date Added", datetime(2009, 6, 1, 20, 15, 0))
        tracks[str(n)] = t
        ids[key] = n

    for i, title in enumerate(titles, 1):
        extra = {"Rating": 80, "Play Count": 12, "Play Date UTC": datetime(2012, 3, 4, 18, 0, 0)} if i == 1 else \
            {"Play Count": 5, "Rating": 60, "Rating Computed": True} if i == 2 else {}
        add(f"nt{i}", Name=title, Artist=artist, Album=album, Year=int(year), **{"Track Number": i, "Track Count": 4},
            Location=loc(artist, album, f"{i:02d} {title}.mp3"), **extra)
    a, alb, y, discs = EV
    for i, title in enumerate(discs[1], 1):
        add(f"ev1{i}", Name=title, Artist=a, **{"Album Artist": a}, Album=alb, Year=int(y),
            **{"Disc Number": 1, "Disc Count": 2, "Track Number": i},
            Location=loc(a, alb, f"1-{i:02d} {title}." + ("wav" if i == 3 else "mp3")),
            **({"Kind": "WAV audio file", "Rating": 100, "Play Count": 3} if i == 3 else {}))
    add("lost", Name="Lost Song", Artist=artist, Album=album, Location=loc(artist, album, "06 Lost Song.mp3"),
        **{"Play Count": 7})
    item = lambda *keys: [{"Track ID": ids[k]} for k in keys]  # noqa: E731
    lib = {
        "Major Version": 1, "Minor Version": 1, "Application Version": "9.2.1", "Features": 5,
        "Music Folder": "file://localhost/C:/" + quote(f"{ITM}/"), "Library Persistent ID": "8F1E2D3C4B5A6978",
        "Tracks": tracks,
        "Playlists": [
            {"Name": "Library", "Master": True, "Playlist ID": 1, "Playlist Persistent ID": "0000000000000001",
             "Visible": False, "All Items": True, "Playlist Items": item(*ids)},
            {"Name": "Music", "Distinguished Kind": 4, "Playlist ID": 2, "Playlist Persistent ID": "0000000000000002",
             "All Items": True, "Playlist Items": item(*ids)},
            {"Name": "Top rated", "Playlist ID": 3, "Playlist Persistent ID": "A1B2C3D4E5F60718", "All Items": True,
             "Playlist Items": item("nt1", "ev13", "lost")},
            {"Name": "Recently added", "Playlist ID": 4, "Playlist Persistent ID": "A1B2C3D4E5F60719",
             "All Items": True, "Smart Info": b"\x01\x00", "Smart Criteria": b"SLst\x00",
             "Playlist Items": item("nt2", "nt3")},
            {"Name": "Empty list", "Playlist ID": 5, "Playlist Persistent ID": "A1B2C3D4E5F6071A", "All Items": True},
        ],
    }
    return plistlib.dumps(lib, fmt=plistlib.FMT_XML, sort_keys=False)


def generate_music(root: str | Path, *, seed: int = 1, clean: bool = True) -> Dataset:
    root = Path(root)
    if clean and root.exists():
        shutil.rmtree(root)
    (root / "drives").mkdir(parents=True, exist_ok=True)
    ds = Dataset(root=root, seed=seed, scale=1)
    b = _Music(ds)
    T = b.truth

    # ── annpc: the old Windows XP PC ─────────────────────────────────────────────
    d = "annpc"
    b.file(d, "WINDOWS/system32/kernel32.dll", b.blob("kernel32", 50_000), "system")
    b.file(d, "Program Files/Winamp/winamp.exe", b.blob("winamp", 40_000), "system")
    artist, album, year, titles = NT
    for i, title in enumerate(titles, 1):
        b.song(d, f"{ITM}/{artist}/{album}/{i:02d} {title}.mp3", f"nt{i}", "mp3",
               _t(artist=artist, album=album, title=title, track=f"{i}/4", date=year))
        b.dropped(d, f"{ITM}/{artist}/{album}/{i:02d} {title}.mp3",
                  "laptop", f"Music/{artist}/{album}/{i:02d} {title}.flac", "an MP3 of the FLAC")
    a, alb, y, discs = EV
    for i, title in enumerate(discs[1][:2], 1):
        b.song(d, f"{ITM}/{a}/{alb}/1-{i:02d} {title}.mp3", f"ev1{i}", "mp3",
               _t(artist=a, album_artist=a, album=alb, title=title, track=i, disc="1/2", date=y),
               expect=f"{a}/{alb} ({y})/1-{i:02d} - {title}.mp3")
    b.song(d, f"{ITM}/{a}/{alb}/1-03 Stone Bridge.wav", "ev13", "wav",
           expect=f"{a}/{alb} ({y})/1-03 - Stone Bridge.wav", tags_from="itunes",
           note="no tags: only the iTunes library knows it")
    b.song(d, f"{ITM}/Nora Quill/Paper Boats/02 Lantern Song.wav", "pb2", "wav",
           expect="Nora Quill/Paper Boats (2012)/02 - Lantern Song.wav", tags_from="version",
           note="no tags and not in the library: the Mac's AAC of it has the tags")
    for i, (who, title) in enumerate(SUMMER, 1):
        b.song(d, f"{ITM}/Compilations/Summer Mix 2008/{i:02d} {title}.mp3", f"sm{i}", "mp3",
               _t(artist=who, album_artist="Various Artists", album="Summer Mix 2008", title=title, track=i,
                  date="2008", compilation=1),
               expect=f"Compilations/Summer Mix 2008 (2008)/{i:02d} - {who} - {title}.mp3")
    unsorted = f"_Unsorted/annpc/{MM}/Misc"
    b.song(d, f"{MM}/Misc/track01.mp3", "misc1", "mp3", expect=f"{unsorted}/track01.mp3", tags_from="",
           note="no tags at all")
    b.song(d, f"{MM}/Misc/Untitled song.mp3", "misc2", "mp3", _t(title="Morning Demo"),
           expect=f"{unsorted}/Untitled song.mp3", note="a title but no artist")
    b.song(d, f"{MM}/Downloads/Marta Reyes - Café Lights.mp3", "cafe", "mp3",
           _t(artist="marta reyes", title="Café Lights"), expect="Marta Reyes/Unknown Album/Café Lights.mp3",
           note="artist in lower case, no album")
    for i, (title, fname) in enumerate([("Either Way", "Either Way"), ("Time: Out", "Time Out")], 1):
        b.song(d, f"{MM}/Bad Good/What Now/{i:02d} {fname}.mp3", f"bg{i}", "mp3",
               _t(artist="Bad/Good", album="What? Now", title=title, track=i, date="2011"),
               expect=f"Bad_Good/What_ Now (2011)/{i:02d} - {title.replace(':', '_')}.mp3",
               note="names Windows forbids")
    b.file(d, f"{MM}/Bad Good/What Now/desktop.ini", b"[.ShellClassInfo]\r\n", "junk")
    for name in ("AlbumArtSmall.jpg", "AlbumArt_{5A3F9C21-7B4D-4E8A-9C1B-2D3E4F5A6B7C}_Large.jpg"):
        b.file(d, f"{MM}/Bad Good/What Now/{name}", media.photo(seed, "wmp:" + name, camera=False))
        T["player_files"].append({"drive": d, "path": f"{MM}/Bad Good/What Now/{name}",
                                  "what": "Windows Media Player album art"})
    b.song(d, f"{MM}/Lanterns/Harbour Lights (Live).mp3", "hl1", "mp3",
           _t(artist="The Lanterns", title="Harbour Lights (Live)"),
           expect="The Lanterns/Unknown Album/Harbour Lights (Live).mp3",
           note="the studio recording's sound, but a live version by name: kept apart")
    b.song(d, f"{H}/My Documents/Recordings/memo 01.m4a", "memo", "m4a")
    T["not_music"].append({"drive": d, "path": f"{H}/My Documents/Recordings/memo 01.m4a"})

    b.file(d, f"{IT}/iTunes Library.itl", b.blob("itl", 60_000))
    b.file(d, f"{IT}/iTunes Music Library.xml", _itunes_xml(seed))
    b.file(d, f"{IT}/Album Artwork/Cache/8F1E2D3C4B5A6978/01/03/0A1B2C3D.itc2", b.blob("itc2", 9_000))
    T["player_files"] += [{"drive": d, "path": f"{IT}/iTunes Library.itl", "what": "iTunes library"},
                          {"drive": d, "path": f"{IT}/iTunes Music Library.xml", "what": "iTunes library"},
                          {"drive": d, "path": f"{IT}/Album Artwork/Cache/8F1E2D3C4B5A6978/01/03/0A1B2C3D.itc2",
                           "what": "iTunes artwork cache"}]
    wmp = f"{H}/Local Settings/Application Data/Microsoft/Media Player/CurrentDatabase_372.wmdb"
    b.file(d, wmp, b.blob("wmdb", 30_000))
    T["player_files"].append({"drive": d, "path": wmp, "what": "Windows Media Player library"})
    ml = f"{H}/Application Data/Winamp/Plugins/ml"
    for name in ("main.dat", "main.idx"):
        b.file(d, f"{ml}/{name}", b.blob("winamp:" + name, 8_000))
        T["player_files"].append({"drive": d, "path": f"{ml}/{name}", "what": "Winamp library"})
    b.file(d, f"{ml}/playlists.xml",
           '<?xml version="1.0" encoding="UTF-8"?>\r\n<playlists playlists="1">\r\n'
           '<playlist filename="plf3A1B.m3u8" title="Sunday morning" id="{0C1D2E3F}" songs="2" seconds="40"/>\r\n'
           '</playlists>\r\n'.encode())
    b.file(d, f"{ml}/plf3A1B.m3u8", "\r\n".join([
        "#EXTM3U", "#EXTINF:20,Ivo Lind - Low Tide", f"{WIN}\\iTunes\\iTunes Music\\Ivo Lind\\Echo Valley\\1-02 Low Tide.mp3",
        "#EXTINF:20,Ivo Lind - Far Shore", "E:\\Music\\Ivo Lind\\Echo Valley\\2-01 Far Shore.flac", ""]).encode())
    T["playlists"].append({"drive": d, "path": f"{ml}/plf3A1B.m3u8", "name": "Sunday morning",
                           "out_name": "Sunday morning.m3u8", "entries": [
                               "Ivo Lind/Echo Valley (2006)/1-02 - Low Tide.mp3",
                               "Ivo Lind/Echo Valley (2006)/2-01 - Far Shore.flac"]})

    road_trip = [
        f"{WIN}\\iTunes\\iTunes Music\\Marta Reyes\\Night Trains\\01 Blue Platform.mp3",
        f"{WIN}\\Downloads\\Marta Reyes - Café Lights.mp3",
        "E:\\Music\\The Lanterns\\Harbour Lights\\02 Paper Moon.mp3",
        "http://radio.example.com:8000/stream",
        f"{WIN}\\Old\\Gone Forever.mp3",
        "..\\iTunes\\iTunes Music\\Compilations\\Summer Mix 2008\\02 Tidal.mp3",
    ]
    road_trip_expect = ["Marta Reyes/Night Trains (2009)/01 - Blue Platform.flac",
                        "Marta Reyes/Unknown Album/Café Lights.mp3",
                        "The Lanterns/Harbour Lights (2004)/02 - Paper Moon.mp3", "stream", "missing",
                        "Compilations/Summer Mix 2008 (2008)/02 - Dee Arden - Tidal.mp3"]
    b.file(d, f"{MM}/Playlists/Road trip.m3u", ("\r\n".join(road_trip) + "\r\n").encode("cp1252"),
           note="Windows code page, C:\\ and E:\\ paths, a stream, a missing song, a relative path")
    T["playlists"].append({"drive": d, "path": f"{MM}/Playlists/Road trip.m3u", "name": "Road trip",
                           "out_name": "Road trip.m3u8", "entries": road_trip_expect})
    b.file(d, f"{MM}/Playlists/Favourites.wpl", "\r\n".join([
        '<?wpl version="1.0"?>', "<smil><head><title>Favourites</title></head><body><seq>",
        '<media src="..\\iTunes\\iTunes Music\\Ivo Lind\\Echo Valley\\1-01 Grey Morning.mp3"/>',
        '<media src="..\\Misc\\track01.mp3"/>', '<media src="..\\Bad Good\\What Now\\02 Time Out.mp3"/>',
        "</seq></body></smil>", ""]).encode())
    T["playlists"].append({"drive": d, "path": f"{MM}/Playlists/Favourites.wpl", "name": "Favourites",
                           "out_name": "Favourites.m3u8", "entries": [
                               "Ivo Lind/Echo Valley (2006)/1-01 - Grey Morning.mp3", f"{unsorted}/track01.mp3",
                               "Bad_Good/What_ Now (2011)/02 - Time_ Out.mp3"]})
    b.file(d, f"{MM}/Playlists/Strange.wpl",
           b'<?xml version="1.0"?>\n<!DOCTYPE smil [<!ENTITY a "aaaaaaaaaa">]>\n'
           b'<smil><body><seq><media src="&a;.mp3"/></seq></body></smil>\n', note="declares XML entities")
    T["unreadable"].append({"drive": d, "path": f"{MM}/Playlists/Strange.wpl"})
    T["playlists"] += [
        {"library": [d, f"{IT}/iTunes Music Library.xml"], "name": "Top rated", "out_name": "Top rated.m3u8",
         "entries": ["Marta Reyes/Night Trains (2009)/01 - Blue Platform.flac",
                     "Ivo Lind/Echo Valley (2006)/1-03 - Stone Bridge.wav", "missing"]},
        {"library": [d, f"{IT}/iTunes Music Library.xml"], "name": "Recently added", "smart": True,
         "out_name": "Recently added.m3u8",
         "entries": ["Marta Reyes/Night Trains (2009)/02 - Night Ferry.flac",
                     "Marta Reyes/Night Trains (2009)/03 - Arrivals.flac"]},
    ]
    T["history"] = [
        {"archive": "Marta Reyes/Night Trains (2009)/01 - Blue Platform.flac", "stars": 4, "plays": 12},
        {"archive": "Ivo Lind/Echo Valley (2006)/1-03 - Stone Bridge.wav", "stars": 5, "plays": 3},
        {"archive": "Marta Reyes/Night Trains (2009)/02 - Night Ferry.flac", "stars": None, "plays": 5},
        {"archive": None, "title": "Lost Song", "stars": None, "plays": 7},
    ]

    # ── laptop: the music drive that was E: ──────────────────────────────────────
    d = "laptop"
    for i, title in enumerate(titles, 1):
        b.song(d, f"Music/{artist}/{album}/{i:02d} {title}.flac", f"nt{i}", "flac",
               _t(artist=artist, album_artist=artist, album=album, title=title, track=f"{i}/4", date=year),
               expect=f"{artist}/{album} ({year})/{i:02d} - {title}.flac")
    b.file(d, f"Music/{artist}/{album}/Folder.jpg", media.photo(seed, "cover:nt", camera=False))
    T["covers"].append({"drive": d, "path": f"Music/{artist}/{album}/Folder.jpg",
                        "archive": f"{artist}/{album} ({year})/folder.jpg"})
    b.song(d, "Music/Misc/Signal Box.mp3", "nt4", "mp3", _t(artist="M. Reyes"), note="the PC's MP3, retagged")
    b.dropped(d, "Music/Misc/Signal Box.mp3", d, f"Music/{artist}/{album}/04 Signal Box.flac", "a retagged MP3 of it")
    b.song(d, "Downloads/Signal Box.flac", "nt4", "flac",
           _t(artist=artist, album=album, title="Signal Box", track=4, date=year), via="mp3",
           note="a FLAC made from the MP3, with a bigger bit rate than the CD rip")
    b.dropped(d, "Downloads/Signal Box.flac", d, f"Music/{artist}/{album}/04 Signal Box.flac",
              "a FLAC made from an MP3, when the CD rip is kept")
    # Only an MP3 and a FLAC made from it: the FLAC is never left out for the MP3 without asking.
    b.song("annpc", f"{ITM}/{artist}/{album}/05 Last Stop.mp3", "nt5", "mp3",
           _t(artist=artist, album=album, title="Last Stop", track=5, date=year),
           expect=f"{artist}/{album} ({year})/05 - Last Stop.mp3")
    b.song(d, f"Music/{artist}/{album}/05 Last Stop.flac", "nt5", "flac",
           _t(artist=artist, album_artist=artist, album=album, title="Last Stop", track=5, date=year), via="mp3",
           expect=f"{artist}/{album} ({year})/05 - Last Stop.flac", note="a FLAC made from the PC's MP3")
    T["suggestions"].append({"drive": d, "path": f"Music/{artist}/{album}/05 Last Stop.flac"})
    # CD rips with no tags and names that say nothing, and MP3s of them on the PC. They share no
    # name, so they're only probably the same until you say so; once you keep the rips, they
    # take the MP3s' tags (or failing that, a file name that says what the song is).
    rips = "Music/Rips/CD 3"
    b.song(d, f"{rips}/Track01.flac", "dusk1", "flac", expect=f"_Unsorted/laptop/{rips}/Track01.flac", tags_from="",
           note="a CD rip with no tags")
    b.song("annpc", f"{MM}/Lia Fenn/Dusk Songs/01 Quiet Harbour.mp3", "dusk1", "mp3",
           _t(artist="Lia Fenn", album="Dusk Songs", title="Quiet Harbour", track=1, date=2015, genre="Folk"),
           expect="Lia Fenn/Dusk Songs (2015)/01 - Quiet Harbour.mp3")
    b.song(d, f"{rips}/Track02.flac", "dusk2", "flac", expect=f"_Unsorted/laptop/{rips}/Track02.flac", tags_from="",
           note="a CD rip with no tags, and none in its MP3 either")
    b.song("annpc", f"{MM}/Downloads/Lia Fenn - Low Lamps.mp3", "dusk2", "mp3",
           expect=f"_Unsorted/annpc/{MM}/Downloads/Lia Fenn - Low Lamps.mp3", tags_from="")
    T["choose"] = [
        {"keep": [d, f"{rips}/Track01.flac"], "leave_out": ["annpc", f"{MM}/Lia Fenn/Dusk Songs/01 Quiet Harbour.mp3"],
         "archive": "Lia Fenn/Dusk Songs (2015)/01 - Quiet Harbour.flac", "tags_from": "version"},
        {"keep": [d, f"{rips}/Track02.flac"], "leave_out": ["annpc", f"{MM}/Downloads/Lia Fenn - Low Lamps.mp3"],
         "archive": f"_Unsorted/laptop/{rips}/Lia Fenn - Low Lamps.flac", "tags_from": ""},
    ]
    hla, hlb, hlt = HL
    for i, title in enumerate(hlt, 1):
        b.song(d, f"Music/{hla}/{hlb}/{i:02d} {title}.mp3", f"hl{i}", "mp3",
               _t(artist=hla, album=hlb, title=title, track=i, date=2004),
               expect=f"{hla}/{hlb} (2004)/{i:02d} - {title}.mp3")
        b.song(d, f"Music/{hla}/{hlb} (2014 Remaster)/{i:02d} {title}.flac", f"hl{i}", "flac",
               _t(artist=hla, album=hlb, title=title, track=i, date=2014), gain_db=4.0,
               expect=f"{hla}/{hlb} (2014)/{i:02d} - {title}.flac", note="the louder remaster: kept apart")
    for i, title in enumerate(discs[2], 1):
        b.song(d, f"Music/{a}/{alb}/2-{i:02d} {title}.flac", f"ev2{i}", "flac",
               _t(artist=a, album_artist=a, album=alb, title=title, track=i, disc="2/2", date=y),
               expect=f"{a}/{alb} ({y})/2-{i:02d} - {title}.flac", note="disc 2; disc 1 is on the PC")
    mill = f"Music/{a}/Live at the Mill"
    b.song(d, f"{mill}/Ivo Lind - Live at the Mill.flac", "mill", "flac",
           _t(artist=a, album="Live at the Mill", title="Live at the Mill", date=2007),
           expect=f"{a}/Live at the Mill (2007)/Ivo Lind - Live at the Mill.flac", note="one file for the album")
    b.file(d, f"{mill}/Ivo Lind - Live at the Mill.cue", "\r\n".join([
        'PERFORMER "Ivo Lind"', 'TITLE "Live at the Mill"', 'FILE "Ivo Lind - Live at the Mill.flac" WAVE',
        "  TRACK 01 AUDIO", '    TITLE "Intro"', "    INDEX 01 00:00:00", "  TRACK 02 AUDIO",
        '    TITLE "Mill Song"', "    INDEX 01 00:10:00", ""]).encode())
    T["cues"].append({"drive": d, "path": f"{mill}/Ivo Lind - Live at the Mill.cue",
                      "archive": f"{a}/Live at the Mill (2007)/Ivo Lind - Live at the Mill.cue"})
    for i, (who, title) in enumerate(ROAD, 1):
        b.song(d, f"Music/Road Songs/{i:02d} {title}.mp3", f"rs{i}", "mp3",
               _t(artist=who, album="Road Songs", title=title, track=i),
               expect=f"Compilations/Road Songs/{i:02d} - {who} - {title}.mp3",
               note="different artists, no album artist")
    b.file(d, "Music/Party.pls", "\r\n".join([
        "[playlist]", "File1=Road Songs\\01 Open Road.mp3", "Title1=Kai Moreno - Open Road",
        "File2=The Lanterns\\Harbour Lights (2014 Remaster)\\01 Harbour Lights.flac",
        f"File3={WIN}\\iTunes\\iTunes Music\\Compilations\\Summer Mix 2008\\03 Night Swim.mp3",
        "NumberOfEntries=3", "Version=2", ""]).encode())
    T["playlists"].append({"drive": d, "path": "Music/Party.pls", "name": "Party", "out_name": "Party.m3u8",
                           "entries": ["Compilations/Road Songs/01 - Kai Moreno - Open Road.mp3",
                                       "The Lanterns/Harbour Lights (2014)/01 - Harbour Lights.flac",
                                       "Compilations/Summer Mix 2008 (2008)/03 - Lia Fenn - Night Swim.mp3"]})
    b.file(d, "Backup/Road trip.m3u8", ("\ufeff#EXTM3U\r\n" + "\r\n".join(road_trip) + "\r\n").encode("utf-8"),
           note="the PC's playlist, saved again as UTF-8: the same playlist")
    T["playlists"].append({"drive": d, "path": "Backup/Road trip.m3u8", "name": "Road trip",
                           "same_as": ["annpc", f"{MM}/Playlists/Road trip.m3u"], "entries": road_trip_expect})

    # ── macbackup: a Mac's music ─────────────────────────────────────────────────
    d = "macbackup"
    pb = "Music/Nora Quill/Paper Boats"
    b.song(d, f"{pb}/01 Folded.m4a", "pb1", "m4a",
           _t(artist="Nora Quill", album="Paper Boats", title="Folded", track=1, date=2012),
           expect="Nora Quill/Paper Boats (2012)/01 - Folded.m4a")
    b.song(d, f"{pb}/02 Lantern Song.m4a", "pb2", "m4a",
           _t(artist="Nora Quill", album="Paper Boats", title="Lantern Song", track=2, date=2012))
    b.dropped(d, f"{pb}/02 Lantern Song.m4a", "annpc", f"{ITM}/Nora Quill/Paper Boats/02 Lantern Song.wav",
              "an AAC of the WAV")
    tin = media.zeroed(media.song(seed, "pb3", "flac", SECONDS,
                                  _t(artist="Nora Quill", album="Paper Boats", title="Tin Roof", track=3, date=2012)),
                       0.5, 16384)
    b.file(d, f"{pb}/03 Tin Roof.flac", tin, note="damaged, and no other copy anywhere", health="corrupt")
    T["quarantined"] = [{"drive": d, "path": f"{pb}/03 Tin Roof.flac"}]
    b.file(d, f"{pb}/cover.jpg", media.photo(seed, "cover:pb", camera=False))
    T["covers"].append({"drive": d, "path": f"{pb}/cover.jpg", "archive": "Nora Quill/Paper Boats (2012)/cover.jpg"})
    b.file(d, ".DS_Store", b.blob("ds", 6_000), "junk")
    b.file(d, "Music/Playlists/Evening.xspf", "\n".join([
        '<?xml version="1.0" encoding="UTF-8"?>', '<playlist version="1" xmlns="http://xspf.org/ns/0/">',
        "  <title>Evening</title>", "  <trackList>",
        "    <track><location>file:///Users/ann/Music/Nora%20Quill/Paper%20Boats/01%20Folded.m4a</location></track>",
        "    <track><location>file:///Users/ann/Music/Nora%20Quill/Paper%20Boats/02%20Lantern%20Song.m4a</location>"
        "</track>",
        "    <track><location>file:///Users/ann/Music/Marta%20Reyes/Night%20Trains/03%20Arrivals.m4a</location>"
        "<creator>Marta Reyes</creator><title>Arrivals</title></track>",
        "    <track><location>file:///Users/ann/Music/Nora%20Quill/Paper%20Boats/03%20Tin%20Roof.flac</location>"
        "</track>",
        "  </trackList>", "</playlist>", ""]).encode())
    T["playlists"].append({"drive": d, "path": "Music/Playlists/Evening.xspf", "name": "Evening",
                           "out_name": "Evening.m3u8", "entries": [
                               "Nora Quill/Paper Boats (2012)/01 - Folded.m4a",
                               "Nora Quill/Paper Boats (2012)/02 - Lantern Song.wav",
                               "Marta Reyes/Night Trains (2009)/03 - Arrivals.flac", "quarantine"]})
    T["summary"] = {"songs": len(T["songs"]), "unsorted": 5, "compilations": 2, "albums": 8,
                    "tags_from_itunes": 1, "tags_from_folders": 0, "tags_from_versions": 1,
                    "names_from_versions": 0, "numbered": 0, "covers": 2, "cues": 1}
    ds.music = T

    ds.devices = [
        Device("annpc", "sdb1", "sdb", "ntfs", "1C2D3E4F5A6B7C8D", "aa11bb22-01", "", 80_026_361_856,
               "WD-WMAM9AB12345", "WDC WD800JD-75MSA3", "WD", "usb", True, "aa11bb22", USB3, _smart(hours=33000),
               True, profile="windows_system", description="Ann's old Windows XP PC"),
        Device("laptop", "sdc1", "sdc", "ntfs", "2D3E4F5A6B7C8D9E", "bb22cc33-01", "MUSIC", 320_072_933_376,
               "S2ABJ9CS123456", "SAMSUNG HM321HI", "Samsung", "usb", True, "bb22cc33", USB3, _smart(hours=15000),
               True, description="The laptop's music drive (was E:)"),
        Device("macbackup", "sdd2", "sdd", "hfsplus", "b1c2d3e4-5f6a-4b7c-8d9e-0f1a2b3c4d5e",
               "c2d3e4f5-0000-4a1b-8c2d-3e4f5a6b7c8e", "Mac backup", 500_107_862_016, "WD-WXB1A2345678",
               "WDC WD5000BMVW-11AMCS0", "WD", "usb", True, "2b3c4d5e-6f7a-8b9c-0d1e-f2a3b4c5d6e7", USB2,
               _smart(hours=9000), True, part_offset=209735680, description="A Mac's music"),
    ]
    (root / "devices.json").write_text(json.dumps([asdict(x) for x in ds.devices], indent=2))
    (root / "manifest.json").write_text(json.dumps(
        {"seed": seed, "scale": 1, "entries": [asdict(e) for e in ds.entries], "duplicates": {}, "music": T},
        indent=1, ensure_ascii=False))
    return ds


__all__ = ["generate_music", "CATALOG"]
