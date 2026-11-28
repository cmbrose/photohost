$ErrorActionPreference = 'Stop'
& wsl -d photohost -u root --exec flock -w 900 /srv/photohost/deploy.lock bash -c 'cd /srv/photohost/app || exit 1; bash deploy/archive-logs.sh || echo "Warning: container log archive failed" >&2; docker compose --profile tailscale down --timeout -1'
if ($LASTEXITCODE -ne 0) { throw 'PhotoHost stop failed.' }
