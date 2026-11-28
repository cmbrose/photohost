# Moves the photo originals to a pinned Windows volume, or back. See README "Originals on a separate drive".
# Run from the clean main checkout after Sync-PhotoHostCode.ps1 has staged this revision.
#
#   -Action Plan      read-only: show the volume, folder, free space and the next commands
#   -Action CatchUp   throttled copy of new originals while PhotoHost keeps running
#   -Action Verify    SHA-256 / size check (-Mode full | pending | counts); retained = post-cutover cleanup audit
#   -Action Mark      once, after a full verify: make the folder the pinned store
#   -Action Cutover   PhotoHost stopped (Stop-PhotoHost.ps1): final copy + checksums, then switch
#   -Action Rollback  PhotoHost stopped: reconcile the new store back to the distro disk and switch back
#
# The volume is pinned by GUID (-VolumeGuid, or -VolumeLabel with -Action Plan to look the GUID up).
# Nothing here deletes originals. Start-PhotoHost.ps1 -Maintenance follows Cutover and Rollback.
[CmdletBinding()]
param(
    [Parameter(Mandatory)][ValidateSet('Plan', 'CatchUp', 'Verify', 'Mark', 'Cutover', 'Rollback')][string]$Action,
    [ValidatePattern('^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')][string]$VolumeGuid,
    [ValidatePattern('^[A-Za-z0-9._-]{1,32}$')][string]$VolumeLabel,
    [ValidatePattern('^[A-Za-z0-9_][A-Za-z0-9._-]*(\\[A-Za-z0-9_][A-Za-z0-9._-]*)*$')][string]$Folder = 'PhotoHost\originals',
    [ValidateSet('full', 'pending', 'counts', 'retained')][string]$Mode = 'full'
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$commit = (& git -C $repo rev-parse --verify HEAD).Trim()
if ((& git -C $repo branch --show-current) -ne 'main' -or (& git -C $repo status --porcelain) -or $LASTEXITCODE) {
    throw 'Run only from the clean, committed main checkout.'
}
. (Join-Path $PSScriptRoot 'PhotoHostStorage.ps1')

$config = Get-PhotoHostStorageConfig
if ($config) {
    if ($VolumeGuid -and $VolumeGuid.ToLowerInvariant() -ne $config.Guid) { throw 'storage.conf pins a different volume than -VolumeGuid.' }
    $guid = $config.Guid
    $Folder = $config.Path
    $volume = Find-PhotoHostVolume -Guid $guid
}
elseif ($VolumeGuid) {
    $guid = $VolumeGuid.ToLowerInvariant()
    $volume = Find-PhotoHostVolume -Guid $guid
}
elseif ($VolumeLabel -and $Action -eq 'Plan') {
    $volume = Find-PhotoHostVolume -Label $VolumeLabel
    $guid = Get-PhotoHostVolumeGuid $volume
}
else {
    throw 'Pass -VolumeGuid (look it up with -Action Plan -VolumeLabel <label>); a label alone is never trusted.'
}
$path = "$($volume.DriveLetter):\$Folder"
$pinned = if ($config) { 'pinned in storage.conf' } else { 'not pinned yet' }
Write-Host "Volume $guid is $($volume.DriveLetter): ($pinned); folder $path; free $([math]::Round($volume.SizeRemaining / 1GB, 1)) GB of $([math]::Round($volume.Size / 1GB, 1)) GB."
$system = Get-Volume -DriveLetter C
Write-Host "C: has $([math]::Round($system.SizeRemaining / 1GB, 1)) GB free."

if ($Action -eq 'Plan') {
    Write-Host "Folder exists: $(Test-Path -LiteralPath $path -PathType Container)"
    Write-Host "Next: Move-PhotoHostOriginals.ps1 -Action CatchUp -VolumeGuid $guid, then -Action Verify, -Action Mark, and in the window Stop-PhotoHost.ps1, -Action Cutover, Start-PhotoHost.ps1 -Maintenance."
    return
}
if (-not (Test-Path -LiteralPath $path -PathType Container)) { throw "$path does not exist; nothing was changed." }

# Do not let a junction redirect the requested folder onto another volume.
$dir = Get-Item -LiteralPath $path -Force
while ($dir) {
    if ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Originals must not be reached through a reparse point.' }
    $dir = $dir.Parent
}
$actualGuid = Get-PhotoHostVolumeGuid (Get-Volume -FilePath $path -ErrorAction Stop)
if ($actualGuid -cne $guid) { throw 'The target directory is not on the resolved volume.' }
$tokenPath = Join-Path $path '.photohost-migration-id'
$identity = '-'
if (Test-Path -LiteralPath $tokenPath) {
    $token = Get-Item -LiteralPath $tokenPath -Force
    if ($token.PSIsContainer -or ($token.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $token.Length -gt 34) {
        throw 'Invalid originals migration identity file.'
    }
    $identity = [IO.File]::ReadAllText($tokenPath).TrimEnd("`r", "`n")
    if ($identity -cnotmatch '^[0-9a-f]{32}$') { throw 'Invalid originals migration identity.' }
}
$command = if ($Action -eq 'CatchUp') { 'catch-up' } else { $Action.ToLowerInvariant() }
$arguments = @($command, $path, $actualGuid, $identity, $Mode)
$launch = 'set -eu; r=/srv/photohost; d="$r/releases/$1"; shift; [[ -d $d/deploy ]] || { echo "This revision is not staged; run Sync-PhotoHostCode.ps1 first" >&2; exit 1; }; for p in /srv "$r" "$r/releases" "$d" "$d/deploy" "$d/deploy/storage-cutover.sh" "$d/deploy/storage.sh" "$d/deploy/storage_migrate.py"; do [[ ! -L $p && $(stat -c %u "$p") == 0 ]] && (( (8#$(stat -c %a "$p") & 0022) == 0 )) || { echo "Unprotected release path; refusing to run" >&2; exit 1; }; done; exec bash "$d/deploy/storage-cutover.sh" "$@"'
& wsl -d photohost -u root --exec bash -c $launch _ $commit @arguments
if ($LASTEXITCODE -ne 0) { throw "$Action failed. No global WSL settings were changed; see the output above." }
