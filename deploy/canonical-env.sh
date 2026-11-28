#!/bin/bash
# Caller supplies the dedicated root; never evaluate dotenv as shell.
protected_dir() {
    local mode
    [[ -d $1 && ! -L $1 && $(stat -c %u "$1") == 0 ]] || return 1
    mode=$(stat -c %a "$1") && (( (8#$mode & 0022) == 0 ))
}

validate_env() {
    local file=$1 line key value seen=' ' hosts_pattern='^[][A-Za-z0-9_.,:-]+$'
    [[ ! -L $file && -f $file && $(stat -c '%u:%a:%h' "$file") == 0:600:1 &&
       $(stat -c %s "$file") -le 8192 ]] || return 1
    while IFS= read -r line || [[ -n $line ]]; do
        [[ $line =~ ^[[:space:]]*(#.*)?$ ]] && continue
        [[ $line == *=* ]] || return 1
        key=${line%%=*}; value=${line#*=}
        [[ $seen != *" $key "* ]] || return 1
        seen+="$key "
        case "$key" in
            PHOTOHOST_ALLOWED_HOSTS|PHOTOHOST_BIND) [[ $value =~ $hosts_pattern ]] || return 1 ;;
            PHOTOHOST_TZ) [[ $value =~ ^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$ ]] || return 1 ;;
            PHOTOHOST_CLIENT_ID) [[ $value =~ ^[A-Za-z0-9-]*$ ]] || return 1 ;;
            PHOTOHOST_PORT) [[ $value =~ ^[0-9]{1,5}$ ]] && (( 10#$value >= 1 && 10#$value <= 65535 )) || return 1 ;;
            PHOTOHOST_WORKER_CPUS) [[ $value =~ ^[0-9]+([.][0-9]+)?$ ]] || return 1 ;;
            PHOTOHOST_WORKER_MEMORY) [[ $value =~ ^[0-9]+[kKmMgG]?$ ]] || return 1 ;;
            *) return 1 ;;
        esac
    done < "$file"
}

prepare_env() {
    local file=$root/.env project=photohost svc cid image tmp
    local -a ids=()
    if [[ -e $file || -L $file ]]; then
        validate_env "$file" || die "Unsafe or unsupported canonical .env; nothing imported"
        return
    fi
    [[ ! -L $root/app && -d $root/app ]] || die "Canonical .env missing. Restore it from a trusted source"
    # No Compose parse, legacy scripts, network, Docker socket or writable host
    # mount in the attestor. Inspect only identified, running project containers.
    for svc in api worker sync web; do
        cid=$(docker ps -q --no-trunc --filter "label=com.docker.compose.project=$project" \
            --filter "label=com.docker.compose.service=$svc" --filter label=com.docker.compose.oneoff=False)
        [[ $cid =~ ^[0-9a-f]{64}$ ]] || die "Cannot uniquely identify legacy $svc; supply a trusted canonical .env"
        ids+=("$cid")
    done
    image=$(awk '$1=="FROM" && $3=="AS" && $4=="runtime" {print $2}' Dockerfile)
    [[ $image =~ ^python:[[:alnum:]._-]+@sha256:[0-9a-f]{64}$ ]] || die "No digest-pinned Python attestation runtime"
    tmp=$(mktemp "$root/.adopt-env.XXXXXX")
    if ! docker inspect "${ids[@]}" | docker run --pull never --rm -i --network none --read-only --cap-drop ALL \
        --security-opt no-new-privileges --pids-limit 16 --memory 64m --user 0:0 -w / \
        --mount "type=bind,src=$root/app,dst=/legacy,readonly" \
        --mount "type=bind,src=$PWD/deploy/adopt_env.py,dst=/attest.py,readonly" \
        --entrypoint /usr/local/bin/python "$image" -ISB /attest.py "$project" "${PHOTOHOST_TAILSCALE_HOST:-}" > "$tmp" ||
        ! validate_env "$tmp"; then
        rm -- "$tmp"
        die "Legacy configuration not attested; prior services untouched. See README for recovery"
    fi
    ln -T "$tmp" "$file" && rm -- "$tmp"
}

if [[ ${BASH_SOURCE[0]} == "$0" ]]; then
    set -euo pipefail
    root=/srv/photohost
    [[ ${WSL_DISTRO_NAME:-} == photohost ]] && protected_dir "$root" || exit 1
    exec 9>>"$root/deploy.lock"
    flock -w 900 9
    validate_env "$root/.env" || { echo "A protected canonical PhotoHost .env is required" >&2; exit 1; }
    [[ $1 == validate ]] && exit 0
    [[ $1 == add-lan-host && $2 =~ ^[0-9.]+$ ]] || exit 2
    hosts=$(sed -n 's/^PHOTOHOST_ALLOWED_HOSTS=//p' "$root/.env")
    hosts=${hosts:-localhost,127.0.0.1,::1}
    if [[ ,$hosts, != *",$2,"* ]]; then
        tmp=$(mktemp "$root/.lan-env.XXXXXX")
        trap 'rm -f -- "$tmp"' EXIT
        sed '/^PHOTOHOST_ALLOWED_HOSTS=/d' "$root/.env" > "$tmp"
        printf '\nPHOTOHOST_ALLOWED_HOSTS=%s,%s\n' "$hosts" "$2" >> "$tmp"
        validate_env "$tmp" && mv -T "$tmp" "$root/.env"
    fi
fi
