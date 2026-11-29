#!/bin/bash
# Read-only evidence before app/schema maintenance. No service is stopped or locked here.
set -euo pipefail
export LC_ALL=C
root=/srv/photohost
[[ ${WSL_DISTRO_NAME:-} == photohost ]] || { echo 'Wrong distro' >&2; exit 1; }
live=$(head -n1 "$root/deployed-commit")
[[ $live =~ ^[0-9a-f]{40}([0-9a-f]{24})?$ ]] || { echo 'Invalid deployed marker' >&2; exit 1; }
printf 'LIVE %s\n' "$live"
compose=(docker compose --env-file "$root/.env" -f "$root/app/compose.yml" --profile tailscale)
services=(api api-green web worker sync health-watch tailscale tailscale-relay)
declare -A known=()
for service in "${services[@]}"; do
    cid=$("${compose[@]}" ps --no-trunc -q "$service")
    [[ -z $cid ]] && continue
    [[ $cid =~ ^[0-9a-f]{64}$ ]] || { echo 'Ambiguous service identity' >&2; exit 1; }
    singleton=$(docker inspect --format '{{index .Config.Labels "com.docker.compose.oneoff"}}' "$cid")
    if [[ ${singleton,,} == false ]]; then known[$cid]=$service; fi
done
inventory() { docker ps -a --no-trunc --format '{{.ID}} {{.State}}' | sort; }
before=$(inventory)
while read -r cid state; do
    [[ -n $cid ]] || continue
    [[ $cid =~ ^[0-9a-f]{64}$ ]] || { echo 'Invalid Docker identity' >&2; exit 1; }
    case $state in
        exited|dead) continue ;;
        running|paused|created|restarting|removing) ;;
        *) echo "Unknown container state: $state" >&2; exit 1 ;;
    esac
    service=${known[$cid]:-unowned}
    printf 'CONTAINER %s %s %s\n' "$cid" "$state" "$service"
    docker inspect --format '{{.Name}} {{json .Mounts}}' "$cid"
    if [[ $service == unowned || $state != running ]]; then
        printf 'BLOCK container %s is %s (%s); identify its owner and reconcile it\n' "$cid" "$state" "$service"
    fi
    if [[ $state == running ]]; then docker top "$cid" -eo pid,ppid,stat,comm; fi
done <<< "$before"
echo 'HOST PROCESSES (no command arguments)'
ps -eo pid,ppid,stat,comm
for target in db originals derived models; do
    printf 'STORE %s ' "$target"
    findmnt -rn -T "$root/$target" -o TARGET,FSTYPE
done
after=$(inventory)
[[ $before == "$after" ]] || echo 'BLOCK container inventory changed during inspection'
[[ $(head -n1 "$root/deployed-commit") == "$live" ]] || echo 'BLOCK serving release changed during inspection'
echo 'END runtime inventory'
exit 0
