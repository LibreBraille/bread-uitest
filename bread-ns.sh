#!/bin/bash
# Run a program inside a firmware chroot, isolated from the host.
#
#   bread-ns.sh [--eeprom FILE] [--capture FILE] [--host-net] CHROOT --shell 'COMMAND'
#   bread-ns.sh [--eeprom FILE] [--capture FILE] [--host-net] CHROOT -- PROGRAM ARGS...
#
# Everything runs in a private mount namespace and (unless --host-net) a private
# network namespace, so nothing done here is visible to the host or persists:
#   /proc, /sys  mounted read-only: the firmware services run as root and would
#                otherwise be able to change host power and kernel settings
#   /dev         a private tmpfs with only null, zero, full, random, urandom, tty,
#                a private devpts and shm. No host input devices.
#   /mnt/user    a private tmpfs with userdata/ and its documents/, the internal memory apps' files go in (empty
#                each run)
#   --capture    a host file that every frame written to /dev/brailledisplay is appended to,
#                in the order written (the firmware's, and a surface app's own).
#   --eeprom     the image at /sys/bus/nvmem/devices/0-00500/nvmem (namespace-local)
#   --host-net   share the host network (needed to reach qemu's gdbstub)
# The chroot needs no mounts of its own; scripts/setup-chroot.sh creates none.
set -euo pipefail

if [ -z "${BREAD_NS_INNER:-}" ]; then
  net=--net
  for arg; do [ "$arg" = --host-net ] && net=; [ "$arg" = -- ] || [ "$arg" = --shell ] && break; done
  exec sudo BREAD_NS_INNER=1 unshare --mount --propagation private $net -- "$0" "$@"
fi

EEPROM= CAPTURE=
while [ $# -gt 0 ]; do
  case "$1" in
    --eeprom) EEPROM=$2; shift 2 ;;
    --capture) CAPTURE=$2; shift 2 ;;
    --host-net) shift ;;
    *) break ;;
  esac
done
[ $# -ge 3 ] || { echo "usage: see header of $0" >&2; exit 2; }
C=$(realpath "$1"); MODE=$2; shift 2
[ -x "$C/usr/bin/qemu-arm-static" ] || { echo "$C is not a bread-uitest chroot" >&2; exit 2; }

mount -t proc -o ro,nosuid,nodev,noexec bread-proc "$C/proc"
mount -t sysfs -o ro,nosuid,nodev,noexec bread-sys "$C/sys"
mount -t tmpfs -o mode=0755,nosuid bread-dev "$C/dev"
for n in null zero full random urandom tty; do
  : > "$C/dev/$n"; mount --bind "/dev/$n" "$C/dev/$n"
done
mkdir -p "$C/dev/pts" "$C/dev/shm" "$C/dev/input"
mount -t devpts -o newinstance,ptmxmode=0666 bread-pts "$C/dev/pts"
ln -s pts/ptmx "$C/dev/ptmx"
mount -t tmpfs -o nosuid,nodev bread-shm "$C/dev/shm"
mkdir -p "$C/mnt/user"
mount -t tmpfs -o mode=0755,nosuid,nodev bread-user "$C/mnt/user"
mkdir -m 0777 "$C/mnt/user/userdata" "$C/mnt/user/userdata/documents"
reader=
if [ -n "$CAPTURE" ]; then
  # A FIFO that a reader appends to the capture, not the capture file itself: the firmware and a
  # surface app each open the display O_WRONLY without O_APPEND, so in a plain file each would
  # write at its own offset and the newest frame would not be the file's last. Writes of up to
  # PIPE_BUF bytes are atomic, so frames from the two never interleave. Opened read-write, the
  # reader sees no end of file between writers.
  mkfifo -m 0666 "$C/dev/brailledisplay"
  cat 0<>"$C/dev/brailledisplay" >>"$CAPTURE" & reader=$!
fi
if [ -n "$EEPROM" ]; then
  [ -d "$C/sys/bus/nvmem/devices" ] ||
    { echo "host kernel has no /sys/bus/nvmem; run without --eeprom" >&2; exit 1; }
  mount -t tmpfs bread-nvmem "$C/sys/bus/nvmem/devices"
  mkdir "$C/sys/bus/nvmem/devices/0-00500"
  cp "$EEPROM" "$C/sys/bus/nvmem/devices/0-00500/nvmem"
fi

case "$MODE" in
  --shell) set -- chroot "$C" /usr/bin/qemu-arm-static /bin/bash -lc "$1" ;;
  --) set -- chroot "$C" /usr/bin/qemu-arm-static "$@" ;;
  *) echo "expected --shell or --" >&2; exit 2 ;;
esac
[ -n "$reader" ] || exec "$@"
# Keep the capture reader only as long as the command (stopped with kill -9 like any process in
# the chroot), then stop it too.
"$@" 0<&0 & child=$!
trap 'kill "$child" 2>/dev/null' INT TERM HUP
status=0; wait "$child" || status=$?
kill "$reader" 2>/dev/null || :
exit "$status"
