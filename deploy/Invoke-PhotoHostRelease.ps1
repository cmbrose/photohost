# Private release records (see AGENTS.md "Release records and routing"). Gathers git facts on Windows, then runs
# deploy/release_record.py in an offline container whose only writable mount is the reserved D: directory.
# It never sends a router message and never deploys: `notify` returns the exact payload and whether one send is permitted.
# The request-building and container code lives in PhotoHostRelease.ps1, which Test-PhotoHostRelease.ps1 also drives.
[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet('open', 'update', 'ready', 'accept', 'reject', 'withdraw', 'confirm-deployed', 'finding', 'resolve-finding',
        'observe', 'notify', 'notify-receipt', 'show', 'list')]
    [string]$Command,
    [ValidateSet('owner', 'main')][string]$Role = 'owner',
    [Parameter(Mandatory)][string]$Actor,
    # The one candidate this command is about; defaults to this checkout's HEAD. -Data.commit may only restate it.
    [string]$Rev = 'HEAD',
    # Command input as a hashtable or a JSON object string.
    [object]$Data = @{},
    [string]$RequestKey
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'PhotoHostRelease.ps1')

Assert-PhotoHostReleaseRole -Command $Command -Role $Role
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$wslRepo = (& wsl -d photohost -u root --exec wslpath -a $repo).Trim()
if ($LASTEXITCODE -ne 0 -or -not $wslRepo) { throw 'Could not resolve the checkout.' }
$records = Get-PhotoHostReleaseWorkDir -Name 'release-coordination' -WslRepo $wslRepo

$request = Get-PhotoHostReleaseRequest -Repo $repo -Command $Command -Role $Role -Actor $Actor -Rev $Rev -Data $Data -RequestKey $RequestKey
$result = Invoke-PhotoHostReleaseHelper -Request $request -WslRepo $wslRepo -WslRecords $records.Wsl
if ($Command -notin 'show', 'list' -and (Test-Path -LiteralPath (Join-Path $records.Windows 'candidates'))) {
    Assert-PhotoHostPrivateAuditPath (Join-Path $records.Windows 'candidates')
}
$result.Output
exit $result.Code
