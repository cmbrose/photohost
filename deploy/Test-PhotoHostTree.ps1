[CmdletBinding()]
param(
    # Commit or branch to verify; its committed tree is exported, so working-tree edits are ignored.
    [string]$Rev = 'HEAD',
    # Report recorded passes without running anything; exits 1 when a suite has none.
    [switch]$CheckOnly,
    # Run every suite even when a pass is already recorded for identical inputs.
    [switch]$Rerun
)

$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\PhotoHostAdmission.ps1"
. "$PSScriptRoot\PhotoHostRelease.ps1"

function Invoke-TreeGate($Job) {
    $repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
    $commit = (& git -C $repo rev-parse --verify "$Rev^{commit}").Trim()
    $tree = (& git -C $repo rev-parse "$commit^{tree}").Trim()
    $keys = Get-PhotoHostSuiteKeys -Repo $repo -Commit $commit
    $missing = if ($Rerun) { @($keys.Keys) } else { @(Get-PhotoHostUnverified -Keys $keys) }

    "commit $($commit.Substring(0, 8)) tree $($tree.Substring(0, 8))"
    foreach ($name in $keys.Keys) {
        '  {0,-8} {1}  {2}' -f $name, $keys[$name].Substring(0, 12), $(if ($name -in $missing) { 'no recorded pass' } else { 'cached' })
    }
    if ($CheckOnly) {
        $Job.code = [int][bool]$missing
        return
    }
    if (-not $missing) { return }

    $clock = [Diagnostics.Stopwatch]::StartNew()
    $wslRepo = (& wsl -d photohost -u root --exec wslpath -a $repo).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $wslRepo) { throw 'Could not resolve the verification checkout.' }
    $dir = Get-PhotoHostReleaseWorkDir verification $wslRepo
    $tarball = Join-Path $dir.Windows "photohost-verify-$($Job.record.id).tar"
    try {
        & git -C $repo archive --format=tar -o $tarball $commit
        if ($LASTEXITCODE -ne 0) { throw 'git archive failed' }
        $wslTarball = "$($dir.Wsl)/$([IO.Path]::GetFileName($tarball))"
        $specs = @($missing | ForEach-Object { "$_=$($keys[$_])" })
        # Run the script from the committed tree so what is tested is what runs it.
        $launch = 'script=$(mktemp); tar -xOf "$1" deploy/verify.sh > "$script"; bash "$script" "$2" "$3" "$1" "${@:4}"; rc=$?; rm -f "$script"; exit $rc'
        & wsl -d photohost -u root --exec env "PHOTOHOST_WINDOW_JOB_ID=$($Job.record.id)" bash -c $launch _ $wslTarball $commit $tree @specs
        $code = $LASTEXITCODE
    } finally {
        Remove-Item $tarball -ErrorAction SilentlyContinue
    }
    'verification {0} in {1:N0}s' -f $(if ($code -eq 0) { 'passed' } else { 'FAILED' }), $clock.Elapsed.TotalSeconds
    $Job.code = $code
    if ($code -ne 0) { throw "Verification exited $code. Reconcile job $($Job.record.id) and any surviving shards." }
}

$job = Enter-WindowJob (Get-ProductionWindowStore) verify
$job.code = 0
$certain = $false
try {
    Invoke-TreeGate $job
    $certain = $true
} finally { Complete-WindowJob $job $certain }
exit $job.code
