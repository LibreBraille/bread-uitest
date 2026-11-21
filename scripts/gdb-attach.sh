#!/bin/bash
# Attach host gdb to a service started by chroot/debug-services.sh and stop at its
# first SIGSEGV, printing registers, the faulting code and the library map.
#   scripts/gdb-attach.sh CHROOT [PORT]
# Notes: the firmware's crash-handler "backtrace" shows the handler itself, not the
# fault, so catch the signal here instead. SIGILL is OpenSSL probing CPU features.
set -euo pipefail
CHROOT=$(realpath "$1"); PORT=${2:-1234}
exec gdb -batch -nx \
  -ex 'set pagination off' -ex 'set debuginfod enabled off' -ex 'set architecture arm' \
  -ex "set sysroot $CHROOT" \
  -ex 'handle SIGSEGV stop print nopass' -ex 'handle SIGILL nostop noprint pass' \
  -ex 'handle SIGPIPE nostop noprint pass' -ex 'handle SIGUSR1 nostop noprint pass' \
  -ex 'handle SIGUSR2 nostop noprint pass' \
  -ex "target remote 127.0.0.1:$PORT" -ex continue \
  -ex 'info registers r0 r1 r2 r3 r4 r5 r6 r7 sp lr pc' -ex 'x/12i $pc-20' \
  -ex 'info sharedlibrary'
