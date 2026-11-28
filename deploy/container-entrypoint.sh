#!/bin/sh
set -eu
exec nice -n 15 ionice -c 2 -n 7 "$@"
