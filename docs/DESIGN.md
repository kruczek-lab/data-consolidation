# Archivist: design proposal

*Working name. Status: **proposal, revision 3, awaiting your OK**. Nothing below is built yet.*

This document covers the architecture, database schema and UI screens, plus the
setup, testing and phase plan around them. The main changes in revision 2:

- **Sources are mostly NTFS and FAT, plus a few HFS+.** FAT handling is added:
  local-time timestamps, codepages, weak volume IDs (§8.2). RAID and NAS disk
  support is dropped from scope.
- **Old Windows and macOS system drives** get a profile: user folders are
  archived, and the OS and installed programs are skipped by default (§4.3).
- **Old iTunes, WMP and Winamp libraries are no longer atomic.** Their music
  goes through the cleanup, their playlists and play history are kept, and the
  databases themselves are skipped by default (§4.6).
- **Little metadata:** photos are organized by folder name, and a folder always
  stays together (§4.7). Matching relies more on pixels and filenames (§4.4).
  Similar-video detection is added.
- **At 2–4 TB in total, every file is fully hashed by default** (§4.1).
- **Destination:** any mounted drive, with a second-copy option (§8.5).
- **Archive disk format: NTFS**, so both Macs and Windows PCs can read it. It
  is sized for this PC's 16 GB of RAM and 500 GB SSD (§3.3, §7.4, §8.5).

---

## 0. Summary

Archivist is a self-hosted web app. It runs on your Linux box and catalogs every
old drive you plug in. It then works out what is duplicated, damaged or unique,
proposes a clean archive, and copies to the destination only after you approve
the plan. Every copy is checked by re-hashing it after it is written.

There are two design principles. They follow your two priorities.

1. **Sources are protected by layers, not by promises.** The app itself never
   opens a source file for writing. The disks are also set read-only in the
   kernel before anything mounts them, filesystems are mounted read-only without
   journal replay, and the service runs as a user that cannot write there (§2).
2. **Review is optional, never blocking.** Every group has a *safe default*:
   keep everything that isn't provably redundant. The engine only drops a copy
   when it is highly confident. Anything less certain stays as "keep both", and
   if it would save meaningful space it also appears in the review queue as a
   suggestion. If you never open the review queue, the archive is still complete
   and correct, just somewhat larger. The queue is sorted by space saved, so ten
   minutes of review gets you most of the benefit (§5.6).

---

## 1. How you'll use it (the multi-session workflow)

Because only a few drives can be connected at once, the app is organized around
**sessions at the machine**. Each time you sit down, the dashboard says which
drives to connect next and why.

| Round | What happens | Drive time | Needs drives? |
|---|---|---|---|
| **1. Inventory** | Plug in, label it, quick metadata walk (names, sizes, dates), SMART, link speed. | Minutes per drive | Yes, one at a time or several |
| **2. Deep scan** | Hashing, integrity checks, photo/audio analysis, previews cached to SSD. Suggested order: **riskiest drive first** (worst health, most data that exists only on it). | Hours (one full read of the media on the drive) | Yes |
| **3. Analyze and review** | Grouping, auto-resolution, optional review, plan preview. | None | **No.** Works with all drives unplugged, because previews are cached. |
| **4. Execute** | Copy and verify. The *drive-swap planner* computes the fewest drives you need to connect. Identical bytes can be copied from whichever connected drive has them, so some drives may not be needed at all. | One read of what is kept | Yes |
| **5. Verify** | Re-hash the archive against the catalog. Can repeat monthly. | None (destination only) | No |

Doing round 1 for every drive before deep scans is recommended but not
required. It gives an early "what's on every drive" map within an evening, and
it lets the app suggest the deep-scan order. You can also do the inventory and
deep scan in a single connection. Every file is fully hashed by default (§4.1),
so no drive ever has to be reconnected just to confirm a match.

---

## 2. Safety model (priority #1)

### 2.1 Never write to a source: defense in depth

| Layer | Mechanism | Stops |
|---|---|---|
| 1. Kernel block-device read-only flag | A udev rule runs `blockdev --setro` on **every disk and partition except** the system disk and registered destination(s), identified by serial/WWN and double-checked against currently mounted rw filesystems. This is **default-deny**: an unknown disk is read-only before anything can mount it. | Userspace writes to the device are refused (`EPERM`). Filesystem drivers check this flag and refuse to replay journals. This is the standard software write-blocker used in forensics. It is strong but not as absolute as a hardware write blocker (see 2.3). |
| 2. Read-only mounts, no recovery | A small privileged helper mounts with `ro,noatime,nosuid,nodev,noexec` plus filesystem-specific no-replay options (ext4 `noload`, XFS `norecovery`, Btrfs `rescue=nologreplay`). See the table in §8.2. | Journal replay. A plain `ro` mount of a dirty ext4 volume **writes** to the disk unless `noload` is given. |
| 3. No auto-assembly or automount | Disable mdadm incremental assembly (`AUTO -all`), LVM auto-activation, udisks2 and desktop automounters. | Old NAS disks being assembled into RAID and **resynced**, which is a write. |
| 4. Unprivileged service, read-only capability | Web and worker run as user `archivist`. The worker gets `CAP_DAC_READ_SEARCH`, which allows reading any file regardless of permissions and grants no write rights. Only the root helper mounts, and it has a fixed command allowlist. | Accidental writes by app code; permission problems on ext4/HFS+ drives from other machines. |
| 5. One code path for source I/O | All source reads go through `SourceReader` (opens `O_RDONLY` only). All writes go through `DestWriter`, which refuses any real path outside the destination root. A test fails the build if any other module opens files under the source mount root. | Future bugs. |
| 6. Destination is never auto-selected | Choosing a destination requires typing its label. The app refuses a disk that holds a registered source volume. The app **never formats** anything. | Picking a source drive as the destination by mistake. |
| 7. Dry-run ON by default | Copy jobs refuse to start unless a plan is approved *and* dry-run is switched off, with a confirmation. An approved plan goes stale if the catalog changes afterwards. | Copying before you've seen the plan. |

`archivist doctor` (also on Settings → Safety) re-checks layers 1–4 live. It
confirms the udev rule is active, every source block device has `ro=1`, mounts
have the expected options, and indexers are off. It shows green or red with a
plain explanation.

### 2.2 Never lose data

- **No-loss invariant**, enforced in code and tests: every distinct content
  found on any source ends up in exactly one of these states. It is archived
  (maybe flagged), quarantined, explicitly skipped as junk (listed in the
  report), or reported as unreadable with the reason. It is never silently
  missing.
- Copies go to a temporary name. Then `fsync`, rename, `fsync` the directory,
  evict the file from the page cache (`POSIX_FADV_DONTNEED`), re-read from disk
  and compare the BLAKE3 hash. Only then is the item marked done in the
  catalog. Power loss at any point leaves either nothing or a fully verified
  file.
- The destination is additive. A later, better plan (for example, a healthier
  copy found on a drive scanned later) moves the superseded file to
  `_Archivist/superseded/` instead of deleting it. Purging that folder is a
  separate, explicit action.

### 2.3 Honest limits

- The kernel read-only flag plus read-only mounts is what forensic labs use in
  software. If a drive is irreplaceable *and* failing, the gold standard is a
  hardware write blocker or a ddrescue image (§3.4). Then the original drive is
  read once, sequentially, and never mounted.
- SMART queries and reads cannot repair a dying drive. The app minimizes reads:
  each byte is read once per deep scan and once per copy. It stops at the first
  sign of trouble instead of hammering the drive.

---

## 3. Architecture

### 3.1 Processes

```
                 laptop / phone browser (LAN only)
                          │ HTTPS or HTTP + login, SSE for live progress
┌─────────────────────────▼──────────────────────────┐
│ archivist-web.service   (user: archivist)          │
│ FastAPI · REST JSON API · SSE · static Svelte app  │
│ reads catalog, writes only small user actions      │
└───────────────┬────────────────────────────────────┘
                │ SQLite (WAL) on internal SSD: /var/lib/archivist/catalog.db
┌───────────────▼────────────────────────────────────┐
│ archivist-worker.service (user: archivist,         │
│                           CAP_DAC_READ_SEARCH)     │
│ job runner: one reader lane per source disk,       │
│ CPU pool for decode/hash/analysis, single DB       │
│ writer, scheduler (nightly backup, spot checks),   │
│ udev monitor (attach/detach), ntfy notifier        │
└───────────────┬────────────────────────────────────┘
                │ Unix socket, allowlisted commands only
┌───────────────▼────────────────────────────────────┐
│ archivist-helper.service (root, tiny)              │
│ mount-ro / unmount / setro / smartctl /            │
│ cryptsetup --readonly / losetup -r / ddrescue      │
└────────────────────────────────────────────────────┘
   source disks → /srv/archivist/src/<volume-id>   (read-only)
   destination  → /srv/archivist/dest              (read-write)
   caches       → /var/lib/archivist/cache         (thumbnails, previews, audio clips)
```

Why three processes:

- **Separate worker.** Closing the browser, restarting the web UI or a UI crash
  never touches running jobs. The worker restarts on its own (`Restart=always`)
  and resumes from checkpoints.
- **Separate root helper.** Almost nothing runs as root. The helper's whole job
  is a few hundred lines you can read: it mounts sources read-only, mounts and
  registers archive disks, and erases a new drive that holds nothing of yours
  (§8, *Erasing a new drive first*), checking that itself.
- **Mounts that outlive the helper, and folders that are only folders.** An NTFS
  (or APFS) mount is a program, ntfs-3g, that runs for as long as the disk is
  mounted. Started straight from the helper it belonged to the helper's service,
  and systemd stops a service's programs with it, so every restart of the helper
  (each update does one) unmounted the NTFS drives while they stayed plugged in.
  What's left is the mount folder, an empty folder on the system disk that
  belongs to root. In one copy run that turned into *Writing on archive disk 1
  failed: Permission denied*, with advice to check the disk that didn't apply.
  So now:
  - the helper starts each FUSE mount in a systemd scope of its own
    (`systemd-run --scope`), and it keeps running until the disk is unmounted;
  - the device number of every mount is noted when it's made
    (`attached_device.mount_dev`), and a folder counts as the drive only while
    it's still on that device (`devices/mounts.py`). Jobs, the archive's writer
    and the catalog backup all check that, so a folder left behind is never
    scanned, read from or written to;
  - the worker notices a drive that's still plugged in but whose mount went
    away, and mounts it again (a dead ntfs-3g mount is unmounted first). Jobs
    that stopped meanwhile carry on as when a drive comes back;
  - a scan whose drive's mount changed while it was listed lists the drive
    again, so no file is taken as gone because of an empty folder;
  - a job going on after a pause is dated anew, so the stall watch doesn't call
    it stalled before it has reported anything; a copy job reports *Getting
    ready* before its first file, its bytes counter moves while a big file is
    read, it says when it reads a batch back, and its first batch is small (25
    files or 256 MB), so the first checked copies show soon. `SIGUSR1` makes the
    worker write every thread's stack to the journal;
  - writing on an archive disk that's refused (*Permission denied*) is checked
    first: if the disk's folder isn't the disk any more, copying waits for it
    as for an unplugged disk. If the disk is mounted, copying pauses with what
    was refused, and where, as a permission problem, not damage.

### 3.2 Stack

| Layer | Choice | Why |
|---|---|---|
| Backend | Python 3.11+ | Your requirement. Best ecosystem for image, audio and metadata work. Ubuntu 26.04 and 24.04 ship 3.14 and 3.12 (Debian 12 ships 3.11); the tests pass on 3.11 to 3.14. |
| Web | FastAPI + Uvicorn | Typed request/response models, which also generate TypeScript types for the frontend. Built-in async SSE. Small footprint. |
| Catalog | SQLite in WAL mode, stdlib `sqlite3`, hand-written SQL, numbered migrations | One file on the SSD, crash-safe, handles millions of rows easily. Explicit SQL and transactions instead of an ORM, which matters for batch performance and for reasoning about crash safety. |
| Jobs | Own durable job table plus the worker process | Resumes after reboots and power loss. No Redis/Celery to install or babysit. |
| Live progress | Server-Sent Events | One-way push, reconnects automatically, works well on phones. Simpler than WebSockets. |
| Frontend | **Svelte 5 + Vite, as a static single-page app with a small router** (as built in Phase 1; SvelteKit and Tailwind turned out to be unnecessary) | The review queue needs real client-side interaction: keyboard model, swipe gestures, synced zoom, A/B flipping, undo, drag-to-reorder rules, a large lazy tree. Svelte compiles to small, fast bundles (good on older phones) with less boilerplate than React. It is **built to static files and committed**, so the server needs no Node.js. |
| Hashing | BLAKE3 (`blake3`) | Cryptographic strength at over 1 GB/s per core with SIMD on older Intel CPUs, well above any USB drive's read speed. One algorithm everywhere. |
| Images | Pillow (libjpeg-turbo), pillow-heif, rawpy (LibRaw), numpy, ImageHash, ExifTool in stay-open mode | ExifTool is the most complete reader for MakerNotes, Live Photo IDs, burst IDs, QuickTime dates and RAW. |
| Audio/video | ffmpeg/ffprobe, `flac`, Chromaprint, mutagen + `mediafile` | `flac -t` checks the MD5 stored inside every FLAC file. |
| Online (optional) | pyacoustid, musicbrainzngs | Rate-limited, cached in the catalog, resumable. |
| Devices | pyudev, smartmontools, util-linux, cryptsetup, ntfs-3g/ntfs3, exfatprogs, hfsprogs, apfs-fuse, gddrescue | |
| Auth | argon2id password hash, signed HttpOnly SameSite=Strict session cookie, login rate limit | |

I considered HTMX with server templates (no build step at all). It would make
the review queue and tree views noticeably clunkier, which is where your time
goes, so I recommend Svelte.

### 3.3 Concurrency on a modest PC

- **One reader thread per physical source disk** (two if it's an SSD).
  Parallel reads on one spinning disk cause seeking and can halve throughput.
  Different disks scan in parallel.
- **Read-once pipeline.** Each file is read sequentially once. The bytes go to
  the hasher and, for media files up to a size cap, into a RAM buffer that the
  checkers work from (via `/dev/shm` when a tool needs a path). Large videos are
  the exception: the hash pass and the ffmpeg check run at the same time on the
  same file, so the second reader is served from the page cache.
- **CPU pool** with *cores − 1* workers for decode and analysis. The reader
  pauses when about 2 GB of data is in flight. That's sized for your 16 GB
  of RAM, and the whole app stays under about 6 GB. Jobs report what limits them, for example "Limited by: drive speed" or
  "Limited by: CPU (HEIC decoding)", so you know whether a faster port would
  help.
- On HDDs, files are read in on-disk order where the filesystem exposes it
  (FIEMAP on ext4/NTFS; inode order as a fallback). This helps a lot with
  folders of many small files.
- All catalog writes go through one writer thread in batched transactions
  (about every 500 files or 2 s).

### 3.4 Drive lifecycle

```
udev "add" ─► set read-only (udev rule) ─► probe: partitions, fs type, encryption, SMART, link speed
          ─► identify: match to a registered volume?
               ├─ confident match → mount read-only, resume any paused job
               ├─ ambiguous / new  → UI asks: "Is this 'WD Passport 2014'?" or "Name this drive"
               ├─ encrypted        → UI shows how to unlock read-only (exact command)
               └─ unhealthy        → warning + "image it with ddrescue first" (guide or job)
udev "remove" or ENODEV/ENXIO ─► pause job (checkpoint saved), lazy-unmount, notify
```

- **Identity.** A volume is identified by its filesystem UUID, partition UUID,
  label, size and partition offset, plus the disk serial/WWN when the USB
  bridge reports a real one. Many enclosures report fake or identical serials,
  so the app detects that. It also keeps a *content fingerprint*: a hash of the
  root directory listing plus metadata of a few sampled files. That is the only
  way to recognize cloned drives or FAT/exFAT volumes whose 32-bit serials
  collide, since we can't write a marker file. If the evidence is weak or
  conflicting, you confirm once in the UI.
- **Disconnect handling.** Detected immediately via udev, or on the first
  `ENODEV`/`ENXIO`/`EIO` after re-checking that the device still exists. The job
  pauses with `waiting_for_drive` and gets one log entry, not thousands. When
  the drive comes back it is re-identified and the job resumes (configurable).
  The kernel log is checked so the pause can explain likely causes in plain
  words:
  - repeated USB resets with UAS bridges: suggests the `usb-storage` quirk, and
    the setup guide shows how;
  - under-voltage: suggests a powered hub;
  - autosuspend: setup disables it for storage devices.
- **Failing-drive detection.** Read errors, or reads that stall for more than N
  seconds (a dying disk retrying a sector), pause the job after a small
  threshold. The pause recommends imaging the drive.
- **Imaging.** The app runs **ddrescue** as a resumable job with a progress map
  (`-n` first pass, retries later). The image is registered as a volume linked
  to the original (`losetup -r -P`, mounted read-only) and all further reads
  come from the image. A first version will have the guide and a manual
  command. The in-app job comes with Phase 1 if it fits, otherwise early in
  Phase 2.

---

## 4. Pipelines

### 4.1 Scanning and hashing

**Inventory** (resumable per directory; finished directories are checkpointed):
- Walk the tree with `os.scandir`. Store each name's raw bytes **and** its NFC
  form, which is used for comparison, search and destination names.
- Record size, mtime/ctime (and btime where available), inode and link count.
  Hard links are hashed once.
- Symlinks are recorded but never followed.
- **Junk rules** (configurable): `.DS_Store`, `Thumbs.db`, `desktop.ini`,
  `._*` AppleDouble files, `$RECYCLE.BIN`, `.Trashes`, `.Trash-*`,
  `.Spotlight-V100`, `.fseventsd`, `System Volume Information`,
  `.TemporaryItems`. Junk directories are not entered. Junk files are cataloged
  by name and size only, and are always kept intact *inside* atomic items.
  Trash contents are skipped by default, with an option to include them.
- **Placeholders are detected and never counted as data**: iCloud `.icloud`
  stubs, OneDrive and Dropbox cloud-only reparse points, NTFS EFS-encrypted
  files, and macOS-compressed (decmpfs) files on HFS+, which Linux can't
  decompress. The report says "This file's content isn't actually on this
  drive", not "corrupt".

**Hashing policy.** At your scale the default is to **hash every file in
full**. With 2–4 TB in total, this costs at most a few extra hours of reading
across all drives. Media is read in full anyway, so only large non-media files
get an extra read. In return, every unreadable sector shows up during the scan,
while you can still image the drive, and no drive ever needs reconnecting to
confirm a match.

The smart policy you asked for (size first, then partial, then full only where
needed) stays available as a setting for bigger collections:

| File | What gets computed | Cost |
|---|---|---|
| All | size | free |
| ≤ 1 MiB | full BLAKE3 | one small read, same cost as a partial hash |
| Photo, video or audio (any size) | full BLAKE3 **during the integrity read** | no extra I/O, since media is read in full anyway |
| Other large files | partial hash (BLAKE3 of size + first 64 KiB + last 64 KiB) | two small reads |
| …which share size and partial hash with any other file in the catalog | full BLAKE3 | one full read |

In smart mode, if a match turns up against a file on a drive that's now
disconnected, that file is marked `pending_reconnect`. The dashboard then says,
for example, *"Connect 'Seagate 2012' to confirm 132 possible duplicates
(4.2 GB to read)."* Unconfirmed matches are **never** treated as duplicates;
they're kept. Any file without a full hash gets one at copy time.

**Progress:** files and bytes done/total, rate (exponentially weighted MB/s and
files/s), ETA, current folder, error count and the limiting factor. The worker
writes progress to the DB about once a second and the web process streams it
over SSE.

### 4.2 Integrity grading

Grades are **Healthy / Suspect / Corrupt**. Two more states exist:
**Unreadable** (an I/O error on *that drive*; the content may be fine on another
drive or via ddrescue) and **Unchecked**.

Health belongs to the *content*, not the file instance, so each distinct content
is checked once no matter how many copies exist. Every reason has a code and a
plain sentence, for example: *"The file ends early. The bottom 38% of the photo
is missing and shows as gray."*

| Type | Checks |
|---|---|
| JPEG | Full entropy decode with truncated loading **off** and libjpeg warnings captured ("Premature end of JPEG file", "Corrupt JPEG data"). Decode runs at reduced DCT scale: still parses every byte of compressed data but is several times faster. Structural walk to EOI, tolerating legitimate data after it (MPF multi-picture, vendor trailers). **Visual check:** looks for MCU-row bands that are perfectly flat gray, black or green, especially running to the bottom edge, and for sudden color or offset tears between block rows. **Embedded EXIF thumbnail check:** the camera made that thumbnail from the intact image, so if the thumbnail shows content where the main image is flat, that is strong evidence of damage. |
| HEIC | Full decode via libheif. Checks item and tile structure. |
| PNG | Chunk CRCs, IEND present, full decode. |
| TIFF | Full decode of all pages/strips. |
| RAW (CR2, NEF, ARW, DNG, …) | LibRaw unpack of the sensor data catches truncation and data errors. The embedded JPEG preview is checked as above. |
| Video | ffprobe (streams, duration, missing moov). Demux-only pass of the whole file (`-c copy -f null`), which is I/O-bound and catches truncation and container damage. Decode of the first and last 10 s. Full decode is optional because it's slow on an older CPU. |
| Audio | Full decode with ffmpeg, error count, and decoded duration compared with the header. `flac -t` checks FLAC MD5. DRM flagged (`.m4p`, `drms` sample entries). |
| Other | Zero-byte files (flagged as empty, not corrupt). All-NUL head and tail ("contains only zeros, common after a failed copy"). ZIP/Office end-of-central-directory, PDF `%%EOF`. These use the head and tail bytes already read for the partial hash, so they cost no extra I/O. |

Thresholds are conservative. Decoder errors or truncation mean **Corrupt**. A
visual anomaly alone, with no decoder error (a night sky, a gray wall), means at
most **Suspect**. False-positive traps for exactly these cases are in the test
set (§9).

**As built (Phase 2).** Measured on real photos while building it, three things
changed from the plan above:

- *A sector of zeros can decode without any warning.* JPEG's Huffman codes often
  resynchronise, so a blanked 4 KB cluster in the middle of a photo can decode with
  no complaint from either decoder, and the rest of the picture is shifted in color.
  Two signals catch it: a sector-sized run of `0x00` or `0xFF` inside the compressed
  data (impossible with the standard tables; allowed only when every table gives its
  all-zero code to "nothing here", which the checker reads from the file), and the
  EXIF thumbnail comparison, which is now general: the decoded picture is scaled to
  the thumbnail's size, and rows where most of the width no longer matches, below
  rows that do, mean damage. A thumbnail that doesn't match at the top (an edited
  photo) is ignored.
- *"N extraneous bytes before marker 0xd9" is harmless only when N is small.* Real
  damage that desynchronises the decoder produces this same warning with hundreds of
  bytes; up to 16 is treated as an encoder quirk.
- *Videos up to a minute are decoded in full*, longer ones at the start, middle and
  end (plus the full demux). AVI headers state their frame count, so a cut-off AVI is
  caught; WAV/AIFF headers state their size, likewise.

Measured on twelve real photographs with each kind of damage at four positions
(with and without a camera thumbnail): truncation with or without an end marker,
zeroed 512 B and 4 KB sectors, and 4 KB of random data are all graded Corrupt
(100%). 4 KB of another photo's data (a FAT cross-link) is Corrupt in 96% of cases
when the photo has a camera thumbnail and 85% when it doesn't, and Suspect in the
rest. 4 KB of text is Corrupt in 92% / 50% and Suspect in the rest. None of 216 healthy
variants (quality 60–95, progressive, optimised tables, grayscale, letterboxed
thumbnails, 4× upscales) was flagged. A single flipped bit usually leaves no
visible damage and is usually not detected; nothing short of a second copy can
tell those apart, which is what Phase 3's similar-photo matching is for.

The read-once pipeline: while a file is hashed, a picture's bytes stay in memory and
a video's or song's are teed to a staging file in RAM (`/dev/shm`, or the SSD above
512 MB); the bytes checked are exactly the bytes hashed. Pictures are decoded in a
pool of processes (cores − 1), video and audio by ffmpeg from two threads. A memory
budget (1.5 GB per scan) makes hashing wait when checks fall behind. Decoder
processes drop the worker's `CAP_DAC_READ_SEARCH` when they start, and ffmpeg runs
through `setpriv` without it: they only see bytes they were handed. A decoder that
crashes takes down one process; its files are retried one at a time and the one that
crashes again is graded Suspect. Files hashed before checks existed (Phase 1) are
re-read once at the next scan of their drive, and their hash is verified on the way;
a mismatch is reported as a sign of an unreliable drive.

### 4.3 Units, atomic items and classification

**Photo units** keep things together throughout. A unit is a primary image plus
its companions in the same folder:
- RAW+JPG pairs (same stem);
- sidecars (`.xmp`, `.aae`, `.thm`);
- Live Photo pairs (HEIC/JPG + MOV), matched by Apple's ContentIdentifier,
  falling back to same stem and a MOV of 4 seconds or less.

Units are compared as wholes. If drive A has CR2+JPG and drive B has only the
same JPG, A's unit is kept and B's JPG is a duplicate. Companions that exist
only in another copy (for example an extra `.xmp`) are merged in. Two
*different* sidecars for the same photo can't be merged, so both are kept and
the case goes to review. This is rare.

**Atomic items** are detected by directory signature (the rules are
configurable). They are never deduplicated or reorganized internally. They are
deduplicated only as exact whole units, by a Merkle hash over relative path and
content. Near-identical versions are kept and offered as optional space
savings, never dropped automatically.

| Kind | Signature |
|---|---|
| Apple Photos / iPhoto / Aperture | `*.photoslibrary`, `*.photolibrary`, `*.aplibrary` |
| Lightroom catalog | `*.lrcat` + `* Previews.lrdata` + `* Smart Previews.lrdata` + `*.lrcat-data` + catalog `Backups/` |
| Old iTunes / WMP / Winamp libraries | **Not atomic**, since your libraries are no longer used. Their music goes through the cleanup; see §4.6, *Old player libraries*. |
| App bundles | `*.app` |
| Git repositories | a working tree containing `.git/`, or a bare repo |
| Virtual machines | `*.vmwarevm`, `*.pvm`, `*.utm`, VMware folders with `.vmx` + `.vmdk` |
| Also | `*.sparsebundle`, `*.fcpbundle`, `*.imovielibrary`, `*.logicx`, `*.band`, Time Machine `Backups.backupdb` (only the latest snapshot is scanned) |

Files inside an atomic item never count as "a copy exists" for loose files by
default. A loose photo that also exists inside a Photos library is kept, so you
never have to open a library package to reach it. The report shows the overlap
("2,300 photos also exist in 'Photos Library 2016', 8 GB").

**Old system drives.** A volume that holds a Windows install
(`Windows/System32`, `pagefile.sys`, `Program Files`) or a macOS install
(`System/Library/CoreServices`) gets the *system drive* profile:
- **Kept:**
  - everything in user folders (`Documents and Settings/*`, `Users/*`):
    Desktop, Documents/My Documents, Pictures, Music, Videos, Downloads,
    Favorites;
  - known valuable app data inside AppData or Library: mail stores such as
    Outlook `.pst`, Outlook Express `.dbx` and Thunderbird profiles; browser
    bookmarks; Sticky Notes; saved games.
- **Skipped by default:**
  - Windows OS and programs: `Windows`, `Program Files*`, `ProgramData`
    caches, `pagefile.sys`, `hiberfil.sys`, `swapfile.sys`, `$WINDOWS.~BT`,
    `Windows.old/Windows`, `MSOCache`, driver folders;
  - macOS: `System`, `Library` caches, `Applications`, `private/var`.
- **Anything outside those known folders** (say, `C:\Family Stuff`) is kept.

The plan lists every skipped folder with its size, and one click includes it.

**Classification**, which decides what gets reorganized:
- **Photos:** camera-like images (camera EXIF, RAW, or from DCIM/phone folders).
- **Camera videos:** camera/phone metadata, a Live Photo pair, or DCIM.
- **Music:** tagged music, or audio in music-library folders.

Everything else keeps its original structure. That includes screenshots, web
graphics, scans, images inside projects, movies, audiobooks, podcasts and voice
memos. The plan preview shows exactly which files fall into which category, and
the rules are adjustable.

**As built (Phase 3).** Units are found per folder: RAW+JPEG, sidecars, Live Photo
pairs, and an `IMG_E1234` edit with its `IMG_1234` original. Atomic items are found
by the signatures above and stored with their size and Merkle hash. Two copies with
the same hash are grouped as an identical library; files inside a library are left
out of the loose-file duplicate counts. Each file gets one category (photo, camera
video, music or files). Nothing is reorganized yet. The category only decides how
Phase 6 will lay the file out.

### 4.4 Similar photos (perceptual grouping)

- For each Healthy or Suspect image: pHash and dHash (64-bit) computed *after*
  applying EXIF orientation. Also stored: EXIF date and time, sub-seconds,
  offset, camera make/model/serial, dimensions, an estimated JPEG quality from
  the quantization tables, and software tags.
- **Finding candidates** without comparing every pair: multi-index hashing,
  where the 64-bit pHash is split into 8 bands. Two hashes within distance 7
  must share at least one band exactly. Pairs with the same EXIF timestamp and
  camera are added too.
- **Classifying each pair** with an aligned similarity measure (SSIM) on cached
  thumbnails:

| Relation | Signals | Effect |
|---|---|---|
| `resave` / `recompressed` | same dimensions, near-identical structure and color, lower estimated JPEG quality and/or stripped EXIF | drop the worse copy **only if high confidence** |
| `downscaled` | same aspect ratio (±0.5%); the larger copy resized down matches the smaller one; no tone shift, no crop; dates match or the small copy has no EXIF | drop the smaller copy **only if high confidence** |
| `damaged_copy` | one copy is Corrupt or Suspect; the undamaged region matches the healthy copy | keep the healthy copy |
| `edit` | different aspect ratio or crop (template match), tone or color shift, rotation, filename hints (`IMG_E1234`, `-edited`), editing software in EXIF | **keep both**, always |
| `burst` | same camera, timestamps within about 2 s, consecutive numbers or Apple BurstUUID, small but real differences | **keep both**, always |
| `similar` | anything else that is close | keep both, no question asked |

**When there's little metadata**, which is likely for most of your photos:
- Pixel evidence carries the match, but a *drop* still needs high confidence.
  That means a near-exact pixel match **plus** at least one corroborating sign:
  - the same filename stem (`IMG_0412` and `IMG_0412`);
  - a matching folder name;
  - matching EXIF, where any exists;
  - a known export pattern on the smaller copy (`for email`, `resized`,
    `_small`, `web`, `fb`).

  Without one of these, both copies are kept.
- Burst detection falls back to consecutive filenames plus small pixel
  differences. Missing a burst is harmless, because similar photos are kept
  anyway.

**Similar videos.** Videos re-encoded or downscaled for sharing are matched by
duration (±0.5 s) and perceptual hashes of frames sampled at fixed points. The
same rules apply: a smaller re-encode is dropped only with high confidence.
Otherwise both are kept, and, since videos are large, the pair is suggested in
the review queue.

Drops come only from directed "same picture, strictly worse copy" edges.
`edit` and `burst` edges can never cause a drop, even through a chain of
relations.

**Timezones:** EXIF times have no timezone and QuickTime times are UTC, so date
comparisons tolerate whole-hour offsets. Implausible camera dates (before 1995,
or `2000-01-01`) are treated as unknown.

**As built (Phase 3).** Everything works from the preview cache, so looking for
duplicates never reads a drive. The 256 px thumbnail made while checking is the
input. A photo without a thumbnail (checks were off, or it couldn't be decoded at
all) isn't matched. Differences from the plan above:

- *SSIM was replaced.* On real photographs and their variants, SSIM at thumbnail
  size rated smooth, unrelated scenes as near-identical. Each pair is now compared at
  64 px on three measures: correlation of the gray image, correlation of its edges
  (Sobel), and a tone score.
  - Same-picture variants (quality 40–95, downscales to 25%, small crops) scored a
    gray correlation of at least 0.97 and an edge correlation of at least 0.89.
  - Different photographs scored at most 0.62 and 0.30.
  - Thresholds: "same picture" needs 0.97 and 0.85; "sure" needs 0.985 and 0.9.
  - A tone score above 0.5 means a color or brightness edit. Copies measured 0.46 or
    less.
- *Candidates* come from multi-index hashing with 4 bands of 16 bits. Each band is
  looked up along with its 16 one-bit neighbours. Two hashes within distance 7
  differ in at most one bit in some band, so every such pair is found. Also added
  as candidates: pairs with the same EXIF time, the same camera within 2 s, or the
  same normalized name.
- *Different camera times mean different shots*, a burst or merely similar, even
  when the pixels match closely (a slow pan of a smooth scene).
- *A damaged copy* is compared on the top quarter of the picture. JPEG damage runs
  downward from where it starts.
- *"Better"* is recorded only when it means something: larger dimensions, healthy
  over damaged, a clearly higher JPEG quality, camera details present, or a file
  more than 10% larger. Two re-saves differing by a few bytes have no better copy.
- *Videos*: the same duration (±0.5 s) and poster frames within pHash distance 10
  make a re-encode, at medium confidence. Comparing frames along the whole video is
  left for Phase 4, when drops become possible.
- Relations are stored as edges, and groups are their connected parts. Edit groups
  rank the version with camera details as the original.

### 4.5 Duplicate folders

- Every directory gets three summaries, computed bottom-up:
  - `tree_hash`: a Merkle hash over names and content, which finds **exact
    copies**;
  - `content_hash`: a hash of the sorted set of contents, which finds
    **identical content that was renamed or reorganized**;
  - a **MinHash** signature, which finds **near-identical** folders (overlap
    weighted by bytes).
- Only the **largest matching subtree** is reported, not each of its children.
  Tiny folders are ignored (thresholds are configurable).
- An example of what you'd see: *"Pictures/2014 Italy (38.2 GB) exists on 3
  drives. The copy on 'Seagate 2016' has 12 extra files; the one on 'WD 2012'
  has 3 that the others lack."*
- **One click** resolves the whole folder. The default is **keep the best copy
  plus the union of anything that exists only in the others**, so nothing is
  lost.
- Folder decisions come first and become per-file decisions marked "from folder
  rule". A *keep folders intact* rule then makes later file-level choices
  prefer the copy whose folder is already being kept. That stops a project
  folder from being split across drives.

**As built (Phase 3).**
- `content_hash` is a 128-bit sum of the contents' fingerprints, plus a count. A
  parent's sum is the sum of its children's, so nothing needs sorting.
- MinHash uses 64 permutations, with LSH in 32 bands of 2.
- *Nearly identical* means:
  - at least half the files in common (by count);
  - **and** either 70% of the bytes in common, or 95% of the smaller folder found
    in the larger with at least 50% of the bytes in common.

  The count condition stops one large file (a disk image) from making two
  otherwise different folders look alike.
- *Settling.* When 95% of what two folders share sits in one subfolder, the match
  moves down to that subfolder. So a drive's root isn't matched to a folder on
  another drive just because that folder holds a backup of it.
- *Climbing.* A pair then climbs while the parents still match, and pairs inside a
  matched pair are dropped. Copies connected through a third copy form one group.
- *Titles.* A folder that only wraps one other folder is titled by the inner one.
  Where two groups would get the same title, the parent's name is added
  ("2009/Photos").
- *Labels:*
  - **Identical** (names and contents);
  - **Renamed** (the same files, named or arranged differently);
  - **One copy has it all** (one copy holds every file the others have, plus more);
  - **Nearly identical**.
- *Folder compare* lists the files that aren't in every copy. Where every file
  under a folder is in the same copies, that folder shows as one row ("Top 6/, a
  folder of 19,200 files, only in A").
- *Bug found while building:* a partial fingerprint was marked by a leading `p`
  byte. One full BLAKE3 hash in 256 also starts with that byte, which stopped about
  18% of 50-file folders from being recognized as exact copies. The flag is now
  explicit, and there is a test for it.

**When it runs.** The duplicate search runs after scans finish, once nothing is
queued or scanning; paused scans don't hold it back. It uses only the catalog and
the preview cache, and rebuilds every group each time. On a synthetic catalog of
307,000 files on four drives, the folder part took 6.6 s and 350 MB. Time and
memory grow in proportion to the number of files, so about 3 million files should
take about a minute and 3.5 GB. Comparing photos adds roughly 1 ms per photo for
fingerprints, plus the candidate pairs.

### 4.6 Music

**Recommendation on beets: use its libraries and ideas, not beets itself as the
engine.**

Beets is excellent, but its importer assumes it owns and changes the library.
It moves files and writes tags, and it is built around an interactive prompt
for each album. You need a non-interactive, resumable pipeline where sources
stay read-only, every change is previewed first, and uncertain cases go to
*your* review queue with a confidence level. Driving beets for that would mean
using internal APIs that change between releases.

Instead I'll use:
- the same building blocks beets uses: `mediafile` (beets' own standalone tag
  library on top of mutagen), Chromaprint and pyacoustid, and musicbrainzngs;
- beets' best idea, **matching whole albums rather than single tracks**, which
  is much more accurate.

The archive will have a clean, standard layout that you can still point beets
at later if you want.

**Old player libraries (iTunes, Windows Media Player, Winamp).** Your old
libraries are no longer used, so they are not treated as atomic items. An old
iTunes folder has two halves, and they're handled differently:

- **The music files** (`iTunes Media/Music/Artist/Album/01 Song.m4a`, or
  `iTunes Music/…` in older versions) go through the cleanup like all your
  other music: deduplicated across drives, best version kept, and filed under
  `Music/Album Artist/Album (Year)/`.
- **The database** (`iTunes Library.itl`, `iTunes Music Library.xml`,
  `Album Artwork/`, `Previous iTunes Libraries/`) only means something to
  iTunes, so it is **not archived by default**. Before it's skipped, the XML
  is read for what's worth keeping:
  - playlists, rebuilt as `.m3u8` files that point at the new locations;
  - tags for files that carried none themselves (iTunes kept WAV tags only in
    its database);
  - ratings, play counts and date added, saved to
    `Music/_Playlists/library-history.csv` (and optionally written as tags on
    the copies).
- **The other iTunes folders aren't music.**
  - Podcasts, Audiobooks, Movies, TV Shows, Ringtones and Voice Memos keep
    their original structure under `Files/`.
  - Old iPhone apps (`Mobile Applications/*.ipa`) are useless today, so they
    are skipped by default and listed in the plan.
  - DRM-protected purchases (`.m4p`, protected `.m4v`) are flagged.
- **Windows Media Player** (`.wmdb` databases, `.wpl` playlists, hidden
  `AlbumArt_*` files) and **Winamp** (`ml/` database and its playlists) get the
  same treatment.
- **One setting** archives the old databases as-is anyway, if you'd rather keep
  them. They're small.

Pipeline:
1. **Read tags** (ID3, MP4, Vorbis/FLAC, WMA, APE) and normalize them. Where
   tags are missing, fall back to the folder and filename pattern the old
   player used (`Artist/Album/01 Title` from iTunes and WMP, `Artist - Title`
   from Winamp) and to the iTunes XML. Both fallbacks count as medium
   confidence.
2. **During the integrity decode, in the same pass:**
   - Chromaprint fingerprint of the decoded audio;
   - EBU R128 loudness;
   - spectral cutoff, which flags "FLAC that was converted from MP3"
     (a 16 kHz wall);
   - a short Opus preview clip cached on the SSD, so review works with the
     drive unplugged.
3. **Group the same recording offline** by fingerprint similarity. Inside a
   group, the "same version" test is all of the following:
   - the fingerprints match over the full overlap;
   - duration differs by less than 1 s;
   - loudness differs by less than 1 LU;
   - the titles don't conflict on version words (live, remix, remaster, radio
     edit, acoustic, demo, mono, instrumental).

   If any of these fails, the files are *different versions* and both are kept.
   "Probably a remaster" (matching fingerprint, louder) is kept as both by
   default and suggested in the review queue.
4. **Quality preference** (configurable): lossless (FLAC/ALAC/WAV) >
   high-bitrate lossy > low-bitrate lossy. Within a tier, Healthy beats Suspect
   and higher bitrate wins. A "fake lossless" file ranks as its real source
   quality. It is never left out for a lossy copy without asking (a lossless
   file never is), but it is left out without asking when a genuine lossless
   copy of the same recording is kept. When two kept files would get the same
   name in the archive, the better-sounding one keeps the plain name, by this
   same ranking, not by bitrate (a FLAC made from an MP3 has the higher bitrate).
5. **Optional online identification**, off until you enable it:
   - AcoustID (needs a free API key) and MusicBrainz (1 request per second,
     with an identifying user-agent);
   - every response is cached in the catalog, the queue resumes after a
     restart, and the app works fully offline without it.

   Results:
   - a high-confidence album match fills gaps and corrects tags;
   - a medium-confidence match goes to review as a suggestion;
   - anything below that keeps the existing tags.
6. **Organization** (template is configurable):
   `Music/{albumartist}/{album} ({year})/{disc-}{track:02} - {title}.{ext}`
   - Compilations go to `Music/Compilations/{album} ({year})/…`. A compilation
     is detected from the compilation flag, a "Various Artists" album artist,
     or many artists sharing one album.
   - Featured artists stay in the title; the folder uses the album artist.
   - Multi-disc albums get a disc prefix only when there is more than one disc.
   - Untagged or unidentifiable tracks go to
     `Music/_Unsorted/{drive}/{source folder}/`. They are never guessed.
   - Embedded art stays as it is. Loose `cover.jpg`/`folder.jpg`/`front.jpg`
     files travel with their album, keeping the largest one.
   - App junk is skipped unless you opt in: `AlbumArt_{GUID}_*.jpg`,
     `AlbumArtSmall.jpg`, `desktop.ini`, `.itl`/`.xml` databases.
7. **No tag writing.** Archived files are byte-for-byte the same as the copy they
   were read from: tags are read to name folders and files, never written. *(Decided
   in Phase 6: a file that differs from every source can't be verified against them,
   and a wrong guess would be written into your files.)*
8. **Playlists:** `.m3u`/`.m3u8`, `.pls`, `.wpl`, `.xspf` and iTunes XML
   playlists are parsed.
   - Each entry is matched to a cataloged file, even when it uses old Windows
     paths like `C:\Users\…\Music\…`, by matching the longest path suffix.
   - Entries are then pointed at the **kept** file. If the MP3 in a playlist
     lost to a FLAC, the rebuilt playlist points to the FLAC.
   - Playlists are written as relative `.m3u8` files in `Music/_Playlists/`,
     with a list of entries that couldn't be matched. Ratings and play counts
     from iTunes XML are kept in the catalog and saved as
     `Music/_Playlists/library-history.csv`.

**As built in Phase 5, part 1 (measuring during the scan).** Step 2 runs inside the
damage check's decode: one ffmpeg run decodes each song once and feeds the damage
check, the Chromaprint muxer (algorithm 2, as AcoustID) and a sparse sample (every 8th
block of 4,096 mono samples). A lossless file also gets an MD5 of its decoded samples
(identical in FLAC, ALAC and WAV), and a lossy one an MD5 of its encoded packets from a
second, stream-copy run (identical whatever the tags). Two changes from the plan:

- *Loudness* is the average level below 15 kHz, from the sample, rather than EBU R128:
  the ebur128 filter cost more than the decode itself, and below 15 kHz a lossy
  encoder's cut-off doesn't move the number. Encodings of one master agree within
  0.5 dB; a remaster is usually 2–6 dB louder.
- *Spectral cut-off* comes from a profile of the average level per 250 Hz, kept in the
  catalog, so the fake-lossless rule can be tuned without re-reading: a cut-off is a
  drop of 25 dB within 1 kHz below the top 5% of the range.

If anything in that run looks unusual (an error line, a non-zero exit), the damage
verdict comes from the plain decode exactly as before. Fingerprints are stored
XOR-delta coded and zlib-compressed (about 5 KB for a 4-minute song). Playlists, cue
sheets, iTunes `.itl`/XML and Winamp's `playlists.xml` are copied, compressed, into
`captured` as they're hashed. The checker version moves to 2 for audio only, so a drive
scanned again re-reads just its music; uncaptured playlists on it are read in the
same job. The 30-second preview clip stays MP3.

**As built in Phase 5, part 2 (the same recording).** `analysis/music.py` runs as the
analyze job's *Matching songs* step and `resolve/music.py` decides, in the resolver's
versions step. Steps 3 and 4 of the plan, with these details:

- *Candidates* come from identical audio checksums and from an index of each song's
  first two minutes of fingerprint values: encodings of one recording share many exact
  32-bit values at one time offset, unrelated songs almost never do. The index is a
  sorted array, built in partitions of 6 million values to bound memory; a value shared
  by more than 48 songs (silence) is ignored, and a pair needs 4 shared values at the
  same offset. On 20,000 synthetic fingerprints (a quarter of them noisy, shifted copies) it took
  9 s and found every copy, with nothing spurious.
- *Comparison* is the bit error rate over the whole song at the best alignment. Same
  recording: at most 0.15 (encodings of one master measure about 0.002, different songs
  0.35–0.45).
  When one alignment can't fit (a damaged file or a rip that skips moves everything
  after the damage), each 5-second stretch is aligned on its own; 80% of stretches must
  match, and such a match is never "certain".
- *Kinds* (`relation.kind`): `same_audio` (identical checksum), `transcode`,
  `damaged_audio` and `remaster` (fingerprints match, loudness differs by 1.5 dB or
  more; shown, never grouped). A length difference over 2.5 s, or different version
  words in title or file name (live, remix, remaster, edit, acoustic, demo, mono, …),
  means another version: no relation at all.
- *Quality* is what the sound really is: genuine lossless (by bit depth and rate), then
  bit rate capped by what the cut-off says the source was (a 320 made from a 128 counts
  as 128, just below a genuine 128). A lossless file with a cut-off below 20.5 kHz is
  fake lossless.
- *Certain* (left out without asking, if its kind is allowed in Settings): bit error
  rate at most 0.06, lengths within 1 s, loudness within 1 dB, the same channels, and
  the same title, file name (not "Track 05") or album and track number. Identical sound
  is certain when the lesser copy's tags are a subset of the kept one's.
- *Safety rules* on top of the photo ones (tested on random cases): a lossless file is
  never left out by the rules for a lossy one; a song inside an atomic item is never
  left out; a damaged copy is only left out for a healthy one that sounds at least as
  good, and otherwise the group is a conflict for review.

**As built in Phase 5, part 3 (filing, playlists, the Music screen).** Steps 6 and 8 of
the plan, in `music/layout.py`, `music/playlists.py` and `music/output.py` (migration
0006). The analyze job reads playlists after *Matching songs* and files music after
*Deciding what to keep*; the layout is worked out again whenever the decisions or the
templates change (the Music screen and the plan check first), so it always follows the
review. That takes about a second per 20,000 songs on a fast PC, and every choice in Review
changes it, so Review never waits for it: its song cards read the layout as last worked out
(`tags.current` says whether your latest choices are in it; `GET
/api/review/groups/{id}/tags` asks again), and the worker works it out again in the
background once the state has stood still for 2 s (`LAYOUT_QUIET_S`), not while finding
duplicates, deciding or making a plan, which work it out themselves.

- *What's filed*: the archived copy of each kept content whose file is categorised
  music (the `keeper`, or its only loose copy), not left out or quarantined. A song kept
  twice by your choice of a folder appears once: Music is filed by content.
- *Templates* (Settings → Music): `{albumartist}/{album}[ ({year})]/[{disc}-][{track:02}
  - ]{title}` and `Compilations/{album}[ ({year})]/[{disc}-][{track:02} - ][{artist} -
  ]{title}`. A part in brackets is dropped when a field in it is empty; `{disc}` is empty
  on single-disc albums. Templates are validated (known fields, `{title}` in the file
  name, an artist in the album template, no `_` first folder).
- *Grouping*: by album artist (else the artist most of the album's songs in that folder
  have, without "feat."), and album, compared without case, accents or punctuation.
  Each artist folder gets one spelling. An album key whose songs carry two years with
  overlapping track numbers is split by year (an original and a reissue).
- *Compilations*: the compilation flag without a single album artist, a "Various
  Artists"-style album artist, or a folder where one album's songs have three or more
  artists making up at least half the songs and no album artist.
- *Missing tags*: placeholders ("Unknown Artist", "Unknown Album (date)", "Track 1")
  count as missing. A file with no artist, album artist or album takes its tags from an
  iTunes library that lists it (matched by path). Then the tags it still lacks come from
  another version of the same recording (`relation` same_audio, transcode or
  damaged_audio, high confidence or left out by your own choice for it): one version
  only, the one with the most tags, skipping any whose title, artist, album artist,
  album, track or disc disagree with the song's (a placeholder title counts as empty).
  `tag_source` holds your choice per song (a version, or 0 for none), and a song with
  no tags anywhere whose name says nothing (`Track01`, `05`) takes that version's file
  name. What was taken is kept in `music_place.borrowed` / `tags_donor`. Failing all
  that, iTunes' own `iTunes Music/Artist/Album/1-02 Title` folders. No artist, or neither title nor album:
  `_Unsorted/<drive>/<original folder>/<own name>`. Artist and title without album:
  `Artist/Unknown Album/`.
- *Writing the tags* (setting `music_write_tags`, off by default; `archivist.music.retag`):
  the plan gives a kept song's item the tags in `music_place.borrowed` (`plan_item.tags`,
  JSON; a file name isn't a tag) when its file is MP3, FLAC, M4A, Ogg or Opus, at most
  400 MB, not corrupt or suspect, and the scan measured its sound (`audio_md5` for lossy,
  `pcm_md5` for lossless). Items already archived (pinned) never get tags. The plan's
  settings include `write_tags` only when it's on, so plans made before it stay current.
- *Names*: `<>:"/\|?*` become `_`, control characters go, no trailing dot or space, no
  reserved device names, folders at most 100 characters and file names 120 before the
  extension. Clashes (compared without case, as on NTFS) are numbered `(2)`, `(3)`, the
  better-sounding song keeping the plain name.
- *Companions*: `cover|folder|front.jpg|jpeg|png` (not left out by the resolver) travel
  with the album when their folder holds that album only; a cue sheet travels with the
  file it names (by name, or by stem when it names the WAV the file was made from), and
  that file keeps its own name. Old player files (`.itl`, `.itc`, `.itdb`, `.wmdb`,
  iTunes library XML, WMP `AlbumArt_*` and `AlbumArtSmall.jpg`, Winamp `Plugins/ml`
  databases) are listed in `music_extra`; the plan leaves them out unless
  `music_keep_player_files` is on. So a picture whose every copy is such a WMP art file
  takes no part in deciding similar pictures (`player_art_only`): the others are decided
  without it, and it's kept as it is (reason `player_art`). Before this, an album's
  `Folder.jpg` (the same bytes as its WMP art) could be left out as a re-save of WMP art
  of the same name on another drive, which the plan left out too.
- *Playlists*: M3U/M3U8 (code page 1252 when not UTF-8), PLS, WPL/ZPL, ASX (with a
  fallback for not-quite-XML), XSPF, iTunes XML (via `plistlib`; the library, built-in
  and folder lists skipped, smart lists kept as saved) and Winamp's `playlists.xml` for
  names. XML declaring entities isn't read. Entries are found in order: exactly,
  relative to the playlist's folder on its drive; by the longest matching end of the
  path on any drive (the playlist's own drive wins a tie; the file name alone only when
  it's meaningful and one song has it); by artist and title, when one song (or one group
  of the same recording) has them. Several different files matching equally are
  "ambiguous": the first is used and the entry is shown. At output, an entry follows
  `outcome.better_id` to the kept song.
- *Output* (written in Phase 6): `Music/_Playlists/<name>.m3u8`, UTF-8 with CRLF,
  relative paths with forward slashes, `#EXTINF` from the playlist or the tags; entries
  not found, quarantined or not archived stay as `#` comments. Playlists with the same
  name and the same songs (two copies of a library) are written once; others with the
  same name are numbered. `library-history.csv` (UTF-8 with BOM, for Excel) has one row
  per kept song with its highest rating and play count across libraries, the earliest
  date added and latest play, and where it's archived; songs not found are listed too.
- *Not yet*: AcoustID/MusicBrainz lookups and writing tags to the copies stay optional
  and off; the Music screen shows where each song's tags came from instead of a tag diff.

### 4.7 Plan, layout and pre-flight

Archive layout (each part is configurable; defaults shown):

```
Archive/
├── README.txt                    explains this layout; readable without the app
├── Photos/                       camera photos and camera videos, by folder
│   ├── 2009/Christmas 2009/      IMG_0412.JPG · IMG_0413.CR2 · IMG_0413.JPG
│   └── _Undated/<folder name>/
├── Music/
│   ├── Radiohead/OK Computer (1997)/01 - Airbag.flac
│   ├── Compilations/ · _Unsorted/<drive>/<folder>/ · _Playlists/
├── Files/<drive label>/<original path>/   documents, other images, atomic items, everything else
├── _Quarantine/<drive label>/<original path>/   + QUARANTINE.html (why each file is here)
└── _Archivist/   manifest.csv.gz · reports/ · catalog-backups/ · logs/ · superseded/
```

- **Photo layout: by folder name.** This is the default, because your photos
  carry little metadata. Folders are the organizing unit, and **a folder
  always stays together**.
  - **Name:** the folder keeps its most meaningful name. Noise segments are
    stripped: drive roots, `My Documents`, `My Pictures`, `Pictures`,
    `Backup`, `Copy of`, `New Folder`, `DCIM`, camera folders like
    `100CANON`, and numbers-only names.
  - **Year:** each folder goes under a year, taken from the first of these
    that exists:
    1. the folder's own name ("Christmas 2009", "2014-07 Italy");
    2. a parent folder's name ("2009/");
    3. the majority year of its photos' EXIF dates or filename dates
       (`IMG_20140712_…`, `2014-07-12 13.45.10`, WhatsApp
       `IMG-20140712-WA…`);
    4. the earliest file dates seen across all copies, marked *estimated*;
    5. otherwise, `_Undated/`.
  - **Across drives:** the same event folder found on several drives is merged
    into one, once duplicate-folder detection confirms it holds the same
    content. Same-named folders with different content stay separate, with the
    drive label added.
  - **Camera dumps** with no meaningful name (`DCIM/100MSDCF`) become
    `{year}/{year}-{month} camera import` when dated, otherwise
    `_Undated/{drive} 100MSDCF`.
  - Example: `My Documents/My Pictures/2009/Christmas 2009/IMG_0412.JPG` →
    `Photos/2009/Christmas 2009/IMG_0412.JPG`.
- **Other layouts:** **by date** (`{year}/{year}-{month}`, best when EXIF is
  good) or **by origin** (`{drive}/{original path}`). The Plan screen switches
  between them, and the plan is made again with the one chosen.
- **Name collisions** get ` (2)`. Companions get the same suffix, so a unit
  stays matched. Nothing is ever overwritten.
- **The archived file's mtime** is the oldest mtime seen across all identical
  copies, since that is the most likely original.
- **`manifest.csv.gz`** lists every archived file: its hash and **every
  original location on every drive**. Deduplication loses no information about
  where things used to live, even without the app.
- **Pre-flight checks**, each with a plain fix:
  - free space, including a margin (default 5% + 10 GB);
  - per-filesystem limits: FAT32's 4 GiB file size, name length (255 bytes on
    ext4, 255 UTF-16 units on NTFS/exFAT), total path length, with a warning
    above 250 characters for Windows/SMB access;
  - characters illegal on the target or across platforms (portable names by
    default), reserved Windows names (`CON`, `AUX`, …), trailing dots and
    spaces;
  - NFC normalization;
  - **case-only collisions** on case-insensitive targets (exFAT, NTFS, SMB,
    APFS). For example, `AC-DC` and `Ac-Dc` artist folders are unified to the
    most common spelling.
- **Export** to CSV and HTML.

**As built in Phase 6 (part 1): the plan.** Nothing is copied yet.

- **Made by a job.** The first plan is made when you ask for it (Plan screen, or
  Home's next step). After that it's made again by itself whenever what it was built
  from changes: the scans, the duplicate search, your decisions, the Music folder's
  templates, the photo layout, a drive's name or the plan's own rules. Each plan
  stores that *basis*; one whose basis no longer matches is stale and can't be
  approved.
- **What goes in:**
  - songs where the Music screen files them (§4.6), with their cover pictures and cue
    sheets;
  - libraries, apps and other items kept whole, every file as it is, unless an
    identical item is archived instead;
  - every other content once, at the place of the copy the rules chose (§5.7);
    files of a folder that duplicates another go into the kept folder;
  - damaged files with no good copy under `_Quarantine/<drive>/<original path>`;
    possibly damaged ones in their usual place, flagged;
  - files only partly hashed (smart mode) are unique by size, so each is included.
- **Photos and their companions.** A photo's raw file, edit, live-photo clip, `.xmp`
  and `.THM` go with it, even when they aren't photos themselves, and share one
  date: the still picture's camera time when there is one (a clip's own time is
  often the time it was re-encoded, or in UTC).
- **Names** are made safe for NTFS and Windows: `\ / : * ? " < > |` and control
  characters become `_`, trailing dots and spaces go, reserved names get a `_`
  (`CON.txt` → `CON_.txt`), and a name over 255 UTF-16 units is shortened keeping its
  extension. Names are unique ignoring capitals; a clash gets ` (2)`, shared by a
  photo's companions; a folder named like a file gets a number too. Folders that
  differ only in capitals are joined, keeping the first spelling.
- **Files already in the archive stay where they are.** The ledger
  (`archive_file`) is read first: content already archived keeps its path, a photo
  group joins the folder it's already in, and a new file never takes the name of a
  file in the archive, even one no drive holds any more.
- **The no-loss check.** After the plan is worked out, every content found on a
  source drive must be in it (maybe flagged or quarantined), or left out because a
  better copy of the same picture or song is in it, or be an old player's file. If
  anything else is missing, the plan carries an error and can't be approved: that
  would be a bug, and the screen says so.
- **The safety net before it.** A loose copy left out for a better one is set aside
  while the plan is built. Afterwards, any whose chain of better copies reaches nothing
  in the plan is archived after all, nearest the better end first (so of a chain only
  one copy comes back), and the pre-flight lists them (*left-out copies archived after
  all*). The decisions shouldn't allow it; this makes sure a mistake there costs space,
  not files.
- **Pre-flight**, in order of importance: how many archive disks the plan needs, and how
  many more to register (each keeps a margin of 5% of the disk + 10 GB free, in
  Settings; see *Several archive disks* below); files bigger than a whole disk; files
  not scanned yet; suggestions not decided (both copies kept
  meanwhile); paths over 250 characters (copied as they are); names changed for
  Windows, shortened or numbered; quarantine; flagged files; photo folders whose year
  is estimated or missing; files that can't be copied; worse copies left out; files
  left out on purpose; files already in the archive. The destination must be NTFS or
  ext4 (§8.5), so FAT32's 4 GiB limit doesn't arise; names in the catalog are already
  NFC.
- **Approving** needs the latest plan, current, with no errors. It replaces the plan
  approved before. A newer plan lists what changed since the approved one: files
  **new**, **moved** (the same content at another place) and **no longer in it**.
- **Exports:** a CSV of every file (archive path, section, size, source drive and
  path, renamed, flagged, already archived, BLAKE3), with a byte-order mark so Excel
  reads the names correctly, and a one-page HTML report.
- **Speed.** On a synthetic catalog of 375,000 files (300,000 to archive), the plan
  takes about 10 s to make here, and each screen of it (a folder, a search, a page of
  changes) answers in under a quarter of a second; the CSV takes about 1.5 s.

### 4.8 Execute and verify

- **Per-drive queues.** The drive-swap planner uses a greedy set cover:
  identical bytes can be read from *any* connected copy (healthiest and fastest
  first), so the dashboard can say *"Connect these 3 drives to copy
  everything. 'Old Laptop' isn't needed: all its kept data is on other
  drives."*
- **Each item:**
  1. hash while reading the source and compare with the catalog hash (a
     mismatch means the source changed or rotted, so try another copy or flag
     it);
  2. write to a temp file, `fsync`, rename;
  3. preserve the timestamp, using sane permissions;
  4. evict from cache, re-read and verify;
  5. mark verified in a ledger row.

  A failure gets one retry, then falls back to another source, then is
  reported. A full archive disk sends the rest to the next disk. A crash mid-item
  is resumed safely.
- **Files are never modified** (no tag writing, §4.6): an archived file's BLAKE3 is
  its source's, so verify compares it with the catalog directly.
- **Verify job:** re-hashes the whole archive and reports mismatches, missing
  files and unexpected files. If a mismatched file still exists on a source, it
  offers a re-copy. It can be scheduled monthly as a "scrub".
- **Final report** (HTML + CSV), per drive:
  - what was archived and where;
  - duplicates skipped and where the kept copy went;
  - flagged Suspect files;
  - quarantined files with reasons;
  - unreadable files and placeholders;
  - junk skipped.
- **NAS note.** Page-cache eviction applies to this PC, not to the NAS's own
  cache, so the verify read can be served from the NAS's RAM. The NAS
  filesystem's checksums and scrubs (btrfs/ZFS) cover the rest. The app
  re-verifies again later, after the NAS cache has turned over.

**As built in Phase 6 (part 2): copying.** Code in `archivist/copy/`.

- **Starting.** Dry run is switched off in one place only: *Start copying* on the
  Plan page, which needs an approved, current plan and a registered destination.
  Changing `dry_run` to false through Settings is refused. Switching it back on
  pauses copying at the next file; so does every copy job, which checks it before each
  batch. Approving a newer plan is refused while a copy job runs; otherwise it cancels
  the queued jobs, and copying waits for *Start copying* again.
- **Jobs.** One `copy` job per source drive, then one `finish` job. Only one of them
  runs at a time, and only with the destination connected; while one is paused for the
  destination (full, failing), for dry run or by you, the others wait too. A drive
  that isn't plugged in leaves its job waiting, and the next connected drive's job
  runs meanwhile. After each drive the remaining items are given out again
  (`cover.py`, greedy set cover: the drive that can give the most bytes first, drives
  of doubtful health last), so a drive that's no longer needed is dropped from the
  list. Each job copies every remaining item its drive holds, not only those given to
  it, in inode order so a spinning disk seeks little. If a drive's job ends with items
  still given to it, they're marked as tried there and go to the next drive, so
  copying can't stall.
- **Each file:**
  1. read once from the source and hashed while it's read; the hash (or for a file only
     partly hashed, its size and partial hash) must match the catalog;
  2. written to `.archivist-partial-<item>` in its folder, dated with the oldest
     modification time among identical copies, `fsync`ed;
  3. once a batch is written (400 files or 2 GB), every partial file has its cached
     pages dropped (`POSIX_FADV_DONTNEED`), the root helper empties the destination
     device's cache (`blockdev --flushbufs`, as ntfs-3g reads through it), and each is
     read back and hashed;
  4. only a copy that reads back right gets its real name (a hard link, or a rename
     after checking the name is free: it never replaces anything), the folders are
     `fsync`ed, and then it's recorded in `archive_file` and the plan item is done.

  So a file under its real name in the archive was always read back first, and a job
  cut short leaves only partial files, removed when that item is copied again and by
  the finish job.
- **Failures.** A read error is retried once, then the item goes to the next drive
  with a copy (`plan_item.tried`). Bytes that differ from the scan go to the next
  drive too; with no other drive left, what was read is written to
  `_Quarantine/<drive>/<original path>` and recorded, never dropped. A copy that
  doesn't read back right is removed and written again once; three such failures in a
  job stop it (`destination_errors`), since the destination may be failing. No space
  (`ENOSPC`, or less than the margin left) sends what's left to the next archive disk
  (see *Several archive disks* below; before that, it paused copying). An unplugged
  destination makes the jobs wait and go on by themselves when it's back. The writer remembers the disk its folder was on, and won't write once
  that folder isn't on it any more, so nothing lands on the system disk in an empty
  mount folder.
- **Songs with tags written in.** An item with `tags` is read whole into memory, its
  bytes checked against the scan's hash as usual, then mutagen writes the tags into a
  copy in memory (only the tag block changes; ID3 keeps its version, 2.3 when there was
  none). That is what's written and read back, checked against its own BLAKE3 and size,
  and then the sound of the partial file is measured again (`av.sound_checksum`: packet
  MD5 for lossy, decoded-sample MD5 for lossless) and compared with the scan's. A copy
  that can't be tagged, or whose sound differs, is removed and the original written
  unchanged instead (event `tags_not_written`, not counted as a failed read-back). The
  ledger keeps the tagged bytes' BLAKE3 and size and the tags (`archive_file.tags`);
  `content.blake3` stays the original's. Verify, the mirror and repair go by the ledger's
  BLAKE3; repair makes a tagged copy again from a source drive (matched by the original's
  hash) with the same tags, which gives the same bytes (checked), or puts the original
  back and clears `tags` (event `repaired_untagged`). Moving files aside matches a tagged
  copy to its song by `content_id` as well as by bytes.
- **Names on the destination.** A file already at the planned name is kept: if its
  bytes are the same it's taken as the copy (read back and recorded), otherwise ours
  takes the next ` (2)` name. The same goes for a name differing only in capitals,
  which Windows would treat as the same file. The final path is in
  `plan_item.copied_path` and the manifest.
- **The finish job** writes, each read back and recorded as `generated` in the
  ledger: `README.txt` (CRLF, readable without the app; it says which songs got tags
  written in), `_Archivist/manifest.csv.gz` (every file: path, size, BLAKE3, source drive
  and path; `tags_written` and `original_blake3` for songs with tags written in),
  `_Archivist/every-file.csv.gz` (every file on every source drive and what became of
  it: archived, identical copy archived, quarantined, left out and why, couldn't be
  copied), `_Archivist/report.html` (per drive, plus what failed, what's quarantined,
  flagged and left out), `_Quarantine/QUARANTINE.html`, and the playlists and
  `library-history.csv` in `Music/_Playlists` pointing at where the songs ended up. It
  never replaces a file it didn't write.
- **Following it.** The Plan page shows progress, the drives still needed in order
  (and which to connect now), pause and resume, and the files that need a look. Home's
  next step follows it, and notifications say when to swap drives, when the
  destination is full or unplugged, and when the archive is complete.

**As built in Phase 6 (part 3): looking after the archive.** Code in `archivist/archive/`,
schema in migration `0010_archive_care.sql`.

- **Archive disks and the second copy.** A volume's role is `source`, `destination` (an
  archive disk) or `mirror` (a second-copy disk); since migration 0011 there can be
  several of each (see *Several archive disks* below), and a mirror needs an archive
  disk first. A blank disk becomes the mirror the way the destination does (the Drives
  page, the name typed twice); the root helper adds it to the writable list and mounts it
  at `mirror_root` (`/srv/archivist/mirror`), never at the other disk's mount point. Each
  archive disk has its own rows in `archive_file`; a mirror row's `copy_of` points at the
  destination row it copies.
- **What a file's row says.** `state` is `ok` (in the archive) or `superseded` (moved
  aside). `problem` is what the last check found: `missing`, `mismatch` (with the hash it
  read in `found`) or `unreadable`, else null; `checked_at` is when. A copy job or repair
  that writes the file again clears it. A row with a problem never counts as archived, so
  the next copy run writes that item again rather than trusting it.
- **Check (`verify` job).** Empties the device's cache, then reads every `ok` row back
  through the read-only reader (with `POSIX_FADV_DONTNEED`) and compares its BLAKE3 with
  the one recorded when it was copied. Results are saved every 500 files with a
  checkpoint, so a check cut short by an unplug or a restart goes on where it stopped.
  Then it walks the disk for files the archive didn't put there (skipping the
  filesystem's own folders, `.archivist-partial-*` files, catalog backups and logs) and
  lists them; they're never touched. Each run is a `verify_run` row (counts and up to
  200 example paths). It only reads, so it runs in dry run too. The worker queues one by
  itself every `scrub_days` (default 30, 0 = never) for each connected archive disk,
  counted from its last completed check or its first copy, when no other disk job is
  active. A problem found notifies (`archive`); a scheduled check that passes says so too.
- **Repair (`repair` job, destination).** For each file with a problem, it looks for a
  good copy: the second copy's file (read and hashed first), then a connected source drive
  with the same content (by BLAKE3), then the row's own source. Each must hash to the
  recorded value while it's read. The damaged file is moved to
  `_Archivist/superseded/` (reason `damaged`) only right before the verified good copy
  takes its name, so the file is never absent and the damaged bytes are never deleted.
  The good copy is written, read back and named the way copying does it (shared
  `Transfer` class: partial file, batch eviction and cache flush, read back, then
  name). Files with no good copy stay as they are and the summary says which drives to
  connect. The archive's own generated files (README, manifest, reports) are written
  again by a `finish` job.
- **Second copy (`mirror` job).** Makes the mirror match the destination: every
  destination file is read and must hash to its recorded value (otherwise that
  destination row is marked `mismatch` and nothing is copied: damage never spreads to the
  second copy), then written, read back and named on the mirror. It follows files the
  destination moved aside, rewrites generated files in place (`os.replace` of a checked
  partial file), and moves aside a mirror file that no longer matches (reason
  `changed`). A fingerprint of the destination's rows (`meta.mirror_synced`) tells the
  worker when the mirror is behind; with both disks connected and dry run off, it queues
  the mirror job by itself, and the finish job queues one when copying completes.
  Repairing the mirror is a mirror job.
- **Better copies found later.** When copying finishes (`finish` step 2), a file the
  approved plan no longer keeps is moved to `_Archivist/superseded/<its path>` only if a
  healthy, kept archive file replaces it: the same content elsewhere (`duplicate`), the
  outcome its item was dropped for (`replaced`), or for a quarantined file, its content
  kept healthy elsewhere (`replaced`). Otherwise it stays where it is. The row keeps
  `moved_from`, `superseded_at`, `reason` and `superseded_by`. The move is a hard link
  then an unlink (or a rename to a free name), so a crash leaves the file under one
  name or both, and the next run tidies up.
- **Removing replaced files (`purge` job).** Only on request, with the disk's name typed
  exactly. It deletes superseded rows moved aside before the request whose replacement
  is still `ok` with no problem; the rest are kept and counted. Empty folders under
  `_Archivist/superseded` go too.
- **Writes.** Everything goes through `DestWriter` (new: `move`, `replace_with` for
  partial files only, `drop_extra_name`, `remove_empty_dirs`), which refuses source
  mounts and the other archive disk. Mirror, repair and purge refuse to run in dry run
  (`JobStopped("dry_run")`); only one disk job (copy, finish, verify, mirror, repair,
  purge) runs at a time.
- **Migration with a table rebuild.** Changing the role check means rebuilding `volume`.
  A migration whose first line is `-- archivist: rebuilds-tables` runs with foreign keys
  off, then must pass `PRAGMA foreign_key_check` before it commits.
- **Following it.** The Archive page shows each disk (connected, free space, files, last
  and next check, problems, replaced files, how far behind the second copy is, the
  running job), with Check now, Repair, Update the second copy and Remove replaced files,
  and lists of the files that need repair (with where a good copy is, or which drive to
  connect), files not from Archivist and replaced files. Home lists archive problems.

**As built: several archive disks.** Code in `archivist/archive/pack.py` and throughout
`copy/` and `archive/`; schema in migration `0011_disk_sets.sql`. For 3–6 TB of sources
and a drawer of 1 TB disks: the archive spans as many blank disks as it needs, of any
sizes, and the second copy is a set of its own.

- **Numbered disks.** `volume.set_no` numbers each role's disks from 1; registering
  another blank disk gives it the next number. The root helper mounts archive disk *N*
  at `dest_root/N` and second-copy disk *N* at `mirror_root/N` (`SLOT_RE`, 1–9999); a
  disk mounted at the old single mount point is moved to its number, and `setup.sh`
  unmounts the old mounts on update. The writer for one disk refuses every source mount
  and every other archive disk's mount.
- **One namespace.** `dest_path` stays one namespace across the archive disks: each path
  is on exactly one disk, so copying every disk's folders into one place gives the whole
  archive with nothing overwritten. Files already in the archive (on any disk) stay
  where they are; the plan records which disk each is on (`plan_item.disk_no`).
- **Packing (`pack.py`).** Disks fill forward in archive order: `Music`, `Photos`,
  `Files`, `_Quarantine`, each in folder order (casefolded path parts). A folder that
  fits on the current disk goes whole. One that doesn't fit and is at most 5% of a disk
  moves whole to the next disk with room; a bigger one is split at its child folders,
  recursively, never inside a folder's own files (an atomic item, like a photo library,
  is one file here). Each disk keeps the margin (`dest_margin_percent` +
  `dest_margin_gb`) plus room for its own files (64 MiB, or 2% of a small disk, plus
  400 B per file in the archive). A file's room is its size rounded up to 4 KiB plus
  1 KiB. Registered disks count with the free space seen when they were last connected
  (`volume.free_bytes`, `fs_bytes`); disks not registered yet count at
  `archive_disk_gb`, or (0) the size of the last disk registered, or 1000 GB. A file
  bigger than any disk can hold gets no disk, is listed (pre-flight warning, not
  blocking) and fails when copying reaches it. A million items pack in about 7 s.
- **The plan.** `summary.disks` describes each disk: files, bytes, new files and bytes,
  and for each top folder the first and last folder under it this plan puts there
  (*Photos/ 1998 … 2013*, or *all of it*). The Plan page adds each disk's name, whether
  it's registered and connected, and how far copying to it has got. The registered
  disks and the size settings are part of an unapproved plan's basis, so registering a
  disk packs it again; an approved plan is never made stale by them. Instead, once
  they differ from what an approved plan was packed for (`build.disks_key`, against its
  basis or `meta packed_for`), the worker lays its files still to copy out again
  (`control.refit`, never while a copy or finish job runs). It starts at the current
  disk, or the one after it once copying has reached it (`fit_disk` has run, or files
  are copied there; that disk is the copier's to judge, since it may have been found
  full). So registering a 4 TB disk for a plan approved when disks were taken to be
  1 TB shows it all on that disk at once. Files no disk can take are left without a
  disk (not failed, as a size setting may change back), and `summary.too_big` is
  counted again. If copying has started, the drives the current disk needs are worked
  out again (`_next`; only `cover.assign` while copying is paused or dry run is on).
- **Copying, one disk at a time.** The current disk is the lowest `disk_no` with items
  left (`cover.current_disk`). The drive-swap planner gives out only that disk's items,
  and copy jobs wait (`destination`) until that disk is registered and connected. The
  first copy job on a disk packs what's left again with the disk's real free space
  (`fit_disk`, once per plan, disk, volume and filesystem size). Free space is measured
  only on the disk's own mount (`disks.note_free` with the mount's device number): once,
  copying reached disk 1 while its NTFS mount had gone, measured the empty folder left
  behind (the system disk: about 46 GB free), packed only that much on a 4 TB disk and
  asked for disk 2. `control.reclaim` (run by the worker when no copy runs, and only when
  the copy disk or a disk's measured room changed) undoes that kind of layout: a
  registered disk before the current one whose room is more than moving on can leave
  (more than `SMALL_SHARE` of the disk or the biggest file still to copy, plus 1 GiB),
  while nothing is copied to a later disk yet, and copying never found it full (`meta
  full_disks:<plan>`, set by `move_on`: a disk can be out of room for new files, ext4
  out of inodes say, while showing bytes free), gets what's still to copy packed from it
  again. Files failed only for how things stood (`TOO_BIG`, no drive left) are decided
  again; read failures stay. Drives a disk no longer needs have their queued copy jobs
  cancelled with a summary and a `copy_dropped` event saying why. At the end of a copy job,
  files on the job's own disk still given to its drive are marked as tried there
  (`plan_item.tried`: the job went through everything it could give, so they weren't
  readable), and only on that disk (`after_drive(..., no)`). Once, the end of a disk-1 job
  came after disk 1 had nothing left, the disk being filled was already disk 2, and the
  drive was marked for everything on disk 2 it was the drive for: files only it holds
  became "No drive has a readable copy of it." `control.recheck_tries` (once, meta
  `tries_checked`, from the worker when no copy runs) forgets marks on files with no failed
  attempt (`attempts=0`) and lists those failed that way to copy again (event
  `copy_tries_fixed`). Resume (`control.resume`) also runs `_next`, so every drive the disk
  being filled needs has a copy job, including drives whose job was dropped while copying
  was paused. When the disk turns out to be full
  (free space would drop below the margin, or `ENOSPC`), the copier repacks the rest
  from the next disk on, keeping the files written and waiting to be read back
  (`Copier.move_on`; event `disk_full`), and carries on: nothing pauses. When copying
  moves past a disk, a `finish` job for that disk is queued (job volume = the disk), so
  its own files are written while the next disk fills.
- **How long it takes (`copy/eta.py`).** Each batch written and read back (up to 400
  files or 2 GB) is a measurement: its wall time, less the time spent waiting on the old
  drive (`Copier.src_seconds`, timed around the reads alone), is fitted by least squares
  as `per_file × files + per_mb × MB` (two cost terms, so a drive of small photos and one
  of videos both come out right). The sums fade by half every 30 minutes of copying, so
  the fit follows the archive disk as it is now, and a starting guess (10 ms a file,
  70 MB/s, weighing one batch of 400 files and one of 2 GB, never fading) gives a
  sensible first estimate. The sums are kept in `meta copy_pace`, so each copy job starts
  from what the last one learnt. Reading the old drive is added at that drive's own
  speed: as measured while copying from it (written to `connection.measured_read_mbps`,
  as scanning does), or while scanning it, or the average seen while copying. The copy
  job reports `eta_seconds` with its progress (live on the Plan page and the job card);
  the copy status gives `seconds` for each drive still needed, `later_seconds` for files
  on archive disks not reached yet, and `seconds_left`. Drive swaps aren't counted.
- **Each disk's own files.** `README.txt` (archive disk *N* of *M*; what's on this disk
  and on the others, by top folder and range; how to merge them), the manifest of the
  whole archive with an `archive_disk` column, `every-file.csv.gz` with the disk of each
  archived file, and `report.html` for the whole set with a table of the disks. The
  quarantine page goes on the disk holding `_Quarantine` and links only its own files;
  playlists go on the disk with most of the music. These are `disks.OWN_FILES`: one of
  each on every disk, never copied from disk to disk. `meta.disk_files:<vid>` holds the
  archive's mark when they were written (`finish.set_mark`); the worker queues a
  `finish` job with `refresh` for a connected disk whose mark is out of date (after a
  repair moved files aside, say), when copying isn't active and dry run is off. The
  *Copying finished* notification only comes once nothing is left.
- **The second copy as a set.** Each archive disk's copy sits whole on one second-copy
  disk (`volume.copy_on`), so a lost disk of either set is replaced by one disk of the
  other. `mirror.assign` gives each archive disk without one the first second-copy disk
  with room for everything that archive disk can hold (its size less the margin, or what
  it holds if more); a second-copy disk may use half its own margin, since disks sold as
  the same size differ by a few MB. So equal disks pair up, and a disk twice the size
  holds two archive disks' copies. An archive disk no second-copy disk has room for is
  listed on the Archive page with the size to add. A mirror job copies from whichever of
  its archive disks are connected (waiting otherwise), follows each one's ledger
  (`_follow`), and writes the second-copy disk's own README and the whole manifest. The
  fingerprint per archive disk is `meta.mirror_synced:<vid>` (and `…_at`); the worker
  queues a mirror job when a connected second-copy disk is behind a connected archive
  disk it holds.
- **Repairs across the set.** A good copy is looked for on every other disk of both
  roles (the second copy first, then other archive disks, where the same bytes may have
  been kept or moved aside), then on source drives; a disk that has it but isn't
  connected is named in *connect …*.
- **Checks.** Each disk is checked by itself when connected and due. The Archive page
  says which disk's check is due next, and with several disks suggests about 90 days
  between checks for disks kept unplugged.
- **Dev mode.** `archivist dev --disk-mb N` makes the simulated blank disks N MB each
  (via `FakeHardware.fs_space`) and sets the GB margin to 0, so the split can be tried
  in the browser; the test suite does the same with a fake capacity.

---

## 5. Automatic resolution (the most important feature)

### 5.1 Model

A **group** is anything that needs a decision:
- `exact`: same content in several places;
- `unit`;
- `near_photo` cluster;
- `folder`;
- `atomic`;
- `music_recording`.

Each member gets **keep / drop / quarantine / keep-flagged**. Each decision
records:
- **reason code and plain explanation;**
- **rule trace:** which rule decided, and which rules tied;
- **confidence:** high, medium or low;
- **space at stake.**

### 5.2 Rule chains (visible and reorderable in Settings)

A rule chain works like a sort key: each rule either picks a winner or reports a
tie and passes to the next rule.

**Exact duplicates.** Choosing the keeper only decides *which path, name and
date* the single kept copy gets; the bytes are identical, so this never needs
review.
1. Readable: no I/O errors on this instance.
2. Healthiest drive, based on SMART and read errors seen during the scan.
3. Keep folders intact: prefer the copy whose folder is being kept anyway.
4. Most sensible path. The scoring is explainable:
   - **penalties** for `backup`, `copy`, `old`, `tmp`, `recovered`,
     `found.000`, `Copy of`, ` (1)`, `New Folder`, `untitled folder`,
     Downloads, cache and thumbnail folders, hidden folders, and very deep
     generic nesting;
   - **credit** for meaningful names (dates, events) and original camera
     structure.
5. Oldest original date. Identical bytes share EXIF, so in practice this is the
   oldest mtime.
6. Deterministic tie-break (registration order, then path).

**Near-duplicate photos.** The default is KEEP BOTH. A copy is dropped only with
a high-confidence `damaged_copy`, `downscaled` or `recompressed` edge. The
preference order is Healthy > Suspect > Corrupt, then higher resolution, then
has EXIF, then larger file.

**Conflicts** (for example, the higher-resolution copy is Suspect and the
lower-resolution copy is Healthy) keep both and become review suggestions.

**Music:** same-version test (§4.6), then format tier, then health, then
bitrate.

**No healthy copy anywhere:**
- Suspect files are archived and flagged.
- Corrupt files go to `_Quarantine`.
- Unreadable files are reported, with "try ddrescue" if the drive is the
  problem.

### 5.3 Confidence

- **High:** the evidence is objective and redundant. Examples: identical bytes;
  same EXIF timestamp + same camera + matching pixels + strictly smaller; a
  decoder error in one copy and a pixel match on the undamaged region of the
  other.
- **Medium:** most signals agree but one doesn't, for example a downscaled copy
  whose EXIF date differs by a few minutes.
- **Low:** close, but ambiguous.

Only **high** confidence can drop anything. Medium and low confidence mean keep
both, and the group goes to the review queue **only if** it would save more than
a configurable amount (default 5 MB per group) or the rules conflicted.

### 5.4 Explanations (examples)

- "Kept the copy on *Seagate 2016*. The copy on *WD 2012* is identical, but that
  drive has 12 reallocated sectors."
- "Kept *Pictures/2014 Italy/IMG_1234.JPG*. *Backup Old/Copy of IMG_1234
  (2).JPG* is byte-for-byte identical and its folder looks like a backup."
- "Kept this photo (4032×3024). The other is the same picture at 1024×768 with
  the camera info removed, probably an email or Facebook export."
- "Kept this copy because the other one is truncated: its bottom 38% is gray."
- "Kept both: burst shots taken 0.3 s apart, not duplicates."
- "Quarantined: decoder error after 61% of the data, and no other copy exists on
  any scanned drive."
- "Kept the FLAC. The 128 kbps MP3 on *Old Laptop* is the same recording."
- "Kept both: *Song (Live)* is 41 s longer and sounds different, so it's a
  different version."

### 5.5 Changing rules

Re-resolving uses the database only and takes seconds. Before you save a rule
change, it shows a diff: *"This change would alter 213 decisions (save 4.1 GB
more)."* Rule sets are versioned. Your manual decisions always win over rules
and survive re-resolution.

### 5.6 Keeping your review time minimal

1. Exact duplicates never reach you.
2. Folder-level and unit-level decisions collapse thousands of file groups into
   a handful.
3. Drops need high confidence. Everything else defaults to keep, so the queue is
   **optional**.
4. The queue is sorted by *space saved × uncertainty*, with a running total
   ("the top 20 groups hold 80% of the possible savings"). Stop at any time and
   safe defaults apply to the rest.
5. "Apply to all similar" turns one choice into a pattern, for example *"keep
   the full-resolution copy from 'Pictures' over the 'Facebook Export' copy:
   212 groups like this."* You see a preview before it applies.
6. Spot-checks show a stratified random sample of auto-decisions per rule and
   track accuracy ("downscaled-copy rule: 48/48 correct"). Once you trust a
   rule, you can turn its spot-checks off.

Summary banner: **"4,812 groups resolved automatically · 37 suggestions for you
(would save 18 GB) · nothing is waiting on you."**

### 5.7 As built in Phase 4

- **When:** deciding is the last step of every duplicate search (*Deciding what to
  keep*), and a job of its own (`resolve`) after a rule change or an upgrade. It never
  runs at the same time as the search. It works from the catalog only.
- **Order:** folders first (largest first), then libraries, then versions of photos and
  videos, then identical files, then health outcomes. An identical file's keeper follows
  its folder: the *keep together* rule scores a copy 2 when its folder copy is kept, 1
  when it isn't in a duplicate folder, 0 when its folder copy is merged away.
- **Folders:** one copy is kept and each other copy gets `merge_into` (its extra files
  join the kept copy). *Keep all separately* keeps every copy. Libraries: one identical
  copy is kept.
- **Versions:** the best version is chosen by the photo chain, then by its best copy's
  place (drive tier, path score). Another version is left out only on a high-confidence
  edge of an allowed kind whose better side is the best one, with the best in at least
  as good a condition, no conflict, and not a burst shot or edit. Otherwise it's kept
  with `suggested=drop`; the group goes to review when that would save at least
  `review_min_bytes` (5 MB), or always on a conflict (the largest version is damaged
  while a healthier one ranks first, or a finding says a lower-ranked version is the
  better one).
- **Identical files:** chain readable → drive health → keep together → sensible path
  (folder words plus file-name words) → oldest (equal within 2 s, or a whole number of
  half hours up to 14 h apart: FAT stores local time) → tie-break. One `keeper` row per
  content (`main=1`), plus extra rows when you keep two folder copies that share a file.
- **Health outcomes** (`outcome` table): `drop` (with the better content), `quarantine`
  (damaged, no healthy version kept), `keep_flagged` (*Worth a look*).
- **Your choices** (`choice`) are stored by group kind and a stable key (the member
  ids), not group ids, so they survive a new duplicate search. A choice whose group
  changed applies to the members it still names and puts the group back in the queue
  (*Changed since you decided*). *Same for similar* writes one choice per group under a
  `bulk` record, undone together.
- **Filters and accept all shown:** the queue filters by type (group kind), what's
  suggested (the pending members' relation kind, or *more than one*), why it asks
  (`review_reason` for conflicts and changes; otherwise `dgroup.doubt`, set where the
  suggestion's wording is chosen: `no_match`, `not_close`, `neither_better`,
  `tags_differ`, `lossless`, `your_rule`, `always_ask`) and drive (where the copies to
  be left out are; for a group with none, where its copies are). Each choice's count
  applies the other filters, not its own. The per-group facts are worked out in a few
  queries and cached until the next decision. *Accept all shown* takes the shown
  suggestions whose reason is `savings` and that have something to leave out; its
  preview returns a token (a hash of those group ids), and accepting is refused unless
  the token still matches, so it applies to exactly what you saw. It writes one `bulk`
  record and one choice per group, then re-decides all of them in one resolver pass
  (`Resolver(only={ids})`) inside the same transaction: all or nothing. Undoing a
  `bulk` re-decides its groups in one pass too. Catalogs from before 0014 get their
  `doubt` from the stored suggestion wording; the next full decide sets it directly.
- **Safety net, whoever decided:** every group keeps something; a version is never left
  out while only worse-conditioned versions are kept; bursts and edits are never left
  out by the rules. `check_no_loss` runs inside the write transaction and refuses to
  commit decisions that break any of this.
- **Rule sets** are versioned (`rule_set`); *Preview changes* runs the whole resolver
  in memory and compares (*"This change would alter 15 decisions, all of them only which
  identical copy is archived"*).
- **Spot-checks** sample per rule (identical files per deciding rule, folders,
  libraries, each kind of left-out copy, quarantine), least-checked rule first.
- On the simulated drives (§9.1) 102 decisions are automatic and none need review at
  the default threshold; with the threshold at 0 there are 5 suggestions.

---

## 6. Database schema

SQLite, WAL mode, `foreign_keys=ON`, `synchronous=NORMAL`. In WAL mode a power
loss can lose the last second of work but never corrupts the database; the
copy ledger is still safe because each item is verified before it is committed.

Timestamps are ISO-8601 UTC. JSON columns are `TEXT`. Expect roughly 0.5 KB of
catalog per file; thumbnails and previews are separate (§7.4).

```sql
-- ───────────── Settings, auth, schema ─────────────
CREATE TABLE schema_version (version INTEGER NOT NULL);
CREATE TABLE setting  (key TEXT PRIMARY KEY, value TEXT NOT NULL);           -- JSON values; includes dry_run=true, home_tz
CREATE TABLE web_session (token_hash BLOB PRIMARY KEY, created_at TEXT, expires_at TEXT, user_agent TEXT);

-- ───────────── Devices and volumes ─────────────
CREATE TABLE disk (
  id INTEGER PRIMARY KEY,
  serial TEXT, serial_trusted INTEGER NOT NULL DEFAULT 0,   -- many USB bridges fake or share serials
  wwn TEXT, model TEXT, vendor TEXT,
  size_bytes INTEGER NOT NULL, rotational INTEGER,
  first_seen TEXT NOT NULL, last_seen TEXT
);
CREATE TABLE volume (
  id INTEGER PRIMARY KEY,
  label TEXT NOT NULL,                       -- your friendly name
  role TEXT NOT NULL CHECK (role IN ('source','destination')),
  disk_id INTEGER REFERENCES disk(id),
  fs_type TEXT, fs_uuid TEXT, fs_label TEXT,
  part_uuid TEXT, part_number INTEGER, part_offset INTEGER, size_bytes INTEGER NOT NULL,
  fingerprint TEXT NOT NULL,                 -- JSON identity evidence (root listing hash, sampled files…)
  identity_state TEXT NOT NULL,              -- confirmed | auto | needs_confirmation
  encryption TEXT,                           -- NULL | bitlocker | luks | filevault | apfs_encrypted | unknown
  profile TEXT,                              -- NULL | windows_system | macos_system
  codepage TEXT,                             -- FAT short-name codepage, e.g. cp437, cp850
  image_of INTEGER REFERENCES volume(id),    -- set if this volume is a ddrescue image of another
  image_path TEXT,
  scan_state TEXT NOT NULL DEFAULT 'never',  -- never | inventoried | deep | deep_partial
  last_scan_at TEXT,
  file_count INTEGER, total_bytes INTEGER,
  unique_bytes INTEGER,                      -- cached: bytes whose content exists on no other volume
  pending_bytes INTEGER,                     -- bytes awaiting a reconnect to confirm matches
  created_at TEXT NOT NULL
);
CREATE TABLE connection (                    -- one row per attach
  id INTEGER PRIMARY KEY, volume_id INTEGER NOT NULL REFERENCES volume(id),
  dev_path TEXT, mount_path TEXT, attached_at TEXT NOT NULL, detached_at TEXT,
  bus TEXT,                                  -- usb | sata | nvme | loop
  link_mbps INTEGER,                         -- 480 / 5000 / 10000 / SATA 1500/3000/6000
  usb_driver TEXT,                           -- uas | usb-storage
  device_usb_version TEXT,                   -- what the device claims to support
  measured_read_mbps REAL, slow_port INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE smart_snapshot (
  id INTEGER PRIMARY KEY, disk_id INTEGER NOT NULL REFERENCES disk(id), taken_at TEXT NOT NULL,
  verdict TEXT NOT NULL,                     -- good | caution | at_risk | unknown
  passed INTEGER, reallocated INTEGER, pending INTEGER, uncorrectable INTEGER,
  crc_errors INTEGER, power_on_hours INTEGER, temp_c INTEGER, raw_json TEXT
);

-- ───────────── Catalog: directories, file instances, unique contents ─────────────
CREATE TABLE dir (
  id INTEGER PRIMARY KEY, volume_id INTEGER NOT NULL REFERENCES volume(id),
  parent_id INTEGER REFERENCES dir(id),
  name_raw BLOB NOT NULL,                    -- exact bytes from the filesystem
  name TEXT NOT NULL,                        -- NFC
  path TEXT NOT NULL,                        -- NFC, relative to the volume root
  scan_state TEXT NOT NULL,                  -- pending | done | error | skipped_junk
  atomic_item_id INTEGER REFERENCES atomic_item(id),
  n_files INTEGER, n_bytes INTEGER,          -- subtree totals
  tree_hash BLOB, content_hash BLOB, minhash BLOB
);
CREATE INDEX dir_parent ON dir(parent_id);
CREATE INDEX dir_vol_path ON dir(volume_id, path);
CREATE INDEX dir_content ON dir(content_hash);

CREATE TABLE content (                       -- one row per distinct byte sequence
  id INTEGER PRIMARY KEY,
  blake3 BLOB NOT NULL UNIQUE,               -- 32 bytes
  size INTEGER NOT NULL,
  health TEXT NOT NULL DEFAULT 'unchecked',  -- unchecked | healthy | suspect | corrupt
  health_reasons TEXT,                       -- JSON [{code, detail}]
  checker_version INTEGER, checked_at TEXT
);
CREATE TABLE file (                          -- one row per file instance on a volume
  id INTEGER PRIMARY KEY,
  volume_id INTEGER NOT NULL REFERENCES volume(id),
  dir_id INTEGER NOT NULL REFERENCES dir(id),
  name_raw BLOB NOT NULL, name TEXT NOT NULL, ext TEXT,
  size INTEGER NOT NULL, mtime_ns INTEGER, ctime_ns INTEGER, btime_ns INTEGER,
  inode INTEGER, nlink INTEGER,
  kind TEXT,                                 -- photo | raw | image | video | audio | document | archive | other
  category TEXT,                             -- photo | camera_video | music | files (drives the layout)
  flags INTEGER NOT NULL DEFAULT 0,          -- bitmask: junk, symlink, placeholder, efs, decmpfs, hardlink_dup, in_trash
  partial_hash BLOB,                         -- 16 bytes
  content_id INTEGER REFERENCES content(id),
  hash_state TEXT NOT NULL DEFAULT 'none',   -- none | partial | full | pending_reconnect | error
  read_error TEXT,
  atomic_item_id INTEGER REFERENCES atomic_item(id),
  unit_id INTEGER REFERENCES unit(id),
  last_seen_scan INTEGER
);
CREATE INDEX file_size_partial ON file(size, partial_hash);
CREATE INDEX file_content ON file(content_id);
CREATE INDEX file_dir ON file(dir_id);
CREATE VIRTUAL TABLE file_search USING fts5(name, path, content='', tokenize='unicode61 remove_diacritics 2');

CREATE TABLE io_error (
  id INTEGER PRIMARY KEY, volume_id INTEGER NOT NULL, file_id INTEGER, dir_id INTEGER,
  ts TEXT NOT NULL, op TEXT, errno INTEGER, message TEXT, attempts INTEGER
);

-- ───────────── Media metadata (per content: computed once) ─────────────
CREATE TABLE image_meta (
  content_id INTEGER PRIMARY KEY REFERENCES content(id),
  width INTEGER, height INTEGER, orientation INTEGER,
  taken_at TEXT, taken_at_source TEXT,       -- exif | quicktime | filename | mtime
  subsec INTEGER, tz_offset TEXT,
  make TEXT, model TEXT, body_serial TEXT, lens TEXT, software TEXT,
  gps_lat REAL, gps_lon REAL,
  jpeg_quality INTEGER, phash INTEGER, dhash INTEGER,
  burst_id TEXT, live_photo_id TEXT, edit_hint TEXT,
  thumb_path TEXT, preview_path TEXT
);
CREATE INDEX image_taken ON image_meta(taken_at, model);
CREATE TABLE phash_band (band INTEGER, value INTEGER, content_id INTEGER, PRIMARY KEY (band, value, content_id)) WITHOUT ROWID;
CREATE TABLE video_meta (
  content_id INTEGER PRIMARY KEY REFERENCES content(id),
  duration_s REAL, width INTEGER, height INTEGER, codec TEXT, creation_time TEXT,
  make TEXT, model TEXT, live_photo_id TEXT,
  frame_hashes BLOB,                         -- pHashes of frames at fixed points, for similar-video matching
  preview_path TEXT
);
CREATE TABLE audio_meta (
  content_id INTEGER PRIMARY KEY REFERENCES content(id),
  codec TEXT, lossless INTEGER, bitrate INTEGER, sample_rate INTEGER, bit_depth INTEGER, channels INTEGER,
  duration_s REAL, loudness_lufs REAL, cutoff_hz INTEGER, drm INTEGER NOT NULL DEFAULT 0,
  fingerprint BLOB,                          -- raw Chromaprint, compressed
  tags TEXT,                                 -- JSON, normalized original tags
  art_hash BLOB, preview_clip TEXT
);

-- ───────────── Structure: units and atomic items ─────────────
CREATE TABLE atomic_item (
  id INTEGER PRIMARY KEY, volume_id INTEGER NOT NULL, root_dir_id INTEGER NOT NULL REFERENCES dir(id),
  kind TEXT NOT NULL,                        -- photos_library | lightroom | itunes_db | app | git | vm | sparsebundle | time_machine …
  name TEXT, n_files INTEGER, n_bytes INTEGER,
  layout_hash BLOB,                          -- over (relpath, size): cheap candidate test
  tree_hash BLOB                             -- over (relpath, content): exact identity
);
CREATE TABLE unit (id INTEGER PRIMARY KEY, volume_id INTEGER NOT NULL, kind TEXT NOT NULL, stem TEXT);
CREATE TABLE unit_member (unit_id INTEGER NOT NULL REFERENCES unit(id), file_id INTEGER NOT NULL REFERENCES file(id),
  role TEXT NOT NULL,                        -- primary | raw | jpeg | sidecar | live_video | edited
  PRIMARY KEY (unit_id, file_id));

-- ───────────── Analysis and decisions ─────────────
CREATE TABLE relation (                      -- pairwise evidence between two contents
  a INTEGER NOT NULL, b INTEGER NOT NULL,
  kind TEXT NOT NULL,                        -- resave | recompressed | downscaled | damaged_copy | edit | burst | similar | same_recording | other_version
  better INTEGER,                            -- which side is the better copy (a or b), if directional
  confidence TEXT NOT NULL, score REAL, details TEXT,
  PRIMARY KEY (a, b, kind)
);
CREATE TABLE dgroup (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,                        -- exact | unit | near_photo | folder | atomic | music_recording
  key TEXT,                                  -- e.g. content id, or the root dirs being compared
  status TEXT NOT NULL,                      -- auto | suggested | needs_review | user | stale
  confidence TEXT, savings_bytes INTEGER,
  explanation TEXT, rule_trace TEXT, rules_version INTEGER, updated_at TEXT
);
CREATE TABLE dgroup_member (
  group_id INTEGER NOT NULL REFERENCES dgroup(id),
  ref_type TEXT NOT NULL,                    -- file | unit | dir | atomic | content
  ref_id INTEGER NOT NULL,
  decision TEXT NOT NULL,                    -- keep | drop | quarantine | keep_flagged
  suggested TEXT,                            -- what the engine would do with more confidence
  reason_code TEXT, reason TEXT, rank INTEGER,
  PRIMARY KEY (group_id, ref_type, ref_id)
);
CREATE TABLE decision_log (                  -- powers undo, and protects manual choices from re-resolution
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, group_id INTEGER NOT NULL,
  actor TEXT NOT NULL,                       -- rules | user | bulk | spot_check
  bulk_id INTEGER, before TEXT, after TEXT, undone_at TEXT
);
CREATE TABLE rule (id INTEGER PRIMARY KEY, chain TEXT NOT NULL, position INTEGER NOT NULL,
  key TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, params TEXT);
CREATE TABLE spot_check (id INTEGER PRIMARY KEY, group_id INTEGER NOT NULL, rule_key TEXT,
  asked_at TEXT, verdict TEXT, note TEXT);  -- verdict: correct | wrong | unsure
-- As built (migration 0004): dgroup gains status (auto | review | user), review_reason,
-- decision_confidence, decided_by, decision, suggestion, rule_trace, saves_bytes,
-- could_save, priority, rules_version; dgroup_member gains decision, suggested,
-- reason_code, reason, rank, merge_into. decision_log became `choice` (keyed by group
-- kind + stable key, so it survives re-analysis) and `bulk`; rule became `rule_set`
-- (one JSON rule set per version); identical files' keepers are in `keeper`, and drop /
-- quarantine / keep_flagged per content in `outcome`. Migration 0014 adds dgroup.doubt
-- (why a suggestion asks, for the Review filters) and an index on dgroup(kind, key).
-- Migration 0015 changes no table: it marks the decisions as not made yet, so the worker
-- makes them again with the rule for old players' album art (§4.6, Companions).

-- ───────────── Music ─────────────
CREATE TABLE album (id INTEGER PRIMARY KEY, album_artist TEXT, title TEXT, year INTEGER,
  disc_count INTEGER, compilation INTEGER, mb_release_id TEXT,
  source TEXT, confidence TEXT);             -- source: tags | musicbrainz | acoustid
CREATE TABLE track (content_id INTEGER PRIMARY KEY REFERENCES content(id), album_id INTEGER REFERENCES album(id),
  disc INTEGER, number INTEGER, title TEXT, artist TEXT, mb_recording_id TEXT,
  final_tags TEXT, tag_diff TEXT, status TEXT); -- status: organized | unsorted | review
CREATE TABLE lookup_cache (service TEXT NOT NULL, key TEXT NOT NULL, status TEXT, response TEXT, fetched_at TEXT,
  PRIMARY KEY (service, key));
-- As built (migration 0005): audio_analysis (fingerprint, audio and sample MD5s, level,
-- cut-off, frequency profile, every tag) and captured (playlist and library file copies).
-- As built (migration 0006): playlist, playlist_entry, library_track (iTunes tags, ratings,
-- plays), music_place (each kept song's folder and name) and music_extra (covers, cue
-- sheets, old player files). album/track/lookup_cache wait for the online lookups.
CREATE TABLE playlist (id INTEGER PRIMARY KEY, file_id INTEGER REFERENCES file(id), format TEXT, name TEXT);
CREATE TABLE playlist_entry (playlist_id INTEGER NOT NULL, pos INTEGER NOT NULL, raw TEXT,
  content_id INTEGER, status TEXT, PRIMARY KEY (playlist_id, pos));

-- ───────────── Plan, execution, verification ─────────────
-- As built (migration 0007): plan (state ready | approved | replaced, the basis it was
-- built from, summary, pre-flight), plan_item (one row per file the archive will hold:
-- dest_path, the file it's read from, section, flagged, renamed, pinned), plan_folder
-- (totals per folder, for browsing) and archive_file (the ledger: what's on the
-- destination, with the BLAKE3 verified by reading it back). Left-out files aren't rows:
-- they're counted in the plan's summary. Migration 0013 adds plan_item.tags and
-- archive_file.tags (JSON: the tags written into a song's copy; NULL for an exact copy).
-- The sketch below was the starting point.
CREATE TABLE plan (id INTEGER PRIMARY KEY, created_at TEXT NOT NULL,
  status TEXT NOT NULL,                      -- draft | approved | running | done | stale | superseded
  settings TEXT, catalog_rev INTEGER NOT NULL, totals TEXT, approved_at TEXT);
CREATE TABLE plan_item (
  id INTEGER PRIMARY KEY, plan_id INTEGER NOT NULL REFERENCES plan(id),
  action TEXT NOT NULL,                      -- copy | copy_flagged | quarantine | skip_duplicate | skip_junk | skip_unreadable
  content_id INTEGER, src_file_id INTEGER,   -- chosen instance (gives the name, path and date)
  alt_src TEXT,                              -- JSON list of other instances with identical bytes
  dest_path TEXT, size INTEGER, mtime_ns INTEGER,
  group_id INTEGER, explanation TEXT,
  state TEXT NOT NULL DEFAULT 'pending',     -- pending | copying | verified | failed | skipped
  attempts INTEGER NOT NULL DEFAULT 0, error TEXT
);
CREATE INDEX plan_item_state ON plan_item(plan_id, state);
CREATE TABLE archive_file (
  id INTEGER PRIMARY KEY, dest_path TEXT NOT NULL UNIQUE, content_id INTEGER, plan_item_id INTEGER,
  orig_blake3 BLOB NOT NULL, cur_blake3 BLOB NOT NULL, size INTEGER, mtime_ns INTEGER,
  written_at TEXT, verified_at TEXT, modified_reason TEXT  -- e.g. 'tags_written'
);
CREATE TABLE verify_run (id INTEGER PRIMARY KEY, started_at TEXT, finished_at TEXT,
  checked INTEGER, ok INTEGER, mismatched INTEGER, missing INTEGER, unexpected INTEGER, report_path TEXT);

-- ───────────── Jobs and events ─────────────
CREATE TABLE job (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,                        -- inventory | deep_scan | image | analyze | music_lookup | plan | execute | verify | backup
  volume_id INTEGER, plan_id INTEGER,
  state TEXT NOT NULL,                       -- queued | running | paused | waiting_for_drive | done | failed | cancelled
  pause_reason TEXT,                         -- user | drive_disconnected | io_errors | destination_full | reboot
  params TEXT, checkpoint TEXT, progress TEXT,
  created_at TEXT, started_at TEXT, heartbeat_at TEXT, finished_at TEXT, error TEXT
);
CREATE TABLE event (                         -- repeats bump count instead of adding rows
  id INTEGER PRIMARY KEY, job_id INTEGER, volume_id INTEGER,
  level TEXT, code TEXT, message TEXT, count INTEGER NOT NULL DEFAULT 1, first_ts TEXT, last_ts TEXT
);
CREATE TABLE catalog_backup (id INTEGER PRIMARY KEY, ts TEXT, path TEXT, size INTEGER, integrity_ok INTEGER);
```

Key design points:

- **`content` vs `file`.** Health, EXIF, pHash and fingerprints belong to the
  bytes, so they are computed once for each content. This is what makes "check
  one file per exact-hash group" automatic.
- **`catalog_rev`** goes up whenever scans or decisions change. Any plan built on
  an older revision is shown as **stale** and can't be executed until you
  re-approve it. You approve the diff, not the whole plan again.
- **`alt_src`** is what lets the executor copy from whichever identical copy is
  connected.

---

## 7. UI screens

The layout is mobile-first and adapts to desktop. On phones there is a bottom
tab bar: **Home · Drives · Review · Jobs · More**. *As built:* Home · Drives · Review ·
Health · Search, with Jobs and Settings as icons in the top bar and Duplicates reached
from Review and Home. The app can be installed to
the home screen (web app manifest). Every screen has a one-line *"What this
means"* explanation, with ⓘ tooltips on terms like *SMART* and *partial hash*.

A clickable mockup of the main screens (sample data) is at
https://claude.ai/artifact/D5BW38ZgnB5xPYbtqjbB2H

### 7.1 Screens

| # | Screen | Purpose |
|---|---|---|
| 1 | **Login** | Password only; rate-limited. |
| 2 | **Home** | The *next step* card, totals, running jobs with live progress, and alerts (slow port, health, pending reconnects). |
| 3 | **Drives** | One card per disk, with its volumes. Connection state, speed badge, health badge, last scan, files, size, **only-on-this-drive** amount, encryption. Sorted by risk. |
| 4 | **Drive detail** | SMART explained in plain words, connection history, scan history, error summary (grouped, not raw), largest folders, what's unique here, pending work, "Image with ddrescue". |
| 5 | **Identify drive** (modal) | "New drive: give it a name" or "Is this *WD Passport 2014*?" with the evidence. Also shows the unlock steps for encrypted volumes. |
| 6 | **Jobs** | Queue and history: progress, speed, ETA, limiting factor, pause/resume/cancel, grouped log. |
| 7 | **Browse and search** | Per-drive folder tree with duplicate shading. Search by name, path or hash. *Where are all copies of this file?* and *Which drives have this folder?* File drawer: all instances, health, metadata, decision. |
| 8 | **Health** | Grade counts by type. Damaged files with a thumbnail of the damage and *"good copy exists: yes/no"*. |
| 9 | **Duplicates overview** | The summary banner, then tabs: Exact · Similar photos · Folders · Libraries · Music. Each tab shows counts, space saved and a drill-down to any decision and its explanation, with an override. *As built in Phase 3 (read-only, nothing decided):* tiles for Folders, Similar photos (Same photo · Bursts · Edits · Videos), Exact copies and Libraries; a photo group opens a compare sheet, side by side or one at a time (tap or Space to flip, ← → between groups, swipe on a phone). *Phase 4:* each folder and photo group shows its decision, and opens it to change. |
| 10 | **Folder duplicates** | "This 40 GB folder exists on 3 drives": side-by-side tree diff and one-click resolve. *As built in Phase 3:* each copy with what only it has and what it lacks; files not in every copy (whole folders rolled up into one row) with ✓/– per copy; the same files under other names. *Phase 4:* "What happens" with **Keep this copy** per copy, **Keep all copies separately**, and back to the automatic choice. |
| 11 | **Review queue** | The fast review screen (wireframes below). *As built in Phase 4:* the summary banner; one suggestion at a time, biggest savings first, with Keep / Leave out switches per version; keys 1 accept · 2 keep everything · S skip · ← → · Z undo · C compare · A same for similar; swipe right/left on a phone; an undo message after every choice; *Your choices* with undo; `/review?group=N` opens any decision. Later: filters with counts (type, what's suggested, why it asks, drive; folded on a phone) and *Accept all N shown…* with a preview and one undo. |
| 12 | **Spot-check** | Same UI as the review queue, showing auto-decisions with ✓ correct / ✗ wrong, and per-rule accuracy. *As built in Phase 4:* a tab of Review; *Looks right / Not right / Not sure*, fix it in place, per-rule counts and an on/off switch per rule. |
| 13 | **Music** | Browse by artist and album as it *will* be. Before→after folder and tag diff, unsorted list, playlists and unmatched entries, summary line. *As built in Phase 5:* the summary line and tiles for Library, Unsorted, Playlists and Not archived; the Music folder as a folder browser (album header with cover, each song with its new name, where it comes from, its sound quality and clip, and where its tags came from), search; each playlist entry with ✓/?/✕ and where it now points; play history; old player files. Templates in Settings → Music with live examples. |
| 14 | **Plan** | Final archive tree with totals, pre-flight results, flagged and quarantined items, layout options, Export, **Approve**. |
| 15 | **Execute** | Per-drive copy queues, the drive-swap planner, verify status, failures. |
| 16 | **Reports** | Final, quarantine and verify reports, catalog backups. |
| 17 | **Settings** | Rule chains (drag to reorder, with a diff preview), thresholds, junk and atomic patterns, layout templates, music preferences, online lookups, notifications, cache sizes, password, **dry-run switch**, Safety check. |

### 7.2 Wireframes

**Home** (stacks to a single column on a phone):
```
┌─ Archivist ───────────────────────────────────────── DRY RUN ● ─┐
│ NEXT STEP                                                       │
│ ▶ Connect "Seagate 2012". 140 GB on it exists nowhere else,     │
│   and its health has been getting worse.             [Details]  │
├─────────────────────────────────────────────────────────────────┤
│ 14 drives · 9 deep-scanned · 6.2 TB found · 2.1 TB unique       │
│ Duplicates: 4,812 resolved automatically · 37 suggestions       │
│ Health: 312 damaged photos, 201 of them have a good copy        │
├─ RUNNING ───────────────────────────────────────────────────────┤
│ Deep scan · WD Passport 2014        ████████████░░░░  78%       │
│ 112 MB/s · 41,220 / 52,800 files · about 38 min left            │
│ Limited by: drive speed                               [Pause]   │
└─────────────────────────────────────────────────────────────────┘
```

**Drive card:**
```
┌─────────────────────────────────────────────────────────────────┐
│ WD Passport 2014 – Photos                         ● Connected   │
│ WDC WD20NMVW · NTFS · 2.0 TB · 1 volume                         │
│ ⚠ Connected at USB 2 (480 Mb/s), but this drive supports USB 3. │
│   Use a blue USB 3 port: scans will be about 4× faster.         │
│ Health ● Good: SMART passed, 0 bad sectors, 3.1 years powered on│
│ Last scan 12 Nov · 182,400 files · 1.42 TB                      │
│ Only on this drive: 312 GB  ▲ most at risk                      │
│ [Scan]  [Details]                                               │
└─────────────────────────────────────────────────────────────────┘
```

**Review queue, desktop:**
```
┌ Review · 12 of 37 · this group saves 2.4 MB · total left 18 GB ──── [U] Undo ┐
│ Similar photos: is the smaller one just a copy?                              │
│ ┌──────────────────── 1 ─────────────────┐ ┌──────────────── 2 ─────────────┐│
│ │                                        │ │                                ││
│ │           [ large preview ]            │ │       [ large preview ]        ││
│ │                                        │ │                                ││
│ └────────────────────────────────────────┘ └────────────────────────────────┘│
│ ● Healthy · 4032×3024 · 3.1 MB            ● Healthy · 2048×1536 · 0.6 MB     │
│ Canon EOS 70D · 2014-07-12 14:03:11       no camera info                     │
│ WD Passport 2014                          Old Laptop                         │
│ Pictures/2014 Italy/IMG_1234.JPG          Desktop/fb export/IMG_1234.jpg     │
│ Suggestion: keep 1. Photo 2 looks like a downscaled export, but its file     │
│ date is 3 days later and it has no camera info, so I'm asking.               │
│ [1] keep 1  [2] keep 2  [B] keep both  [S] skip  [Z] zoom/flip  [←][→] move  │
│ [A] apply "keep full-res over 'fb export'" to all 212 groups like this…      │
└──────────────────────────────────────────────────────────────────────────────┘
```
Zoom (Z) shows a synced 100% crop. Space flips between the two images at the
same position, which makes damage or recompression easy to spot. Full
resolution needs the drive to be connected; otherwise cached previews are
used and the screen says so. For music, each card has an audio player, and an
A/B switch keeps the playback position when you switch.

**Review queue, phone:**
```
┌─────────────────────────┐
│ 12 / 37 · saves 2.4 MB  │
│ ┌─────────────────────┐ │
│ │                     │ │   tap photo  → flip 1 ⇄ 2 (same position)
│ │     [ photo 1 ]     │ │   pinch      → synced zoom
│ │                     │ │   long-press → full details
│ └─────────────────────┘ │
│ 1 of 2 · ● Healthy      │
│ 4032×3024 · WD 2014     │
│ Suggest: keep 1         │
│ ─────────────────────── │
│ swipe →  accept         │
│ swipe ←  keep both      │
│ swipe ↑  skip           │
│ [Keep 1][Keep 2][Both]  │
└─────────────────────────┘
```
Every decision shows an undo toast for 5 seconds and is listed under Review →
History, where any decision can be undone until execution.

**Plan:**
```
Plan #3 (draft) · 1.92 TB to copy · 182,410 files · saves 1.1 TB vs. copying everything
✓ Free space: 3.6 TB free; needs 1.92 TB + margin
⚠ 14 paths over 250 characters will be shortened                        [list]
✓ No case-only name collisions · ✓ All names valid on Windows and Mac · ✓ NFC
▸ Photos/        612 GB   148,201 files   (layout: by folder name)  [change]
   ▸ 2014/  ▸ Italy 2014/           ← from WD 2014: Pictures/2014 Italy
▸ Music/         188 GB    31,402 tracks · 2,100 duplicates removed · 85 suggestions
▸ Files/         1.1 TB    per drive, original structure
▸ _Quarantine/   240 MB    96 files                                   [why?]
Flagged (Suspect, no better copy): 41 files                           [list]
[Export CSV] [Export HTML]                                  [Approve plan…]
```

### 7.3 API and live updates

- REST JSON under `/api/…`. TypeScript types are generated from the FastAPI
  OpenAPI schema.
- `GET /api/events` is an SSE stream of job progress, drive attach/detach and
  alerts.
- Source files are only ever served by `file_id`, never by path, so a request
  can't traverse outside the catalog. Previews come from the SSD cache. RAW and
  HEIC are converted to JPEG for browsers.

### 7.4 Caches (internal SSD, configurable caps)

| Cache | Size |
|---|---|
| Thumbnails, 256 px | about 15 KB each |
| Review previews, 1600 px | about 150 KB each; for example ~15 GB per 100k photos |
| Audio preview clips, 30 s Opus | about 250 KB each |

Previews are generated during the deep scan, so review and planning work with
every drive unplugged.

**On your 500 GB SSD**, the default budget is:
- the catalog: about 1 GB;
- previews for every photo and video, capped at 60 GB (expect 10–30 GB for
  2–4 TB of sources);
- 14 local catalog backups: about 5 GB.

That leaves well over 300 GB free, so the "candidates only" fallback below
isn't needed. If the SSD is small, previews can be limited to photos
in near-duplicate candidate sets, at the cost of a second read during review.

---

## 8. Deployment

### 8.1 Setup script (`deploy/setup.sh`, idempotent, Ubuntu 26.04 / 24.04 LTS)

1. Install packages:
   - imaging, audio and metadata: python3-venv, ffmpeg, flac,
     libchromaprint-tools, libimage-exiftool-perl, libjpeg-turbo-progs;
   - device and filesystem tools: smartmontools, gddrescue, ntfs-3g,
     exfatprogs, hfsprogs, cryptsetup, libfvde-utils, apfs-fuse (from Ubuntu
     universe; built from source on Debian if it isn't packaged).

   Then create a venv in `/opt/archivist` and install the app.
2. Create the `archivist` user and the directories
   `/var/lib/archivist/{catalog,cache,logs,backups}` (on the SSD),
   `/srv/archivist/src`, `/srv/archivist/dest`.
3. Record the **system disk** (and later the destination) in the write
   allowlist. Install the **udev read-only rule** and re-trigger it for
   already-attached disks.
4. Install the units: `archivist-helper`, `archivist-worker` (with
   `AmbientCapabilities=CAP_DAC_READ_SEARCH`, `Nice=10`, systemd sandboxing)
   and `archivist-web`. Enable them on boot with `Restart=always`.
5. Disable things that could write to or interfere with source drives:
   - mdadm auto-assembly (`AUTO -all`) and LVM auto-activation;
   - udisks2 and gvfs automounting;
   - tracker and baloo (only present if a desktop is installed);
   - updatedb: add `/srv/archivist` to `PRUNEPATHS`;
   - USB autosuspend for storage;
   - smartd scans of removable disks (the app reads SMART itself);
   - a check for any Samba/NFS export or antivirus on-access scanner covering
     `/srv/archivist/src`.
6. `archivist set-password`. Choose the bind address. Set up the firewall
   (ufw: allow the port from the LAN subnet only). The app also rejects any
   client IP that isn't private (RFC 1918, link-local, ULA). Optionally
   generate a self-signed HTTPS certificate.
7. Run `archivist doctor`. It prints the safety checklist, green or red.

`docs/SETUP.md` explains every step and why, plus how to undo it.

### 8.2 Read-only mounting by filesystem

| Filesystem | Driver and options | Notes |
|---|---|---|
| NTFS | `ntfs-3g -o ro` (the mature driver; also used to write the destination) | Hibernated or "Fast Startup" volumes mount read-only fine. Never use `remove_hiberfile`. EFS-encrypted files are reported, not read. OneDrive placeholders are detected. Old Windows system drives get the system-drive profile (§4.3). |
| exFAT | kernel `exfat`: `ro,iocharset=utf8` | |
| FAT12/16/32 | `vfat`: `ro,utf8,shortname=mixed,tz=UTC,codepage=<per volume>` | **Identity:** FAT has no real UUID, only a 32-bit serial, so identification relies on the content fingerprint. **Timestamps:** stored in local time with 2-second resolution. They're read raw (`tz=UTC`) and interpreted in the timezone your old PCs used (a setting). Comparisons with NTFS or HFS+ copies tolerate 2-second and whole-hour differences. **Names:** names without long-filename entries (very old drives and cards) use the original Windows codepage. The codepage is set per volume, with a preview of a few names, so accented letters come out right. |
| HFS+ | kernel `hfsplus`: `ro` | Names are NFD, so NFC comparison matters here. macOS-compressed (decmpfs) files can't be read by Linux and are flagged. CoreStorage/FileVault 2 volumes need `fvdemount` (read-only). |
| APFS | `apfs-fuse` (read-only by design) | **Limitations:** FUSE is slower; encrypted volumes need the password, and T2/Apple-silicon *internal* disks can't be read off-machine; Fusion drives are unsupported; snapshots and Time Machine-on-APFS are only partly browsable; it's less battle-tested, though our integrity checks will catch bad reads. For important APFS drives, the safest route is a ddrescue image first, then scanning the image. |
| ext2/3/4 | `ro,noload` | Without `noload`, a read-only mount *still replays the journal*. |
| XFS | `ro,norecovery` | |
| Btrfs | `ro,rescue=nologreplay` | |
| BitLocker | `cryptsetup open --type bitlk --readonly` | Password or recovery key. |
| LUKS | `cryptsetup open --readonly` | |
| VeraCrypt / unknown | — | No recognizable filesystem plus high-entropy data is shown as "possibly an encrypted container, or damaged". |

All mounts also get `noatime,nosuid,nodev,noexec`, and the block device is
already read-only (§2.1). Tip from experience: connect each drive through the
enclosure it was formatted in. Some enclosures use 4K logical sectors, so the
same disk in a different enclosure shows a broken partition table.

### 8.3 Connection speed

Detected from sysfs:
- USB link: `…/speed` reports 480 / 5000 / 10000 / 20000 Mb/s;
- driver: UAS or the older usb-storage;
- SATA link speed from `ata_link`;
- NVMe.

A **slow-port warning** appears when the link is USB 2 and either the device
looks USB 3-capable, or the PC has a free USB 3 port, or the measured read
speed hits the USB 2 ceiling (about 35–40 MB/s). Rough read speeds for one full
pass of a 2 TB HDD: USB 2 at ~35 MB/s takes about 16 h; USB 3 at ~130 MB/s
takes about 4.5 h.

Many older drives sit in USB 2 enclosures or IDE/SATA-to-USB adapters. For bare
drives, a USB 3 dock is the cheapest speed-up. IDE adapters often don't pass
SMART data through. Health then shows *unknown*, and the app relies on watching
for read errors and stalls instead.

### 8.4 Background reliability

- The worker writes a heartbeat. On start, any job that was `running` is
  re-queued and continues from its checkpoint, or waits for its drive.
- **Nightly catalog backup.** SQLite's online backup API, then
  `PRAGMA integrity_check` on the copy, then compression. Copies go to the SSD
  (keep 14) and to `Archive/_Archivist/catalog-backups/` when the destination
  is connected (keep 14 daily + 12 monthly). If the destination wasn't
  connected, the backup is caught up when it reconnects.
- **ntfy notifications** (optional): scan finished, drive disconnected, I/O
  errors or job paused, plan ready, copy finished, verify mismatch, backup
  failed. Messages contain drive labels only, no file paths. Use a random topic
  name, or self-host ntfy.

### 8.5 Destination

- **Any mounted filesystem works:** a USB disk (the expected case), an internal
  disk or a network share. The app detects the filesystem and adjusts the
  pre-flight rules to it (§4.7).
- **Format: NTFS**, because you'll plug the disk into both Macs and Windows
  PCs.
  - **Windows** reads and writes it. **Macs** read it without extra software
    but can't write to it. For an archive that's a plus: plugging it into a
    Mac can't add `.DS_Store` files or change anything.
  - **Journaled**, so unplugging at the wrong moment doesn't damage the
    filesystem.
  - **Written by ntfs-3g**, the mature NTFS driver, mounted with
    `windows_names`, which refuses any name Windows couldn't open. It's a
    little slower than the newer in-kernel driver, but the source drives are
    the bottleneck anyway, and every copy is re-hashed after writing.
  - **Rejected options:**
    - **exFAT:** both systems can write it, but it has no journal;
    - **ext4:** neither Mac nor Windows reads it without extra software;
    - **HFS+ and APFS:** Windows can't read them.
  - **Formatting:** done once, with `mkfs.ntfs` on this box (the setup guide
    has the exact command) or in Windows. The app never formats anything.
  - **Unclean unplugs:** if the disk was last removed from Windows without
    ejecting, the app notices the unclean flag and asks you to check the disk
    (chkdsk in Windows) before it writes anything.
  - **Rules that follow from NTFS on Windows and Mac:**
    - Windows-safe names (`: ? * " < > |`, trailing dots and spaces, and
      reserved names are replaced);
    - no two names that differ only in capitals;
    - paths kept under 250 characters, so Explorer can open everything.

    The plan's pre-flight check shows each change (§4.7).
- **Size.** One disk big enough for everything (for 2–4 TB of sources, a 6–8 TB
  disk, with room left for ddrescue images of the riskiest drives), or several
  smaller blank disks of any sizes: the archive is packed across them in order
  (§4.8, *Several archive disks*). Only blank disks: a disk that already holds
  files of yours is a source, never an archive disk.
- **A second copy.** Once the old drives are retired, the archive is the only
  copy. A *mirror* job copies each archive disk whole onto a disk of the second
  copy with the same verification, and the verify job checks every disk (§4.8,
  part 3). A second-copy disk the same size as an archive disk holds one; a disk
  twice the size holds two. Keep the two sets in different places if you can.
- **Registering it.** The first time you plug a new disk in, it's read-only like
  every other disk (§2.1). Choose *Use for the archive* (or *Use for the second
  copy*) in the UI and type its name to confirm. It gets the next number in its
  set. Only a blank disk is offered this, formatted as one of `mountopts.DEST_FS`
  with a partition table.
- **Erasing a new drive first** (`archivist/devices/erase.py`). A drive as it comes
  from the shop has its maker's software on it, or is FAT32. Its card offers *Erase
  and use for the archive* only when nothing of yours can be on it: the listing
  (three levels, `identity.root_listing`) was read whole; every top-level name is one
  a maker or formatting puts there (`MAKER` patterns: a known product name, or a
  maker's name with a software word, as in *Install Western Digital Software for
  Mac.dmg*; a folder called *Samsung Galaxy photos* or *SanDiskSecureAccess Vault*
  never counts, nor does a folder with *backup* in its name, where backup software
  keeps your files); no photo, song, video or office document is inside those; trash
  folders hold only empty folders and `desktop.ini`, `lost+found` is empty; under
  2 GiB is used (`statvfs` on the read-only mount); the disk's other partitions are
  only EFI or Microsoft reserved ones under 1 GiB; the device is `new` (not ambiguous)
  and no registered volume is on the same disk (partition-table ID, trusted serial, or
  filesystem ID). The request names the filesystem ID and listing hash the page showed.
  The worker (`DeviceManager._erase`) lists the drive again and checks it all; then the
  root helper (`erase_disk`) checks once more on its own listing, refuses the system
  disk, an allowlisted disk, a size or filesystem ID that differs, and any mount but
  its own read-only one under the source root. Only then: unmount; mark the disk
  (`/run/archivist/erasing/<disk>`, in the helper's root-only runtime directory, holding
  the disk's size) so the udev rule leaves it as it is; `wipefs` each partition and the
  disk, `parted mklabel gpt`, `parted mkpart` one partition, `mkfs.ntfs --quick` with
  the disk's name as label, each step after `udevadm settle` and `blockdev --setrw`;
  then (in `finally`) unmark it and set it read-only again. udev is never paused:
  `parted` waits for udev's queue to empty after each change, so with the queue stopped
  it hangs. That's what stopped the first real erase (a 4 TB WD Elements drive, killed
  at the old 3-minute limit with an empty GPT written); the format itself took 3
  seconds. Two `parted` calls, each after a fresh `setrw`, mean it also works with an
  older copy of the rule that doesn't know the mark. The new filesystem's ID is kept in
  `meta erased:<uuid>` with the name and role asked for; when the new partition is
  seen (blank NTFS, read-only like any new disk), it's registered as that archive or
  second-copy disk without asking again. Nothing about it bypasses dry run's purpose:
  no file is copied, and the drive held nothing of yours.
- **When erasing doesn't finish.** A drive can be unplugged mid-erase, and on a big,
  slow or failing USB drive a step can take longer than the helper's general 3-minute
  limit for a command. So each erase step has its own
  limit (`STEP_TIMEOUT`: an hour for `mkfs.ntfs`, ten minutes for `wipefs` and
  `parted`), the helper logs each step's time, the client waits up to two hours, and the
  worker runs the erase in a thread (`_start_erase`), leaving that disk alone meanwhile
  (state `erasing`) so the worker loop isn't held up. Before touching a disk the helper
  writes a record to `etc/unfinished-erases.json` (root's: size, serial, and the
  partition table's ID once written), removed when the format is done. If a step fails
  or is stopped, what `mkfs` left is wiped, the disk is unmarked and read-only again, and the record stays. The
  worker keeps its own note (`meta erase_attempt:<serial>:<size>`) with the name, role
  and error; a drive with no filesystem that matches it is shown as `erase_failed`
  ("Erase didn't finish", the error, **Finish erasing**), not as "Not readable".
  Finishing (`finish_erase`) needs no listing, as there's nothing to list: the helper
  allows it only for a disk on its own record (same size, and the partition table it
  wrote or the same serial number), unmounted, not the system disk or an archive disk,
  with no filesystem signature on any partition and nothing that looks encrypted. A
  damaged drive Archivist never touched looks the same but is on no record, so it's
  never offered or erased. A record is dropped as soon as the disk is mounted with a
  readable filesystem (formatted and used elsewhere since), so it can't apply later.
  Rows set aside as unreadable while the probe didn't yet know a filesystem are looked
  at again once it does (`_learned_more`).

---

## 9. Testing

### 9.1 Synthetic dataset generator (`archivist-testdata`)

The generator is deterministic (seeded) and scalable with `--scale`. It writes
a set of fake drives together with a **ground-truth manifest** (JSON) that
states the intended relationship of every file.

The fake drives exist in two forms:
- **as directories**, for fast unit and integration tests;
- **as real filesystem images** (NTFS, exFAT, FAT32, HFS+, ext4, and one ext4
  with a *dirty journal*). These are mounted through the real loop-device
  mount stack. They need root, so they run on your box or in a VM.

Contents:

- **Photos:**
  - procedurally generated images (texture, shapes, noise, so perceptual
    hashes behave realistically) with full EXIF;
  - HEIC; DNG built from synthetic sensor data; CC0 sample CR2/NEF/ARW files
    if they can be downloaded, otherwise those tests skip;
  - exact copies under other names and folders, re-saves at lower quality,
    downscales, EXIF-stripped copies, crops, filters, rotations (EXIF vs
    physical);
  - bursts 0.2 s apart, RAW+JPG pairs, sidecars, Live Photo pairs with
    ContentIdentifiers.
- **Damage:**
  - truncation at 5–95%, with and without a fake EOI marker added back;
  - zeroed sectors mid-file, flipped bits in compressed data, broken headers;
  - all-zero files, zero-byte files, trailing garbage.
- **False-positive traps:** night skies, gray walls, white-out, screenshots
  with flat areas, MPF multi-picture JPEGs, vendor trailers.
- **Music:**
  - synthetic "songs" (distinct melodies) in FLAC, ALAC, WAV, MP3 320/128,
    AAC and OGG;
  - live / remaster / radio-edit variants (tempo change, louder master,
    shortened);
  - complete, missing and wrong tags; compilations, multi-disc albums,
    featured artists, `AC/DC`-style illegal characters;
  - iTunes, WMP (`AlbumArt_{GUID}`, `desktop.ini`) and Winamp folder styles;
  - m3u with Windows absolute paths, pls, iTunes XML;
  - truncated or bit-flipped audio; a fake `.m4p` with a `drms` entry.
- **Videos:** ffmpeg test clips, a truncated MP4, and an MP4 missing its moov.
- **Structure:**
  - fake Photos libraries, Lightroom catalogs, iTunes folders, .app bundles,
    real git repos and VMware folders, duplicated and near-duplicated across
    drives;
  - duplicated folder trees with renames and 98% overlap; nested
    duplicates;
  - all the junk files;
  - NFD vs NFC names, emoji, Windows-illegal names, case-only differences,
    very long paths;
  - hard links, symlinks, symlink loops, placeholder stubs.

**The messy music drives** (`archivist testdata --music`, `archivist dev --music`,
`archivist/testdata/music.py`) are a second, smaller set made for Phase 5: three
drives (an old Windows PC, a laptop, a Mac backup) whose manifest states, for every
song, where it must end up in `Music/` (and where its tags came from), which copies
are left out and for which better copy, which suggestions must be asked rather than
decided, which playlist entry must point at which archived song, and what the play
history must say. It holds:
- the same album as MP3 and FLAC, a retagged copy, a FLAC made from an MP3 (next to
  a real FLAC, and alone next to its MP3), an AAC copy of a WAV;
- untagged WAVs whose tags come from the iTunes library or from iTunes folder names,
  songs with no tags at all, a lower-case artist, a two-disc album split across
  drives, two kinds of compilation, a remaster, a live version and names Windows
  forbids;
- a damaged song with no healthy copy (quarantine, listed in its playlist as a comment);
- playlists in M3U (cp1252 and UTF-8 with a BOM), PLS, WPL (with relative paths and
  one with XML entities, which isn't read), XSPF with `file://` addresses, Winamp's
  numbered playlist files, iTunes playlists (one smart) and a duplicate playlist;
- an iTunes XML library with ratings and play counts, including a song on no drive;
- cover pictures, a cue sheet, and iTunes, Windows Media Player and Winamp files
  that only meant something to the player.

`tests/test_music_drives.py` scans the drives end to end and checks every one of
these against the manifest, plus the invariants: every song lands once, nothing is
lost, every archive name is unique (ignoring case) and valid on Windows. A filing run
for 30,000 songs (2,900 albums) takes about 2 seconds on a development machine, and
the Music screen answers in hundredths of a second once it's built.

### 9.2 What the tests measure

- **Hard invariants**, where any failure fails the build:
  - the **no-loss invariant** (property-based tests with Hypothesis);
  - no burst shot or edit is ever dropped;
  - exact-duplicate detection is 100%;
  - **the source filesystem images are byte-identical (SHA-256) before and
    after a full run**, including the dirty-journal ext4 image;
  - no write to any source path is possible through the app's I/O layer.
- **Accuracy reports**, with thresholds tracked per phase:
  - precision and recall for corrupt detection, with a separate false-positive
    rate on the traps;
  - a confusion matrix for near-duplicate classification;
  - music same-version vs different-version accuracy;
  - folder duplicate detection;
  - atomic item detection.
- **Fault injection:**
  - disconnect mid-scan (remove the loop device): the job pauses with one log
    entry and resumes after reattach;
  - bad sectors via device-mapper `dm-dust`/`dm-flakey`: per-file errors, then
    the failing-drive pause;
  - `kill -9` of the worker at random points during copy: after restart, the
    destination is consistent and every file is verified.
- **UI:** Playwright tests for the review queue keyboard and touch gestures,
  undo, and the main flows at phone and desktop sizes.

---

## 10. Build phases

Each phase ends with tests passing, a short "try it on one real drive"
checklist, and me waiting for your feedback. **Phases 1–3 together are a
complete first version**: a full catalog, health report and duplicate map of
every drive, with nothing copied yet.

| Phase | Builds | Try on a real drive |
|---|---|---|
| **1. Foundation** | Setup script and guide, root helper, udev rule, `doctor`. Catalog and migrations. Drive detection, identity, encryption detection, SMART, link speed. Inventory and hashing (smart policy), junk rules, NFC, placeholders. Resumable jobs, disconnect handling, worker. Web: login, Home, Drives, Drive detail, Jobs, Browse/Search. ntfy. Nightly backup. Generator framework with files, folders, junk, Unicode, dups and atomic structures. | Install on the box, run `doctor`, connect one drive, label it, inventory it, pull the cable mid-scan, plug it back in, search the catalog. |
| **2. Integrity** | Image, RAW, video, audio and other checks. Grading and reasons. Read-once pipeline. Thumbnails and previews. Health screen. Generator adds media and damage. *(Drives scanned during the Phase 1 trial need their media re-read once.)* | Deep-scan a drive with known bad JPGs; check the grades and reasons. |
| **3. Duplicates** | Exact groups, units, atomic items, perceptual hashing and relations, bursts and edits, folder duplicates. Duplicates overview and Folder duplicates screens (read-only, "what we found"). | Scan two overlapping drives; look at "this folder is on both" and similar photos. |
| **4. Resolution and review** | Rule chains, confidence, explanations, review queue (desktop and phone), bulk actions, spot-checks, undo, rule settings with a diff preview. | Let it auto-resolve, check the summary, do a few minutes of review on your phone. |
| **5. Music** | Tags, fingerprints, version separation, quality preference, optional AcoustID/MusicBrainz, organization templates, art, playlists, Music screen. | Scan a messy music drive and walk through the before→after view. |
| **6. Plan, execute, verify** | Layout, pre-flight, plan tree, export, approval and stale-plan handling. Executor with verification, drive-swap planner, quarantine. Verify job. Mirror job to a second copy. Reports, manifest, archive README. The archive split across several blank disks, and a second copy made of disks of any size. (Tags are written into songs' copies only if you switch that on: Settings → Music; otherwise archived files stay byte-identical to their sources.) | Turn off dry-run on a small approved plan for one drive, then run verify. |

---

## 11. Decisions

1. Svelte frontend, prebuilt and committed (no Node on the server).
2. BLAKE3 everywhere. Every file is fully hashed by default; smart hashing is a
   setting.
3. Review is optional: only high-confidence decisions drop anything.
4. Photos are organized by folder name, and a folder is never split up.
5. Non-media files go under `Files/<drive label>/<original path>`, one tree per
   drive. The alternative is one merged tree for all drives.
6. Camera videos are reorganized together with photos. Other videos keep their
   folders.
7. On old system drives, user folders are archived and the OS and programs are
   skipped. Skipped folders are listed, and one click includes them.
8. Old player databases are skipped, but their playlists and play history are
   kept.
9. Loose photos are kept even if they also exist inside a Photos library or
   Lightroom catalog.
10. HTTP on the LAN by default, with self-signed HTTPS as an option.
11. Folder near-duplicates resolve to "best copy + union of extras".
12. Archived files are byte-for-byte identical to their sources: tags are never
    written (Phase 6).
13. The archive can span several blank disks, filled in order (music, photos, then
    everything else), with folders kept whole where they fit. The second copy is
    not tied to the archive disks' sizes: each archive disk's copy goes whole onto
    one second-copy disk with room.

---

## 12. Known limitations (stated up front)

- APFS support depends on apfs-fuse (§8.2). Disks encrypted by T2 or Apple
  silicon Macs can't be read off-machine.
- Classic Mac resource forks and macOS-compressed HFS+ files can't be read
  faithfully on Linux. They are flagged, never silently mangled.
- Perceptual matching is tuned for safety, not maximum savings. Some real
  duplicates will be kept as "keep both". That costs disk space, never data.
- A full video decode isn't feasible on an older CPU at scale. The default
  video check (demux the whole file, decode start, middle and end; short clips in
  full) catches truncation and container damage, but not every corrupted frame.
- A flipped bit or a zeroed stretch in formats without checksums (MP3, WAV, most
  documents) can go unnoticed if it doesn't break decoding. FLAC and PNG carry
  checksums and are checked against them.
