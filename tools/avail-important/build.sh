#!/bin/sh
# Builds bin/avail-important from main.swift (swiftc -O). Run it on a Mac that has Xcode or the Command Line
# Tools; the binary it makes runs on any Apple-silicon Mac without them. fleet/diskfree.py falls back to
# `df`'s figure wherever the binary is missing or cannot run, so nothing else has to be done there.
#
#   tools/avail-important/build.sh            build over bin/avail-important
#   tools/avail-important/build.sh OUT        build somewhere else (to try it first)
set -eu
here=$(cd "$(dirname "$0")" && pwd)
out=${1:-"$here/../../bin/avail-important"}
# Without developer tools /usr/bin/swiftc is the stub that opens an install window: ask quietly first.
if ! /usr/bin/xcode-select -p >/dev/null 2>&1; then
  echo "avail-important: no Swift compiler on this Mac (xcode-select -p finds no developer tools); $out is left as it is" >&2
  exit 1
fi
# Built beside its destination, then moved into place: a failed build leaves the old binary whole.
work=$(/usr/bin/mktemp -d "${TMPDIR:-/tmp}/avail-important.XXXXXX")
/usr/bin/swiftc -O -o "$work/avail-important" "$here/main.swift"
/bin/mv "$work/avail-important" "$out"
/bin/rmdir "$work"
echo "built $out"
