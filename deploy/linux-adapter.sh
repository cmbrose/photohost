#!/bin/bash
# Loaded only with a live inherited native admission lease. WSL defaults stay in the callers.
native_guard() {
    python3 "${PHOTOHOST_NATIVE_TOOL:?}" _guard
}

docker() {
    native_guard || return
    command docker "$@"
}

native_intent() {
    python3 "${PHOTOHOST_NATIVE_TOOL:?}" _intent "$1" "$2"
}

native_compose_file() {
    local file=$root/run/native/compose/$1.json
    [[ -f $file && ! -L $file && $(stat -c '%u:%a:%h' "$file") == 0:600:1 ]] ||
        die "Render the protected native Compose configuration before starting"
    export COMPOSE_FILE=$file COMPOSE_PROJECT_NAME=photohost
    unset COMPOSE_PROFILES
}
