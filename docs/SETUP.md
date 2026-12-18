# Setting up Archivist

This guide covers installing Archivist on the dedicated Linux PC, what the setup script
changes and why, how to check the read-only protection yourself, and the jobs you do by
hand for now: unlocking encrypted drives, imaging failing drives, and formatting the
archive disks.

Phase 1 status: drives, health, scanning, catalog and search work. Nothing is ever
copied yet; dry run is locked on.

---

## 1. What you need

- A PC running **Ubuntu Server 26.04 LTS** (recommended) or **24.04 LTS**, wired to your
  home network. 8–16 GB of RAM, with the catalog on an internal SSD. Debian 12 or 13
  should work too but hasn't been tested. Archivist needs Python 3.11 or newer, so
  Ubuntu 22.04 (Python 3.10) won't work.
- On 26.04, the standard server install is all you need. It replaces `sudo` and the
  basic command-line tools with Rust versions (sudo-rs, uutils); the setup script and
  the read-only udev rule were tested with them.
- USB 3 ports if possible. A powered USB 3 dock for bare SATA/IDE drives helps a lot.
- `git` to fetch the code.

## 2. Install

```sh
git clone https://github.com/kruczek-lab/data-consolidation.git
cd data-consolidation
sudo ./deploy/setup.sh
```

The script is safe to run again, for example after `git pull` to update. At the end
it asks for a web password, runs the safety check, and prints the address to open:
`http://<this-pc>:8470` from a laptop or phone on the same network.

Updating while a scan or copying runs is fine: jobs pause for the update and carry on
after it, and the drives stay mounted. (Updates before December 2026 unmounted NTFS
drives; the worker now notices that and mounts them again.)

**From a USB stick or Zip disk instead of GitHub.** Copy the folder to the PC first and
run it from there (the PC still needs internet for Ubuntu's packages and Python's):

```sh
lsblk -o NAME,SIZE,FSTYPE,LABEL          # find the stick's partition, e.g. sdb1 (Zip disks often use sdb4)
sudo mount -o ro /dev/sdb1 /mnt
cp -r /mnt/data-consolidation ~/          # or, for a .zip file: sudo apt install unzip && unzip /mnt/*.zip -d ~/
sudo umount /mnt                          # then unplug it
cd ~/data-consolidation*                  # check it has deploy/setup.sh and archivist/integrity/
sudo bash deploy/setup.sh
```

`sudo bash deploy/setup.sh` works even if copying lost the files' "executable" mark. If
the copy passed through Windows and got Windows line endings, the script says so and
gives the one-line fix. Once Archivist is installed, every USB stick you plug in is made
read-only and shows up as a new drive; unplug it if it's not one to scan.

## 3. What the setup script does, and how to undo it

| Step | What | Why | Undo |
|---|---|---|---|
| 1 | Installs packages: python3, smartmontools, ntfs-3g, dosfstools, exfatprogs, cryptsetup, gddrescue, parted, ffmpeg, flac, libjpeg-turbo-progs, and hfsprogs/libfvde-utils/apfs-fuse where packaged | Reading every filesystem read-only, health data, imaging, checking files for damage | `apt remove` them |
| 2 | Creates the `archivist` system user, `/var/lib/archivist` (catalog), `/srv/archivist/src`, `/srv/archivist/dest` and `/srv/archivist/mirror` | The services run unprivileged | `userdel archivist` |
| 3 | Installs the app into `/opt/archivist` and links `/usr/local/bin/archivist`; writes `/etc/archivist/config.toml` (kept if it exists) | | `rm -rf /opt/archivist /usr/local/bin/archivist` |
| 4 | Records the **system disk** in `/etc/archivist/writable-disks` (by its partition-table ID and size) | So the next step can never make it read-only | Edit the file |
| 5 | Installs the **kernel read-only rule** (`/etc/udev/rules.d/61-archivist-readonly.rules`) and a rule that keeps USB devices powered (`62-…`) | Every disk not on the list becomes read-only the moment it's plugged in | Delete both files, `sudo udevadm control --reload` |
| 6 | Masks `udisks2` (automounting) and desktop file indexers, adds `AUTO -all` to `/etc/mdadm/mdadm.conf` (keeping any arrays you already use), makes `updatedb` skip `/srv/archivist` | Nothing else should mount, assemble or crawl the old drives. Assembling an old NAS disk into a RAID array can start a resync, and a resync **writes** | `systemctl unmask udisks2`; remove the `AUTO -all` lines and run `sudo update-initramfs -u` |
| 7 | Installs and starts three services | See below | `systemctl disable --now archivist-web archivist-worker archivist-helper` |
| 8 | If `ufw` is active, opens port 8470 to your LAN subnet only | | `sudo ufw delete allow 8470/tcp` |
| 9 | Asks for the web password; runs `archivist doctor` | | |

**The three services**

- `archivist-helper` (root) does the privileged jobs: it mounts source volumes
  read-only, unmounts them, reads SMART data and the first sectors of a device (to spot
  encryption). It accepts a fixed list of checked commands over a Unix socket that only
  the `archivist` user can use.
- `archivist-worker` (user `archivist`) runs scans and other jobs, watches for drives
  coming and going, and backs up the catalog every night. It can read any file on a
  source drive (`CAP_DAC_READ_SEARCH`), and can't write to one.
- `archivist-web` (user `archivist`, heavily sandboxed) serves the web UI. It never
  touches hardware.

All three start at boot. A scan that was running when the PC lost power picks up where
it left off.

## 4. Checking the read-only protection yourself

```sh
archivist doctor                       # every layer, OK / Check / Problem, with fixes
cat /sys/block/sdb/ro                  # 1 = read-only in the kernel (use your drive's name)
findmnt -o TARGET,FSTYPE,OPTIONS /srv/archivist/src/*   # every mount shows "ro"
```

The protection comes in layers, and any one of them would stop a write:

1. **The kernel flag.** The udev rule runs `blockdev --setro` on every new disk and
   partition before anything can mount it. The kernel then refuses writes from programs,
   and filesystem drivers refuse to replay journals.
2. **Read-only mounts, no journal replay.** For example, ext4 is mounted with
   `ro,noload`. A plain `ro` mount of an ext4 drive that was unplugged mid-write still
   writes to it. The test suite demonstrates this on a real image.
3. **The helper checks its own work.** It refuses to mount anything as a source if the
   device isn't read-only. Any mount that doesn't come up read-only is undone at once.
4. **Single code path.** The app reads source files through one read-only code path. A
   test fails if any other code writes files.

The only disks that can be written are the system disk and the archive disks you
registered by typing their names.

## 5. Filesystems and encrypted drives

| On the drive | Works? | Notes |
|---|---|---|
| NTFS | Yes | Through ntfs-3g, read-only. Fine with drives from Windows PCs that were hibernated or shut down with "Fast Startup". |
| FAT32 / FAT16 / FAT12 | Yes | Old short file names use a Windows codepage: set it per drive if accented names look wrong (437 US, 850 Western Europe, 852 Central Europe). File times are local time; set your old time zone in Settings. |
| exFAT | Yes | |
| HFS+ (Mac OS Extended) | Yes | App files that macOS compressed can't be read on Linux. They're flagged and listed, never silently skipped. |
| APFS (newer Macs) | Limited | See below. |
| ext2/3/4, XFS, Btrfs | Yes | Mounted without journal replay. |

**BitLocker** (Windows). Archivist shows the drive as locked. Unlock it read-only, with
your password or recovery key:

```sh
sudo cryptsetup open --type bitlk --readonly /dev/sdc2 old-laptop-d
```

Within a few seconds the unlocked volume appears in the UI as a new drive. When you're
done, run `sudo cryptsetup close old-laptop-d`.

**LUKS** (Linux). Same idea: `sudo cryptsetup open --readonly /dev/sdc1 name`.

**FileVault on older Macs** (Core Storage, about 2011–2016). Run
`sudo fvdemount -p <password> /dev/sdc2 /mnt/fvde` (or `-r <recovery key>`). The decrypted volume then shows up
as `/mnt/fvde/fvde1`; attach it with `sudo losetup -r -f /mnt/fvde/fvde1` and it
appears in the UI.

**APFS** is read with apfs-fuse, which is read-only by design. Its limits:

- slower than the other filesystems;
- encrypted volumes need the password, and the internal disks of Macs with a T2 or
  Apple-silicon chip can't be decrypted on another computer at all;
- Fusion drives aren't supported.

If apfs-fuse isn't packaged for your system (it isn't for Ubuntu 26.04), build it from
github.com/sgan81/apfs-fuse. For an important APFS drive, the safest route is a ddrescue
image first (section 6), then attaching the image.

## 6. Failing drives: make an image first

When a drive's health shows *Caution* or *At risk*, or a scan pauses for read errors,
make an image with ddrescue. It reads the drive once, start to finish, and leaves the
damaged spots until last. From then on, everything uses the image and the drive can
rest.

The image needs as much free space as the whole drive. An archive disk with room is a
good place for it (archive disk 1 is mounted at `/srv/archivist/dest/1`). Use the
drive's device name in place of `sdX`, which the drive's page in the UI shows:

```sh
sudo mkdir -p /srv/archivist/dest/1/_Archivist/images
cd /srv/archivist/dest/1/_Archivist/images
sudo ddrescue -d -n  /dev/sdX maxtor160.img maxtor160.map   # pass 1: everything easy, fast
sudo ddrescue -d -r3 /dev/sdX maxtor160.img maxtor160.map   # pass 2: retry the bad spots 3 times
```

Either pass can be interrupted and run again: the `.map` file remembers progress. Then
**unplug the original drive** and attach the image read-only:

```sh
sudo losetup -r -f -P --show maxtor160.img
```

Archivist recognises it as the same drive (same filesystem ID) and continues its catalog
from the image. The connection shows as "Disk image". In-app imaging with a progress bar
is planned for a later phase.

## 7. Connection speed

Each drive's card shows how it's connected. If a USB 3 drive is on a USB 2 port, you get
a warning: try a blue port (or one marked SS), and use the drive's own cable.

For one full read of a 2 TB hard drive, expect about 16 hours over USB 2 and about
4–5 hours over USB 3.

If a drive keeps disconnecting on USB 3, check the kernel log with `dmesg`. Repeated
"uas" resets mean the USB bridge chip doesn't handle the faster UAS mode well:

1. Find its ID with `lsusb` (for example `152d:0578`).
2. Add `usb-storage.quirks=152d:0578:u` to `GRUB_CMDLINE_LINUX_DEFAULT` in
   `/etc/default/grub`.
3. Run `sudo update-grub` and reboot.

Disconnects under load can also come from too little power: a powered hub or dock fixes
that.

## 8. The archive disks (needed from Phase 6, and for off-PC catalog backups)

The archive goes onto blank disks: one big enough for everything, or several smaller
ones (any sizes; the Plan page says how many it needs once it's made). Format each as
**NTFS** with a **GPT** partition table. Macs can then read it, Windows can
read and write it, and the archive can't be changed by accident from a Mac.

- **Easiest: let Archivist do it.** A new drive straight from the shop usually has
  only its maker's software on it (Western Digital's software installers, Seagate's
  Start_Here, LaCie Setup Assistant and the like), or it's formatted in a way an archive disk can't be (FAT32).
  Plug it in: its card on the Drives page says *Only its maker's software is on it*
  and offers **Erase and use for the archive…** (or **…for the second copy**). The
  form lists exactly what's on the drive; type its new name twice and it's erased,
  formatted as NTFS on GPT, and registered, all in one go. Archivist offers this only
  when it could read the whole drive and found nothing but a maker's software (or
  nothing at all), with under 2 GB used, empty trash folders, and no other partition
  holding anything. The worker and the root helper each check all that again on what
  the drive holds at that moment, and erase nothing if anything changed. A drive with
  anything else on it is never offered: its card says why.

  Formatting a big or slow drive can take several minutes: leave it plugged in while
  the card says *Erasing…*. If erasing doesn't finish (the drive was unplugged, or a
  step took too long), the card says *Erase didn't finish* with the reason, and
  **Finish erasing** does it again. That's offered only for a drive Archivist itself
  started erasing, never for any other unreadable drive. If it fails twice, try another
  USB port or cable, and look for USB resets in `sudo journalctl -k | grep -i usb`.

- **On a Windows PC** (for a drive Archivist won't erase). Open Disk Management, initialize the disk as
  GPT, create a new simple volume, and choose NTFS.
- **On the Archivist PC.** This **erases the disk**. Check the name, size and model three
  times. Archivist makes a disk it doesn't know read-only when it's plugged in, and again
  each time it changes. So each step below first waits for that to happen
  (`udevadm settle`), then makes the disk writable:

  ```sh
  lsblk -o NAME,SIZE,MODEL,SERIAL            # find the NEW, EMPTY disk, e.g. sdk
  d=/dev/sdk
  sudo blockdev --setrw $d && sudo parted $d --script mklabel gpt
  sudo udevadm settle
  sudo blockdev --setrw $d && sudo parted $d --script mkpart Archive ntfs 1MiB 100%
  sudo udevadm settle
  sudo blockdev --setrw $d ${d}1 && sudo mkfs.ntfs --quick --label Archive ${d}1
  ```

  Don't pause udev (`udevadm control --stop-exec-queue`) to get round this: `parted`
  waits for udev after every change, and with udev paused it hangs.

Then unplug it and plug it back in. In the UI it appears as a new drive: choose **Use for
the archive instead…** and type its name to confirm (a blank exFAT disk is accepted
too, but NTFS is better: it keeps a journal, so an unplug mid-copy can't damage its
file table). That adds it to the writable list
and mounts it at `/srv/archivist/dest/1`; the next archive disk you register becomes
disk 2 at `/srv/archivist/dest/2`, and so on. You can register the others now or when
copying asks for them. Archivist only takes a blank disk: one with nothing on it but what
formatting leaves (such as `System Volume Information` or `lost+found`). A new disk that
came with the maker's software on it needs formatting first, and the button isn't offered
for a drive with files on it. Write each disk's number on it: copying fills them in order, and each disk's
README says which it is.

**A second copy (recommended).** Once the old drives are retired, the archive disks are
the only copy. The second copy is a set of blank disks of its own, formatted the same
way: plug one in, and on the Drives page choose **Use for the second copy instead…**
(offered once an archive disk is registered). Each archive disk's copy goes whole onto
one second-copy disk: a disk the same size as an archive disk holds one, a disk twice
the size holds two. They're mounted at `/srv/archivist/mirror/1`, `/2`, and so on. Keep
the two sets in different places if you can; until the second copy is made, keep your
old drives.

An earlier version mounted a single archive disk at `/srv/archivist/dest` itself (and
the second copy at `/srv/archivist/mirror`). The setup script unmounts those when you
update; the disks are mounted again at their numbers the next time they're seen.

## 9. Phone notifications (optional)

1. Install the **ntfy** app on your phone.
2. Subscribe to a long, random topic name (for example `archivist-7f3k9q2m`): anyone
   who knows the name can read the messages.
3. In Archivist, open Settings → Phone notifications, paste
   `https://ntfy.sh/<your-topic>`, and press **Send a test**.

Messages name the drive only, never files. If you'd rather not use the public ntfy.sh
server, you can run your own ntfy server instead.

## 10. HTTPS (optional)

On a home network, plain HTTP plus the local-network-only rule is reasonable. For
HTTPS with a self-signed certificate:

```sh
sudo mkdir -p /etc/archivist/tls
sudo openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj "/CN=archivist" \
  -keyout /etc/archivist/tls/key.pem -out /etc/archivist/tls/cert.pem
sudo chgrp archivist /etc/archivist/tls/key.pem && sudo chmod 640 /etc/archivist/tls/key.pem
```

Then uncomment `tls_cert` and `tls_key` in `/etc/archivist/config.toml` and run
`sudo systemctl restart archivist-web`. Browsers warn once per device about the
self-signed certificate.

## 11. Catalog backups and restoring one

Every night (02:00 by default, changeable in Settings) the catalog is checked and backed
up:

- to `/var/lib/archivist/backups/`, keeping 14;
- to `_Archivist/catalog-backups/` on the destination when it's connected, keeping 14
  daily plus 12 monthly.

If the PC was off at backup time, the backup runs as soon as it's back on. To back up
right away, run `sudo archivist backup-now`.

To restore a backup:

```sh
sudo systemctl stop archivist-web archivist-worker
cd /var/lib/archivist
sudo -u archivist mv catalog.db catalog.db.old && sudo rm -f catalog.db-wal catalog.db-shm
sudo -u archivist sh -c 'gunzip -c backups/catalog-YYYYMMDD-HHMMSS.db.gz > catalog.db'
sudo systemctl start archivist-worker archivist-web
```

## 12. Checking files for damage (Phase 2)

During a deep scan every file is read once. The same read fingerprints the file and
checks it: photos (JPEG, HEIC, PNG, TIFF, camera RAW), videos and music are fully
decoded, and documents get quick structure checks. Each distinct file is checked once,
however many copies exist. Results are on the **Health** page, on each drive's page,
and next to files in Search and Browse.

| Grade | Means |
|---|---|
| **Damaged** | It can't be opened, or part of it is missing. The reason says what, e.g. *"The file ends early: the bottom 43% of the picture is missing (shown as gray)."* |
| **Worth a look** | It opens, but something suggests damage: a perfectly flat gray band at the bottom of a photo, a PDF without its end marker, a decoder warning with no visible damage. |
| **Couldn't check** | Empty files, copy-protected iTunes purchases, RAW formats LibRaw doesn't know. Kept exactly as they are. |
| **Healthy** | Decoded completely (or, for documents, the structure is complete). |

Nothing is ever deleted because of its grade. In later phases a damaged file is
replaced by a healthy copy from another drive when one exists, and goes to a
quarantine folder in the archive when none does.

**Try it on a real drive.** Take a drive or card you know has a few broken photos (the
ones that show a gray bottom half, or won't open). Scan it, then open **Health**:

1. The broken photos are under *Damaged*, each with a reason and a preview that shows
   the damage as it decodes.
2. Open one and use ← → (or swipe on a phone) to step through them.
3. Look at *Worth a look* too. If something there is actually fine (a scan with a
   gray margin, say), tell me: it helps tune the thresholds.

**Drives scanned during the Phase 1 trial** were fingerprinted before checks existed.
Their files are checked during the drive's next scan (*Scan again* on its page): each
photo, video and song is read once more, and its fingerprint is verified on the way.
Files that haven't changed are not hashed again.

**Settings → Checking files for damage**: switch checks off, decode every frame of
long videos (slow on an older CPU; videos up to a minute always are), keep 30-second
music clips for reviewing, and cap the space previews use on the SSD (60 GB by
default; large previews of healthy files are removed first when it fills up).

**Speed.** A 12-megapixel photo takes about a tenth of a second per CPU core to check
(measured on a 2.1 GHz core), and checks run on all cores but one, so they keep up with
a USB 2 drive. On USB 3 a scan can become limited by decoding; the job card then says
*Limited by: checking*. Memory use is capped: hashing waits rather than piling files
up in RAM.

## 13. Finding duplicates (Phase 3)

After scans finish, Archivist looks for duplicates by itself. It works from the
catalog and the previews made while checking, so the drives don't need to stay
connected. The **Duplicates** page shows what was found; what's kept is decided right
after (section 14).

| Tab | Shows |
|---|---|
| **Folders** | Folders that are in more than one place. A folder is *Identical*, *Same files, renamed or rearranged*, *Nearly identical*, or *One copy has it all* (an older or partial copy). **Compare the copies** lists what each copy has that the others lack; a whole folder that only one copy has shows as one row. |
| **Similar photos** | *Same photo*: one picture in several files (smaller, saved again at lower quality, or damaged), with the best one marked. *Bursts* and *Edits* are always kept. *Videos*: the same video re-encoded or shrunk for sharing. Tap a group to compare: side by side, or one at a time (tap the picture, or press Space, to flip between versions). |
| **Exact copies** | The same bytes in more than one place, largest waste first. |
| **Libraries** | Photo libraries, Lightroom catalogs, apps, code repositories and virtual machines. They're archived whole, as they are. |

**Browse** marks a folder that's also elsewhere (*also elsewhere*), and a file's sheet
shows its other versions (*the same picture at another size; this one is better*), the
RAW+JPEG or Live Photo pair it belongs to, and the library it's in.

**Try it on real drives.** Scan two drives you know overlap, say a laptop drive and a
backup of it:

1. Open **Duplicates → Folders**. Check that "this folder is on both" matches what you
   know, and open **Compare the copies** for one that is *Nearly identical* or *One
   copy has it all*: the files listed are the ones that would otherwise be lost.
2. Open **Similar photos**. Step through the *Same photo* groups with ← → and flip
   between versions. A group where the photos are actually *different* pictures is
   the most useful thing to tell me about; so is a resized copy that wasn't found.
3. Look at **Bursts** and **Edits**: these are kept whatever happens.

**Settings → Finding duplicates**: switch the automatic search off, ignore duplicate
folders with fewer files, or **Look now**. The search also has a **Look again** button
on the Duplicates page. On a catalog of 300,000 files the folder part takes seconds;
photos add about a millisecond each.

**Drives scanned before Phase 2** have no previews yet, so their photos can't be
compared until the drive is scanned again (*Scan again* on its page). Their folders and
exact copies are found anyway.

## 14. Deciding what to keep (Phase 4)

Right after looking for duplicates, Archivist decides what to keep. Nothing is copied:
it's the plan the archive will be built from (Phase 6), and every decision can be
changed until then.

- **Identical files** are archived once. The rules only pick *which* copy's folder,
  name and date it's archived under: a healthy drive over a worn one, the copy whose
  folder is kept anyway, a meaningful folder over a backup, *Copy of*, Downloads or
  recovered folder, then the oldest date. These never need you.
- **Folders in several places**: one copy is kept and the files only the others have
  are added to it, so nothing is lost.
- **Versions of the same photo**: a version is only left out when it's *certainly* a
  worse copy of the best one (smaller, re-saved or damaged, with a matching name,
  folder or camera time). Bursts and edits are always kept.
- **Anything the rules aren't sure of keeps every copy.** If leaving one out would save
  at least 5 MB, or the rules disagree, it becomes a suggestion on **Review**.
- **Damaged files** with no healthy copy go to a quarantine folder in the archive;
  *Worth a look* files are kept and listed in the report.

**Review** (a tab of its own) shows the summary (*"4,812 decided automatically · 37
suggestions for you…"*) and the suggestions, biggest savings first. Suggestions are
optional: whatever you don't look at is kept.

| On a computer | On a phone | Does |
|---|---|---|
| **1** | swipe right | Accept the suggestion |
| **2** | swipe left | Keep everything |
| **S** | Skip | Leave it for later |
| **← →** | ‹ › | Move between suggestions |
| **Z** | Undo in the message | Undo the last choice |
| **C** | Compare | Compare the versions side by side or one at a time |
| **A** | Same for similar… | Do the same for every suggestion like it (with a preview; undone in one go) |

Tap **Keep** / **Leave out** under a version to choose yourself, then **Save my
choice**. Every choice is listed under **Your choices** with an undo, and survives new
scans, new duplicate searches and rule changes.

**With thousands of suggestions**, narrow them down and decide them together. Above the
suggestion, **Filter** has a row of choices for each of these, with how many
suggestions each would show (on a phone, tap **Filter** to open it):

- **Type**: songs, photos, videos, folders, libraries.
- **Suggested**: what would be left out, for example *Songs in lower quality*, *Songs
  with identical sound*, *Smaller copies*, *Re-saved copies*.
- **Why it asks**: why the rules didn't decide by themselves, for example *Not a close
  enough match*, *Nothing else says it's a copy*, *Same sound, different tags*,
  *Lossless files*, *You asked to be asked*, *The rules disagree*.
- **Drive**: where the copy that would be left out is.

Tap a choice to filter by it, tap it again (or **Show all**) to clear it. The filters
stay in the page address, so a reload keeps them.

**Accept all N shown…** first shows what it would do: how many suggestions it takes and
the space it saves, what kinds of copies it leaves out, how many the rules were less
sure about, what it leaves out of the batch, and a few examples you can open in a new
tab. Suggestions where the rules disagree, or that changed since you decided, are never
included: those need a look one at a time. **Accept** records it as one decision: undo
it with **Undo** in the message that follows, **Z**, or **Undo all** next to any of its
choices under **Your choices**. If the suggestions changed in the meantime (a new
duplicate search, say), it refuses and shows you the new list instead.

A good way through a long list: pick **Type** and **Suggested**, open a few of the
examples, accept all shown, then do the same for the next kind. Leave the ones the
rules were less sure about for one at a time, or for later: whatever you don't decide
is kept.

Elsewhere:

- A file's sheet (Search, Browse, Health) says what happens to it: *archived from
  here*, *not copied again: the identical copy at … is archived instead, because…*, or
  *left out: a smaller copy of …*, with **Archive this copy instead**.
- **Duplicates → Compare the copies** for a folder shows what's decided, with **Keep
  this copy** and **Keep all copies separately**.
- **Review → Spot-check** shows a random automatic decision, a different rule each
  time: answer *Looks right*, *Not right* (then fix it there) or *Not sure*. The table
  counts how often each rule was right. Switch a rule's checks off once you trust it.
- **Settings → Deciding what to keep**: the order of the rules and which are on,
  which kinds of copies may be left out without asking, and the 5 MB threshold.
  **Preview changes** says what a change would do (*"This change would alter 213
  decisions and save 4.1 GB more"*) before you save it.

**Try it on real drives.** Once two overlapping drives are scanned:

1. Open **Review** and read the summary. Open a few decisions from it (the file sheets,
   or **Duplicates**), and check that the *reason* makes sense.
2. Do a few minutes of suggestions on your phone: swipe, undo once, try **Same for
   similar…**, and filter down to one kind and try **Accept all shown…** (then undo it).
3. **Spot-check** five or ten automatic decisions. A *Not right* is the most useful
   thing to tell me about, with what it should have been.

## 15. Music (Phase 5)

Phase 5 matches the same song across drives, keeps the best version and files music by
artist and album. Its first part is already in: while a drive is scanned, each song is
measured in the same read as its damage check, and playlists and old player libraries
are copied into the catalog.

- **A fingerprint** of the sound (Chromaprint, as used by AcoustID), so the same
  recording is recognised in MP3, AAC, FLAC or WAV, whatever it's called or tagged.
- **Audio checksums**: one of the encoded sound, the same for copies whose tags differ,
  and, for lossless files, one of the decoded samples, the same in FLAC, ALAC or WAV.
- **Level and frequency profile**, from a sample of the sound: they tell a remaster from
  the original, and a FLAC that was made from an MP3 (its sound stops abruptly near
  16 kHz, where the MP3 encoder cut it).
- **Copies of playlists** (M3U, PLS, WPL, XSPF and others), cue sheets, iTunes library
  files (`iTunes Library.itl`, `iTunes Music Library.xml`) and Winamp's playlist list,
  so playlists can be rebuilt and old ratings read without the drive.

This adds roughly half again to the time a song takes to check; photos and documents
are unaffected.

**Drives scanned before this update** show *Music to read again* on Home and on their
page. When one is plugged in, press **Scan again**: only its music, playlists and
library files are read (each once, with its fingerprint verified). Nothing else is
re-read, and there's no hurry: do it whenever the drive is next connected.

`archivist doctor` (and the top of Settings) reports if ffmpeg can't make fingerprints.
Ubuntu's ffmpeg can.

### The same song in several files

The second part is in too: after each scan, *Looking for duplicates* has a step
**Matching songs**. It needs no drive, only what the scan measured.

- **Identical sound** (only the tags differ, or the same lossless sound as FLAC, Apple
  Lossless and WAV): one file is kept, the one with the fullest tags.
- **The same recording in lower quality** (an MP3 next to its FLAC, a 128 kbit/s copy
  of a 320): the better one is kept. A lower-quality copy is only left out without
  asking when the sound, length and loudness match *and* its title, file name or album
  and track agree. Otherwise it's a suggestion on Review.
- **A "FLAC" made from an MP3** counts as the MP3 it came from. Next to that MP3, it's
  never left out without asking: both are kept and you're offered the choice, with the
  space it would save. Next to a real lossless copy of the same song, it's simply the
  worse of two lossless files, so it's left out like any other lower-quality copy.
- **Damaged copies**: a damaged song is left out when a healthy copy sounds at least as
  good. If the damaged one sounds better (a damaged FLAC, a healthy MP3), both are kept,
  the damaged one goes to quarantine, and you're asked.
- **Always kept, never grouped**: remasters (louder or quieter than the original), live
  versions, edits, remixes and anything else whose title says it's another version, or
  whose length differs by more than a couple of seconds.
- Songs inside something kept whole (an app, a project, a library) are never left out.

You'll find them on **Duplicates → Songs** and, when there's something to decide, on
**Review**, with the 30-second clips to listen to. The order of preference (undamaged,
best sound, fullest tags) and which kinds are left out without asking are in
**Settings → Deciding what to keep**.

### Your Music folder

The third part is the **Music** screen (in the menu on a computer; from Home on a
phone). It shows the archive's Music folder as it will be. Nothing is copied yet, and it
follows your decisions: leave out an MP3 on Review and its FLAC takes its place here.
After the update that adds it, a **Finding duplicates** job runs once by itself to read
the playlists on drives you've already scanned; the Music screen fills in when it ends.

- **Library**: every song kept once, as `Music/Artist/Album (Year)/01 - Title.flac`.
  Tap through artists and albums. Each song shows where it comes from (drive and
  original path), and the album shows its cover when a `cover.jpg` or `folder.jpg` was
  next to it.
  - Compilations go to `Music/Compilations/`, with the artist in each file name.
  - Songs with an artist and title but no album go to `Artist/Unknown Album/`.
  - The same album found on two drives is one folder, even if the tags differ in upper
    and lower case or punctuation.
  - Names are safe for Windows: `AC/DC` becomes `AC_DC`, as iTunes did.
- **Unsorted**: songs whose tags don't say enough (no artist, or neither title nor
  album). They're never guessed. They keep their own names under
  `Music/_Unsorted/<drive>/<original folder>/`. WAV files from an old iTunes folder get
  their tags from the iTunes library, and files in iTunes' own `iTunes Music/Artist/
  Album/` folders from those folder names.
- **Tags from another version**: when the kept song is the better-sounding one but has
  fewer tags (a FLAC rip called `Track03.flac` kept over a well-tagged MP3 of it), the
  tags it lacks are taken from the version left out, so it's filed and named as the MP3
  would have been. Only empty tags are filled, all from one version, and only from a
  version that's certainly the same recording (identical
  sound, a lower-quality copy or a damaged copy; never a remaster, live take or remix).
  A version whose tags disagree with the song's gives nothing. A song with no tags
  anywhere and a name that says nothing takes the other version's file name if that
  one says what it is. Two files that share no name (`Track03.flac`, `03 Signal
  Box.mp3`) are only *probably* the same until you keep one of them in **Review**; then
  the same applies. Each song on the Music screen says what it took and from where
  (*title, artist, album from another version: MP3, 192 kbit/s on “Old PC” · …*), and in
  **Review** each kept song has **Name and tags from**: automatic (what it lacks, from
  the best match), its own tags only, or a version you pick, whose tags then come first,
  over the song's own. This decides the archive's folders and names; the song's file is
  copied as it is, unless you switch on the next setting. Where songs go is worked out
  again in the background after your choices (a few seconds with a large library), so
  Review never waits for it: until then a song's card says *updating after your latest
  choices* and shows where it was going, then corrects itself.
- **Writing the tags into the copies** (off unless you switch it on: **Settings → Music
  → Write missing tags into the archived songs**): a song filed by tags it lacked (from
  a version left out for it, an old iTunes library or iTunes' folder names) gets them
  written into its copy on the archive, so every player shows them, not just the folder
  names. The original on the source drive is never touched. Only the tag block changes:
  each tagged copy is read back as every copy is, and its sound is checked to be
  bit-for-bit the original's (the scan measured it); if it isn't, the copy is thrown away
  and the original copied unchanged instead. MP3, FLAC, M4A (AAC and ALAC), Ogg and Opus
  only; WAV and AIFF files, damaged songs and songs already on the archive are copied as
  they are. Such a copy is no longer byte-for-byte the original: the plan says how many
  songs get tags, and the archive's `README.txt` and manifest list them (with the tags
  written and the original's checksum). A repair makes the copy again from the original
  with the same tags, which gives the same bytes; if it ever can't, it puts the original
  back unchanged and says so.
- **Playlists**: `.m3u`, `.pls`, `.wpl`, `.xspf` files and iTunes playlists, rebuilt to
  point at the kept songs (an MP3 left out for its FLAC plays the FLAC). Old Windows
  paths like `C:\Users\Ann\Music\...` are found on whichever drive has the song. Each
  playlist shows what was found and what wasn't; anything not found stays in the
  rebuilt file as a comment. **Play history** lists ratings and play counts from old
  iTunes libraries, which are saved as `Music/_Playlists/library-history.csv`.
- **Not archived**: old iTunes, Windows Media Player and Winamp databases and artwork
  caches. They're read, then left behind, unless you tick **Keep old player files** in
  **Settings → Music**. A player's copy of an album's art never gets a real picture left
  out as "a copy of it": an album's `Folder.jpg` is kept, and goes with the album.

The folder names can be changed in **Settings → Music**: two templates (albums and
compilations) with examples that update as you type.

## 16. The copy plan and copying (Phase 6)

Phase 6 copies everything that's kept onto the archive disks and checks every copy.
The **Plan** screen shows where every file will go, what's left out and why, and lets
you approve it; then **Start copying** copies it (see *Copying* below).

Once every drive is scanned and the duplicates are decided, Home says *Make the copy
plan*. On **Plan**, press **Make the plan**. It reads the whole catalog, so a large one
takes a minute or two (see Jobs). After that the plan is made again by itself whenever
something it depends on changes: a scan, a decision in Review, the Music folder's
templates, the photo layout, a drive's name. A plan made before the change can't be
approved.

What goes where:

| In the archive | What |
|---|---|
| `Photos/2009/Christmas 2009/` | photos and camera videos, by folder name and year (or by month, or as they were on each drive: buttons on the Plan screen and in Settings). A photo's raw file, edit, live-photo clip and `.xmp` stay next to it |
| `Music/Artist/Album (Year)/` | songs, as the Music screen shows them, with cover pictures and cue sheets |
| `Files/<drive>/<original path>` | everything else, in its original folders: documents, other pictures, libraries and apps kept whole |
| `_Quarantine/<drive>/<original path>` | damaged files with no copy known to be good |

Each file is archived once. Identical copies come from the place the rules chose
(Review shows why); files in a folder that's a copy of another go into the kept folder.

- **Names Windows can't take** are changed: `: ? * " < > |` become `_`, a trailing dot
  or space goes, `CON.txt` becomes `CON_.txt`. Two files that would get the same name
  (ignoring capitals) get ` (2)`. Very long paths are copied as they are, with a
  warning. The CSV lists every original name.
- **Archive disks.** The plan packs the archive onto disks, filled in order: music
  first, then photos, then everything else, each in folder order. A folder that fits on
  a disk goes there whole; a big one is split between folders, never inside one, and the
  folders simply continue on the next disk, so nothing clashes when you copy them all
  into one place later. Each disk keeps 5% of its size plus 10 GB free (Settings). The
  card lists each disk with what goes on it (for example *Photos/ 1998 … 2013*), and
  whether it's registered and connected. Disks not registered yet are counted at the size
  of the last one you registered (or set it in **Settings → Archive disk size**); you can
  register them now or when copying asks. Register a disk of another size, or change that
  setting, and the plan's disks are worked out again within a few seconds, even after
  you've approved it (a disk copying has already reached is left as copying found it). A
  file bigger than a whole disk is listed and left out; it can't be split.
- **Before copying** lists what's worth knowing, most important first. Red items block
  approval: Archivist's own no-loss check finding a file that's neither in the plan nor
  left out for a reason. That would be a bug: please tell me.
- **Browse** the archive folder by folder, or search it. **Worth a look** lists files in
  quarantine, flagged as possibly damaged, renamed, with long paths, or already in the
  archive. **Left out** says what isn't copied and why: worse copies, system clutter,
  OS files, shortcuts, old player databases, unreadable files.
- **Open the report** gives a one-page summary to keep or print; **Download every file
  (CSV)** lists every file with where it comes from, for a spreadsheet.
- **Approve this plan** means "copy exactly this". It copies nothing by itself. Approve
  again after a change and the newer plan replaces the older; until then the Plan screen
  shows what changed: files new, moved, or no longer in it.

Archived files will be byte-for-byte the same as on the old drives: Archivist doesn't
write tags into songs or photos. Folder and file names come from the tags; the files
themselves are untouched, which is what lets every copy be checked against its source.
The one exception is a setting you switch on yourself: **Write missing tags into the
archived songs** (see *Your Music folder* above). Those songs' copies get the tags they
lacked; their sound is checked against the original instead, and the plan, the README
and the manifest say which they are.

Files already in the archive stay where they are: a later plan never moves them, and a
new file never takes their name.

### Copying

With a plan approved and archive disk 1 registered and plugged in, the Plan page shows
**Copy and check**. **Start copying** asks once more, then switches dry run off: it's the
only way dry run goes off.

- **One archive disk at a time.** Copying fills archive disk 1 first, then asks for
  disk 2 (plug it in, or register a blank one on the Drives page), and so on. When a disk
  is done its README, manifest and report are written, so you can put it away. If a disk
  turns out to hold a little less than planned, what's left simply goes on the next one.

- **Drive by drive.** The Plan page lists the drives still needed, in order: the one that
  can give the most first, drives in poor health last. Plug them in as you like: each
  drive's copying starts by itself when it's connected, and a notification says when
  it's time to swap. A drive that's no longer needed (everything on it came from the
  others) drops off the list. Drives that are identical clones (two copies of the same
  memory card) ask which is which when plugged in again, on the Drives page.
- **How long it takes.** The drive being copied has its own progress bar, the time left
  on it and the clock time to swap drives. Each drive still needed shows how long it
  should take, and the card shows the copying left in all, not counting the time you take
  to swap drives. The estimates come from the copying itself (how long each file and
  each GB takes to write and check on your archive disk) and from how fast each drive
  read when it was scanned, so they settle down after the first few minutes.
- **Every file is checked.** It's hashed while it's read from the old drive and must
  match its scan; it's written under a temporary name (`.archivist-partial-…`), read back
  from the archive disk once the cache is emptied, and only then given its name and
  counted. A file that reads differently from its scan is taken from another drive; if
  no drive has a good copy, what was read goes to `_Quarantine`, never thrown away. A
  read error is tried again, then another drive is used.
- **Nothing is replaced.** If a file is already at a name on an archive disk (copied by
  hand earlier, say), identical bytes are simply recorded; anything else stays as it is
  and the new file gets ` (2)`.
- **Pause and resume** whenever you like; copying goes on where it stopped. Unplugging a
  drive or the archive disk pauses it too, and it goes on by itself when the disk is
  back; nothing half-written ever counts. If copies keep reading back wrong, copying
  stops and asks you to check the archive disk (chkdsk in Windows) first.
- **Dry run back on** (Settings → Safety) pauses copying after the current file.
  Approving a newer plan needs copying paused; after that, press Start copying again.
- **Files that need a look** on the Plan page lists anything that couldn't be copied or
  went to quarantine, with the reason.

When it's done, Home says *The archive is complete*, and each archive disk holds its part
of `Photos`, `Music`, `Files` and `_Quarantine`, and:

| File | What |
|---|---|
| `README.txt` | which disk this is, what's on it and on the other disks, readable without Archivist |
| `_Archivist/report.html` | the archive disks, totals per drive, and everything that went wrong |
| `_Archivist/manifest.csv.gz` | every file in the whole archive: size, BLAKE3 hash, the archive disk it's on, the drive and path it came from (and for a song with tags written in, which tags and the original's hash) |
| `_Archivist/every-file.csv.gz` | every file on every drive and what became of it |
| `_Quarantine/QUARANTINE.html` | the damaged files and why (on the disk that holds them) |
| `Music/_Playlists/` | the rebuilt playlists and `library-history.csv` (on the disk with the music) |

To check a file yourself, compare its BLAKE3 hash (`b3sum`) with the manifest. These
files are written again by themselves when they fall out of date (after a repair, say)
the next time the disk is connected.

### Looking after the archive

The **Archive** page (in the menu on a computer; on a phone, linked from the Plan page and
from Home when something needs a look) shows each archive disk and second-copy disk:
what it holds, free space, when it was last checked and when it's checked next, and at
the top, which disk's check is due next.

- **Checking.** Every file is read back from the disk and compared with the hash taken
  when it was copied. It runs by itself every 30 days for each disk that's connected
  (Settings → *Checking the archive*; 0 turns it off), or press **Check now**. With
  several disks kept unplugged in a drawer, checking each every 90 days or so is plenty:
  plug in the one the Archive page says is due. It only
  reads, so it works in dry run too. A check cut short by unplugging goes on where it
  stopped. It also lists files on the disk that Archivist didn't put there; they're left
  alone. A problem found sends a notification, as does a monthly check that passes.
- **Repair.** Files that are missing, changed or unreadable are listed with where a good
  copy is. **Repair** takes it from the second copy, another archive disk that has the
  same file, or a connected source drive; each must hash to the recorded value first. The damaged file is
  moved to `_Archivist/superseded/` (never deleted) only as the good copy takes its
  place. If no good copy is connected, it says which drive to plug in.
- **The second copy** is brought up to date by itself whenever a second-copy disk is
  connected with one of the archive disks it holds and something changed, and after
  copying finishes; **Update it** does it now. Each archive disk's copy sits whole on one
  second-copy disk (the card says which), every file at the same place. Every file is
  read from its archive disk and checked first, so damage there is never copied on; it's
  then written, read back and checked like any copy. Each second-copy disk gets its own
  README and the whole archive's manifest. If no second-copy disk has room for an archive
  disk, the page says so and how big a disk to add.
- **Better copies found later.** If you scan another drive and approve a new plan, a file
  the plan no longer keeps (a better copy is now in the archive, or the same file is
  kept elsewhere) is moved to `_Archivist/superseded/<its old path>` when copying
  finishes, not deleted. A file without a healthy replacement in the archive stays where
  it is.
- **Removing replaced files** frees their space: open *Replaced files* on the Archive
  page and type the disk's name. Only files whose replacement passed its last check are
  removed. This is the only way Archivist deletes anything in the archive.

Repairs, the second copy and removing files write to the disks, so they wait while dry
run is on. (After updating, run `sudo ./deploy/setup.sh`: the root helper learns to
mount the second disk.)

## 17. Running the tests on the box

```sh
python3 -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m pytest -q                                # about 2 minutes
sudo .venv/bin/python -m pytest tests/test_real_filesystems.py -v
```

The second command builds real NTFS, FAT32, exFAT, HFS+ and ext4 images on loop
devices. It scans each one through the real read-only stack and checks that every image
is byte-for-byte unchanged. It also includes a demonstration of an ordinary read-only
mount writing to a dirty ext4.

## 18. Trying it without real drives

```sh
.venv/bin/archivist dev --password demo-password
```

This opens a full working copy at http://127.0.0.1:8470 with nine simulated drives
(Windows XP disk, Mac drive, camera cards, a worn disk on a slow port, …). You can plug
and unplug them from the Drives page. It runs on any computer and touches nothing real.
Add `--host 0.0.0.0` to reach it from a phone.
Name and scan each drive, and once *Finding duplicates* has finished the **Plan** page can
make a plan for them (about 200 files, with a few renamed and some in quarantine). To try
copying, plug in the simulated *New archive disk* on the Drives page and choose **Use for
the archive**; the copies land in the `destination` folder next to the simulated drives.
Then plug in *Second blank disk* and choose **Use for the second copy** to try the
Archive page; its copies land in the `mirror` folder. Changing or deleting a file in
`destination` and pressing **Check now** shows what a damaged archive looks like.

To try an archive split across several disks, add `--disk-mb 12`: the blank disks then
hold 12 MB each (and two more blank disks are added), so the plan needs three of them.
Register the first, make the plan, approve it and start copying; when disk 1 is done the
Plan page asks for the next, and its copies land in `destination-2`. The simulated
drives are kept next to the data folder, in `./dev-data-drives`.

To try the Music screen, add `--music`. You then get three drives full of messy music
instead: an old Windows PC with iTunes, Windows Media Player and Winamp; a laptop with
FLAC copies, a FLAC made from an MP3, and untagged downloads; and a Mac backup with a
damaged song. They come with old playlists in five formats, an iTunes library with
ratings and play counts, compilations, a remaster, a live version, cover pictures, a
cue sheet and names Windows doesn't allow. On the Drives page, plug all three in, give
each a name and press **Scan this drive**. Within a minute *Finding duplicates* has
finished, and Music shows 32 songs. Its catalog is kept apart from the ordinary dev
mode's, in `./dev-data-music`.

## 19. Uninstalling

```sh
sudo systemctl disable --now archivist-web archivist-worker archivist-helper
sudo rm /etc/systemd/system/archivist-*.service /usr/local/bin/archivist \
        /etc/udev/rules.d/61-archivist-readonly.rules /etc/udev/rules.d/62-archivist-usb-power.rules \
        /usr/local/lib/archivist/archivist-ro
sudo systemctl daemon-reload && sudo udevadm control --reload
sudo rm -rf /opt/archivist
```

Your catalog stays in `/var/lib/archivist` and your settings in `/etc/archivist` until
you delete them. Drives that are plugged in stay read-only until they're unplugged.

## 20. Troubleshooting

- **A drive doesn't appear.**
  - `journalctl -u archivist-worker -n 50` shows what the worker saw.
  - `lsblk` shows whether Linux sees the drive at all.
  - A drive that was already mounted by something else is shown with "Already mounted
    at …": unmount it there.
- **"Couldn't open … read-only".** The message includes the mount error. Common causes:
  - the filesystem is damaged (image it first, section 6);
  - for HFS+, the kernel module is missing. On Ubuntu 24.04: `sudo apt install linux-modules-extra-$(uname -r)`.
    On 26.04 it's part of the standard kernel; after a kernel update, reboot.
- **The web page won't load from the phone.** Check that both devices are on the same
  network. Run `sudo systemctl status archivist-web`, and `sudo ufw status` if you use
  ufw.
- **"Out of memory: Killed process … (archivist)" on the console.** Run
  `sudo ./deploy/memory-report.sh` from the repository folder: it shows which service was
  killed, which job was running, and how big the catalog is. It only reads. If the worker
  is killed four times within two hours during the same job, that job is paused (Home and
  Jobs say so) instead of being started again; press Resume once the cause is fixed.
- **Home says the background worker isn't running, is busy, or keeps hitting an error.**
  - *Isn't running*: the worker process is gone. `sudo systemctl restart archivist-worker`;
    if it comes back, `sudo journalctl -u archivist-worker -n 40` shows why.
  - *Is busy*: it's running, but a long step (usually finding duplicates) is using the
    catalog. New drives and scans wait for that step. Don't restart it: that starts the
    step over.
  - *Keeps hitting an error*: it's running, but each round stops at the error shown.
    Restarting won't help; the journal command above shows the details.
- **The Archive page says files need repair.** Press **Repair**. If it says to connect a
  drive, plug that one in and press Repair again. A file reported *changed* on both disks
  with no source drive left has no good copy anywhere; it stays as it is and is listed.
  If many files are reported at once, check the disk itself first (chkdsk in Windows, or
  its SMART data) before repairing onto it.
- **Setup stops at the catalog upgrade** ("Couldn't upgrade the catalog … migration …
  failed: …"). Each step of an upgrade is all or nothing, so the catalog is as it was
  before. The worker and web page stay stopped, because the new version can't use the
  old catalog. What the end of the message means:
  - *database is locked*: something else had the catalog open for more than five
    minutes. Run the setup script again; it stops the worker and web page first.
  - *readonly database* or *unable to open database file*: a catalog file belongs to
    the wrong account. Setup gives the catalog files back to `archivist`, so running it
    again usually fixes this; `ls -l /var/lib/archivist` shows who owns what.
  - *database or disk is full*: free some space on the internal SSD (`df -h /var/lib`).
  - Anything else: leave the catalog as it is, keep the message, and get help with it.
    Older copies of the catalog are in `/var/lib/archivist/backups`.
- **Copying or a scan seems stuck.** Copying counts a file as copied only once it has been
  read back and checked, which happens after each batch (the first holds 25 files or
  256 MB, later ones up to 400 files or 2 GB). Before the first file of each drive, the
  Plan page says *Getting ready* while it works out which files that drive gives. If
  nothing moves for long (the bytes counter moves at least once a second while a file is
  read), see what the worker is doing:
  ```sh
  sudo systemctl kill -s USR1 --kill-whom=main archivist-worker   # writes where each thread is
  sudo journalctl -u archivist-worker -n 120 --no-pager
  sudo journalctl -k --since -1h --no-pager | grep -iE "I/O error|reset|sd[a-z]" | tail -20
  ```
  The first two show where each job is; nothing is interrupted. The last shows disk and
  USB errors: many of them for one drive mean it's struggling (see §6).
- **Writing on an archive disk is refused** ("… was refused in “Some/Folder”: Permission
  denied"). This isn't damage to the disk: something on it is set so Archivist (the
  `archivist` account) can't write there. Nothing was changed, and what was copied and
  checked is kept. Check these, then press **Resume** on the Plan page:
  - *Is the disk mounted?* `findmnt /srv/archivist/dest/1` (the number is the disk's)
    should print a line with `fuseblk` (NTFS) or the disk's filesystem. If it prints
    nothing, the disk isn't mounted and the folder is an empty one that belongs to root.
    Archivist mounts it again by itself within a few seconds. If it doesn't, unplug the
    disk and plug it back in. (Before this was fixed, updating Archivist unmounted NTFS
    disks this way.)
  - *ext4 disk*: a folder made or copied there as root, or by another computer's user.
    `ls -ld "/srv/archivist/dest/1/Some/Folder"` shows its owner; give it back with
    `sudo chown -R archivist: "/srv/archivist/dest/1/Some/Folder"`.
  - *NTFS disk*: Archivist owns everything on it, so a refusal there is unusual. Run
    `archivist doctor` and keep the message.
- **An archive disk was called done long before it was full**, and copying asks for the
  next disk. Fixed: copying once reached an archive disk while its mount had gone (the
  update that unmounted NTFS disks, above), measured the free space of the empty folder
  left behind (that's the system disk's) and planned only that much for the disk. Since
  then free space is measured only on the disk's own mount. After updating, Archivist sees
  the disk's real room by itself: what was waiting for the next disk goes on it after all,
  files that failed only because of the layout are tried again, and Activity says so
  ("… has far more room than copying counted on …"). What was copied stays where it is;
  each file was read back and checked when it was written. To recover with nothing
  starting before you've looked:
  1. Press **Pause** on the Plan page, then update (`git pull && sudo ./deploy/setup.sh`).
  2. `sudo archivist diagnose | less` (below): the plan by disk should now show the files
     to copy on disk 1 and none on disk 2, and "Marks from drives never asked, checked"
     with a time (the next entry).
  3. On the Archive page, press **Check now** on the disk: every file on it is read back
     and its hash compared with the one recorded when it was copied (which matched the
     original). It also lists anything on the disk Archivist didn't put there.
  4. Press **Resume** on the Plan page. When the disk is done, its README, manifest and
     report are written again with everything on it.
- **Thousands of files "couldn't be copied: No drive has a readable copy of it" while their
  drive is fine.** Fixed: when a drive's job for one archive disk ended just as that disk
  had nothing more to copy, the drive was marked as unable to give the files it was meant
  to give for the *next* disk, although it hadn't been asked for any of them, so the files
  only that drive holds were listed as couldn't be copied. Nothing was read, written or
  lost. After updating, Archivist forgets those marks by itself, once (only on files that
  never had a failed read), and Activity says how many ("… files were marked as unreadable
  on a drive that was never asked for them …"). `sudo archivist diagnose` then shows the
  drive among those the disk is waiting for again. Pressing **Resume** queues a copy job for
  every drive the disk still needs, the connected ones first.
- **A copy job shows as cancelled although you didn't cancel it.** Copying queues a job
  for each drive the disk being filled needs. When the plan changes underneath (a disk
  turns out bigger or smaller, or a drive couldn't give its files), drives no longer needed
  for that disk are taken off the queue. Activity says which and why, and the job's line
  on the Jobs page too. They're asked for again when a later disk needs them.
- **Gathering what Archivist knows, to get help.** `sudo archivist diagnose` prints the
  approved plan by archive disk and state, why files couldn't be copied (with an example
  of each), the archive disks with the size and free space measured on them, the drives,
  the latest jobs and events, and what's mounted under /srv/archivist. It only reads. Save
  it, and the logs, to files in your home folder:
  ```sh
  sudo archivist diagnose > ~/archivist-diagnose.txt
  journalctl -u archivist-worker -u archivist-web -u archivist-helper --since "2 days ago" --no-pager > ~/archivist-logs.txt
  ```
- **Forgot the password.** Run `sudo archivist set-password`. Everyone is logged out.
- **An account called archivist.** Archivist's services run as a user named
  `archivist`. If that's also the account you log in with (the name chosen while
  installing Ubuntu), the setup script stops, because the services would share your
  account's rights, sudo included. Fix it like this:
  1. While still logged in as `archivist`, make your own admin account and log in with it:
     `sudo adduser yourname`, then `sudo usermod -aG sudo yourname`. Log out, log in as
     `yourname`, and check that `sudo -v` accepts your password.
  2. Turn `archivist` into a service-only account (no login, no sudo, its data folder as
     home): `sudo usermod -L -s /usr/sbin/nologin -G "" -d /var/lib/archivist archivist`
  3. Run the setup script again: `sudo bash /home/archivist/data-consolidation/deploy/setup.sh`
     (or wherever you copied the folder).
- **Everything at once.** Run `archivist doctor`.
