#!/bin/bash
# Maintenance page support. Sourced by start.sh; also run directly by Set-PhotoHostMaintenance.ps1:
#   unavailable.sh set <base64-message> <until-utc|-->   write an owner notice
#   unavailable.sh clear                                  remove the notice
# The ingress container serves this directory read-only, so files are replaced atomically and the
# container never needs recreating to pick up a change.
#
# Sourced, the directory follows start.sh's own $root, so a rehearsal with a synthetic root never touches the
# live one; there is deliberately no other override. Run directly, it is always the live ingress.
if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    unavailable_dir=/srv/photohost/run/ingress/unavailable
elif [[ -n ${root:-} ]]; then
    unavailable_dir=$root/run/ingress/unavailable
else
    echo "unavailable.sh must be sourced after root is set" >&2
    return 1
fi

# Copies the page and its scripts into the served directory, leaving notice.json alone.
unavailable_install_assets() {
    local source=$1 file name tmp
    install -d -m 0755 "$unavailable_dir"
    for file in "$source"/*; do
        [[ -f $file ]] || continue
        tmp=$(mktemp "$unavailable_dir/.install.XXXXXX") || return 1
        install -m 0644 "$file" "$tmp" && mv -f -- "$tmp" "$unavailable_dir/${file##*/}" || { rm -f -- "$tmp"; return 1; }
    done
    for file in "$unavailable_dir"/*; do
        name=${file##*/}
        [[ -f $file && $name != notice.json && ! -e $source/$name ]] && rm -f -- "$file"
    done
    return 0
}

# message: 1-200 characters, no control characters. until: UTC ISO 8601 (yyyy-mm-ddThh:mm:ssZ) or empty.
unavailable_notice_write() {
    local message=$1 until=${2:-} set_by=${3:-owner} since until_json=null json tmp
    [[ -n $message && ${#message} -le 200 && $message != *[[:cntrl:]]* ]] || { echo "Invalid maintenance message" >&2; return 1; }
    [[ -z $until || $until =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] || { echo "Invalid end time" >&2; return 1; }
    [[ $set_by == start || $set_by == owner ]] || return 1
    [[ -z $until ]] || until_json=\"$until\"
    since=$(date -u +%FT%TZ)
    message=${message//\\/\\\\}
    message=${message//\"/\\\"}
    json=$(printf '{"kind":"maintenance","message":"%s","since":"%s","until":%s,"set_by":"%s"}' \
        "$message" "$since" "$until_json" "$set_by")
    tmp=$(mktemp "$unavailable_dir/.notice.XXXXXX") || return 1
    printf '%s\n' "$json" > "$tmp" && chmod 0644 "$tmp" && mv -f -- "$tmp" "$unavailable_dir/notice.json" || { rm -f -- "$tmp"; return 1; }
}

unavailable_notice_clear() {
    rm -f -- "$unavailable_dir/notice.json"
}

# True while a notice the owner wrote is still worth showing (same freshness rule as the page).
unavailable_owner_notice_active() {
    local file=$unavailable_dir/notice.json until since
    [[ -f $file ]] && grep -q '"set_by":"owner"' "$file" || return 1
    until=$(sed -n 's/.*"until":"\([^"]*\)".*/\1/p' "$file")
    since=$(sed -n 's/.*"since":"\([^"]*\)".*/\1/p' "$file")
    if [[ -n $until ]]; then
        [[ $until > $(date -u -d '1 hour ago' +%FT%TZ) ]]
    else
        [[ $since > $(date -u -d '24 hours ago' +%FT%TZ) ]]
    fi
}

# Deploy notices never replace an owner's notice.
unavailable_notice_default() {
    case $1 in
        starting) set -- "PhotoHost is starting." ;;
        failed) set -- "The update did not finish. It is being fixed." ;;
        *) set -- "PhotoHost is being updated." ;;
    esac
    unavailable_owner_notice_active || unavailable_notice_write "$1" "" start
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    set -euo pipefail
    [[ ${WSL_DISTRO_NAME:-} == photohost ]] || { echo "Run only in the dedicated photohost distro" >&2; exit 1; }
    case ${1:-} in
        set)
            [[ -d $unavailable_dir ]] || { echo "The maintenance page is not installed yet; start a release that includes it first" >&2; exit 1; }
            message=$(printf '%s' "${2:?Missing message}" | base64 -d) || { echo "Invalid message encoding" >&2; exit 1; }
            until=${3:--}
            [[ $until != - ]] || until=
            unavailable_notice_write "$message" "$until" owner
            ;;
        clear) unavailable_notice_clear ;;
        *) echo "Usage: unavailable.sh set <base64-message> <until-utc|-> | clear" >&2; exit 2 ;;
    esac
fi
