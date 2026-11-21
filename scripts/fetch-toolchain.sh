#!/bin/bash
# Download and verify the Arm GNU toolchain (GCC 10.3-2021.07, arm-none-linux-gnueabihf)
# built for this host, into work/toolchain. Same compiler release on every host.
set -euo pipefail
. "$(dirname "$0")/lib.sh"
declare -A SHA256=(
  [aarch64]=fccd7af76988da2b077f939eb2a78baa9935810918d2bf3f837bc74f52efa825
  [x86_64]=aa074fa8371a4f73fecbd16bd62c8b1945f23289e26414794f130d6ccdf8e39c
)
[ -n "${SHA256[$TC_HOST]:-}" ] || die "no Arm toolchain build for host $(uname -m)"
DEST="$WORK/toolchain"
[ -x "$DEST/$TC_NAME/bin/arm-none-linux-gnueabihf-g++" ] && { echo "already present: $DEST/$TC_NAME"; exit 0; }
mkdir -p "$DEST"
URL="https://developer.arm.com/-/media/Files/downloads/gnu-a/10.3-2021.07/binrel/$TC_NAME.tar.xz"
echo "downloading $URL"
curl -fL --retry 3 -o "$DEST/$TC_NAME.tar.xz.part" "$URL"
echo "${SHA256[$TC_HOST]}  $DEST/$TC_NAME.tar.xz.part" | sha256sum -c -
tar -C "$DEST" -xJf "$DEST/$TC_NAME.tar.xz.part"
rm "$DEST/$TC_NAME.tar.xz.part"
echo "installed $DEST/$TC_NAME"
