#!/usr/bin/env bash
# Copy this Pi's running SD card onto a new card in a USB card reader, ready to swap in.
# Everything comes along: settings, password, keys, certificates, Wi-Fi, history.
# The services keep running; history.db is copied as a clean SQLite snapshot.
# The new card may be smaller or larger than the old one, as long as the files fit;
# its root partition fills the card, and it gets its own partition IDs, so the two
# cards never get mixed up.
#
#   sudo ./clone_card.sh             # finds the one USB card reader plugged in
#   sudo ./clone_card.sh /dev/sda    # or name it
#
# Then: sudo poweroff, unplug the reader, put the new card in the Pi's slot, power on.
# Keep the old card, labelled, as a ready fallback. Works on the shed Pi and the car Pi.
set -euo pipefail
[ "$(id -u)" = 0 ] || exec sudo "$0" "$@"
export PATH=/usr/local/sbin:/usr/sbin:/sbin:$PATH

SRC=/dev/mmcblk0
YES=0
[ "${1:-}" = "--yes" ] && { YES=1; shift; }
die() { echo "clone_card: $*" >&2; exit 1; }

[ "$(findmnt -no SOURCE /)" = "${SRC}p2" ] || die "this Pi does not run from ${SRC}p2, nothing to copy"
[ "$(findmnt -no SOURCE /boot/firmware)" = "${SRC}p1" ] || die "/boot/firmware is not ${SRC}p1"

if [ $# -ge 1 ]; then
  DST=$1
else
  mapfile -t found < <(lsblk -dnpo NAME,TRAN | awk '$2 == "usb" {print $1}')
  [ ${#found[@]} -eq 1 ] || die "plug in exactly one USB card reader with the new card (found ${#found[@]}: ${found[*]:-none}), or name the device"
  DST=${found[0]}
fi
[ -b "$DST" ] && [ "$(lsblk -dno TYPE "$DST")" = disk ] || die "$DST is not a disk"
[ "$DST" != "$SRC" ] || die "$DST is the card this Pi is running from"
case $DST in *[0-9]) P1=${DST}p1 P2=${DST}p2 ;; *) P1=${DST}1 P2=${DST}2 ;; esac

# Room check: the files on / plus 1 GB of headroom must fit after the boot partition.
BOOT_START=$(cat /sys/block/mmcblk0/mmcblk0p1/start)
BOOT_SIZE=$(cat /sys/block/mmcblk0/mmcblk0p1/size)
dst_bytes=$(blockdev --getsize64 "$DST")
used_bytes=$(df -B1 --output=used / | tail -1)
need=$(( (BOOT_START + BOOT_SIZE) * 512 + used_bytes + 1024 * 1024 * 1024 ))
[ "$dst_bytes" -ge "$need" ] || die "$DST holds $((dst_bytes / 1000000000)) GB, the copy needs $((need / 1000000000)) GB"

echo "Copy this Pi ($(hostname), $((used_bytes / 1000000)) MB in use) onto:"
lsblk -o NAME,SIZE,MODEL,FSTYPE,LABEL,MOUNTPOINT "$DST"
echo "EVERYTHING on $DST will be erased."
if [ "$YES" != 1 ]; then
  read -r -p "Type yes to go on: " answer
  [ "$answer" = yes ] || die "stopped, nothing changed"
fi

MNT=$(mktemp -d /tmp/clone_card.XXXXXX)
cleanup() {
  umount "$MNT/boot/firmware" 2>/dev/null || true
  umount "$MNT" 2>/dev/null || true
  rmdir "$MNT" 2>/dev/null || true
}
trap cleanup EXIT

echo "==> partitioning $DST"
for p in $(lsblk -lnpo NAME "$DST" | tail -n +2); do umount "$p" 2>/dev/null || true; done
wipefs -qa "$DST"
OLD_ID=$(blkid -s PTUUID -o value "$SRC")
NEW_ID=$OLD_ID
while [ "$NEW_ID" = "$OLD_ID" ]; do NEW_ID=$(od -An -N4 -tx4 /dev/urandom | tr -d ' '); done
sfdisk -q "$DST" <<EOF
label: dos
label-id: 0x$NEW_ID
unit: sectors
start=$BOOT_START, size=$BOOT_SIZE, type=c
start=$((BOOT_START + BOOT_SIZE)), type=83
EOF
partprobe "$DST" 2>/dev/null || true
udevadm settle
mkfs.vfat -F 32 -n bootfs "$P1" >/dev/null
mkfs.ext4 -F -q -L rootfs "$P2"

echo "==> copying files (a few minutes)"
mount "$P2" "$MNT"
# -x stays on the card: /proc, /sys, /dev, /run, /tmp and /boot/firmware are other
# filesystems, so only their empty mount points are made.
rsync -aHAXx --numeric-ids --info=progress2 --exclude=/lost+found / "$MNT/"
mkdir -p "$MNT/boot/firmware"
mount "$P1" "$MNT/boot/firmware"
rsync -rt --modify-window=1 /boot/firmware/ "$MNT/boot/firmware/"

# A database being written can be copied half-way; replace each with a clean snapshot.
for db in /home/*/solar_tesla_charger/history.db; do
  [ -f "$db" ] || continue
  echo "==> snapshot of $db"
  rm -f "$MNT$db" "$MNT$db-wal" "$MNT$db-shm"
  python3 -c 'import sqlite3, sys
src = sqlite3.connect(sys.argv[1], timeout=30)
dst = sqlite3.connect(sys.argv[2])
src.backup(dst)
dst.close()' "$db" "$MNT$db"
  chown --reference="$db" "$MNT$db"
done

echo "==> pointing the new card at its own partitions ($OLD_ID -> $NEW_ID)"
sed -i "s/PARTUUID=$OLD_ID-/PARTUUID=$NEW_ID-/g" "$MNT/etc/fstab" "$MNT/boot/firmware/cmdline.txt"
grep -q "PARTUUID=$NEW_ID-02" "$MNT/boot/firmware/cmdline.txt" || die "cmdline.txt was not updated; do not boot this card"
[ "$(grep -c "PARTUUID=$NEW_ID-0[12]" "$MNT/etc/fstab")" = 2 ] || die "fstab was not updated; do not boot this card"

sync
cleanup
trap - EXIT
e2fsck -fn "$P2" >/dev/null 2>&1 && echo "==> filesystem check ok" || echo "==> filesystem check reported problems; run it again before trusting this card"
echo
echo "Done. Now: sudo poweroff, unplug the reader, swap the cards, power on."
echo "Keep the old card as a fallback; it is unchanged."
