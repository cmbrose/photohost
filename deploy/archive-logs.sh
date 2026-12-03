#!/bin/bash
# Archive PhotoHost container logs before compose recreates or removes containers.
# Lines are split by the UTC day Docker logged them, one private gzip file per
# container and day, so retention follows log age rather than when a file was last appended.
set -euo pipefail
if [[ -n ${PHOTOHOST_NATIVE_CONFIG:-} ]]; then
    source "$(dirname "${PHOTOHOST_NATIVE_TOOL:?}")/linux-adapter.sh"
    native_guard
fi
archive=${PHOTOHOST_LOG_ARCHIVE:-/srv/photohost/logs/containers}
keep_days=${PHOTOHOST_LOG_ARCHIVE_DAYS:-14}
[[ "$keep_days" =~ ^[0-9]+$ ]] || { echo "PHOTOHOST_LOG_ARCHIVE_DAYS must be a whole number" >&2; exit 1; }
now=${PHOTOHOST_LOG_ARCHIVE_NOW:-$(date -u +%s)}
day=86400
cutoff=$(( now - now % day - keep_days * day ))
iso() { date -u -d "@$1" +%Y-%m-%dT%H:%M:%SZ; }
umask 077
mkdir -p "$archive"
chmod 700 "$archive"
chunk=$(mktemp "$archive/.chunk.XXXXXX")
trap 'rm -f "$chunk"' EXIT
docker ps -aq --no-trunc --filter label=com.docker.compose.project=photohost \
    --filter label=com.docker.compose.oneoff=False | while read -r id; do
    read -r service created < <(docker inspect -f '{{index .Config.Labels "com.docker.compose.service"}} {{.Created}}' "$id")
    [[ "$service" =~ ^[a-z0-9_-]+$ ]] || continue
    base="$archive/$service/$(printf '%s' "${created:0:19}" | tr -d ':-')_${id:0:12}"
    mkdir -p "$archive/$service"
    cursor="$base.since"
    # Archives written before daily files used one file per container with its own cursor.
    [ -s "$cursor" ] || { [ -s "$base.log.gz.since" ] && mv "$base.log.gz.since" "$cursor"; } || true
    if [ -s "$cursor" ]; then since=$(head -n1 "$cursor"); else since=$(iso "$(date -u -d "$created" +%s)"); fi
    until=$(iso "$now")
    start=$(date -u -d "$since" +%s)
    if (( start < cutoff )); then start=$cutoff; since=$(iso "$cutoff"); fi
    for (( d = start - start % day; d < now; d += day )); do
        from=$since; (( d > start )) && from=$(iso "$d")
        to=$until; (( d + day < now )) && to=$(iso $(( d + day )))
        docker logs --timestamps --since "$from" --until "$to" "$id" > "$chunk" 2>&1
        # gzip members concatenate into one valid stream, so appending is safe.
        [ -s "$chunk" ] && gzip -c "$chunk" >> "$base.$(date -u -d "@$d" +%Y%m%d).log.gz"
    done
    printf '%s\n' "$until" > "$cursor"
done
for file in "$archive"/*/*.log.gz; do
    [ -e "$file" ] || continue
    if [[ "$file" =~ \.([0-9]{8})\.log\.gz$ ]]; then
        (( $(date -u -d "${BASH_REMATCH[1]}" +%s) < cutoff )) && rm -f "$file"
    elif [ -n "$(find "$file" -mtime "+$keep_days")" ]; then
        rm -f "$file" "$file.since"
    fi
done
# Cursors are rewritten on every run while their container exists.
find "$archive" -type f -name '*.since' -mtime "+$keep_days" -delete
