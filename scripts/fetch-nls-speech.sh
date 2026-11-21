#!/bin/bash
# Copy nls-speech's capture adapter from an NLS eReader that has the package installed, for
# the nls-speech scenario. The device needs no extra tools (cat, sha256sum).
#   scripts/fetch-nls-speech.sh root@DEVICE
# The adapter is an Openbread package's binary: it goes under work/nls-speech/ (gitignored)
# and is checked against the package's own SHA256SUMS. Never commit it.
set -euo pipefail
. "$(dirname "$0")/lib.sh"
HOST=${1:?usage: $0 root@DEVICE}
DEST=$WORK/nls-speech
mkdir -p "$DEST"
NAME=$(ssh "$HOST" 'cd /opt/lib/nls-speech && ls adapter-*.so' | head -1)
case "$NAME" in adapter-*.so) ;; *) echo "no nls-speech adapter on $HOST" >&2; exit 1 ;; esac
WANT=$(ssh "$HOST" "awk '\$2 == \"opt/lib/nls-speech/$NAME\" { print \$1 }' /opt/lib/nls-speech/SHA256SUMS")
ssh "$HOST" "cat /opt/lib/nls-speech/$NAME" > "$DEST/$NAME.part"
GOT=$(sha256sum "$DEST/$NAME.part" | cut -d' ' -f1)
[ -n "$WANT" ] && [ "$GOT" = "$WANT" ] || { rm -f "$DEST/$NAME.part"; echo "checksum mismatch for $NAME" >&2; exit 1; }
mv "$DEST/$NAME.part" "$DEST/$NAME"
echo "saved $DEST/$NAME (sha256 matches the package)"
