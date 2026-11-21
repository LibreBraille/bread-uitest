#!/bin/bash
# Create a test chroot from your own decrypted firmware root filesystem image.
#   scripts/setup-chroot.sh VERSION ROOTFS_IMAGE [DESTINATION]
# VERSION is the firmware version (e.g. 3.1.0); ROOTFS_IMAGE is the decrypted ext2/ext4
# root filesystem from that firmware's update (rootfs.ext2). DESTINATION defaults to
# CHROOT_<VERSION> from local.conf, else work/chroot/VERSION.
#
# Steps: extract the image (inside a throwaway mount namespace, so nothing stays
# mounted), install qemu-arm-static, install cellshock's activation coordinator with a
# test activation latch, stage the bread-uitest binaries, then run the services once so
# they create their user profile, and select computer braille (plain-ASCII cells).
set -euo pipefail
. "$(dirname "$0")/lib.sh"
require_cellshock
VERSION=${1:?usage: $0 VERSION ROOTFS_IMAGE [DESTINATION]}
IMAGE=$(realpath "${2:?usage: $0 VERSION ROOTFS_IMAGE [DESTINATION]}")
DEST=$(realpath -m "${3:-$(chroot_for "$VERSION")}")
[ -f "$IMAGE" ] || die "no such image: $IMAGE"
[ ! -e "$DEST" ] || [ -z "$(sudo ls -A "$DEST")" ] || die "$DEST exists and is not empty"
QEMU=$(command -v qemu-arm-static) || die "install qemu-user-static"
grep -qs '^enabled' /proc/sys/fs/binfmt_misc/qemu-arm ||
  grep -ls '^magic 7f454c4601010100000000000000000002002800' /proc/sys/fs/binfmt_misc/* >/dev/null 2>&1 ||
  die "no binfmt handler for ARM; run scripts/register-binfmt.sh"

echo "== extracting $IMAGE"
sudo mkdir -p "$DEST"
sudo unshare --mount --propagation private -- sh -ec '
  m=$(mktemp -d); mount -o loop,ro "$1" "$m"; cp -a "$m"/. "$2"/; umount "$m"; rmdir "$m"' \
  sh "$IMAGE" "$DEST"
[ -x "$DEST/usr/bin/baker" ] || die "$IMAGE does not look like an NLS eReader / Braille Reader rootfs"

echo "== qemu, activation latch"
sudo install -m 755 "$QEMU" "$DEST/usr/bin/qemu-arm-static"
sudo install -d "$DEST/usr/lib/bread-boot" "$DEST/etc/unlocker" "$DEST/mnt/profile"
sudo install -m 755 "$CELLSHOCK/boot/bread-boot" "$DEST/usr/lib/bread-boot/bread-boot"
sudo install -m 644 "$CELLSHOCK/boot/allowed.sh" "$DEST/usr/lib/bread-boot/allowed.sh"
# bread-boot allows activation when these two files exist and are identical.
printf 'bread-uitest %s\nactivated-for-test\n' "$VERSION" | sudo tee "$DEST/etc/sw-versions" >/dev/null
sudo install -m 600 "$DEST/etc/sw-versions" "$DEST/etc/unlocker/activation"

echo "== building and staging binaries"
"$BREAD_UITEST/build.sh" "$DEST"

echo "== first boot (creates the user profile)"
PROFILE="$DEST/mnt/profile/userprofile/global_languageprofile.xml"
CAPTURE="$OUT/capture-setup-$VERSION.bin"; : > "$CAPTURE"; chmod 666 "$CAPTURE"
"$BREAD_UITEST/bread-ns.sh" ${EEPROM:+--eeprom "$EEPROM"} --capture "$CAPTURE" "$DEST" \
  --shell /services.sh > "$OUT/setup-$VERSION.log" 2>&1 || true
for i in $(seq 1 100); do sudo test -s "$PROFILE" && break; sleep 3; done
stop_chroot "$DEST"
sudo test -s "$PROFILE" || die "services did not create $PROFILE (see $OUT/setup-$VERSION.log)"
sudo sed -i -E 's#<(Input|Output)BrailleGrade>[0-9]</#<\1BrailleGrade>0</#' "$PROFILE"
sudo grep -q '<OutputBrailleGrade>0<' "$PROFILE" || die "could not select computer braille in $PROFILE"
echo "ready: $DEST (computer braille selected)"
