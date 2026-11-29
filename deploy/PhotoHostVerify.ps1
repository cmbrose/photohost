$ErrorActionPreference = 'Stop'

# A suite's key hashes the tracked files it depends on plus its container image, so a pass recorded
# for one tree is valid for every other commit whose inputs are identical. Exclusions are
# deliberate: a new path counts as an input unless it is listed here.
$script:VerifyRoot = '/srv/photohost/verified'
$script:VerifyRunner = @(
    'deploy/PhotoHostVerify.ps1', 'deploy/Test-PhotoHostTree.ps1', 'deploy/verify.sh', 'deploy/pytest_shard.py',
    'deploy/PhotoHostAdmission.ps1', 'deploy/PhotoHostWindow.ps1', 'deploy/PhotoHostStorage.ps1', 'deploy/PhotoHostRelease.ps1',
    '.github/skills/automated-improvement-agent/SKILL.md', 'api/suggestion-router.md'
)
$script:VerifySuites = [ordered]@{
    python = @{
        # Keep in sync with deploy/verify.sh.
        Image = 'photohost-duplicate-eval-test:latest'
        CompilerImage = 'node:22@sha256:e13726ca604184d7a91fcacab1fc09eefd642dc28e79ac34e85540dd93b78cfb'
        # test_maintenance_page.py runs the shell inside Stop-PhotoHost.ps1 and Set-PhotoHostMaintenance.ps1, and the
        # startup tests compare the readiness probe in Start-PhotoHost.ps1 with Start-PhotoHostOnBoot.ps1's copy, so
        # those four operator scripts are inputs.
        Exclude = '\.md$|^\.github/|^api/frontend/|^api/changelog\.json$|^deploy/(?!(?:Stop-PhotoHost|Set-PhotoHostMaintenance|Start-PhotoHost|Start-PhotoHostOnBoot)\.ps1$)[^/]+\.ps1$'
    }
    browser = @{
        Image = 'photohost-contribution-browser:latest'
        Exclude = '\.md$|^\.git(?!hub/extensions/(health-incidents|suggestion-router)/)|^worker/|^sync/|^tests/|^fixtures/|^api/tests/test_|^api/changelog\.json$|^deploy/(?!nginx\.conf$|bridge-admission(?:\.test)?\.mjs$|maintenance/public/)|^Dockerfile$|^compose\.yml$|^Makefile$|^requirements|^\.env\.example$|^conftest\.py$'
    }
    # Adding a changelog entry reruns only this suite, which checks the entry rules.
    changelog = @{
        Image = 'photohost-duplicate-eval-test:latest'
        Include = '^api/__init__\.py$|^api/changelog\.(json|py)$|^api/tests/test_changelog\.py$|^conftest\.py$|^pyproject\.toml$'
    }
}

function Get-PhotoHostSuiteKeys {
    param([Parameter(Mandatory)][string]$Repo, [Parameter(Mandatory)][string]$Commit)
    $listing = @(& git -C $Repo ls-tree -r --full-tree $Commit)
    if ($LASTEXITCODE -ne 0) { throw "git ls-tree $Commit failed" }
    $names = @($script:VerifySuites.Values | ForEach-Object { $_.Image; if ($_.CompilerImage) { $_.CompilerImage } } | Select-Object -Unique)
    $ids = @(& wsl -d photohost -u root --exec docker image inspect --format '{{.Id}}' $names)
    if ($LASTEXITCODE -ne 0 -or $ids.Count -ne $names.Count) {
        throw 'Verification images are missing from the photohost distro.'
    }
    $keys = [ordered]@{}
    foreach ($name in $script:VerifySuites.Keys) {
        $suite = $script:VerifySuites[$name]
        $inputs = foreach ($line in $listing) {
            $path = ($line -split "`t", 2)[1]
            $used = if ($suite.Include) { $path -match $suite.Include } else { $path -notmatch $suite.Exclude }
            if ($path -in $script:VerifyRunner -or $used) { $line }
        }
        $imageIds = @($ids[[array]::IndexOf($names, $suite.Image)])
        if ($suite.CompilerImage) { $imageIds += $ids[[array]::IndexOf($names, $suite.CompilerImage)] }
        $text = "$name`n" + ($imageIds -join "`n") + "`n" + ($inputs -join "`n")
        $hash = [Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($text))
        $keys[$name] = [Convert]::ToHexString($hash).Substring(0, 32).ToLowerInvariant()
    }
    $keys
}

# Returns the suites that have no recorded pass for the given keys.
function Get-PhotoHostUnverified {
    param([Parameter(Mandatory)]$Keys)
    $records = @($Keys.Keys | ForEach-Object { "$script:VerifyRoot/$_/$($Keys[$_]).json" })
    $found = @(& wsl -d photohost -u root --exec bash -c 'for p in "$@"; do [ -f "$p" ] && echo "$p"; done; true' _ @records)
    if ($LASTEXITCODE -ne 0) { throw 'Verification cache lookup failed.' }
    @($Keys.Keys | Where-Object { "$script:VerifyRoot/$_/$($Keys[$_]).json" -notin $found })
}
