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
. (Join-Path $PSScriptRoot 'PhotoHostVerify.ps1')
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
    if ($missing) { exit 1 }
    return
}
if (-not $missing) { return }

$clock = [Diagnostics.Stopwatch]::StartNew()
$tarball = Join-Path ([IO.Path]::GetTempPath()) "photohost-verify-$([guid]::NewGuid().ToString('n')).tar"
try {
    & git -C $repo archive --format=tar -o $tarball $commit
    if ($LASTEXITCODE -ne 0) { throw 'git archive failed' }
    $wslTarball = (& wsl -d photohost -u root --exec wslpath -a $tarball).Trim()
    $specs = @($missing | ForEach-Object { "$_=$($keys[$_])" })
    # Run the script from the committed tree so what is tested is what runs it.
    $launch = 'script=$(mktemp); tar -xOf "$1" deploy/verify.sh > "$script"; bash "$script" "$2" "$3" "$1" "${@:4}"; rc=$?; rm -f "$script"; exit $rc'
    & wsl -d photohost -u root --exec bash -c $launch _ $wslTarball $commit $tree @specs
    $code = $LASTEXITCODE
} finally {
    Remove-Item $tarball -ErrorAction SilentlyContinue
}
'verification {0} in {1:N0}s' -f $(if ($code -eq 0) { 'passed' } else { 'FAILED' }), $clock.Elapsed.TotalSeconds
exit $code
