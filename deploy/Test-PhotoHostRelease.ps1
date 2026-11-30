# Contract harness for the release-record wrapper: drives the real library functions (PhotoHostRelease.ps1, the same
# code Invoke-PhotoHostRelease.ps1 runs) and the real offline helper container against an ISOLATED fixture on D:.
# It never touches /srv/photohost/deployed-commit, /srv/photohost/verified or D:\PhotoHost\work\release-coordination:
# the repository, records, verified passes and live marker are all fixture copies, so a false confirmation can be
# provoked without shared state. The only shared-state access is one read-only `list` through the real wrapper.
#
# This script is NOT part of the Test-PhotoHostTree gate (deploy/*.ps1 are not python-suite inputs). Run it whenever
# release_record.py, PhotoHostRelease.ps1 or Invoke-PhotoHostRelease.ps1 changes:  .\deploy\Test-PhotoHostRelease.ps1
[CmdletBinding()]
param([switch]$KeepFixture)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'PhotoHostRelease.ps1')

$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$wslRepo = (& wsl -d photohost -u root --exec wslpath -a $repo).Trim()
if ($LASTEXITCODE -ne 0 -or -not $wslRepo) { throw 'Could not resolve the checkout.' }
$fixtures = Get-PhotoHostReleaseWorkDir -Name 'release-contract-fixture' -WslRepo $wslRepo
$evidence = Get-PhotoHostReleaseWorkDir -Name 'release-coordination-evidence' -WslRepo $wslRepo
$runId = "run-$([guid]::NewGuid().ToString('N').Substring(0, 12))"
$fixWin = Join-Path $fixtures.Windows $runId
$fixWsl = "$($fixtures.Wsl)/$runId"
$gitRepo = Join-Path $fixWin 'repo'
$markerWin = Join-Path $fixWin 'deployed-commit'
$markerWsl = "$fixWsl/deployed-commit"
$verifiedWsl = "$fixWsl/verified"
$script:Lines = [Collections.Generic.List[string]]::new()
$script:Failures = 0

function Write-Log([string]$Line) { $script:Lines.Add($Line); Write-Host $Line }
function Check([string]$Name, [bool]$Ok, [string]$Detail = '') {
    if (-not $Ok) { $script:Failures++ }
    Write-Log ("{0} {1}{2}" -f $(if ($Ok) { 'PASS' } else { 'FAIL' }), $Name, $(if ($Detail) { "  [$(($Detail -replace '\s+', ' ').Trim())]" } else { '' }))
}
function Fixture-Git {
    & git -C $gitRepo -c user.name=fixture -c user.email=fixture@example.invalid -c commit.gpgsign=false -c core.autocrlf=false @args | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "fixture git $($args -join ' ') failed" }
}
function Fixture-Commit([string]$File, [string]$Message) {
    [IO.File]::WriteAllText((Join-Path $gitRepo $File), "$Message`n")
    Fixture-Git add $File
    Fixture-Git commit -q -m $Message
}
function Rev([string]$Name) { (& git -C $gitRepo rev-parse --verify "$Name^{commit}").Trim() }
function Set-Marker([string]$Sha) { [IO.File]::WriteAllText($markerWin, "$Sha`nbranch=fixture`n") }
function Short([string]$Sha) { $Sha.Substring(0, 12) }

function New-Records([string]$Name) {
    $win = Join-Path $fixWin "records-$Name"
    New-Item -ItemType Directory -Force -Path $win | Out-Null
    [pscustomobject]@{ Win = $win; Wsl = "$fixWsl/records-$Name" }
}
function Send-Request($Records, $Request) {
    $r = Invoke-PhotoHostReleaseHelper -Request $Request -WslRepo $wslRepo -WslRecords $Records.Wsl -WslVerified $verifiedWsl -WslMarker $markerWsl -LockTimeoutSeconds 5
    $json = try { $r.Output | ConvertFrom-Json -AsHashtable } catch { $null }
    [pscustomobject]@{ Code = $r.Code; Json = $json; Raw = $r.Output }
}
function Release($Records, [string]$Command, [string]$Rev, $Data = @{}, [string]$Role = 'owner') {
    $request = Get-PhotoHostReleaseRequest -Repo $gitRepo -Command $Command -Role $Role -Actor "harness-$Role" -Rev $Rev -Data $Data -Marker $markerWsl
    Send-Request $Records $request
}
function Record-Hash($Records, [string]$Sha) { (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $Records.Win "candidates\$Sha.json")).Hash }
function Record-State($Records, [string]$Sha) {
    (Send-Request $Records ([ordered]@{ command = 'show'; role = 'main'; actor = 'harness-main'; facts = [ordered]@{ commit = $Sha }; input = @{ commit = $Sha } })).Json.record.disposition.state
}
function Copy-Records($From, [string]$Name) {
    $to = New-Records $Name
    Copy-Item -Recurse -Force (Join-Path $From.Win '*') $to.Win
    $to
}
function Throws([scriptblock]$Action) { try { & $Action | Out-Null; $null } catch { $_.Exception.Message } }

try {
    Write-Log "contract harness $(Get-Date -Format 'yyyy-MM-ddTHH:mm:ssK')  fixture=$fixWin"
    New-Item -ItemType Directory -Force -Path $fixWin | Out-Null
    New-Item -ItemType Directory -Force -Path $gitRepo | Out-Null
    & git init -q -b main $gitRepo
    Fixture-Commit 'base.txt' 'M0 main'
    foreach ($name in 'cand-a', 'cand-b', 'cand-c') {
        Fixture-Git checkout -q -b $name main
        Fixture-Commit "$name.txt" "$name candidate"
    }
    # The live line contains A and C but never B, and has a second step so a moved marker is still a descendant.
    Fixture-Git checkout -q -b live cand-a
    Fixture-Git merge -q --no-ff -m 'live merges A and C' cand-c
    Fixture-Commit 'live-1.txt' 'live step 1'
    Fixture-Git branch live-1
    Fixture-Commit 'live-2.txt' 'live step 2'
    Fixture-Git checkout -q cand-b
    $A, $B, $C, $L1, $L2 = (Rev 'cand-a'), (Rev 'cand-b'), (Rev 'cand-c'), (Rev 'live-1'), (Rev 'live')
    $head = Rev 'HEAD'
    Write-Log "A=$(Short $A) B=$(Short $B) C=$(Short $C) live1=$(Short $L1) live2=$(Short $L2) HEAD=$(Short $head) (HEAD is candidate B)"

    # Fake passes for the real suite keys, in a fixture verified dir (the helper mounts it read-only).
    foreach ($sha in $A, $B, $C) {
        $keys = Get-PhotoHostSuiteKeys -Repo $gitRepo -Commit $sha
        foreach ($suite in $keys.Keys) {
            $dir = Join-Path $fixWin "verified\$suite"
            New-Item -ItemType Directory -Force -Path $dir | Out-Null
            $pass = [ordered]@{ suite = $suite; key = $keys[$suite]; commit = $sha; tree = (& git -C $gitRepo rev-parse "$sha^{tree}").Trim(); passed = 1; finished_at = '2026-12-01T00:00:00Z' }
            [IO.File]::WriteAllText((Join-Path $dir "$($keys[$suite]).json"), (ConvertTo-Json $pass -Compress))
        }
    }

    # Template records: A and B accepted, C only ready. Every scenario below works on its own copy.
    Set-Marker (Rev 'main')
    $template = New-Records 'template'
    foreach ($entry in @(@($A, 'cand-a', $true), @($B, 'cand-b', $true), @($C, 'cand-c', $false))) {
        $sha, $name, $accept = $entry
        $open = @{ correlation_key = "contract-$name"; owner = 'harness-owner'; maintenance = @{ required = 'no' }; risk = 'Fixture only.'
            rollback = 'Delete the fixture.'; evidence = 'D:\PhotoHost\work\release-contract-fixture'; post_check = @{ owner = 'main'; action = 'None; fixture.' } }
        $r = Release $template 'open' $sha $open
        Check "template open $name" ($r.Code -eq 0) $r.Json.error
        $r = Release $template 'ready' $sha
        Check "template ready $name" ($r.Code -eq 0 -and $r.Json.record.disposition.state -eq 'ready') $r.Json.error
        if ($accept) {
            $r = Release $template 'accept' $sha @{} 'main'
            Check "template accept $name" ($r.Code -eq 0 -and $r.Json.record.disposition.state -eq 'accepted')
        }
    }

    Write-Log '--- S1: HEAD is candidate B, the release names candidate A (the divergence main found)'
    $s1 = Copy-Records $template 's1'
    Set-Marker $L2
    $before = @{ A = Record-Hash $s1 $A; B = Record-Hash $s1 $B; C = Record-Hash $s1 $C }
    $msg = Throws { Release $s1 'confirm-deployed' 'HEAD' @{ commit = $A } 'main' }
    Check 'S1a -Rev HEAD with -Data.commit=A is refused before the helper runs' ($msg -match 'Name one candidate') $msg
    $msg = Throws { Release $s1 'confirm-deployed' 'HEAD' ('{"commit":"' + $A + '"}') 'main' }
    Check 'S1a2 the same refusal for a JSON-string -Data' ($msg -match 'Name one candidate') $msg
    Check 'S1a3 nothing changed' ((Record-Hash $s1 $A) -eq $before.A -and (Record-Hash $s1 $B) -eq $before.B)
    $r = Release $s1 'confirm-deployed' $B @{} 'main'
    Check 'S1b default-style HEAD candidate B is not in the live line: refused' ($r.Code -eq 1 -and $r.Json.error -match 'does not contain') $r.Json.error
    Check 'S1b2 B untouched' ((Record-Hash $s1 $B) -eq $before.B)
    $r = Release $s1 'confirm-deployed' $A @{ commit = $A } 'main'
    $dep = $r.Json.record.deployed
    Check 'S1c naming A confirms A as a descendant of the live commit' ($r.Code -eq 0 -and $r.Json.record.candidate.commit -eq $A -and $dep.relation -eq 'descendant' -and $dep.commit -eq $L2 -and $dep.candidate -eq $A) $r.Json.error
    Check 'S1c2 B and C records are byte-identical afterwards' ((Record-Hash $s1 $B) -eq $before.B -and (Record-Hash $s1 $C) -eq $before.C)
    $r = Release $s1 'confirm-deployed' $A @{} 'main'
    Check 'S1d repeating the confirmation is unchanged' ($r.Code -eq 0 -and $r.Json.status -eq 'unchanged')

    Write-Log '--- S2: forged or legacy requests reach the helper directly'
    $s2 = Copy-Records $template 's2'
    $before = Record-Hash $s2 $A
    $good = Get-PhotoHostReleaseRequest -Repo $gitRepo -Command 'confirm-deployed' -Role main -Actor harness-main -Rev $A -Marker $markerWsl
    $forged = $good | ConvertTo-Json -Depth 8 | ConvertFrom-Json -AsHashtable
    $forged.facts.ancestry.candidate = $B
    $forged.facts.ancestry.candidate_in_live = $true
    $r = Send-Request $s2 $forged
    Check 'S2a ancestry computed for B is refused for A' ($r.Code -eq 1 -and $r.Json.error -match 'ancestry was checked for') $r.Json.error
    $forged = $good | ConvertTo-Json -Depth 8 | ConvertFrom-Json -AsHashtable
    $forged.facts.commit = $B
    $forged.input = @{ commit = $A }
    $r = Send-Request $s2 $forged
    Check 'S2b facts for B with input for A: two candidates refused' ($r.Code -eq 1 -and $r.Json.error -match 'two different candidates') $r.Json.error
    $legacy = [ordered]@{ command = 'confirm-deployed'; role = 'main'; actor = 'harness-main'; facts = [ordered]@{ commit = $A; deployed_includes = $true }; input = @{ commit = $A } }
    $r = Send-Request $s2 $legacy
    Check 'S2c a bare deployed_includes flag is refused' ($r.Code -eq 1 -and $r.Json.error -match 'facts.ancestry') $r.Json.error
    $forged = $good | ConvertTo-Json -Depth 8 | ConvertFrom-Json -AsHashtable
    $forged.role = 'owner'
    $r = Send-Request $s2 $forged
    Check 'S2d the owner role cannot confirm deployment' ($r.Code -ne 0) $r.Json.error
    Check 'S2e A untouched by every forged request' ((Record-Hash $s2 $A) -eq $before -and (Record-State $s2 $A) -eq 'accepted')

    Write-Log '--- S3: the marker moves between building the request and running the helper'
    $s3 = Copy-Records $template 's3'
    Set-Marker $L1
    $before = Record-Hash $s3 $A
    $request = Get-PhotoHostReleaseRequest -Repo $gitRepo -Command 'confirm-deployed' -Role main -Actor harness-main -Rev $A -Marker $markerWsl
    Check 'S3a the request was built against the first live commit' ($request.facts.ancestry.live -eq $L1 -and $request.facts.ancestry.candidate_in_live)
    Set-Marker $L2
    $r = Send-Request $s3 $request
    Check 'S3b the moved marker is refused as retryable and names both commits' ($r.Code -eq 1 -and $r.Json.retryable -eq $true -and $r.Json.live -eq $L2 -and $r.Json.checked_live -eq $L1) $r.Json.error
    Check 'S3c the record is unchanged' ((Record-Hash $s3 $A) -eq $before)
    $r = Release $s3 'confirm-deployed' $A @{} 'main'
    Check 'S3d rerunning binds to the new live commit and confirms' ($r.Code -eq 0 -and $r.Json.record.deployed.commit -eq $L2)

    Write-Log '--- S4: a merely ready record cannot be confirmed by a later live commit'
    $s4 = Copy-Records $template 's4'
    Set-Marker $L2
    $before = Record-Hash $s4 $C
    Check 'S4a C is ready, not accepted' ((Record-State $s4 $C) -eq 'ready')
    $r = Release $s4 'confirm-deployed' $C @{} 'main'
    Check 'S4b descendant confirmation of a ready record is refused' ($r.Code -eq 1 -and $r.Json.error -match 'only an accepted' -and $r.Json.state -eq 'ready') $r.Json.error
    Check 'S4c the record is unchanged' ((Record-Hash $s4 $C) -eq $before)
    $r = Release $s4 'accept' $C @{} 'main'
    $r = Release $s4 'confirm-deployed' $C @{} 'main'
    Check 'S4d after main accepts it the same confirmation succeeds' ($r.Code -eq 0 -and $r.Json.record.deployed.state_before -eq 'accepted')

    Write-Log '--- S5: an exact marker match is a physical fact'
    $s5 = Copy-Records $template 's5'
    Set-Marker $C
    $r = Release $s5 'confirm-deployed' $C @{} 'main'
    Check 'S5a marker equal to a ready candidate is recorded as exact' ($r.Code -eq 0 -and $r.Json.record.deployed.relation -eq 'exact' -and $r.Json.record.deployed.exact -eq $true)
    Check 'S5b the other candidates keep their state' ((Record-State $s5 $A) -eq 'accepted' -and (Record-State $s5 $B) -eq 'accepted')

    Write-Log '--- S6: an unreadable or unknowable marker fails closed before anything is sent'
    $s6 = Copy-Records $template 's6'
    $before = Record-Hash $s6 $A
    foreach ($case in @(@('not a commit id', 'S6a'), @(('f' * 40), 'S6b'), @('', 'S6c'))) {
        Set-Marker $case[0]
        $msg = Throws { Release $s6 'confirm-deployed' $A @{} 'main' }
        Check "$($case[1]) marker '$($case[0])' is refused" ($msg -match 'marker|could not decide|unreadable') $msg
    }
    $absent = Throws { Get-PhotoHostReleaseRequest -Repo $gitRepo -Command 'confirm-deployed' -Role main -Actor harness-main -Rev $A -Marker "$fixWsl/no-such-marker" }
    Check 'S6d a missing marker file is refused' ($absent -match 'unreadable') $absent
    Check 'S6e the record is unchanged' ((Record-Hash $s6 $A) -eq $before)

    Write-Log '--- S7: roles are enforced before any git or container work'
    foreach ($case in @(@('open', 'main'), @('ready', 'main'), @('accept', 'owner'), @('confirm-deployed', 'owner'))) {
        $msg = Throws { Get-PhotoHostReleaseRequest -Repo $gitRepo -Command $case[0] -Role $case[1] -Actor harness -Rev $A }
        Check "S7 $($case[1]) cannot run $($case[0])" ($msg -match 'Only') $msg
    }

    Write-Log '--- S8: the real wrapper loads and reads the shared records (read-only)'
    $out = & (Join-Path $PSScriptRoot 'Invoke-PhotoHostRelease.ps1') list -Role main -Actor harness-readonly
    $json = try { ($out -join "`n") | ConvertFrom-Json -AsHashtable } catch { $null }
    Check 'S8 Invoke-PhotoHostRelease.ps1 list answers ok' ($LASTEXITCODE -eq 0 -and $json -and $json.ok) "exit $LASTEXITCODE"

    Write-Log '--- S9: once main accepts, the owner can neither withdraw nor supersede the candidate'
    $s9 = Copy-Records $template 's9'
    Fixture-Git checkout -q -b cand-d main
    Fixture-Commit 'cand-d.txt' 'cand-d revision of A'
    $D = Rev 'cand-d'
    Fixture-Git checkout -q cand-b
    $before = Record-Hash $s9 $A
    $r = Release $s9 'withdraw' $A @{ reason = 'owner found a bug' }
    Check 'S9a owner withdraw of accepted A is refused and points to a decision finding' ($r.Code -eq 1 -and $r.Json.state -eq 'accepted' -and $r.Json.error -match 'only main can stop it' -and $r.Json.error -match "severity='decision'") $r.Json.error
    $r = Release $s9 'open' $D @{ inherit_from = $A }
    Check 'S9b a revision of accepted A is refused and no record is created' ($r.Code -eq 1 -and $r.Json.accepted -contains $A -and -not (Test-Path -LiteralPath (Join-Path $s9.Win "candidates\$D.json"))) $r.Json.error
    Check 'S9c A is byte-identical and still accepted' ((Record-Hash $s9 $A) -eq $before -and (Record-State $s9 $A) -eq 'accepted')
    $r = Release $s9 'finding' $A @{ key = 'stop-a'; to = 'main'; severity = 'decision'; summary = 'Please reject A.' }
    Check 'S9d the owner can still record a decision finding for main' ($r.Code -eq 0) $r.Json.error
    $r = Release $s9 'reject' $A @{ reason = 'owner asked' } 'main'
    Check 'S9e main can reject it' ($r.Code -eq 0 -and $r.Json.record.disposition.state -eq 'rejected') $r.Json.error
    $r = Release $s9 'open' $D @{ inherit_from = $A }
    Check 'S9f after main rejects, the revision opens as a fresh draft' ($r.Code -eq 0 -and $r.Json.record.disposition.state -eq 'draft' -and $r.Json.record.revises -eq $A) $r.Json.error
}
catch {
    Check 'harness completed without an unexpected error' $false $_.Exception.Message
}
finally {
    if (-not $KeepFixture -and (Test-Path -LiteralPath $fixWin)) { Remove-Item -Recurse -Force -LiteralPath $fixWin }
    $summary = if ($script:Failures) { "FAILED: $script:Failures check(s)" } else { 'all checks passed' }
    Write-Log "result: $summary"
    $logPath = Join-Path $evidence.Windows ("release-contract-{0}.log" -f (Get-Date -AsUTC -Format 'yyyyMMddTHHmmssZ'))
    [IO.File]::WriteAllText($logPath, (($script:Lines -join "`n") + "`n"))
    Write-Host "log: $logPath"
}
exit $(if ($script:Failures) { 1 } else { 0 })
