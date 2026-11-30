#!/usr/bin/env bash
# Build the ARM binaries and stage them into firmware chroots.
#   ./build.sh               stage into every configured chroot that exists
#   ./build.sh CHROOT...     stage into these
# Binaries (work/out):
#   bread-harness  test app: the cellshock runtime + src/harness.cpp
#   bread-sdk-harness  test app on the Bread SDK (app.h), with a widget root: src/sdk-harness.c
#   audiostub      stand-in for com.humanware.service.audioserver
#   injectseq      sends hwcommon.key_event onKeyEvent sequences
#   injectsweep    sweeps onKeyEvent codes (key-encoding discovery)
# Also staged: chroot/services.sh and chroot/debug-services.sh as /services.sh etc.
#
# The runtime links dynamically against the firmware's libstdc++ 6.0.24: it carries
# hidden shims for the few newer libsupc++ symbols, so -static-libstdc++ would collide
# with them. The build fails if any symbol version is newer than the firmware provides
# (GLIBC 2.26 / GLIBCXX_3.4.24).
set -euo pipefail
. "$(dirname "$0")/scripts/lib.sh"
require_cellshock
# The runtime under test: cellshock's snapshot, or BREAD_SDK_RUNTIME (a bread-sdk checkout's
# runtime/source) to try a change there first.
RUNTIME="${BREAD_SDK_RUNTIME:-$CELLSHOCK/runtime/bread-app-runtime/source}"
[ -x "$TOOLCHAIN/bin/arm-none-linux-gnueabihf-g++" ] || die "no toolchain at $TOOLCHAIN (run scripts/fetch-toolchain.sh)"
CC="$TOOLCHAIN/bin/arm-none-linux-gnueabihf-gcc"
CXX="$TOOLCHAIN/bin/arm-none-linux-gnueabihf-g++"
READELF="$TOOLCHAIN/bin/arm-none-linux-gnueabihf-readelf"
ARCH=(-march=armv7-a -mtune=cortex-a5 -mfpu=vfpv4-d16 -mfloat-abi=hard)

if [ $# -gt 0 ]; then TARGETS=("$@")
else TARGETS=(); for v in $FIRMWARES; do c=$(chroot_for "$v"); [ -d "$c/usr/lib" ] && TARGETS+=("$c"); done
fi
[ ${#TARGETS[@]} -gt 0 ] || die "no chroots to stage into (run scripts/setup-chroot.sh)"

echo "== bread-harness"
"$CXX" "${ARCH[@]}" -O1 -g -std=c++17 -fPIC -Wno-psabi -I"$RUNTIME" \
  "$RUNTIME/native_runtime.cpp" "$RUNTIME/native_keys.cpp" "$BREAD_UITEST/src/harness.cpp" \
  -ldl -lpthread -o "$OUT/bread-harness"
# libdbus headers: the host's <dbus/dbus.h> (needs its dbus development headers) with our
# 32-bit dbus-arch-deps.h first on the path. translation.c loads libdbus at run time.
DBUS_INC=$(pkg-config --cflags-only-I dbus-1 2>/dev/null | tr ' ' '\n' | grep -m1 'dbus-1.0$' || echo -I/usr/include/dbus-1.0)
echo "== bread-sdk-harness"
# The SDK's C sources: picker.c and device.c from bread-app-runtime 0.4-2 and 0.4-3, where the
# runtime has them.
SDK_OBJECTS=()
for f in app view translation picker device; do
  [ -f "$RUNTIME/$f.c" ] || continue
  "$CC" "${ARCH[@]}" -O1 -g -std=gnu11 -fPIC -I"$RUNTIME" -I"$BREAD_UITEST/src/include" "$DBUS_INC" \
    -c "$RUNTIME/$f.c" -o "$OUT/sdk-$f.o"
  SDK_OBJECTS+=("$OUT/sdk-$f.o")
done
"$CC" "${ARCH[@]}" -O1 -g -std=gnu11 -I"$RUNTIME" -c "$BREAD_UITEST/src/sdk-harness.c" -o "$OUT/sdk-harness.o"
"$CXX" "${ARCH[@]}" -O1 -g -std=c++17 -fPIC -Wno-psabi -I"$RUNTIME" \
  "$RUNTIME/native_runtime.cpp" "$RUNTIME/native_keys.cpp" "${SDK_OBJECTS[@]}" \
  "$OUT/sdk-harness.o" -ldl -lpthread -o "$OUT/bread-sdk-harness"
# CXXABI_1.3.9 is below the regex's range on purpose: libstdc++ 6.0.24 provides it.
BAD=$(for b in bread-harness bread-sdk-harness; do "$READELF" --dyn-syms -W "$OUT/$b"; done \
  | grep -oE 'GLIBCXX_3\.4\.(2[5-9]|[3-9][0-9])|GLIBC_2\.(2[7-9]|[3-9][0-9])|CXXABI_1\.3\.(1[0-9])' \
  | sort -u || true)
[ -z "$BAD" ] || die "symbol versions newer than the firmware provides: $BAD"

# libdbus tools: host <dbus/dbus.h> (needs the host's dbus development headers), our
# 32-bit dbus-arch-deps.h first on the path, and the firmware's libdbus-1 to link.
DBUS=(-I"$BREAD_UITEST/src/include" "$DBUS_INC"
      -L"${TARGETS[0]}/usr/lib" -Wl,-rpath-link,"${TARGETS[0]}/usr/lib" -Wl,--allow-shlib-undefined -ldbus-1)
for tool in audiostub injectseq injectsweep; do
  echo "== $tool"
  "$CC" "${ARCH[@]}" -O1 -pthread "$BREAD_UITEST/src/$tool.c" "${DBUS[@]}" -o "$OUT/$tool"
done

# Copy-then-rename: overwriting a running binary in place corrupts its mapped code.
stage() {  # source chroot destination mode
  sudo install -m "$4" "$1" "$2$3.new"; sudo mv -f "$2$3.new" "$2$3"
}
for c in "${TARGETS[@]}"; do
  for b in bread-harness bread-sdk-harness audiostub injectseq injectsweep; do stage "$OUT/$b" "$c" "/usr/bin/$b" 755; done
  for s in services.sh debug-services.sh; do stage "$BREAD_UITEST/chroot/$s" "$c" "/$s" 755; done
  echo "staged into $c"
done
