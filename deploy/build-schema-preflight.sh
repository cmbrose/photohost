#!/bin/sh
set -eu
if [ "$#" -ne 1 ]; then
    echo "usage: build-schema-preflight.sh <output-file>" >&2
    exit 2
fi
source_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "${CC:-cc}" -std=c11 -O2 -Wall -Wextra -Werror \
    -D_FORTIFY_SOURCE=2 -fstack-protector-strong -fPIE -pie \
    -Wl,-z,relro,-z,now -o "$1" "$source_dir/schema-preflight.c" -ldl
