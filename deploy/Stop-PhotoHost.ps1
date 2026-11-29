[CmdletBinding()]
param(
    # Stops the application and its background services but leaves the ingress (and Tailscale) running, so every
    # client gets the maintenance page instead of a refused connection. Bring everything back with
    # Start-PhotoHost.ps1 -Maintenance.
    [switch]$KeepIngress
)
$ErrorActionPreference = 'Stop'
# No double quotes in the text passed to wsl.exe: Windows PowerShell 5.1 hands them over unescaped.
$archive = 'cd /srv/photohost/app || exit 1; bash deploy/archive-logs.sh || echo ''Warning: container log archive failed'' >&2;'
$stop = if ($KeepIngress) {
    # The same graceful drain as start.sh: never escalate to SIGKILL, and a stopped container stays stopped across daemon restarts.
    'for s in health-watch api api-green worker sync suggestion-agent; do c=$(docker compose --profile suggestions ps -q $s); [ -z $c ] || docker stop -t -1 $c >/dev/null || exit 1; done'
} else {
    'docker compose --profile tailscale down --timeout -1'
}
& wsl -d photohost -u root --exec flock -w 900 /srv/photohost/deploy.lock bash -c "$archive $stop"
if ($LASTEXITCODE -ne 0) { throw 'PhotoHost stop failed.' }
if ($KeepIngress) {
    Write-Host 'The application is stopped; the ingress still answers with the maintenance page. Set a notice with Set-PhotoHostMaintenance.ps1, and restart with Start-PhotoHost.ps1 -Maintenance.'
}
