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
$launch = 'set -eu; r=/srv/photohost; d="$r/releases/$1"; for p in /srv "$r" "$r/releases" "$d" "$d/deploy" "$d/deploy/start.sh" "$d/deploy/canonical-env.sh" "$d/deploy/handover.sh" "$d/deploy/storage.sh"; do [[ ! -L $p && $(stat -c %u "$p") == 0 ]] && (( (8#$(stat -c %a "$p") & 0022) == 0 )) || { echo "Unprotected release path; refusing start" >&2; exit 1; }; done; exec bash "$d/deploy/start.sh" "$@"'
& wsl -d photohost -u root --exec bash -c $launch _ $commit $mode $(if ($zone) { $zone } else { '-' }) $(if ($storage) { $storage } else { '-' })
if ($LASTEXITCODE -ne 0) { throw 'PhotoHost did not start. No global WSL settings were changed.' }
