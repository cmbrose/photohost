#!/bin/bash
# Resumes the already deployed PhotoHost after the WSL VM restarted, for example after a Windows
# reboot. Run as root in the photohost distro, from the immutable release directory, by the
# optional startup task (deploy/Start-PhotoHostOnBoot.ps1):
#   bash /srv/photohost/releases/<deployed-commit>/deploy/boot.sh <deployed-commit> [<originals path>|-]
# It only resumes: it never syncs, builds, migrates, recreates containers or switches the API slot
# (Start-PhotoHost.ps1 does those) and it holds deploy.lock for the whole run. Docker restores the
# unless-stopped containers itself; this script verifies storage and the actual WAL-aware
# migration state before starting Docker. A missing native checker refuses the cold start.
# Exit codes: 0 healthy; 1 refused or failed; 75 the deployed release changed; 76 the deploy lock
# stayed busy; 77 an unfinished maintenance start; 78 no containers to resume; 79 boot-hold present.
# PHOTOHOST_BOOT_{LOCK,DOCKER,READY,TAILNET}_WAIT and PHOTOHOST_BOOT_START_GRACE set the waits (seconds).
set -Eeuo pipefail
umask 022
root=/srv/photohost
reported=false
err_line= err_cmd=
log() {
    local line
    printf -v line '%s boot: %s' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"
    printf '%s\n' "$line"
    { printf '%s\n' "$line" >> "$root/logs/boot.log"; } 2>/dev/null || true
}
die() { reported=true; log "ERROR: $*"; exit 1; }
refuse() { local code=$1; shift; reported=true; log "$*"; exit "$code"; }
on_exit() {
    local rc=$?
    if (( rc != 0 )) && [[ $reported != true ]]; then
        log "ERROR: stopped unexpectedly (exit $rc) near line ${err_line:-?}: ${err_cmd:-unknown}"
    fi
}
trap 'err_line=$LINENO err_cmd=$BASH_COMMAND' ERR
trap on_exit EXIT

[[ ${WSL_DISTRO_NAME:-} == photohost && $EUID == 0 ]] ||
    { reported=true; echo "boot: run only as root in the dedicated photohost distro" >&2; exit 1; }
commit=${1:-}
[[ $commit =~ ^[0-9a-f]{40,64}$ ]] || die "Usage: boot.sh <deployed-commit> [<originals path>|-]"
storage=${2:--}
if [[ $storage == - ]]; then storage=; fi
path_re='^[A-Za-z]:(\\[A-Za-z0-9._-]+)+$'
[[ -z $storage || $storage =~ $path_re ]] || die "Invalid originals path"
lock_wait=${PHOTOHOST_BOOT_LOCK_WAIT:-600}
docker_wait=${PHOTOHOST_BOOT_DOCKER_WAIT:-90}
ready_wait=${PHOTOHOST_BOOT_READY_WAIT:-300}
tailnet_wait=${PHOTOHOST_BOOT_TAILNET_WAIT:-60}
start_grace=${PHOTOHOST_BOOT_START_GRACE:-15}
for seconds in "$lock_wait" "$docker_wait" "$ready_wait" "$tailnet_wait" "$start_grace"; do
    [[ $seconds =~ ^[0-9]{1,5}$ ]] || die "PHOTOHOST_BOOT_* waits must be whole seconds"
done
lock_wait=$((10#$lock_wait)) docker_wait=$((10#$docker_wait)) ready_wait=$((10#$ready_wait))
tailnet_wait=$((10#$tailnet_wait)) start_grace=$((10#$start_grace))

cd "$root/releases/$commit" 2>/dev/null || die "Release ${commit:0:12} is not installed"
[[ -f deploy/canonical-env.sh && -f deploy/handover.sh ]] || die "Release helper scripts are missing"
source deploy/canonical-env.sh
source deploy/handover.sh
protected_dir "$root" || die "PhotoHost root must be protected"
if [[ ! -d $root/logs ]]; then install -d -m 0755 "$root/logs"; fi
if [[ -f $root/logs/boot.log ]] && (( $(stat -c %s "$root/logs/boot.log") > 1048576 )); then
    mv -f -- "$root/logs/boot.log" "$root/logs/boot.log.1"
fi
log "Resuming release ${commit:0:12}"

# Nothing below may race a deploy or a start; hold the same lock they use for the whole run.
exec 9>>"$root/deploy.lock"
if ! flock -n 9; then
    log "Another deploy or start holds the deploy lock; waiting up to ${lock_wait}s"
    flock -w "$lock_wait" 9 || refuse 76 "The deploy lock stayed busy for ${lock_wait}s; try again"
fi
[[ ! -e $root/boot-hold ]] || refuse 79 "boot-hold exists; automatic start is disabled. Remove it to enable"
current=$(head -n1 "$root/deployed-commit" 2>/dev/null || true)
[[ $current == "$commit" ]] || refuse 75 "The deployed release is now '${current:0:64}', not ${commit:0:12}; retry"
validate_env "$root/.env" || die "The protected .env is missing or unsafe; not starting"
[[ ! -e $root/run/maintenance-required ]] ||
    refuse 77 "A maintenance start did not finish; run .\\deploy\\Start-PhotoHost.ps1 -Maintenance"
if [[ -f $root/pending ]]; then
    staged=$(head -n1 "$root/pending" 2>/dev/null || true)
    [[ $staged != "$commit" ]] || die "A start of this release was interrupted; run .\\deploy\\Start-PhotoHost.ps1"
    log "Release ${staged:0:12} is staged but not started; resuming the deployed release"
fi
active=$(readlink "$root/run/routing/active" 2>/dev/null || true)
[[ $active == api || $active == api-green ]] || die "The active API slot is unknown; run .\\deploy\\Start-PhotoHost.ps1"
compose=(docker compose --env-file "$root/.env")
tailscale=false
unset PHOTOHOST_TAILSCALE_HOST
if [[ -f $root/tailscale-hostname ]]; then
    IFS= read -r PHOTOHOST_TAILSCALE_HOST < "$root/tailscale-hostname" || true
    [[ $PHOTOHOST_TAILSCALE_HOST =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.ts\.net$ ]] ||
        die "Invalid Tailscale hostname"
    export PHOTOHOST_TAILSCALE_HOST
    compose+=(--profile tailscale)
    tailscale=true
fi

# The originals must be mounted and verified before dockerd exists: it restarts containers that
# bind that directory, and an unmounted directory would silently look like an empty library.
if [[ -f deploy/storage.sh ]]; then
    source deploy/storage.sh
    declare -F ensure_originals_storage >/dev/null || die "deploy/storage.sh does not define ensure_originals_storage"
    ensure_originals_storage "$storage"
elif [[ -e $root/storage.conf || -n $storage ]]; then
    die "This release cannot mount the configured originals storage; not starting"
fi

docker_ready() { timeout 10 docker info >/dev/null 2>&1; }
already_running=false
if docker_ready; then already_running=true; fi
# schema.lock is shared with operator migrations. Keep it through restoration; the daemon launcher
# closes fd 8 so it cannot retain this lock after boot exits.
exec 8>>"$root/run/schema.lock"
flock -s -w 30 8 || die "The schema lock is busy; no Docker or container starts attempted"
[[ -f deploy/schema-preflight.sh ]] || die "This release has no native schema preflight; no Docker start attempted"
source deploy/schema-preflight.sh
if ! check_boot_schema "$commit"; then
    if [[ $already_running == true ]]; then
        die "Schema preflight refused. Docker was already running and is left untouched; no additional workloads started"
    fi
    die "Schema preflight refused before cold Docker start; no daemon or workloads started by boot"
fi
log "Actual database migration state matches the deployed release (WAL-aware preflight)"
if [[ $already_running == true ]]; then
    log "Docker is already running"
else
    old_pid=$(cat "$root/run/docker.pid" 2>/dev/null || true)
    dockerd_pid=
    # A pidfile that survived the reboot may name an unrelated, reused process id.
    if [[ $old_pid =~ ^[0-9]+$ && $(cat "/proc/$old_pid/comm" 2>/dev/null || true) == dockerd ]]; then
        log "dockerd (pid $old_pid) is already starting; waiting for it"
    else
        rm -f -- "$root/run/docker.pid"
        if [[ -s $root/logs/docker.log ]]; then mv -f -- "$root/logs/docker.log" "$root/logs/docker.log.1"; fi
        log "Starting dockerd"
        start_dockerd
    fi
    deadline=$((SECONDS + docker_wait))
    until docker_ready; do
        if [[ -n $dockerd_pid ]] && ! kill -0 "$dockerd_pid" 2>/dev/null; then
            tail -n 10 "$root/logs/docker.log" 2>/dev/null | while IFS= read -r line; do log "  dockerd: $line"; done || true
            die "dockerd exited during startup (see $root/logs/docker.log)"
        fi
        (( SECONDS < deadline )) || die "Docker was not ready after ${docker_wait}s (see $root/logs/docker.log)"
        sleep 1
    done
fi
docker_up_at=$SECONDS

found=()
find_cids() { # all containers (any state) of one Compose service
    local out
    out=$(docker ps -a -q --no-trunc --filter label=com.docker.compose.project=photohost \
        --filter "label=com.docker.compose.service=$1" --filter label=com.docker.compose.oneoff=False) || return 1
    found=()
    if [[ -n $out ]]; then mapfile -t found <<< "$out"; fi
}
# running; stopped (left stopped on purpose: Docker never restarts those); restore-failed (Docker
# tried and failed, or never tried); busy (restarting, paused, removing); broken; missing.
container_state() {
    local out status error
    out=$(docker inspect --format '{{.State.Status}}|{{.State.Error}}' "$1" 2>/dev/null) || { echo missing; return 0; }
    status=${out%%|*} error=${out#*|}
    case $status in
        running) echo running ;;
        created) echo restore-failed ;;
        exited) if [[ -n $error ]]; then echo restore-failed; else echo stopped; fi ;;
        restarting | paused | removing) echo busy ;;
        *) echo broken ;;
    esac
}

declare -A cid_of=()
core_seen=false
for svc in web sync api api-green worker; do
    find_cids "$svc" || die "Cannot list the PhotoHost containers"
    if (( ${#found[@]} > 0 )); then core_seen=true; fi
done
[[ $core_seen == true ]] ||
    refuse 78 "No PhotoHost containers exist (Stop-PhotoHost or a Docker reset removes them); nothing to resume. Run .\\deploy\\Start-PhotoHost.ps1"
relay_svc=tailscale-relay ts_svc=tailscale
order=(web sync "$active" worker health-watch)
if [[ $tailscale == true ]]; then order+=("$relay_svc" "$ts_svc"); fi
for svc in "${order[@]}"; do
    find_cids "$svc" || die "Cannot list the PhotoHost containers"
    (( ${#found[@]} <= 1 )) || die "Several containers match service $svc; inspect before starting"
    if (( ${#found[@]} == 1 )); then
        [[ ${found[0]} =~ ^[0-9a-f]{64}$ ]] || die "Unexpected container id for $svc"
        cid_of[$svc]=${found[0]}
    elif [[ $svc == web || $svc == sync || $svc == "$active" || $svc == worker ]]; then
        die "Service $svc has no container; run .\\deploy\\Start-PhotoHost.ps1"
    else
        log "WARNING: optional service $svc has no container"
    fi
done

# Defense in depth: check again with the deployed image before explicitly retrying failed containers.
docker image inspect photohost:local >/dev/null 2>&1 ||
    die "The deployed image photohost:local is missing; run .\\deploy\\Start-PhotoHost.ps1"
rc=0
out=$(PHOTOHOST_RELEASE=$commit PHOTOHOST_IMAGE_TAG=local timeout 300 "${compose[@]}" run --rm --no-deps -T migrate \
    python -m contracts.migrate --check 2>&1 < /dev/null) || rc=$?
if (( rc != 0 )); then
    while IFS= read -r line; do log "  schema check: $line"; done < <(tail -n 8 <<< "$out")
    case $rc in
        42) die "The database is missing or behind this release; run .\\deploy\\Start-PhotoHost.ps1" ;;
        *) die "The database schema does not match the deployed code (check exited $rc); no explicit container starts attempted. Docker may already have restored containers; operator recovery is required" ;;
    esac
fi

local_ready() {
    local mapping
    mapping=$(docker port "${cid_of[web]}" 8080 2>/dev/null) || return 1
    mapping=${mapping%%$'\n'*}
    [[ $mapping =~ :([0-9]+)$ ]] || return 1
    check_http "http://127.0.0.1:${BASH_REMATCH[1]}" "$commit" 2>/dev/null
}
check_tailnet() {
    local status answer
    status=$(docker exec "${cid_of[$ts_svc]}" tailscale status --json --peers=false 2>/dev/null) || return 1
    [[ $status =~ \"BackendState\"[[:space:]]*:[[:space:]]*\"Running\" ]] || return 1
    answer=$(docker exec "${cid_of[$relay_svc]}" wget -ST3 -O- --header="Host: $PHOTOHOST_TAILSCALE_HOST" \
        http://127.0.0.1:8081/photos/api/ready 2>&1) || return 1
    [[ ${answer,,} == *"x-photohost-release: $commit"* && $answer == *'{"status":"ok"}'* ]]
}

declare -A attempts=() noted=()
deadline=$((SECONDS + ready_wait))
ready=false
while :; do
    settled=true
    for svc in "${order[@]}"; do
        cid=${cid_of[$svc]:-}
        [[ -n $cid ]] || continue
        case $(container_state "$cid") in
            running) ;;
            stopped)
                [[ $svc != web && $svc != "$active" ]] ||
                    die "$svc was stopped before the restart; run .\\deploy\\Start-PhotoHost.ps1"
                if [[ -z ${noted[$svc]:-} ]]; then noted[$svc]=1; log "$svc was stopped before the restart; leaving it stopped"; fi ;;
            restore-failed)
                settled=false
                # Docker retries nothing it failed to restore (for example the GPU was not ready yet).
                if (( SECONDS >= docker_up_at + start_grace && ${attempts[$svc]:-0} < 3 )); then
                    attempts[$svc]=$(( ${attempts[$svc]:-0} + 1 ))
                    log "Starting $svc (attempt ${attempts[$svc]}); Docker did not restore it"
                    docker start "$cid" >/dev/null 2>&1 || log "WARNING: docker start $svc failed"
                fi ;;
            *) settled=false ;;
        esac
    done
    if [[ $settled == true ]] && local_ready; then ready=true; break; fi
    (( SECONDS < deadline )) || break
    sleep 2
done
summary=
for svc in "${order[@]}"; do
    if [[ -n ${cid_of[$svc]:-} ]]; then summary+=" $svc=$(container_state "${cid_of[$svc]}")"; fi
done
log "Containers:$summary"
if [[ $ready != true ]]; then
    while IFS= read -r line; do log "  $line"; done < <(docker ps -a --filter label=com.docker.compose.project=photohost \
        --format '{{.Names}}: {{.Status}}' 2>&1 || true)
    die "PhotoHost was not ready within ${ready_wait}s"
fi

# Tailnet access is an extra path (the relay joins the tailnet asynchronously): report, do not fail.
if [[ $tailscale == true && -n ${cid_of[$ts_svc]:-} && -n ${cid_of[$relay_svc]:-} ]]; then
    tailnet_ok=false
    deadline=$((SECONDS + tailnet_wait))
    while :; do
        if check_tailnet; then tailnet_ok=true; break; fi
        (( SECONDS < deadline )) || break
        sleep 3
    done
    if [[ $tailnet_ok == true ]]; then
        log "Tailnet access is ready"
    else
        log "WARNING: the tailnet check did not pass within ${tailnet_wait}s; local access is healthy"
    fi
fi
log "PhotoHost resumed and healthy: release ${commit:0:12}, API slot $active"
