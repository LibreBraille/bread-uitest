#!/bin/bash
# Start the firmware services the UI needs, inside the chroot (run via bread-ns.sh).
# Daemons are started with setsid and outlive this script. Idempotent.
#   dbus-daemon         --nofork under setsid (--fork dies under qemu-user)
#   audiostub           stand-in audioserver; the UI refresh path needs it to answer
#   PowerManagerService settings backend (crashes without a real EEPROM; not required)
#   baker               app registration / focus
#   BrailleTranslator   text -> braille cells
set +e
export PATH=/usr/bin:/usr/sbin:/bin:/sbin DAEMONIZE_APPS=1
mkdir -p /run/dbus /var/run/dbus /tmp /run/bread-boot
# The UI's message catalogs (gettext domain "br") are bound to /tmp/localization; on the device
# a boot service copies the current language's catalogs there from /usr/share/locale/bread.
[ -d /tmp/localization/en ] || { mkdir -p /tmp/localization && cp -r /usr/share/locale/bread/en /tmp/localization/; }
[ -s /etc/machine-id ] || dbus-uuidgen --ensure=/etc/machine-id
bus() { dbus-send --system --print-reply --dest=org.freedesktop.DBus /org/freedesktop/DBus "org.freedesktop.DBus.$1" 2>/dev/null; }
SOCK=/var/run/dbus/system_bus_socket
if ! bus GetId >/dev/null; then
  rm -f "$SOCK"                                  # left behind by a killed daemon
  setsid dbus-daemon --system --nofork --nopidfile >/tmp/dbus.log 2>&1 &
  for i in $(seq 1 60); do bus GetId >/dev/null && break; sleep 0.5; done
fi
have() { bus ListNames | grep -q "\"$1\""; }
start() {  # binary bus-name
  have "$2" || { setsid "$1" >"/tmp/$1.log" 2>&1 & }
  for i in $(seq 1 120); do have "$2" && { echo "[services] $2"; return; }; sleep 0.5; done
  echo "[services] WARNING: $2 did not appear (see /tmp/$1.log)"
}
have com.humanware.service.audioserver || { setsid audiostub >/tmp/audiostub.log 2>&1 & }
have com.humanware.service.powermanager || { setsid PowerManagerService >/tmp/PowerManagerService.log 2>&1 & }
start baker com.humanware.service.baker
start BrailleTranslator com.humanware.service.brailletranslator
echo "[services] READY"
