"""Phase 6: the plan's naming rules and photo layout, one rule at a time."""

from hypothesis import given, settings as hsettings, strategies as st

from archivist.plan import photos as P
from archivist.plan.names import Namer, safe_name, units, with_number


# ── names ──────────────────────────────────────────────────────────────────────
def test_names_are_made_safe_for_windows():
    assert safe_name("What? Now: live") == ("What_ Now_ live", "windows")
    assert safe_name("notes.") == ("notes", "windows")
    assert safe_name("CON.txt") == ("CON_.txt", "windows")
    assert safe_name("aux") == ("aux_", "windows")
    assert safe_name("Console.txt") == ("Console.txt", None)
    assert safe_name("tab\there") == ("tab_here", "windows")
    assert safe_name("Café.jpg") == ("Café.jpg", None)
    assert safe_name("") == ("_", "windows")


def test_long_names_keep_their_extension():
    name = "x" * 300 + ".jpeg"
    out, why = safe_name(name)
    assert why == "long" and out.endswith(".jpeg") and units(out) == 255
    emoji = "😀" * 200 + ".txt"                        # two UTF-16 units each
    out, _ = safe_name(emoji)
    assert units(out) <= 255 and out.endswith(".txt")


def test_with_number():
    assert with_number("IMG_0001.JPG", 2) == "IMG_0001 (2).JPG"
    assert with_number("README", 3) == "README (3)"
    assert with_number(".bashrc", 2) == ".bashrc (2)"
    assert units(with_number("y" * 251 + ".txt", 12)) <= 255


def test_folders_differing_only_in_capitals_are_joined():
    n = Namer()
    a, node_a = n.folder(["Files", "Drive", "Photos"])
    b, node_b = n.folder(["Files", "Drive", "photos"])
    assert a == b == ["Files", "Drive", "Photos"] and node_a is node_b


def test_clashing_files_get_a_number_and_companions_share_it():
    n = Namer()
    _, node = n.folder(["Photos", "2009", "Christmas 2009"])
    assert n.claim(node, ["IMG_0001.JPG"]) == ["IMG_0001.JPG"]
    # Another photo of the same name, with its RAW: both get (2).
    assert n.claim(node, ["IMG_0001.CR2", "img_0001.jpg"]) == ["IMG_0001 (2).CR2", "img_0001 (2).jpg"]
    # Names differing only in capitals in one group are numbered one at a time.
    assert n.claim(node, ["a.txt", "A.TXT"]) == ["a.txt", "A (2).TXT"]


def test_a_file_and_a_folder_never_share_a_name():
    n = Namer()
    n.register("Files/D/Report")                 # a file called Report
    parts, _ = n.folder(["Files", "D", "report"])
    assert parts == ["Files", "D", "report (2)"]
    _, node = n.folder(["Files", "D"])
    assert n.claim(node, ["REPORT"]) == ["REPORT (3)"]


def test_files_already_in_the_archive_keep_their_names():
    n = Namer()
    n.register("Music/A/B/01 - x.mp3")
    _, node = n.folder(["Music", "a", "b"])
    assert n.claim(node, ["01 - X.mp3"]) == ["01 - X (2).mp3"]


@hsettings(max_examples=200, deadline=None)
@given(st.lists(st.lists(st.text(min_size=1, max_size=40), min_size=1, max_size=4), min_size=1, max_size=30))
def test_every_path_handed_out_is_unique_and_safe(paths):
    n = Namer()
    out = []
    for p in paths:
        *folders, name = [safe_name(s)[0] for s in p]
        parts, node = n.folder(folders)
        out.append("/".join(parts + n.claim(node, [name])))
    keys = [o.casefold() for o in out]
    assert len(set(keys)) == len(keys)
    for o in out:
        for seg in o.split("/"):
            assert safe_name(seg)[0] == seg and units(seg) <= 255


# ── photo folders ──────────────────────────────────────────────────────────────
def E(key, parts, date=None, mdate=None, vol=1, label="Old PC", camera=False):
    return P.Entry(key, vol, label, parts.split("/") if parts else [], date, mdate, camera=camera)


def test_dates_from_file_names_and_cameras():
    assert P.file_date("IMG_20140712_134510.jpg") == (2014, 7)
    assert P.file_date("2014-07-12 13.45.10.jpg") == (2014, 7)
    assert P.file_date("IMG-20140712-WA0001.jpg") == (2014, 7)
    assert P.file_date("IMG_0412.JPG") is None
    assert P.file_date("DSC_99991399.JPG") is None
    assert P.stamp_date("2009:12:25 10:00:00") == (2009, 12)
    assert P.stamp_date("0000:00:00 00:00:00") is None


def test_noise_and_names():
    assert P.is_noise("My Pictures") and P.is_noise("100CANON") and P.is_noise("2009") and P.is_noise("DCIM")
    assert P.is_noise("Ann", "Documents and Settings") and P.is_noise("New Folder (2)")
    assert not P.is_noise("Christmas 2009") and not P.is_noise("2009-12-25") and not P.is_noise("Ann")
    assert P.tidy("Copy of Christmas 2009 - Copy (2)") == "Christmas 2009"


def test_a_named_folder_gets_its_year_from_its_name_or_a_parent():
    out, groups = P.by_folder([
        E(1, "My Documents/My Pictures/2009/Christmas 2009", (2010, 1)),
        E(2, "My Documents/My Pictures/2011/Garden", None),
        E(3, "Pictures/Italy trip", (2014, 7)),
        E(4, "Pictures/Italy trip/Day 1", (2014, 7)),
    ])
    assert out[1] == ["Photos", "2009", "Christmas 2009"]
    assert out[2] == ["Photos", "2011", "Garden"]
    assert out[3] == ["Photos", "2014", "Italy trip"]
    assert out[4] == ["Photos", "2014", "Italy trip", "Day 1"]      # a folder stays together


def test_a_folder_of_folders_from_different_years_is_split():
    out, _ = P.by_folder([E(i, "Pictures/Holidays/Italy", (2014, 7)) for i in range(3)] +
                         [E(10 + i, "Pictures/Holidays/Spain", (2015, 8)) for i in range(3)] +
                         [E(20 + i, "Pictures/Wedding/Ceremony", (2012, 6)) for i in range(2)] +
                         [E(30 + i, "Pictures/Wedding/Party", (2012, 6)) for i in range(2)])
    assert out[0] == ["Photos", "2014", "Italy"] and out[10] == ["Photos", "2015", "Spain"]
    assert out[20] == ["Photos", "2012", "Wedding", "Ceremony"] and out[30] == ["Photos", "2012", "Wedding", "Party"]


def test_camera_dumps_and_undated_folders():
    out, groups = P.by_folder([
        E(1, "DCIM/100CANON", (2009, 12), camera=True, label="SD card"),
        E(2, "DCIM/100CANON", (2009, 12), camera=True, label="SD card"),
        E(3, "DCIM/101CANON", None, None, camera=True, label="SD card"),
        E(4, "My Pictures", None, (2008, 3)),
    ])
    assert out[1] == ["Photos", "2009", "2009-12 camera import"]
    assert out[3] == ["Photos", "_Undated", "SD card 101CANON"]
    assert out[4] == ["Photos", "2008", "2008-03 My Pictures"]
    assert next(g for g in groups if g.root == ("My Pictures",)).estimated


def test_same_name_different_folders_are_told_apart_by_drive():
    out, _ = P.by_folder([E(1, "Pictures/Christmas 2009", vol=1, label="Old PC"),
                          E(2, "Backup/Christmas 2009", vol=2, label="Laptop"),
                          E(3, "Stuff/christmas 2009", vol=2, label="Laptop")])
    assert out[1] == ["Photos", "2009", "Christmas 2009"]
    assert out[2] == ["Photos", "2009", "Christmas 2009 (Laptop)"]
    assert out[3] == ["Photos", "2009", "christmas 2009 (Laptop 2)"]


def test_folders_already_in_the_archive_keep_their_names():
    out, _ = P.by_folder([E(1, "Backup/Christmas 2009", vol=2, label="Laptop"),
                          E(2, "Pictures/Christmas 2009", vol=1, label="Old PC")],
                         pinned={1: ["Photos", "2009", "Christmas 2009"]})
    assert out[1] == ["Photos", "2009", "Christmas 2009"]
    assert out[2] == ["Photos", "2009", "Christmas 2009 (Old PC)"]
    out, _ = P.by_folder([E(1, "Pictures/Christmas 2009")], taken={"photos/2009/christmas 2009"})
    assert out[1] == ["Photos", "2009", "Christmas 2009 (Old PC)"]


def test_by_date_and_by_origin():
    entries = [E(1, "Pictures/Party", (2010, 5)), E(2, "Pictures/Party", None, (2011, 2)), E(3, "x", None, None)]
    assert P.by_date(entries) == {1: ["Photos", "2010", "2010-05"], 2: ["Photos", "2011", "2011-02"],
                                  3: ["Photos", "_Undated", "Old PC", "x"]}
    assert P.by_origin(entries)[1] == ["Photos", "Old PC", "Pictures", "Party"]
