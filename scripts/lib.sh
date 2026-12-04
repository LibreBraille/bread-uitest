# Shared configuration for bread-uitest scripts (sourced, not run).
#
# Settings come from local.conf in the repository root (gitignored): plain
# KEY=VALUE lines, no shell code, because uitest.py reads the same file.
#   LEAVEN=/path/to/leaven            Leaven checkout providing bread-boot
#   BREAD_SDK=/path/to/bread-sdk      bread-sdk checkout providing the runtime
#   FIRMWARES="3.1.0 3.0.1 2.6.0"           firmware versions to test
#   CHROOT_3_1_0=/path/to/chroot      per-version chroot (default work/chroot/VERSION)
#   EEPROM=/path/to/eeprom.bin        device EEPROM image (optional; see README)
#   TOOLCHAIN=/path/to/gcc-arm-...    Arm GCC (default work/toolchain/<host build>)

BREAD_UITEST=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
WORK="$BREAD_UITEST/work"
OUT="$WORK/out"
if [ -f "$BREAD_UITEST/local.conf" ]; then
  while IFS='=' read -r key value; do
    case "$key" in ''|\#*) continue ;; esac
    value=${value%\"}; value=${value#\"}
    printf -v "$key" '%s' "$value"
  done < "$BREAD_UITEST/local.conf"
fi
: "${FIRMWARES:=3.1.0 3.0.1 2.6.0}"
: "${EEPROM:=}"
case "$(uname -m)" in
  aarch64|arm64) TC_HOST=aarch64 ;;
  x86_64|amd64)  TC_HOST=x86_64 ;;
  *)             TC_HOST=unsupported ;;
esac
TC_NAME="gcc-arm-10.3-2021.07-$TC_HOST-arm-none-linux-gnueabihf"
: "${TOOLCHAIN:=$WORK/toolchain/$TC_NAME}"
mkdir -p "$OUT"

die() { echo "error: $*" >&2; exit 1; }

require_leaven() {
  [ -n "${LEAVEN:-}" ] || die "set LEAVEN in local.conf to a Leaven checkout"
  [ -f "$LEAVEN/src/boot/bread-boot" ] || die "$LEAVEN does not look like a Leaven checkout"
}
require_bread_sdk() {
  [ -n "${BREAD_SDK:-}" ] || die "set BREAD_SDK in local.conf to a bread-sdk checkout"
  [ -f "$BREAD_SDK/runtime/source/native_runtime.cpp" ] ||
    die "$BREAD_SDK does not look like a bread-sdk checkout"
}

chroot_for() {  # VERSION -> chroot directory
  local var="CHROOT_${1//./_}"
  echo "${!var:-$WORK/chroot/$1}"
}

# Kill every process whose root is CHROOT (they run in private mount namespaces,
# so match on /proc/PID/root rather than on mounts).
stop_chroot() {
  sudo python3 - "$1" <<'PY'
import os, signal, sys
root = os.path.realpath(sys.argv[1])
for p in os.listdir('/proc'):
    if p.isdigit():
        try:
            if os.readlink(f'/proc/{p}/root') == root:
                os.kill(int(p), signal.SIGKILL)
        except OSError:
            pass
PY
}
