# Library for the private release-record wrapper (see AGENTS.md "Release records and routing"). Dot-sourced by
# Invoke-PhotoHostRelease.ps1 and by the isolated-fixture contract harness Test-PhotoHostRelease.ps1, so the harness
# drives exactly the code the wrapper runs. Nothing here deploys, sends a router message or touches the live app.
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'PhotoHostStorage.ps1')
. (Join-Path $PSScriptRoot 'PhotoHostVerify.ps1')

$script:ReleaseSha = '^[0-9a-f]{40}(?:[0-9a-f]{24})?$'
$script:ReleaseWorkRoot = 'D:\PhotoHost\work'
$script:ReleaseLiveMarker = '/srv/photohost/deployed-commit'
$script:ReleaseOwnerOnly = 'open', 'update', 'ready', 'withdraw'
$script:ReleaseMainOnly = 'accept', 'reject', 'confirm-deployed'

function Assert-PhotoHostReleaseRole {
    param([Parameter(Mandatory)][string]$Command, [Parameter(Mandatory)][string]$Role)
    if ($Command -in $script:ReleaseOwnerOnly -and $Role -ne 'owner') { throw "Only the owner runs '$Command'." }
    if ($Command -in $script:ReleaseMainOnly -and $Role -ne 'main') { throw "Only main runs '$Command'." }
}

# Reserves (through work-dir.sh) and validates a private directory on the pinned D: volume. No alternate storage is used.
function Get-PhotoHostReleaseWorkDir {
    param([Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][string]$WslRepo)
    $pin = Get-PhotoHostStorageConfig
    if (-not $pin -or (Find-PhotoHostVolume -Guid $pin.Guid).DriveLetter -ne 'D') { throw 'The pinned PhotoHost D: volume is unavailable.' }
    foreach ($p in 'D:\', 'D:\PhotoHost', $script:ReleaseWorkRoot, (Join-Path $script:ReleaseWorkRoot '.photohost-work-root')) {
        Assert-PhotoHostPrivateAuditPath $p
    }
    $resolved = & wsl -d photohost -u root --exec env -u PHOTOHOST_WORK_ROOT sh "$WslRepo/deploy/work-dir.sh" $Name
    if ($LASTEXITCODE -ne 0 -or $resolved -cne "/mnt/d/PhotoHost/work/$Name") {
        throw "The $Name directory is unavailable; no alternate storage is used."
    }
    $windows = Join-Path $script:ReleaseWorkRoot $Name
    Assert-PhotoHostPrivateAuditPath $windows
    if ((Get-PhotoHostVolumeGuid (Get-Volume -FilePath $windows)) -cne $pin.Guid) { throw "$Name is not on the pinned volume." }
    [pscustomobject]@{ Windows = $windows; Wsl = "/mnt/d/PhotoHost/work/$Name" }
}

function Resolve-PhotoHostReleaseGit {
    param([Parameter(Mandatory)][string]$Repo, [Parameter(Mandatory)][string]$Spec)
    $id = (& git -C $Repo rev-parse --verify --quiet $Spec) 2>$null
    if ($LASTEXITCODE -ne 0 -or "$id" -notmatch $script:ReleaseSha) { throw "Could not resolve $Spec." }
    "$id".Trim()
}

# The live commit exactly as the marker states it. Anything that is not a commit id fails closed.
function Read-PhotoHostLiveMarker {
    param([string]$Marker = $script:ReleaseLiveMarker)
    $lines = @(& wsl -d photohost -u root --exec head -n 1 $Marker 2>$null)
    if ($LASTEXITCODE -ne 0 -or $lines.Count -lt 1) { throw 'The deployed-commit marker is unreadable; nothing can be confirmed.' }
    $live = "$($lines[0])".Trim()
    if ($live -notmatch $script:ReleaseSha) { throw "The deployed-commit marker does not hold a commit id: '$live'." }
    $live
}

# Ancestry is computed for one exact candidate against one exact live commit and returned with both ids, so the helper
# can refuse an answer that was not computed for the record and the marker it holds. A git failure is not "false":
# a live commit this checkout cannot see is an error, not a negative.
function Get-PhotoHostReleaseAncestry {
    param([Parameter(Mandatory)][string]$Repo, [Parameter(Mandatory)][string]$Candidate, [Parameter(Mandatory)][string]$Live)
    & git -C $Repo merge-base --is-ancestor $Candidate $Live 2>$null
    $in = switch ($LASTEXITCODE) {
        0 { $true }
        1 { $false }
        default { throw "git could not decide whether $Candidate is contained in $Live (exit $LASTEXITCODE); is the live commit present in this checkout?" }
    }
    [ordered]@{ candidate = $Candidate; live = $Live; candidate_in_live = $in }
}

function ConvertTo-PhotoHostReleaseData {
    param($Data)
    if ($null -eq $Data) { return [ordered]@{} }
    if ($Data -is [string]) { return $(if ($Data.Trim()) { $Data | ConvertFrom-Json -AsHashtable } else { [ordered]@{} }) }
    if ($Data -is [System.Collections.IDictionary]) { return [ordered]@{} + $Data }
    ConvertTo-Json -InputObject $Data -Depth 8 -Compress | ConvertFrom-Json -AsHashtable
}

# Builds the complete helper request. The candidate is resolved once from -Rev; -Data.commit may only restate it.
function Get-PhotoHostReleaseRequest {
    param(
        [Parameter(Mandatory)][string]$Repo, [Parameter(Mandatory)][string]$Command, [Parameter(Mandatory)][string]$Role,
        [Parameter(Mandatory)][string]$Actor, [string]$Rev = 'HEAD', $Data = @{}, [string]$RequestKey,
        [string]$Marker = $script:ReleaseLiveMarker, [string]$MainRef = 'refs/heads/main'
    )
    Assert-PhotoHostReleaseRole -Command $Command -Role $Role
    $input_ = ConvertTo-PhotoHostReleaseData $Data
    $facts = $null
    if ($Command -ne 'list') {
        $commit = Resolve-PhotoHostReleaseGit -Repo $Repo -Spec "$Rev^{commit}"
        if ($input_.Contains('commit') -and "$($input_['commit'])".Trim()) {
            $named = Resolve-PhotoHostReleaseGit -Repo $Repo -Spec "$($input_['commit'])^{commit}"
            if ($named -ne $commit) {
                throw "-Rev '$Rev' is $commit but -Data.commit is $named. Name one candidate; nothing was run."
            }
            $input_['commit'] = $commit
        }
        $facts = [ordered]@{ commit = $commit }
        if ($Command -in 'open', 'ready') {
            if ($Command -eq 'ready' -and $Rev -eq 'HEAD' -and (& git -C $Repo status --porcelain)) {
                throw 'Mark ready from a clean, committed checkout: the gate verifies committed files only.'
            }
            $mainHead = Resolve-PhotoHostReleaseGit -Repo $Repo -Spec $MainRef
            $base = (& git -C $Repo merge-base $mainHead $commit).Trim()
            if ($LASTEXITCODE -ne 0 -or $base -notmatch $script:ReleaseSha) { throw 'No merge base with main.' }
            $branch = @(& git -C $Repo for-each-ref --points-at $commit --format='%(refname:short)' refs/heads | Where-Object { $_ -ne 'main' })[0]
            if (-not $branch) { $branch = (& git -C $Repo symbolic-ref --short -q HEAD) }
            $facts['tree'] = Resolve-PhotoHostReleaseGit -Repo $Repo -Spec "$commit^{tree}"
            $facts['base'] = $base
            $facts['branch'] = if ($branch) { "$branch".Trim() } else { 'detached' }
            $facts['main_head'] = $mainHead
            $facts['gate_keys'] = Get-PhotoHostSuiteKeys -Repo $Repo -Commit $commit
        }
        if ($Command -eq 'confirm-deployed') {
            $live = Read-PhotoHostLiveMarker -Marker $Marker
            $facts['ancestry'] = Get-PhotoHostReleaseAncestry -Repo $Repo -Candidate $commit -Live $live
        }
    }
    $request = [ordered]@{ command = $Command; role = $Role; actor = $Actor; facts = $facts; input = $input_ }
    if ($RequestKey) { $request['request_key'] = $RequestKey }
    $request
}

# Runs release_record.py in an offline container whose only writable mount is the records directory. The request travels
# as base64 of UTF-8 because Windows PowerShell mangles non-ASCII and appends CRLF on stdin.
function Invoke-PhotoHostReleaseHelper {
    param(
        [Parameter(Mandatory)]$Request, [Parameter(Mandatory)][string]$WslRepo, [Parameter(Mandatory)][string]$WslRecords,
        [string]$WslVerified = '/srv/photohost/verified', [string]$WslMarker = $script:ReleaseLiveMarker,
        [int]$LockTimeoutSeconds = 30
    )
    $json = ConvertTo-Json -InputObject $Request -Depth 8 -Compress
    $payload = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json))
    $run = @('docker', 'run', '--rm', '-i', '--user', '0:0', '--read-only', '--log-driver', 'none', '--network', 'none',
        '--cpus', '1', '--pids-limit', '64', '-e', 'PYTHONDONTWRITEBYTECODE=1', '-e', "PHOTOHOST_RELEASE_LOCK_TIMEOUT=$LockTimeoutSeconds",
        '--mount', "type=bind,src=$WslRecords,dst=/records",
        '--mount', "type=bind,src=$WslRepo/deploy/release_record.py,dst=/release_record.py,readonly",
        '--mount', "type=bind,src=$WslVerified,dst=/verified,readonly",
        '--mount', "type=bind,src=$WslMarker,dst=/deployed-commit,readonly",
        '--entrypoint', 'python', 'photohost-duplicate-eval-test:latest', '/release_record.py', '--b64')
    $output = $payload | & wsl -d photohost -u root --exec @run
    [pscustomobject]@{ Code = $LASTEXITCODE; Output = ($output -join "`n") }
}
