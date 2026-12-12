# Archivist

A self-hosted web app that consolidates many old drives into one deduplicated, verified
archive. **The source drives are never written to.**

It runs on a dedicated Linux PC and is used from a laptop or phone browser on your home
network. Plug in a few drives at a time: each one is set read-only in the kernel,
mounted read-only, health-checked, cataloged and fingerprinted. Then you search, compare
and (in later phases) build one clean archive.

**Status: Phase 6 of 6 under way.** You can see what's on every drive: health,
connection speed, what exists only on that drive, and where every copy of a file lives.
Every photo, video and song is also decoded while it's hashed (from the same read), and
graded Healthy, Worth a look or Damaged with a plain reason and a preview showing the
damage. Duplicates are found (folders in several places, photos in several versions,
bursts, edits, re-encoded videos, exact copies, libraries kept whole) and **decided**:

- each identical file is archived once, from the most sensible place, with the reason;
- duplicate folders keep one copy plus everything only the others have;
- a worse version of a photo is only left out when that's certain; everything else is
  kept, with a suggestion on the **Review** screen when it's worth your time;
- damaged files with no healthy copy go to quarantine.

Review is optional and fast (keys on a computer, swipes on a phone), every choice can be
undone, spot-checks show how often each rule is right, and the rules can be reordered
in Settings with a preview of what would change.

**Music (Phase 5).** The same recording is recognised by its sound across MP3, AAC,
FLAC and WAV, whatever it's called or tagged; the best copy is kept, worse copies are
left out only when that's certain, and remasters and live versions are always kept. The
**Music** screen shows the Music folder as it will be: songs filed by artist and album
(compilations together, songs without enough tags kept apart, never guessed), and your
playlists rebuilt to point at the songs that are kept, with ratings and play counts
from old iTunes libraries saved alongside.

**The copy plan and copying (Phase 6).** The **Plan** screen shows where every file
will go (photos by year and folder, music by artist and album, everything else in its
own folders), what's left out and why, names changed for Windows, and how many archive
disks it needs. The archive can span several blank disks of any size: they fill in
order (music, then photos, then everything else), folders stay together where they fit,
and the Plan screen shows what goes on each disk. A no-loss check confirms every file
found is either in the plan or left out for a reason. You approve the plan; it's made
again by itself when scans or decisions change. **Start copying** switches dry run off
and copies the plan one archive disk at a time and drive by drive, telling you which
drive or disk to plug in next. Every file is hashed as it's read, written, read back
from the archive disk and checked before it counts; a file that reads differently from
its scan is taken from another drive, or kept in quarantine if no drive has a good copy.
Archived files are byte-for-byte the same as their sources (no tags are written), and
every archive disk gets a README saying what's on it and on the others, a manifest of
the whole archive with every file's BLAKE3 hash and disk, and a report of what became of
every file on every drive. Once a month (or when you ask) every file in the archive is
read back and checked; damaged files are repaired from the second copy, another archive
disk or a source drive. An optional second copy keeps every archive disk's files on a
second set of disks (one the same size per archive disk, or a bigger one holding
several). Better copies found later move replaced files aside, never deleting them until
you say so.

- Design: [docs/DESIGN.md](docs/DESIGN.md)
- Setup guide: [docs/SETUP.md](docs/SETUP.md)

## Quick start

On the Archivist PC (Ubuntu Server 26.04 LTS recommended; 24.04 LTS also works):

```sh
git clone https://github.com/kruczek-lab/data-consolidation.git && cd data-consolidation
sudo ./deploy/setup.sh
```

Then open `http://<that-pc>:8470` and plug in a drive.

To try it anywhere, with simulated drives and nothing real touched:

```sh
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/archivist dev --password demo-password     # http://127.0.0.1:8470
.venv/bin/archivist dev --password demo-password --disk-mb 12   # small blank disks: the archive spans several
```

## Layout

| Path | What |
|---|---|
| `archivist/safety/` | the only code that reads sources (read-only) or writes files (confined) |
| `archivist/helper/` | the small root helper: read-only mounts, SMART, the archive disks' allowlist |
| `archivist/devices/` | probing drives, link speed, SMART verdicts, identity, attach/detach |
| `archivist/scan/` | inventory walk, hashing (BLAKE3), junk/system-drive rules, per-drive totals |
| `archivist/analysis/` | duplicates: units and libraries, duplicate folders, similar photos and videos (catalog and preview cache only) |
| `archivist/music/` | music: fingerprints, frequency profile, copies of playlists and player libraries, the Music folder's layout, rebuilt playlists |
| `archivist/archive/` | the archive disks: packing them, checking, repairs, the second copy, replaced files |
| `archivist/plan/` | the copy plan: what goes where, safe and unique names, photo folders, pre-flight checks |
| `archivist/integrity/` | damage checks (JPEG, HEIC/PNG/TIFF, RAW, video, audio, documents), the read-once check runner, previews |
| `archivist/worker.py`, `archivist/jobs/` | durable background jobs, resume after unplug or reboot |
| `archivist/web/` | FastAPI app (LAN-only, login, CSRF header) and the prebuilt UI |
| `archivist/testdata/` | generator for simulated drives with known contents, real media and a damaged set; messy music drives (`--music`) |
| `frontend/` | Svelte 5 UI source; `npm run build` writes `archivist/web/static` |
| `deploy/` | setup script, udev rules, systemd units, config template |
| `tests/` | unit, end-to-end, resilience and real-filesystem tests |

## Development

```sh
.venv/bin/python -m pytest -q                       # all tests (~2 min; needs ffmpeg, flac, djpeg)
sudo .venv/bin/python -m pytest tests/test_real_filesystems.py -v   # real images on loop devices
cd frontend && npm install && npm run dev            # UI with hot reload, proxying /api to `archivist dev`
cd frontend && npm run build                         # rebuild archivist/web/static before committing
```
