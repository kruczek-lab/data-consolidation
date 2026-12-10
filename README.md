# Archivist

A self-hosted web app that consolidates many old drives into one deduplicated, verified
archive. **The source drives are never written to.**

It runs on a dedicated Linux PC and is used from a laptop or phone browser on your home
network. Plug in a few drives at a time: each one is set read-only in the kernel,
mounted read-only, health-checked, cataloged and fingerprinted. Then you search, compare
and (in later phases) build one clean archive.

**Status: Phase 3 of 6.** You can see what's on every drive: health, connection speed,
what exists only on that drive, and where every copy of a file lives. Every photo,
video and song is also decoded while it's hashed (from the same read), and graded
Healthy, Worth a look or Damaged with a plain reason and a preview showing the damage.
The Duplicates screen shows:

- folders that are in more than one place;
- the same photo in several versions (smaller, re-saved, damaged), with the best one
  marked;
- bursts and edits, which are always kept;
- re-encoded videos;
- exact copies, by wasted space;
- photo libraries, apps and repositories, which are kept whole.

Nothing is decided or copied yet.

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
```

## Layout

| Path | What |
|---|---|
| `archivist/safety/` | the only code that reads sources (read-only) or writes files (confined) |
| `archivist/helper/` | the small root helper: read-only mounts, SMART, destination allowlist |
| `archivist/devices/` | probing drives, link speed, SMART verdicts, identity, attach/detach |
| `archivist/scan/` | inventory walk, hashing (BLAKE3), junk/system-drive rules, per-drive totals |
| `archivist/analysis/` | duplicates: units and libraries, duplicate folders, similar photos and videos (catalog and preview cache only) |
| `archivist/integrity/` | damage checks (JPEG, HEIC/PNG/TIFF, RAW, video, audio, documents), the read-once check runner, previews |
| `archivist/worker.py`, `archivist/jobs/` | durable background jobs, resume after unplug or reboot |
| `archivist/web/` | FastAPI app (LAN-only, login, CSRF header) and the prebuilt UI |
| `archivist/testdata/` | generator for simulated drives with known contents, real media and a damaged set |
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
