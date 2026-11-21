#!/bin/bash
# Make the kernel run 32-bit little-endian ARM ELF binaries with qemu-arm-static.
# Flags OCF: "F" opens the interpreter now, so it also works inside chroots.
# Skips registration if any enabled handler already covers ARM.
set -euo pipefail
QEMU=$(command -v qemu-arm-static) || { echo "install qemu-user-static first" >&2; exit 1; }
B=/proc/sys/fs/binfmt_misc
[ -e "$B/register" ] || sudo mount -t binfmt_misc binfmt_misc "$B"
MAGIC=7f454c4601010100000000000000000002002800
for h in "$B"/*; do
  [ -f "$h" ] && grep -q "^magic $MAGIC" "$h" && grep -q '^enabled' "$h" &&
    { echo "ARM already handled by $(basename "$h")"; exit 0; }
done
printf ':qemu-arm:M::\\x7fELF\\x01\\x01\\x01\\x00\\x00\\x00\\x00\\x00\\x00\\x00\\x00\\x00\\x02\\x00\\x28\\x00:\\xff\\xff\\xff\\xff\\xff\\xff\\xff\\x00\\xff\\xff\\xff\\xff\\xff\\xff\\xff\\xff\\xfe\\xff\\xff\\xff:%s:OCF\n' "$QEMU" |
  sudo tee "$B/register" >/dev/null
echo "registered qemu-arm -> $QEMU"
