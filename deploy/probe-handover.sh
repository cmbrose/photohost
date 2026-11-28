#!/bin/bash
# Read-only, independent lanes. Duration in seconds, period/threshold in ms.
# Authority is deliberately restricted to loopback.
set -euo pipefail
base=${1:-http://127.0.0.1} duration=${2:-120} period=${3:-500} threshold=${4:-1000}
[[ $base =~ ^http://127\.0\.0\.1(:[0-9]{1,5})?$ && $duration =~ ^[1-9][0-9]{0,3}$ &&
   $period =~ ^[1-9][0-9]{1,3}$ && $threshold =~ ^[1-9][0-9]{1,3}$ ]] || exit 2
now() { local t rest; read -r t rest < /proc/uptime; echo $((10#${t%.*}*1000 + 10#${t#*.}*10)); }
start=$(now)
lane() {
    local path=$1 due=$start end=$((start+1000*duration)) before after latency body ok
    local count=0 failed=0 slow=0 missed=0 longest=0 previous=$start lead=0 last=0 peak=0
    while (( due < end )) && [[ -z ${PHOTOHOST_PROBE_STOP_FILE:-} || ! -e $PHOTOHOST_PROBE_STOP_FILE ]]; do
        before=$(now)
        if (( before < due )); then sleep "$(printf '%d.%03d' $(((due-before)/1000)) $(((due-before)%1000)))"; fi
        before=$(now)
        ok=false
        if body=$(curl -fsSL --noproxy '*' --max-time 3 -H 'Host: localhost' "$base$path" 2>/dev/null); then
            if [[ $path == /photos && $body == *'<title>PhotoHost</title>'* && $body == *'<div id="app">'* ||
                 $path == /photos/api/health && $body == '{"status":"ok"}' ]]; then ok=true; fi
        fi
        after=$(now); latency=$((after-before))
        count=$((count+1))
        (( latency < threshold )) || slow=$((slow+1))
        (( latency <= peak )) || peak=$latency
        if [[ $ok == true ]]; then
            if (( last )); then
                (( after-previous <= longest )) || longest=$((after-previous))
            else lead=$((after-start)); fi
            previous=$after; last=$after
        else failed=$((failed+1)); fi
        due=$((due+period))
        while (( due < after && due < end )); do due=$((due+period)); missed=$((missed+1)); done
    done
    printf 'path=%s requests=%s failed=%s slow_ge_%sms=%s missed_slots=%s longest_success_gap_ms=%s max_request_ms=%s first_success_ms=%s last_success_ms=%s\n' \
        "$path" "$count" "$failed" "$threshold" "$slow" "$missed" "$longest" "$peak" "$lead" "$((last ? last-start : -1))"
}
echo "Probe start $(date -u +%FT%TZ) duration_s=$duration period_ms=$period deadline_ms=3000 clock_resolution_ms=10"
lane /photos & page=$!
lane /photos/api/health & health=$!
wait "$page"; wait "$health"
