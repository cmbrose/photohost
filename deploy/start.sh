#!/bin/bash
set -euo pipefail
root=/srv/photohost
die() { echo "$*" >&2; exit 1; }
native=false
if [[ -n ${PHOTOHOST_NATIVE_CONFIG:-} ]]; then
    root=$(python3 "${PHOTOHOST_NATIVE_TOOL:?}" _root)
    source "$(dirname "$PHOTOHOST_NATIVE_TOOL")/linux-adapter.sh"
    native=true
else
    [[ ${WSL_DISTRO_NAME:-} == photohost ]] || die "Run only in the dedicated photohost distro"
fi
commit=${1:?Missing committed release}
[[ $commit =~ ^[0-9a-f]{40,64}$ ]] || die "Invalid release"
mode=${2:-normal}
[[ $mode == normal || $mode == maintenance ]] || die "Invalid start mode"
cd "$root/releases/$commit"
source deploy/canonical-env.sh
protected_dir "$root" || die "PhotoHost root must be protected"
exec 9>>"$root/deploy.lock"
flock -w 900 9 || die "Another PhotoHost deploy is still running"
current=$(head -n1 "$root/deployed-commit" 2>/dev/null || true)
if [[ -f $root/pending ]]; then
    [[ $(head -n1 "$root/pending") == "$commit" ]] || die "Another revision was staged; sync again"
    [[ $(sed -n '2p' "$root/pending") == "$current" || $commit == "$current" ]] ||
        die "Staged predecessor is not the deployed commit; sync again"
else
    [[ $current == "$commit" ]] || die "Sync the verified main commit before starting"
fi
if [[ $native == true ]]; then native_guard; native_compose_file "$commit"; fi
source deploy/handover.sh
if [[ $native != true ]]; then source deploy/storage.sh; fi
source deploy/unavailable.sh
route=$root/run/routing
install -d -m 0755 "$root/run/health" "$route"
install -d -m 0700 -o 1000 -g 1000 "$root/incidents" "$root/run/suggestion-router"
exec 8>>"$root/run/schema.lock"
chmod 0644 "$root/run/schema.lock"
for slot in api api-green; do
    install -d -m 0755 "$route/$slot" "$route/$slot/assets"
    install -d -m 0750 -o 1000 -g 101 "$route/$slot/socket"
done
export PHOTOHOST_RELEASE=$commit PHOTOHOST_IMAGE_TAG=candidate
compose=(docker compose --env-file "$root/.env")
infra=(web sync)
unset PHOTOHOST_TAILSCALE_HOST
if [[ -f $root/tailscale-hostname ]]; then
    IFS= read -r PHOTOHOST_TAILSCALE_HOST < "$root/tailscale-hostname"
    [[ $PHOTOHOST_TAILSCALE_HOST =~ ^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.ts\.net$ ]] ||
        die "Invalid Tailscale hostname"
    export PHOTOHOST_TAILSCALE_HOST
    compose+=(--profile tailscale)
    infra+=(tailscale-relay tailscale)
fi
# The originals volume must be mounted before dockerd or any container can see the directory.
storage_path=${4:--}
[[ $storage_path != - ]] || storage_path=
if [[ $native == true ]]; then
    native_guard
else
    ensure_originals_storage "$storage_path"
fi
if [[ $native != true ]] && ! docker info >/dev/null 2>&1; then
    start_dockerd
    for _ in {1..60}; do docker info >/dev/null 2>&1 && break; sleep 1; done
    docker info >/dev/null
fi
prepare_env
if [[ -n ${3:-} && $3 != - ]] && ! grep -q '^PHOTOHOST_TZ=' "$root/.env"; then
    [[ $3 =~ ^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$ ]] || die "Invalid worker timezone"
    printf '\nPHOTOHOST_TZ=%s\n' "$3" >> "$root/.env"
fi
bash deploy/archive-logs.sh || echo "Warning: container log archive failed; continuing" >&2
"${compose[@]}" build migrate worker sync
source deploy/schema-preflight.sh
stage_schema_preflight "$commit"

id() { "${compose[@]}" ps -q "$1"; }
drain() {
    local cid
    if [[ $native == true ]]; then native_guard; native_intent "$1" no; fi
    cid=$(id "$1")
    if [[ -n $cid ]]; then
        # Docker remembers manual stop across daemon restarts. Never escalate
        # to SIGKILL: a timed-out drain leaves the container to finish safely.
        timeout 180 docker stop -t -1 "$cid" >/dev/null || die "$1 did not finish draining; inspect before retrying"
    fi
}
up() {
    local svc
    if [[ $native == true ]]; then native_guard; fi
    "${compose[@]}" up --no-build -d --no-deps "$@"
    if [[ $native == true ]]; then
        for svc in "$@"; do [[ $svc == --* ]] || native_intent "$svc" yes; done
    fi
}
run_migrate() {
    if [[ $native == true ]]; then
        native_guard
        "${compose[@]}" run --rm --no-deps -T --name "photohost-native-$PHOTOHOST_NATIVE_JOB-migrate" migrate "$@"
    else
        "${compose[@]}" run --rm --no-deps -T migrate "$@"
    fi
}
# True when a running web container's published port refuses connections. A web container that is not
# running is not "lost": `up` starts it with a fresh proxy. Retried briefly so a slow answer is not a loss.
web_listener_lost() {
    local port try
    [[ -n $(id web) ]] || return 1
    port=$("${compose[@]}" port web 8080 2>/dev/null) || return 0
    port=${port##*:}
    [[ $port =~ ^[0-9]+$ ]] || return 0
    for try in 1 2 3; do
        listener_answers "$port" && return 1
        (( try == 3 )) || sleep 1
    done
}
old=$(readlink "$route/active" || true)
[[ -z $old || $old == api || $old == api-green ]] || die "Unrecognized active slot"
next=api
[[ $old != api ]] || next=api-green

schema=0
run_migrate python -m contracts.migrate --check || schema=$?
[[ $schema == 0 || $schema == 42 ]] || die "Schema preflight failed; refusing activation"
# Hash the effective listener/singleton configuration, not its release directory.
# Compose excludes build context from its service config hash.
fingerprint=$({
    for svc in "${infra[@]}"; do "${compose[@]}" config --hash "$svc" || exit 1; done
    sha256sum deploy/nginx.conf deploy/tailscale/{nginx.conf,serve.json} || exit 1
    # BuildKit attestation/index IDs change on a cached rebuild. Compare actual
    # rootfs and runtime configuration, not the timestamped provenance wrapper.
    docker image inspect -f '{{json .RootFS.Layers}} {{json .Config}}' photohost-sync:candidate | sha256sum
})
reason=
[[ -n $old && $(cat "$route/$old/infra" 2>/dev/null) == "$fingerprint" ]] || reason="ingress/sync change or initial slot adoption"
for svc in "${infra[@]}"; do [[ -n $(id "$svc") ]] || reason="$svc is not running"; done
[[ $schema != 42 ]] || reason="database migration"
[[ ! -e $root/run/maintenance-required ]] || reason="unfinished maintenance"
[[ $mode != maintenance ]] || reason=${reason:-"operator-requested incompatible change"}
if [[ -n $reason ]]; then
    cold=false
    if [[ $commit == "$current" && ! -e $root/run/maintenance-required &&
          -z $(id web) && -z $(id sync) && -z $(id api) && -z $(id api-green) && -z $(id worker) ]]; then cold=true; fi
    if [[ -n $current && $mode != maintenance && $cold != true ]]; then
        die "$reason: prior route unchanged. Schedule maintenance and run Start-PhotoHost.ps1 -Maintenance"
    fi
    if [[ $schema == 42 && -n $current && -z $old ]]; then
        die "Adopt slot deployment on the current schema before applying a migration"
    fi
    echo "Maintenance start: $reason. Requests can be unavailable."
    flock -x -w 30 8 || die "A one-off database writer is busy"
    # Ingress stays up through maintenance. With the API stopped it answers 503 with the maintenance
    # page, so clients see a message instead of a refused connection. A recreate leaves a gap of a few
    # seconds, so it happens only when the running ingress cannot serve this release as it is: a changed
    # configuration (a file mount cannot be refreshed in place) or a lost published port.
    ingress_changed=false
    cmp -s deploy/nginx.conf "$root/run/ingress/nginx.conf" || ingress_changed=true
    ingress_cid=$(id web)
    if [[ -n $ingress_cid ]] && ! docker exec "$ingress_cid" cat /etc/nginx/conf.d/default.conf 2>/dev/null | cmp -s - deploy/nginx.conf; then
        ingress_changed=true
    fi
    if [[ $ingress_changed == true ]]; then
        # A configuration nginx rejects must not replace a working ingress. Nothing has been touched yet.
        ingress_image=$("${compose[@]}" config --images web)
        if docker image inspect "$ingress_image" >/dev/null 2>&1; then
            nginx_options=()
            nginx_mount="$PWD/deploy/nginx.conf:/etc/nginx/conf.d/default.conf:ro"
            if [[ $native == true ]]; then
                nginx_options=(--name "photohost-native-$PHOTOHOST_NATIVE_JOB-nginx-check")
                nginx_mount+=,z
            fi
            nginx_check=$(docker run --rm --network none --read-only --tmpfs /tmp:size=8m --cap-drop ALL \
                "${nginx_options[@]}" --security-opt no-new-privileges:true -v "$nginx_mount" \
                "$ingress_image" nginx -t 2>&1) || die "nginx rejects deploy/nginx.conf; the running ingress was not changed: $nginx_check"
        fi
    fi
    touch "$root/run/maintenance-required"
    install -d "$root/run/ingress/tailscale"
    install -m 0644 deploy/nginx.conf "$root/run/ingress/nginx.conf"
    install -m 0644 deploy/tailscale/{nginx.conf,serve.json} "$root/run/ingress/tailscale/"
    # The page is a courtesy: never let it block a start.
    unavailable_install_assets deploy/maintenance/public || echo "Warning: maintenance page install failed; continuing" >&2
    { if [[ $cold == true ]]; then unavailable_notice_default starting; else unavailable_notice_default updating; fi; } ||
        echo "Warning: maintenance notice not written; continuing" >&2
    # From here a failed start leaves ingress up, so say so instead of "being updated".
    trap '(( $? == 0 )) || unavailable_notice_default failed || true' EXIT
    # `up` leaves an unchanged container alone, but the published port can die while its container keeps
    # running (see start_dockerd). A working ingress is kept; one that does not answer is recreated.
    if [[ $ingress_changed != true ]] && web_listener_lost; then
        echo "Ingress is running but its published port does not answer; recreating it." >&2
        ingress_changed=true
    fi
    if [[ $ingress_changed == true ]]; then up --force-recreate web; else up web; fi
    for svc in api api-green worker sync; do drain "$svc"; done
    run_migrate
    up sync
else
    [[ -n $(id "$old") ]] || die "Active API is missing; inspect before cutover"
    old_port=$("${compose[@]}" port web 8080)
    check_http "http://127.0.0.1:${old_port##*:}" "$current" || die "No healthy previous release to fall back to"
fi

drain "$next"
up --force-recreate "$next"
cid=$(id "$next")
[[ -n $cid ]] || die "Candidate did not start"
wait_candidate() {
    local deadline=$((SECONDS+120))
    until check_http http://localhost "$commit" --unix-socket "$route/$next/socket/api.sock" &&
        docker exec "$cid" python -c 'import json,urllib.request; assert json.load(urllib.request.urlopen("http://sync:8001/internal/health",timeout=3)) == {"service":"sync"}'; do
        (( SECONDS < deadline )) || return 1
        sleep 1
    done
}
if ! wait_candidate; then drain "$next"; die "Candidate failed readiness; not activated"; fi
# Save only immutable frontend assets (never code, credentials or library data).
find "$route/$next/assets" -mindepth 1 -maxdepth 1 -type f -delete
docker cp "$cid:/srv/photohost/app/api/frontend/dist/assets/." "$route/$next/assets/"
point_to "$PWD" "$route/$next/source"
printf '%s\n' "$fingerprint" > "$route/$next/infra"
{
    echo "$commit"
    if [[ -f $root/pending ]]; then tail -n +3 "$root/pending"; else sed '/^deployed_at=/d;1d' "$root/deployed-commit"; fi
    echo "deployed_at=$(date -Is)"
} > "$route/$next/marker"
if [[ -n $reason && -n ${PHOTOHOST_TAILSCALE_HOST:-} ]]; then
    # Docker cannot remove a namespace owner while another container still uses it.
    drain tailscale
    "${compose[@]}" rm -f tailscale
    up --force-recreate tailscale-relay
    up --force-recreate tailscale
fi
if [[ -n $reason ]] && web_listener_lost; then
    # The ingress has been up since the start of maintenance. Restore a published port lost since then
    # before readiness is judged, as the late recreate here used to.
    echo "Ingress published port does not answer; recreating it." >&2
    up --force-recreate web
fi
port=$("${compose[@]}" port web 8080)
local_url=http://127.0.0.1:${port##*:}
check_public() {
    check_http "$local_url" "$commit" || return 1
    if [[ -n ${PHOTOHOST_TAILSCALE_HOST:-} ]]; then
        local status answer
        status=$("${compose[@]}" exec -T tailscale tailscale status --json --peers=false) &&
            [[ $status =~ \"BackendState\"[[:space:]]*:[[:space:]]*\"Running\" ]] || return 1
        answer=$("${compose[@]}" exec -T tailscale-relay wget -ST3 -O- --header="Host: $PHOTOHOST_TAILSCALE_HOST" \
            http://127.0.0.1:8081/photos/api/ready 2>&1) &&
            [[ ${answer,,} == *"x-photohost-release: $commit"* && $answer == *'{"status":"ok"}'* ]] || return 1
    fi
}
if [[ -n $reason ]]; then
    # Old code must never be restored to traffic after DDL. Keep the maintenance latch set and recover
    # forward. Ingress stays up serving the maintenance page: the stopped API is a refused upstream.
    point_to "$next" "$route/active"
    ready=false
    for _ in {1..60}; do if check_public; then ready=true; break; fi; sleep 1; done
    if [[ $ready != true ]]; then
        if [[ -n $old ]]; then point_to "$old" "$route/active"; else rm -- "$route/active"; fi
        die "Maintenance readiness failed; prior API remains stopped, recover forward"
    fi
else
    unavailable_install_assets deploy/maintenance/public || echo "Warning: maintenance page install failed; continuing" >&2
    if ! activate "$route" "$next" "$old"; then
        [[ $(readlink "$route/active") == "$old" ]] && drain "$next"
        die "Cutover failed; inspect route and retry"
    fi
fi
if [[ ! -L $root/app ]]; then
    [[ ! -e $root/pre-slot-app ]] || die "Legacy app backup already exists"
    mv -T "$root/app" "$root/pre-slot-app"
fi
point_to "$route/active/source" "$root/app"
point_to "$route/active/marker" "$root/deployed-commit"
cp "$root/deployed-commit" "$root/run/health/deployed-commit.tmp"
chmod 0644 "$root/run/health/deployed-commit.tmp"
mv -T "$root/run/health/deployed-commit.tmp" "$root/run/health/deployed-commit"
printf '%s\t%s\t%s\t%s\n' "$(date -u +%FT%TZ)" "$commit" "$(grep '^branch=' "$root/deployed-commit")" \
    "$(grep '^forced=' "$root/deployed-commit")" >> "$root/deploy-history.log"
docker tag photohost:candidate photohost:local
docker tag photohost-worker:candidate photohost-worker:local
docker tag photohost-sync:candidate photohost-sync:local
if [[ -n $old && $old != "$next" ]]; then drain "$old"; fi
# The worker is a singleton with an exclusive store lock, never a second slot.
drain worker
up worker health-watch
rm -f -- "$root/pending" "$root/run/maintenance-required"
# A normal deploy leaves a notice the owner announced ahead of time; any start that took the app down ends it.
[[ -z $reason ]] || unavailable_notice_clear
if [[ $native == true ]]; then python3 "$PHOTOHOST_NATIVE_TOOL" _finish-start "$commit"; fi
echo "PhotoHost ready at http://localhost/photos ($next, $commit)"
