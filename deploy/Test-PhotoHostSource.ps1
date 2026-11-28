[CmdletBinding()]
param(
    [string]$PublisherPath = (Join-Path $PSScriptRoot 'Publish-PhotoHostSource.ps1')
)

$ErrorActionPreference = 'Stop'
$work = Join-Path ([IO.Path]::GetTempPath()) "photohost-source-test-$([guid]::NewGuid().ToString('n'))"
$fixture = Join-Path $work 'source'
$remote = Join-Path $work 'remote.git'
$otherRemote = Join-Path $work 'other.git'
$publisher = Join-Path $fixture 'deploy\Publish-PhotoHostSource.ps1'
$hooks = Join-Path $work 'hooks'
$gitExecutable = (Get-Command git -CommandType Application | Select-Object -First 1).Source
$contactGuard = @{ Forbid = $false; Attempted = $false }
$fixtureDeployed = $null

function git {
    if ($contactGuard.Forbid -and
        ((($args -contains 'ls-remote') -and ($args -notcontains '--get-url')) -or
            ($args -contains 'fetch') -or ($args -contains 'push'))) {
        $contactGuard.Attempted = $true
        throw 'Offline refusal test attempted remote contact.'
    }
    & $gitExecutable @args
}

function Invoke-FixtureGit {
    $output = & git @args
    if ($LASTEXITCODE -ne 0) { throw "Fixture git $args failed." }
    $output
}

function Assert-True([bool]$Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
}

function Write-FixtureFile([string]$Path, [string]$Text) {
    [IO.File]::WriteAllText($Path, $Text, [Text.UTF8Encoding]::new($false))
}

# The publisher sees a synthetic deployed commit, never the real WSL marker.
function wsl {
    if ($fixtureDeployed) { $fixtureDeployed } else { Invoke-FixtureGit -C $fixture rev-parse HEAD }
}

function Assert-RefusedBeforeContact([hashtable]$Options, [string]$ExpectedError) {
    $contactGuard.Forbid = $true
    $contactGuard.Attempted = $false
    $refused = $false
    try {
        try { & $publisher @Options } catch {
            if ($_.Exception.Message -notlike $ExpectedError) { throw }
            $refused = $true
        }
        Assert-True $refused "Expected refusal: $ExpectedError"
        Assert-True (-not $contactGuard.Attempted) 'Refusal occurred after remote contact.'
    } finally {
        $contactGuard.Forbid = $false
    }
}

$saved = @{}
foreach ($name in @('GIT_CONFIG_GLOBAL', 'GIT_CONFIG_NOSYSTEM')) {
    $saved[$name] = [Environment]::GetEnvironmentVariable($name)
}
try {
    New-Item -ItemType Directory -Path (Split-Path $publisher), $hooks -Force | Out-Null
    $env:GIT_CONFIG_GLOBAL = Join-Path $work 'gitconfig'
    $env:GIT_CONFIG_NOSYSTEM = '1'
    Write-FixtureFile $env:GIT_CONFIG_GLOBAL ''
    Copy-Item -LiteralPath $PublisherPath -Destination $publisher
    Invoke-FixtureGit init --quiet --initial-branch=main --template= $fixture
    Invoke-FixtureGit init --quiet --bare --initial-branch=main --template= $remote
    Invoke-FixtureGit init --quiet --bare --initial-branch=main --template= $otherRemote
    Invoke-FixtureGit -C $fixture config user.name 'Private Fixture'
    Invoke-FixtureGit -C $fixture config user.email 'private@example.test'
    Invoke-FixtureGit -C $fixture config core.autocrlf false
    Invoke-FixtureGit -C $fixture config core.hooksPath $hooks

    $deny = Join-Path $work 'denylist'
    Write-FixtureFile $deny "not-present-in-fixture`n"
    $content = Join-Path $fixture 'content.txt'
    Write-FixtureFile $content "First release`n"
    Invoke-FixtureGit -C $fixture add content.txt
    Invoke-FixtureGit -C $fixture commit --quiet -m 'Synthetic private initial subject'
    Invoke-FixtureGit -C $fixture branch private-work
    $privateInitial = Invoke-FixtureGit -C $fixture rev-parse HEAD
    Invoke-FixtureGit -C $fixture remote add publication $remote
    Invoke-FixtureGit -C $fixture config remote.publication.mirror true
    Invoke-FixtureGit -C $fixture config remote.publication.push 'refs/heads/*:refs/heads/*'
    Invoke-FixtureGit -C $fixture config remote.publication.fetch '+refs/*:refs/*'
    Invoke-FixtureGit -C $fixture config --add remote.publication.pushurl $remote
    Invoke-FixtureGit -C $fixture config --add remote.publication.pushurl $otherRemote
    Invoke-FixtureGit -C $fixture config "url.$otherRemote.pushInsteadOf" $remote
    Invoke-FixtureGit -C $fixture config push.default matching
    Invoke-FixtureGit -C $fixture config push.followTags true

    $options = @{
        RemoteUrl = $remote; DenyList = $deny; AllowUndeployed = $true; Rev = 'HEAD'
        AuthorName = 'Public Fixture'; AuthorEmail = 'public@example.test'
    }
    & $publisher @options -DryRun
    Assert-True (@(Invoke-FixtureGit --git-dir=$remote for-each-ref).Count -eq 0) 'Dry run pushed refs.'
    & $publisher @options
    $first = Invoke-FixtureGit --git-dir=$remote rev-parse main
    Assert-True ((Invoke-FixtureGit --git-dir=$remote rev-list --count main) -eq '1') 'Initial publication included private ancestry.'
    $message = (Invoke-FixtureGit --git-dir=$remote log -1 --format=%B main) -join "`n"
    Assert-True ($message.Trim() -eq 'Initial commit') 'Initial message is not generic.'
    Assert-True ((Invoke-FixtureGit --git-dir=$remote rev-parse 'main^{tree}') -eq
        (Invoke-FixtureGit -C $fixture rev-parse 'HEAD^{tree}')) 'Initial tree differs from the selected source.'
    Write-Host 'PASS: initial publication and dry run.'

    Invoke-FixtureGit -C $fixture tag -a private-tag $first -m 'Synthetic private annotation'
    Write-FixtureFile $content "Second release`n"
    Invoke-FixtureGit -C $fixture add content.txt
    Invoke-FixtureGit -C $fixture commit --quiet -m 'Synthetic unlisted private subject'
    $privateSecond = Invoke-FixtureGit -C $fixture rev-parse HEAD
    $hook = Join-Path $hooks 'pre-push'
    Write-FixtureFile $hook "#!/bin/sh`nexit 23`n"
    $refused = $false
    try { & $publisher @options } catch {
        if ($_.Exception.Message -notlike 'git *push * failed') { throw }
        $refused = $true
    }
    Assert-True $refused 'Publisher bypassed the rejecting pre-push hook.'
    Assert-True ((Invoke-FixtureGit --git-dir=$remote rev-parse main) -eq $first) 'Rejected push changed the remote.'
    Write-Host 'PASS: pre-push rejection preserves the remote.'

    Write-FixtureFile $hook "#!/bin/sh`nexit 0`n"
    & $publisher @options
    $second = Invoke-FixtureGit --git-dir=$remote rev-parse main
    Assert-True ($second -ne $first) 'Update was not published.'
    $message = (Invoke-FixtureGit --git-dir=$remote log -1 --format=%B main) -join "`n"
    Assert-True ($message.Trim() -eq 'Update to the current release') 'Private subjects appeared in the public message.'
    Assert-True ((Invoke-FixtureGit --git-dir=$remote rev-parse 'main^') -eq $first) 'Update is not parented on the public history.'
    Assert-True ((Invoke-FixtureGit --git-dir=$remote rev-parse 'main^{tree}') -eq
        (Invoke-FixtureGit -C $fixture rev-parse 'HEAD^{tree}')) 'Published update has the wrong tree.'
    $refs = @(Invoke-FixtureGit --git-dir=$remote for-each-ref '--format=%(refname)')
    Assert-True ($refs.Count -eq 1 -and $refs[0] -eq 'refs/heads/main') 'Publication sent incidental refs.'
    $types = @(Invoke-FixtureGit --git-dir=$remote cat-file --batch-all-objects '--batch-check=%(objecttype)')
    Assert-True (@($types | Where-Object { $_ -eq 'commit' }).Count -eq 2) 'Private commit objects were uploaded.'
    Assert-True (@($types | Where-Object { $_ -eq 'tag' }).Count -eq 0) 'Private tag objects were uploaded.'
    Assert-True (@(Invoke-FixtureGit --git-dir=$otherRemote for-each-ref).Count -eq 0) 'Publication followed an incidental push URL.'
    Assert-True ((Invoke-FixtureGit -C $fixture remote) -eq 'publication') 'Publication persisted a temporary remote.'
    Assert-True ((Invoke-FixtureGit -C $fixture rev-parse main) -eq $privateSecond) 'Fetch overwrote local main.'
    Assert-True ((Invoke-FixtureGit -C $fixture rev-parse private-work) -eq $privateInitial) 'Publication changed a private branch.'
    Write-Host 'PASS: generic update, exact branch-only push and unchanged private refs under conflicting Git defaults.'

    & $publisher @options
    Assert-True ((Invoke-FixtureGit --git-dir=$remote rev-parse main) -eq $second) 'Republishing changed the remote.'
    Write-FixtureFile $deny "Second release`n"
    Assert-RefusedBeforeContact $options 'Refusing to publish *'
    Assert-True ((Invoke-FixtureGit --git-dir=$remote rev-parse main) -eq $second) 'Failed same-tree scan changed the remote.'
    Write-FixtureFile $deny "not-present-in-fixture`n"
    Write-Host 'PASS: same-tree publication still enforces scan findings before contact.'

    $network = $options.Clone()
    $network.RemoteUrl = 'https://publication.example.test/repository.git'
    Assert-RefusedBeforeContact $network '-AllowUndeployed cannot be used for a network publication.'
    $network.AllowUndeployed = $false
    $network.Rev = $privateInitial
    Assert-RefusedBeforeContact $network 'Publish only the live commit *'
    $tree = Invoke-FixtureGit -C $fixture rev-parse 'HEAD^{tree}'
    $fixtureDeployed = Invoke-FixtureGit -C $fixture commit-tree $tree -p HEAD -m 'Synthetic off-main commit'
    $network.Rev = $fixtureDeployed
    Assert-RefusedBeforeContact $network '* is not on main.'
    $fixtureDeployed = $null
    Write-Host 'PASS: network publications cannot bypass the deployed-main rule.'

    $alias = $options.Clone()
    $alias.RemoteUrl = 'publication'
    Assert-RefusedBeforeContact $alias 'Use a literal HTTPS endpoint *'
    $rewriteKey = "url.https://unapproved.example.test/repository.git.insteadOf"
    Invoke-FixtureGit -C $fixture config $rewriteKey $remote
    Assert-RefusedBeforeContact $options 'Git rewrites the approved publication endpoint.*'
    Invoke-FixtureGit -C $fixture config --unset $rewriteKey
    Invoke-FixtureGit -C $fixture config $rewriteKey $network.RemoteUrl
    $network.AllowUndeployed = $true
    $network.DryRun = $true
    $network.Rev = 'HEAD'
    Assert-RefusedBeforeContact $network 'Git rewrites the approved publication endpoint.*'
    Invoke-FixtureGit -C $fixture config --unset $rewriteKey
    Write-Host 'PASS: remote aliases and local/HTTPS URL rewrites refused before contact.'

    $refused = $false
    $options.Branch = 'main:refs/tags/unreviewed'
    try { & $publisher @options } catch {
        if ($_.Exception.Message -notlike 'git check-ref-format * failed') { throw }
        $refused = $true
    }
    Assert-True $refused 'Invalid branch ref was accepted.'
    Write-Host 'PASS: no-op republish and invalid branch refusal.'
} finally {
    foreach ($name in $saved.Keys) {
        if ($null -eq $saved[$name]) {
            Remove-Item -LiteralPath "Env:$name"
        } else {
            [Environment]::SetEnvironmentVariable($name, $saved[$name])
        }
    }
    if (Test-Path -LiteralPath $work) { Remove-Item -LiteralPath $work -Recurse -Force }
}
