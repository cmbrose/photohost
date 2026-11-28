#!/bin/bash
set -euo pipefail
test "${WSL_DISTRO_NAME:-}" = photohost || { echo "Run only in the dedicated photohost distro" >&2; exit 1; }
cd /srv/photohost/app

resume=false
if [ "${1:-}" = --resume ] && [ "$#" -eq 1 ]; then
    resume=true
elif [ "$#" -ne 0 ]; then
    echo "Usage: enable-tailscale.sh [--resume]" >&2
    exit 1
fi

state_dir=/srv/photohost/tailscale
key_file=$state_dir/auth.key
host_file=/srv/photohost/tailscale-hostname
compose=(docker compose --profile tailscale)
if [ -e "$host_file" ] && [ "$resume" != true ]; then
    echo "Tailscale is already configured; use --resume to reconnect it" >&2
    exit 1
fi
if ! docker compose exec -T sync true </dev/null >/dev/null 2>&1; then
    echo "Start PhotoHost before enabling Tailscale" >&2
    exit 1
fi
install -d -m 700 "$state_dir"
key_created=false
enabled=false
host_tmp=
cleanup() {
    if [ "$key_created" = true ]; then
        if ! rm -f -- "$key_file"; then
            echo "Could not remove the temporary Tailscale key file" >&2
        fi
    fi
    if [ -n "$host_tmp" ]; then
        rm -f -- "$host_tmp"
    fi
    if [ "$enabled" != true ]; then
        if ! "${compose[@]}" stop tailscale tailscale-relay >/dev/null 2>&1; then
            echo "Could not stop the Tailscale containers after setup failed" >&2
        fi
    fi
}
trap cleanup EXIT

if [ "$resume" != true ]; then
    if [ -e "$key_file" ]; then
        echo "Refusing to overwrite an existing Tailscale key file" >&2
        exit 1
    fi
    if [ -t 0 ]; then
        IFS= read -r -s -p "One-time tagged Tailscale auth key: " auth_key || {
            echo "No Tailscale auth key supplied" >&2
            exit 1
        }
        echo >&2
    else
        IFS= read -r auth_key || { echo "No Tailscale auth key supplied" >&2; exit 1; }
    fi
    # PowerShell adds a CRLF when it pipes the key into WSL.
    auth_key=${auth_key%$'\r'}
    [[ "$auth_key" =~ ^tskey-auth-[a-zA-Z0-9-]+$ ]] || {
        echo "Invalid Tailscale auth key format" >&2
        exit 1
    }
    umask 077
    set -o noclobber
    : > "$key_file"
    set +o noclobber
    key_created=true
    printf '%s' "$auth_key" > "$key_file"
    unset auth_key
fi

enrollment_started_at=$(date -u +%Y-%m-%dT%H:%M:%SZ)
"${compose[@]}" up -d --no-deps tailscale-relay
"${compose[@]}" up -d --no-deps tailscale
domain=
status_code=1
for _ in $(seq 1 60); do
    if domain=$(
        "${compose[@]}" exec -T tailscale tailscale status --json --peers=false 2>/dev/null |
            docker compose exec -T sync python -c '
import json, sys
status = json.load(sys.stdin)
node = status.get("Self") or {}
if status.get("BackendState") != "Running":
    sys.exit(1)
if "tag:photohost" not in (node.get("Tags") or []):
    sys.exit(2)
domain = (node.get("DNSName") or "").rstrip(".").lower()
if not domain.endswith(".ts.net"):
    sys.exit(3)
if domain not in (status.get("CertDomains") or []):
    sys.exit(4)
print(domain)
' 2>/dev/null
    ); then
        break
    else
        status_code=$?
    fi
    if [ "$status_code" -eq 2 ]; then
        echo "The Tailscale node does not have tag:photohost; check the auth key and tailnet policy" >&2
        exit 1
    fi
    sleep 2
done
if [ -z "$domain" ]; then
    case "$status_code" in
        3) echo "Tailscale has no MagicDNS hostname; enable MagicDNS in the tailnet" >&2 ;;
        4) echo "Tailscale HTTPS is unavailable; enable HTTPS certificates in the tailnet" >&2 ;;
        *)
            if "${compose[@]}" logs --since "$enrollment_started_at" --no-color --no-log-prefix \
                --tail 200 tailscale 2>/dev/null | grep -F 'requested tags [tag:photohost] are invalid or not permitted' >/dev/null; then
                echo "Tailscale denied tag:photohost. Check tag ownership and select tag:photohost when generating the auth key." >&2
                exit 1
            fi
            echo "Tailscale did not connect; check the auth key and whether the device needs approval" >&2
            ;;
    esac
    echo "After correcting the issue, rerun with --resume to use the saved node state" >&2
    exit 1
fi
if [ "$key_created" = true ]; then
    rm -- "$key_file"
    key_created=false
fi
umask 077
host_tmp=$(mktemp /srv/photohost/.tailscale-hostname.XXXXXX)
printf '%s\n' "$domain" > "$host_tmp"
mv -f -- "$host_tmp" "$host_file"
host_tmp=

bash deploy/start.sh "$(head -n1 /srv/photohost/deployed-commit)" maintenance
serve_ready=false
for _ in $(seq 1 30); do
    if "${compose[@]}" exec -T tailscale tailscale serve status --json 2>/dev/null |
        docker compose exec -T sync python -c '
import json, sys
config = json.load(sys.stdin)
host = sys.argv[1] + ":443"
handler = config.get("Web", {}).get(host, {}).get("Handlers", {}).get("/", {})
if (not config.get("TCP", {}).get("443", {}).get("HTTPS")
        or handler.get("Proxy") != "http://127.0.0.1:8081"
        or any(config.get("AllowFunnel", {}).values())):
    sys.exit(1)
' "$domain" 2>/dev/null; then
        serve_ready=true
        break
    fi
    sleep 2
done
if [ "$serve_ready" != true ]; then
    echo "Tailscale Serve did not become ready; check tailnet HTTPS and container logs" >&2
    exit 1
fi
if ! "${compose[@]}" exec -T tailscale-relay wget -qO- --timeout=5 \
    --header="Host: $domain" http://127.0.0.1:8081/photos/api/health | grep -q '"status":"ok"'; then
    echo "Tailscale's local proxy could not reach a healthy PhotoHost" >&2
    exit 1
fi
enabled=true
echo "PhotoHost Tailscale URL: https://$domain/photos/"
