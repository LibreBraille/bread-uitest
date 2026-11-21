#!/bin/bash
# Copy a device's EEPROM over SSH (the device needs no extra tools: dd and od).
#   scripts/dump-eeprom.sh root@DEVICE [OUTPUT]      (default work/eeprom.bin)
# The image contains the device serial number. It stays under work/, which is
# gitignored; never commit it. Point EEPROM= in local.conf at it.
set -euo pipefail
. "$(dirname "$0")/lib.sh"
HOST=${1:?usage: $0 root@DEVICE [OUTPUT]}; OUTFILE=${2:-$WORK/eeprom.bin}
ssh "$HOST" 'dd if=/sys/bus/nvmem/devices/0-00500/nvmem bs=256 count=1 2>/dev/null | od -An -v -tx1' |
  python3 -c '
import sys
data = bytes.fromhex("".join(sys.stdin.read().split()))
if len(data) != 128 or data[:4] != bytes.fromhex("fecaadbe"):
    sys.exit(f"unexpected EEPROM contents ({len(data)} bytes, magic {data[:4].hex()})")
sys.stdout.buffer.write(data)' > "$OUTFILE.part"
chmod 600 "$OUTFILE.part"; mv "$OUTFILE.part" "$OUTFILE"
echo "saved $OUTFILE (128 bytes, magic 0xBEADCAFE)"
