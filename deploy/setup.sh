#!/usr/bin/env bash
# A copy unzipped or edited on Windows can have Windows line endings, which Linux can't run.
# The next line catches that before anything else runs (its trailing comment absorbs the
# stray carriage return, so the line still works in such a copy).
grep -q $'\r' "$0" && echo "This copy of Archivist has Windows line endings (it was probably copied or unzipped on Windows). Fix it from the Archivist folder with:  sudo apt install dos2unix && find . -type f -not -path './.git/*' -exec dos2unix -q {} +   and then run this again." >&2 && exit 1 # keep this comment
# Archivist setup for Ubuntu Server 26.04 LTS (recommended) or 24.04 LTS. Debian 12/13 should work but are untested.
# Safe to run again (after a `git pull`, for example). Every step is explained in docs/SETUP.md.
#
#   sudo bash deploy/setup.sh
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PREFIX=/opt/archivist
ETC=/etc/archivist
DATA=/var/lib/archivist
SRV=/srv/archivist
SVC_USER=archivist
PORT=8470
ALLOW="$ETC/writable-disks"

bold() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
note() { printf '   %s\n' "$*"; }
warn() { printf '\033[33m!! %s\033[0m\n' "$*"; }
die() { printf '\033[31mxx %s\033[0m\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "Run this with sudo: sudo ./deploy/setup.sh"
. /etc/os-release
case "${ID:-}" in
  ubuntu|debian) ;;
  *) warn "Untested system (${PRETTY_NAME:-unknown}). Continuing, but Ubuntu Server or Debian is expected." ;;
esac

# ── 1. Packages ──────────────────────────────────────────────────────────────────
bold "1/9 Installing packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq --no-install-recommends \
  python3 python3-venv python3-pip util-linux udev iproute2 smartmontools ntfs-3g dosfstools exfatprogs \
  cryptsetup gddrescue ca-certificates parted \
  ffmpeg flac libjpeg-turbo-progs >/dev/null   # file checks: video/audio decoding, FLAC checksums, djpeg
# Optional: FileVault and APFS tools (see docs/SETUP.md), and hfsprogs, which only the
# real-filesystem tests use (reading HFS+ needs just the kernel module).
for optional in libfvde-utils apfs-fuse hfsprogs; do
  if apt-cache show "$optional" >/dev/null 2>&1; then
    apt-get install -y -qq --no-install-recommends "$optional" >/dev/null && note "installed $optional"
  elif [[ "$optional" != hfsprogs ]]; then
    warn "$optional isn't packaged for this system. See docs/SETUP.md (APFS / FileVault) if you need it."
  fi
done
if ! modprobe -n hfsplus >/dev/null 2>&1; then
  # Ubuntu 24.04 keeps it in linux-modules-extra; from 26.04 it's part of the standard kernel package.
  extra="linux-modules-extra-$(uname -r)"
  if apt-cache show "$extra" >/dev/null 2>&1; then
    apt-get install -y -qq "$extra" >/dev/null || warn "couldn't install $extra (the HFS+ kernel module)"
  else
    warn "The hfsplus kernel module isn't available for the running kernel ($(uname -r)): Mac HFS+ drives can't be read. If you've just updated the kernel, reboot and run this again."
  fi
fi

# Archivist needs Python 3.11 or newer (Ubuntu 22.04 ships 3.10).
python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' ||
  die "$(python3 --version) is too old: Archivist needs Python 3.11 or newer. Use Ubuntu Server 26.04 or 24.04 LTS."

# ── 2. User and folders ──────────────────────────────────────────────────────────
bold "2/9 Creating the '$SVC_USER' service user and folders"
if ! id -u "$SVC_USER" >/dev/null 2>&1; then
  useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin --user-group "$SVC_USER"
  note "created user $SVC_USER"
else
  # A person's account with this name (often the one made while installing Ubuntu) would
  # give the services that person's rights. Stop until it's a service-only account.
  svc_shell=$(getent passwd "$SVC_USER" | cut -d: -f7)
  if (( $(id -u "$SVC_USER") >= 1000 )) &&
     { id -nG "$SVC_USER" | grep -qwE 'sudo|admin|wheel' || [[ "$svc_shell" != */nologin && "$svc_shell" != */false ]]; }; then
    die "'$SVC_USER' is a login account here (probably the one you made while installing Ubuntu). Archivist's services run under that name, so they would share its rights. Make yourself a separate admin account, turn '$SVC_USER' into a service-only account, then run this again. The steps are in docs/SETUP.md, under \"An account called archivist\"."
  fi
fi
install -d -o "$SVC_USER" -g "$SVC_USER" -m 0750 "$DATA"
install -d -o root -g root -m 0755 "$SRV" "$SRV/src" "$SRV/dest" "$SRV/mirror" "$ETC" /usr/local/lib/archivist
note "catalog and caches: $DATA (should be on the internal SSD)"
note "source drives appear under $SRV/src (read-only); archive disks under $SRV/dest/1, /2, ..., second-copy disks under $SRV/mirror/1, ..."

# ── 3. Archivist itself ──────────────────────────────────────────────────────────
bold "3/9 Installing Archivist into $PREFIX"
[[ -f "$REPO/archivist/web/static/index.html" ]] || die "The web UI build is missing from the repository (archivist/web/static)."
# Stop the worker and the web page while their code is replaced and the catalog upgraded,
# so nothing half-old uses the catalog meanwhile. Jobs pause and carry on after step 7.
for svc in archivist-worker archivist-web; do
  case "$(systemctl is-active "$svc" 2>/dev/null || true)" in   # "activating" while it restarts
    active|activating|reloading) systemctl stop "$svc" && note "stopped $svc for the update" ;;
  esac
done
# Archive disks used to be mounted straight at $SRV/dest and $SRV/mirror; now each has a numbered
# folder there (1, 2, ...). Unmount an old-style mount, so the worker mounts the disk at its number.
for mp in "$SRV/dest" "$SRV/mirror"; do
  if mountpoint -q "$mp" 2>/dev/null; then
    umount "$mp" && note "unmounted the archive disk at $mp; it comes back at $mp/1"
  fi
done
python3 -m venv "$PREFIX/venv"
"$PREFIX/venv/bin/pip" install -q --upgrade pip
"$PREFIX/venv/bin/pip" install -q --upgrade "$REPO"
ln -sf "$PREFIX/venv/bin/archivist" /usr/local/bin/archivist
install -d "$PREFIX/docs"
install -m 0644 "$REPO"/docs/*.md "$PREFIX/docs/"
if [[ ! -f "$ETC/config.toml" ]]; then
  install -m 0644 "$REPO/deploy/config.toml" "$ETC/config.toml"
  note "wrote $ETC/config.toml"
else
  note "kept your existing $ETC/config.toml"
fi
note "version: $("$PREFIX/venv/bin/archivist" --version)"

# ── 4. Record the system disk (before any read-only rule exists) ─────────────────
bold "4/9 Recording the system disk, so it is never made read-only"
touch "$ALLOW"
chmod 0644 "$ALLOW"
system_disks=()
add_disk() {   # whole-disk kernel name -> allowlist line
  local d="$1" why="$2" pt size
  pt=$(blkid -p -o value -s PTUUID "/dev/$d" 2>/dev/null | tr 'A-Z' 'a-z' || true)
  size=$(cat "/sys/class/block/$d/size")
  system_disks+=("$d")
  if [[ -z "$pt" ]]; then
    note "/dev/$d ($why) has no partition-table ID; the rule leaves it alone because it's in use"
    return
  fi
  if ! grep -Eq "^ptuuid=$pt size=$size( |$)" "$ALLOW"; then
    echo "ptuuid=$pt size=$size # system disk /dev/$d ($why), added by setup.sh $(date +%F)" >> "$ALLOW"
    note "allowlisted /dev/$d ($why)"
  fi
}
disks_under() {   # device path -> whole disks beneath it (follows LVM, RAID, LUKS)
  lsblk -nrso NAME,TYPE "$1" 2>/dev/null | awk '$2 == "disk" { print $1 }' | sort -u
}
for mp in / /boot /boot/efi /usr /var /home; do
  mountpoint -q "$mp" 2>/dev/null || continue
  fstype=$(findmnt -no FSTYPE "$mp")
  src=$(findmnt -no SOURCE "$mp" | sed 's/\[.*//')
  if [[ "$fstype" == zfs ]]; then
    command -v zpool >/dev/null || die "$mp is on ZFS but zpool isn't available, so its disks can't be identified."
    pool="${src%%/*}"
    while read -r dev; do
      for d in $(disks_under "$dev"); do add_disk "$d" "ZFS pool $pool"; done
    done < <(zpool status -P "$pool" | awk '$1 ~ /^\/dev\// { print $1 }')
    continue
  fi
  [[ "$src" == /dev/* ]] || continue
  for d in $(disks_under "$src"); do add_disk "$d" "$mp"; done
done
while read -r sw; do
  [[ "$sw" == /dev/* ]] || continue
  for d in $(disks_under "$sw"); do add_disk "$d" "swap"; done
done < <(swapon --show=NAME --noheadings 2>/dev/null || true)
[[ ${#system_disks[@]} -gt 0 ]] || die "Couldn't identify the system disk. Not installing the read-only rule. See docs/SETUP.md."

# ── 5. Kernel read-only rule ─────────────────────────────────────────────────────
bold "5/9 Installing the kernel read-only rule for every other disk"
install -m 0755 "$REPO/deploy/udev/archivist-ro" /usr/local/lib/archivist/archivist-ro
install -m 0644 "$REPO/deploy/udev/61-archivist-readonly.rules" /etc/udev/rules.d/
install -m 0644 "$REPO/deploy/udev/62-archivist-usb-power.rules" /etc/udev/rules.d/
udevadm control --reload
udevadm trigger --action=change --subsystem-match=block
udevadm trigger --action=add --subsystem-match=usb
udevadm settle || true
for d in "${system_disks[@]}"; do
  [[ "$(cat /sys/class/block/$d/ro)" == 0 ]] || die "The system disk /dev/$d became read-only. Run: sudo blockdev --setrw /dev/$d and report this."
done
note "new disks are now read-only in the kernel the moment they're plugged in"

# ── 6. Things that could touch the drives ────────────────────────────────────────
bold "6/9 Turning off automounting, RAID auto-assembly and file indexers"
if systemctl list-unit-files udisks2.service >/dev/null 2>&1 && systemctl list-unit-files udisks2.service | grep -q udisks2; then
  systemctl mask --now udisks2.service >/dev/null 2>&1 && note "masked udisks2 (automounting)"
fi
for unit in tracker-miner-fs-3.service tracker-extract-3.service tracker-miner-fs.service; do
  systemctl --global mask "$unit" >/dev/null 2>&1 && note "masked $unit for desktop users" || true
done
if command -v mdadm >/dev/null 2>&1; then
  conf=/etc/mdadm/mdadm.conf
  mkdir -p /etc/mdadm
  touch "$conf"
  changed=0
  if mdadm --detail --scan 2>/dev/null | grep -q ARRAY; then
    while read -r line; do
      uuid=$(sed -n 's/.*UUID=\([^ ]*\).*/\1/p' <<<"$line")
      grep -q "$uuid" "$conf" || { echo "$line" >> "$conf"; changed=1; }
    done < <(mdadm --detail --scan)
  fi
  if ! grep -Eq '^\s*AUTO\s+-all' "$conf"; then
    printf '\n# Archivist: never auto-assemble arrays found on plugged-in disks (a resync writes to them).\nAUTO -all\n' >> "$conf"
    changed=1
  fi
  if [[ $changed == 1 ]] && command -v update-initramfs >/dev/null; then
    update-initramfs -u >/dev/null 2>&1 || warn "update-initramfs failed; run it by hand"
    note "RAID auto-assembly is off (your existing arrays, if any, are still listed and start normally)"
  fi
fi
if [[ -f /etc/updatedb.conf ]] && ! grep -q "$SRV" /etc/updatedb.conf; then
  sed -i "s|^PRUNEPATHS=\"|PRUNEPATHS=\"$SRV |" /etc/updatedb.conf
  note "locate's nightly updatedb now skips $SRV"
fi

# ── 7. Services ──────────────────────────────────────────────────────────────────
bold "7/9 Installing and starting the services"
install -m 0644 "$REPO"/deploy/systemd/archivist-*.service /etc/systemd/system/
systemctl daemon-reload
# The catalog belongs to the service user; a copy opened as root (by hand) can leave a
# file it can't write, and then the upgrade below fails.
while IFS= read -r f; do
  chown "$SVC_USER:$SVC_USER" "$f" && note "gave $f back to $SVC_USER (it belonged to someone else)"
done < <(find "$DATA" -maxdepth 1 -name 'catalog.db*' ! -user "$SVC_USER" 2>/dev/null)
if ! sudo -u "$SVC_USER" "$PREFIX/venv/bin/archivist" init 2>&1 | sed 's/^/   /'; then
  die "The catalog couldn't be upgraded; the reason is on the line above. Nothing in it was changed, and the worker and web page stay stopped until it can be. See \"Setup stops at the catalog upgrade\" in docs/SETUP.md."
fi
for svc in archivist-helper archivist-worker archivist-web; do
  systemctl enable "$svc" >/dev/null 2>&1
  systemctl restart "$svc"
  note "$svc: $(systemctl is-active "$svc")"
done

# ── 8. Firewall ──────────────────────────────────────────────────────────────────
bold "8/9 Firewall"
lan=$(ip -o -f inet route show scope link 2>/dev/null | awk '$1 ~ /\// && $3 !~ /^(docker|br-|virbr|veth|lo)/ { print $1; exit }')
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
  if [[ -n "$lan" ]]; then
    ufw allow from "$lan" to any port "$PORT" proto tcp comment "Archivist web UI (LAN only)" >/dev/null
    note "ufw: port $PORT open to $lan only"
  else
    warn "Couldn't work out your LAN subnet; open port $PORT to it yourself (docs/SETUP.md)."
  fi
else
  note "ufw isn't active. Archivist refuses non-local addresses itself; never forward port $PORT on your router."
fi

# ── 9. Password and safety check ─────────────────────────────────────────────────
bold "9/9 Password and safety check"
if ! sudo -u "$SVC_USER" "$PREFIX/venv/bin/python" -c "
from archivist import db, settings
from archivist.config import load_config
c = db.connect(load_config().db_path)
raise SystemExit(0 if settings.get(c, settings.PASSWORD_KEY) else 1)" 2>/dev/null; then
  if [[ -t 0 ]]; then
    archivist set-password
  else
    warn "No web password yet. Set one with: sudo archivist set-password"
  fi
fi
sleep 3
archivist doctor || true

# The address to open: this PC's IPv4 address on the home network. Archivist listens on
# IPv4 only, so an IPv6 address (which `hostname -I` may list first) wouldn't work.
ip_addr=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{ for (i = 1; i < NF; i++) if ($i == "src") { print $(i + 1); exit } }')
[[ -n "$ip_addr" ]] || ip_addr=$(ip -4 -o addr show scope global 2>/dev/null | awk '{ split($4, a, "/"); print a[1]; exit }')
bold "Done"
if [[ -n "$ip_addr" ]]; then
  note "Open http://$ip_addr:$PORT from a laptop or phone on your home network."
else
  warn "This PC has no IPv4 address on your network, and Archivist needs one. Check the network cable, then: ip -4 -br addr"
fi
note "Plug in a drive: within a few seconds it's set read-only and shows up under Drives."
note "Logs: journalctl -u archivist-worker -f    Safety check any time: archivist doctor"
