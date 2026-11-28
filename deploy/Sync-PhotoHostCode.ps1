[CmdletBinding()]
param(
    [switch]$Initialize,
    # Skips the main/clean/ancestry checks. Use only with the user's explicit approval.
    [switch]$Force
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$marker = '/srv/photohost/deployed-commit'
. (Join-Path $PSScriptRoot 'PhotoHostVerify.ps1')

function Invoke-Git {
    $out = & git -C $repo @args
    if ($LASTEXITCODE -ne 0) { throw "git $args failed" }
    $out
}

$commit = Invoke-Git rev-parse HEAD
$branch = Invoke-Git rev-parse --abbrev-ref HEAD
$dirty = [bool](Invoke-Git status --porcelain)
$deployed = ''
if (-not $Initialize) {
    $deployed = "$(& wsl -d photohost -u root --exec bash -c "head -n1 $marker 2>/dev/null || true")".Trim()
}

# Every session shares one live app, and a sync copies the whole tree. Deploying a tree
# that does not contain what is live silently removes other sessions' features.
if ($Force) {
    Write-Warning "Forced deploy of $branch@$commit (dirty=$dirty) over deployed '$deployed'."
    if ($dirty) { Write-Warning 'Only committed files are deployed; uncommitted changes are left out.' }
} else {
    if ($branch -ne 'main') {
        throw "Deploy only from the main checkout (current branch: $branch). Hand the branch to the main session to merge and deploy."
    }
    if ($dirty) { throw 'Commit before deploying; the live app must match a commit on main.' }
    if ($deployed) {
        $null = & git -C $repo rev-parse --verify --quiet "$deployed^{commit}"
        if ($LASTEXITCODE -ne 0) { throw "Deployed commit $deployed is not in this repository; merge it first." }
        & git -C $repo merge-base --is-ancestor $deployed HEAD
        if ($LASTEXITCODE -ne 0) { throw "HEAD does not contain deployed commit $deployed; merge it first so live features are kept." }
    }
    if (-not $Initialize) {
        $unverified = @(Get-PhotoHostUnverified -Keys (Get-PhotoHostSuiteKeys -Repo $repo -Commit $commit))
        if ($unverified) {
            throw "HEAD has no recorded passing run for: $($unverified -join ', '). Run .\deploy\Test-PhotoHostTree.ps1 first (identical inputs are cached)."
        }
    }
}

# Deploy exactly the committed tree, so untracked or ignored local files can never reach the live app.
$archive = Join-Path ([IO.Path]::GetTempPath()) "photohost-deploy-$([guid]::NewGuid().ToString('n')).tar"
& git -C $repo archive --format=tar -o $archive $commit
if ($LASTEXITCODE -ne 0) { throw 'git archive failed' }

$vars = [ordered]@{
    PHOTOHOST_SOURCE = $repo; PHOTOHOST_ARCHIVE = $archive; PHOTOHOST_COMMIT = $commit; PHOTOHOST_BRANCH = $branch
    PHOTOHOST_DIRTY = [int]$dirty; PHOTOHOST_EXPECTED_DEPLOYED = $deployed; PHOTOHOST_FORCE = [int][bool]$Force
}
$saved = @{ WSLENV = $env:WSLENV }
try {
    $entries = @($env:WSLENV -split ':' | Where-Object { $_ -and ($_ -split '/')[0] -notin $vars.Keys })
    foreach ($name in $vars.Keys) {
        $saved[$name] = [Environment]::GetEnvironmentVariable($name)
        [Environment]::SetEnvironmentVariable($name, [string]$vars[$name])
        $entries += if ($name -in 'PHOTOHOST_SOURCE', 'PHOTOHOST_ARCHIVE') { "$name/p" } else { $name }
    }
    $env:WSLENV = $entries -join ':'
    $mode = if ($Initialize) { 'initialize' } else { 'sync' }
    & wsl -d photohost -u root --exec bash -c 'set -eo pipefail; tar -xOf "$PHOTOHOST_ARCHIVE" deploy/copy-app.sh | bash -s -- "$1"' -- $mode
    if ($LASTEXITCODE -ne 0) { throw 'App code sync failed. Existing data and .env were not replaced.' }
} finally {
    foreach ($name in $saved.Keys) { [Environment]::SetEnvironmentVariable($name, $saved[$name]) }
    Remove-Item $archive -ErrorAction SilentlyContinue
}
