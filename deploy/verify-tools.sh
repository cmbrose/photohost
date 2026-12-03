#!/bin/sh
# Export the committed schema checker and the pinned compiler image's Git for offline fixtures.
set -eu
out=$1
mkdir -p "$out/compiler" "$out/git"
export TMPDIR="$out/compiler"
sh "$(dirname "$0")/build-schema-preflight.sh" "$out/check"
"$out/check" --self-test
cp /usr/bin/git "$out/git/git"
chmod 0555 "$out/git/git"
cp -a /usr/lib/git-core "$out/git/core"
cp -a /usr/share/git-core "$out/git/share"
