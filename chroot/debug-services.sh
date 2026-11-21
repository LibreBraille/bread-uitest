#!/bin/bash
# Like services.sh, but one service runs non-daemonized under qemu's gdbstub, and the
# services after it start only once it has registered (i.e. after the debugger let it run).
#   debug-services.sh [SERVICE [PORT]]   SERVICE: PowerManagerService | baker | BrailleTranslator
# Launch:  ./bread-ns.sh --host-net [--eeprom F] --capture F CHROOT --shell '/debug-services.sh baker 1234'
# Attach:  scripts/gdb-attach.sh CHROOT 1234
set +e
export PATH=/usr/bin:/usr/sbin:/bin:/sbin DAEMONIZE_APPS=1
TARGET=${1:-PowerManagerService} PORT=${2:-1234}
declare -A NAME=([PowerManagerService]=com.humanware.service.powermanager
                 [baker]=com.humanware.service.baker
                 [BrailleTranslator]=com.humanware.service.brailletranslator)
[ -n "${NAME[$TARGET]}" ] || { echo "unknown service $TARGET"; exit 2; }
mkdir -p /run/dbus /var/run/dbus /tmp /run/bread-boot
bus() { dbus-send --system --print-reply --dest=org.freedesktop.DBus /org/freedesktop/DBus "org.freedesktop.DBus.$1" 2>/dev/null; }
if ! bus GetId >/dev/null; then
  rm -f /var/run/dbus/system_bus_socket
  setsid dbus-daemon --system --nofork --nopidfile >/tmp/dbus.log 2>&1 &
  for i in $(seq 1 60); do bus GetId >/dev/null && break; sleep 0.5; done
fi
have() { bus ListNames | grep -q "\"$1\""; }
setsid audiostub >/tmp/audiostub.log 2>&1 &
for svc in PowerManagerService baker BrailleTranslator; do
  if [ "$svc" = "$TARGET" ]; then
    # DAEMONIZE_APPS would fork the service away from the debugger; busybox env lacks -u.
    setsid /bin/sh -c "unset DAEMONIZE_APPS; export QEMU_GDB=$PORT; exec $svc" >"/tmp/$svc.log" 2>&1 &
    echo "[debug] $svc waiting for gdb on :$PORT"
    for i in $(seq 1 1200); do have "${NAME[$svc]}" && break; sleep 0.5; done
  else
    setsid "$svc" >"/tmp/$svc.log" 2>&1 &
    for i in $(seq 1 120); do have "${NAME[$svc]}" && break; sleep 0.5; done
  fi
  echo "[debug] $svc up"
done
