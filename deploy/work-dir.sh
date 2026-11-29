#!/bin/sh
# Prints a directory on the owner's D: drive for experiments and other agent-generated data, creating it if
# needed. It refuses rather than fall back to the C:-backed distro disk, for example when D: is not mounted
# and /mnt/d is only an empty directory on that disk.
set -eu
root=${PHOTOHOST_WORK_ROOT:-/mnt/d/PhotoHost/work}
name=${1-}
case $name in
    '' | .* | *[!A-Za-z0-9._-]*)
        echo "usage: work-dir.sh <name>: letters, digits, '.', '_' and '-', not starting with '.'" >&2
        exit 2 ;;
esac
if [ ! -f "$root/.photohost-work-root" ] || [ "$(stat -c %d "$root")" = "$(stat -c %d /)" ]; then
    echo "work-dir.sh: $root is not the D: work root; not writing experiment data to C:" >&2
    exit 1
fi
mkdir -p "$root/$name"
printf '%s\n' "$root/$name"
