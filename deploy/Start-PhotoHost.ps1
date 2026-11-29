[CmdletBinding()]
param([switch]$Maintenance)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$commit = (& git -C $repo rev-parse --verify HEAD).Trim()
if ((& git -C $repo branch --show-current) -ne 'main' -or (& git -C $repo status --porcelain) -or $LASTEXITCODE) {
    throw 'Start only from the clean, committed main checkout.'
}
# The worker's full-speed hours are local time, but the distro and containers run in UTC.
$zone = $null
$windowsZone = (Get-TimeZone).Id
if (-not ([System.TimeZoneInfo].GetMethod('TryConvertWindowsIdToIanaId', [type[]]@([string], [string].MakeByRefType())) -and
        [System.TimeZoneInfo]::TryConvertWindowsIdToIanaId($windowsZone, [ref]$zone) -and $zone -match '^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$')) {
    Write-Warning "Could not map Windows time zone '$windowsZone' to an IANA zone; the worker keeps its previous time zone (UTC by default). Use PowerShell 7 to apply it."
}
$mode = if ($Maintenance) { 'maintenance' } else { 'normal' }
# Originals may live on a separate Windows volume pinned by GUID in /srv/photohost/storage.conf. Its drive
# letter is looked up again on every start (it can change); a missing or ambiguous volume stops here,
# before any service is touched. The distro then proves the folder is the pinned store before mounting it.
. (Join-Path $PSScriptRoot 'PhotoHostStorage.ps1')
$storage = Get-PhotoHostOriginalsPath
$launch = 'set -eu; r=/srv/photohost; d="$r/releases/$1"; for p in /srv "$r" "$r/releases" "$d" "$d/deploy" "$d/deploy/start.sh" "$d/deploy/canonical-env.sh" "$d/deploy/handover.sh" "$d/deploy/storage.sh" "$d/deploy/unavailable.sh"; do [[ ! -L $p && $(stat -c %u "$p") == 0 ]] && (( (8#$(stat -c %a "$p") & 0022) == 0 )) || { echo "Unprotected release path; refusing start" >&2; exit 1; }; done; exec bash "$d/deploy/start.sh" "$@"'
& wsl -d photohost -u root --exec bash -c $launch _ $commit $mode $(if ($zone) { $zone } else { '-' }) $(if ($storage) { $storage } else { '-' })
if ($LASTEXITCODE -ne 0) { throw 'PhotoHost did not start. No global WSL settings were changed.' }
# The start session has closed. Closing it used to hang up a Docker that the session had launched: the daemon lost
# its docker-proxy processes, so the published port refused connections although the readiness checks made inside
# that session had passed. Probe the port from a new session. Keep this text free of double quotes and backslashes
# (Windows PowerShell 5.1 passes them to wsl.exe unescaped); Start-PhotoHostOnBoot.ps1 carries an identical copy.
$probe = (@(
        'set -u; sleep 3;'
        'docker info >/dev/null 2>&1 || { echo ''Docker is not answering'' >&2; exit 4; };'
        'c=$(docker ps -q --filter label=com.docker.compose.project=photohost --filter label=com.docker.compose.service=web --filter label=com.docker.compose.oneoff=False | head -n 1);'
        '[[ -n $c ]] || { echo ''No running PhotoHost web container'' >&2; exit 2; };'
        'p=$(docker port $c 8080 | head -n 1); p=${p##*:};'
        '[[ $p =~ ^[0-9]+$ ]] || { echo ''The web container publishes no port 8080'' >&2; exit 3; };'
        'for i in 1 2 3 4 5 6; do'
        '[[ $(curl -fsS --max-time 3 --noproxy ''*'' -H ''Host: localhost'' http://127.0.0.1:$p/photos/api/health 2>/dev/null) == *status*ok* ]] && { echo published port $p answers; exit 0; };'
        'sleep 2; done;'
        'echo published port $p does not answer >&2; exit 1'
    ) -join ' ')
& wsl -d photohost -u root --exec bash -c $probe
if ($LASTEXITCODE -ne 0) {
    throw "PhotoHost started, but its published port does not answer from a new session (probe exit $LASTEXITCODE). See /srv/photohost/logs/docker.log in the distro; restarting the web container under deploy.lock restores a lost port proxy."
}
# Windows reaches the app through the WSL localhost relay. A miss there is reported, not fatal.
$reached = $false
foreach ($try in 1..3) {
    try { $reached = (Invoke-WebRequest -Uri 'http://localhost/photos/api/health' -UseBasicParsing -TimeoutSec 5).StatusCode -eq 200 } catch { $reached = $false }
    if ($reached) { break }
    Start-Sleep -Seconds 2
}
if (-not $reached) { Write-Warning 'http://localhost/photos/api/health does not answer from Windows yet. The app is up inside the distro; check the Windows localhost forwarding.' }
