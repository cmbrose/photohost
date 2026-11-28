# Publishes the deployed source tree to the public GitHub repository as one new commit
# (the root commit when the repository is empty). Local main stays authoritative: the
# public history never contains private commits, authors or agent refs, only snapshots
# of trees that are live. Run from the main checkout only with owner approval
# for the publication destination, visibility, identity and one-time/recurring scope.
[CmdletBinding()]
param(
    # A literal HTTPS endpoint or an existing absolute local directory, not a remote name.
    [string]$RemoteUrl = 'https://github.com/cmbrose/photohost.git',
    [string]$Branch = 'main',
    [string]$AuthorName = 'Caleb Brose',
    [string]$AuthorEmail = '5447118+cmbrose@users.noreply.github.com',
    # Instance-specific patterns (addresses, tailnet, account and private names), one
    # extended regular expression per line, matched case-insensitively. Kept outside
    # the checkout so the patterns themselves are never published. The approved public
    # author name appears in LICENSE, so do not list it.
    [string]$DenyList = (Join-Path $env:LOCALAPPDATA 'PhotoHost\publication-denylist.txt'),
    # Publish this commit instead of the deployed one. Requires -AllowUndeployed.
    [string]$Rev,
    # For dry runs and local test remotes only; never permits a network push.
    [switch]$AllowUndeployed,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$marker = '/srv/photohost/deployed-commit'
$maxBlobBytes = 5MB
$binaryAllowed = '\.(png|ico|woff2?)$'
# Generic leak patterns; extended regular expressions that are also valid in .NET.
$builtin = @(
    '-----BEGIN [A-Z ]*PRIVATE KEY-----',
    'gh[pousr]_[A-Za-z0-9]{30,}',
    'github_pat_[A-Za-z0-9_]{40,}',
    'AKIA[0-9A-Z]{16}',
    'xox[baprs]-[A-Za-z0-9-]{10,}',
    '[A-Za-z]:\\+Users\\+[A-Za-z]',
    '/mnt/[a-z]/Users/',
    'tail[0-9a-f]{4,}\.ts\.net'
)

function Invoke-Git {
    $out = & git -C $repo @args
    if ($LASTEXITCODE -ne 0) { throw "git $args failed" }
    $out
}

$targetRef = "refs/heads/$Branch"
Invoke-Git check-ref-format $targetRef | Out-Null

$localRemote = [IO.Path]::IsPathFullyQualified($RemoteUrl) -and -not $RemoteUrl.StartsWith('\\')
if ($localRemote) {
    $drive = [IO.DriveInfo]::new([IO.Path]::GetPathRoot($RemoteUrl))
    $localRemote = $drive.DriveType -in @([IO.DriveType]::Fixed, [IO.DriveType]::Removable, [IO.DriveType]::Ram) -and
        (Test-Path -LiteralPath $RemoteUrl -PathType Container)
}
$uri = $null
$httpsRemote = [Uri]::TryCreate($RemoteUrl, [UriKind]::Absolute, [ref]$uri) -and $uri.Scheme -eq 'https'
if (-not $localRemote -and -not $httpsRemote) {
    throw 'Use a literal HTTPS endpoint or an existing absolute local directory, not a remote name.'
}
if ($AllowUndeployed -and -not $localRemote -and -not $DryRun) {
    throw '-AllowUndeployed cannot be used for a network publication.'
}

# Explicit pushurl disables pushInsteadOf; both transports use the same insteadOf
# expansion, which ls-remote --get-url resolves without contacting the endpoint.
$publicationRemote = "photohost-publication-$([guid]::NewGuid().ToString('n'))"
$remoteArgs = @('-c', "remote.$publicationRemote.url=$RemoteUrl",
                '-c', "remote.$publicationRemote.pushurl=$RemoteUrl")
$transportUrls = @(Invoke-Git @remoteArgs ls-remote --get-url -- $publicationRemote)
if ($transportUrls.Count -ne 1 -or $transportUrls[0] -cne $RemoteUrl) {
    throw 'Git rewrites the approved publication endpoint. Refusing before remote contact.'
}

if ($AllowUndeployed) {
    if (-not $Rev) { throw '-AllowUndeployed requires an explicit -Rev.' }
} else {
    $deployed = "$(& wsl -d photohost -u root --exec bash -c "head -n1 $marker 2>/dev/null || true")".Trim()
    if (-not $deployed) { throw "No deployed commit in $marker; deploy before publishing." }
    if (-not $Rev) { $Rev = $deployed }
}
$source = Invoke-Git rev-parse --verify "$Rev^{commit}"
if (-not $AllowUndeployed) {
    if ($source -ne $deployed) { throw "Publish only the live commit ($deployed), not $source." }
    & git -C $repo merge-base --is-ancestor $source main
    if ($LASTEXITCODE -ne 0) { throw "$source is not on main." }
}
$tree = Invoke-Git rev-parse "$source^{tree}"

if (-not (Test-Path -LiteralPath $DenyList)) {
    throw "Missing $DenyList. Add the instance's private patterns (one per line) before publishing."
}
$patterns = @(Get-Content -LiteralPath $DenyList | ForEach-Object { $_.Trim() } | Where-Object { $_ -and -not $_.StartsWith('#') })
if (-not $patterns) { throw "$DenyList has no patterns." }
$patterns += $builtin

$work = Join-Path ([IO.Path]::GetTempPath()) "photohost-publish-$PID"
New-Item -ItemType Directory -Path $work -Force | Out-Null
try {
    $patternFile = Join-Path $work 'patterns'
    [IO.File]::WriteAllText($patternFile, ($patterns -join "`n") + "`n", [Text.UTF8Encoding]::new($false))

    # Findings name files only; printing the matching text could leak it into logs.
    $problems = [Collections.Generic.List[string]]::new()
    $hits = & git -C $repo grep -I -i -E -l -f $patternFile $source --
    if ($LASTEXITCODE -gt 1) { throw 'git grep failed.' }
    foreach ($hit in @($hits)) { if ($hit) { $problems.Add("private or secret pattern: $($hit.Substring($source.Length + 1))") } }

    $paths = @(Invoke-Git -c core.quotepath=off ls-tree -r --name-only $source)
    foreach ($path in $paths) {
        foreach ($pattern in $patterns) {
            if ($path -match $pattern) { $problems.Add("private or secret pattern in a file name: $path"); break }
        }
    }
    # Paths go as arguments: piping them adds a carriage return that defeats the rules.
    for ($i = 0; $i -lt $paths.Count; $i += 100) {
        $batch = $paths[$i..([Math]::Min($i + 99, $paths.Count - 1))]
        $ignored = & git -C $repo check-ignore --no-index -- @batch
        if ($LASTEXITCODE -gt 1) { throw 'git check-ignore failed.' }
        foreach ($path in @($ignored)) { if ($path) { $problems.Add("matches an ignore rule: $path") } }
    }

    foreach ($line in Invoke-Git -c core.quotepath=off ls-tree -r -l $source) {
        $meta, $path = $line -split "`t", 2
        $size = ($meta -split '\s+')[3]
        if ($size -ne '-' -and [int64]$size -gt $maxBlobBytes) { $problems.Add("larger than $($maxBlobBytes / 1MB) MB: $path") }
    }
    if ((Invoke-Git rev-parse --show-object-format) -ne 'sha1') { throw 'Only SHA-1 repositories are supported.' }
    $emptyTree = '4b825dc642cb6eb9a060e54bf8d69288fbee4904'
    foreach ($line in Invoke-Git -c core.quotepath=off diff --numstat $emptyTree $tree) {
        $added, $removed, $path = $line -split "`t", 3
        if ($added -eq '-' -and $path -notmatch $binaryAllowed) { $problems.Add("unexpected binary file: $path") }
    }

    if ($problems.Count) {
        $problems | ForEach-Object { Write-Host "  $_" }
        throw "Refusing to publish $source; fix the findings above in a new commit on main."
    }

    # A command-local remote avoids configured mirror mode, pushurl fan-out and
    # fetch maps that overwrite local refs.
    $remote = @(Invoke-Git @remoteArgs ls-remote --refs -- $publicationRemote $targetRef)
    $parent = $null
    if ($remote -and $remote[0]) {
        $parent = ($remote[0] -split '\s+')[0]
        Invoke-Git @remoteArgs fetch --quiet --no-tags --no-recurse-submodules --refmap= -- $publicationRemote $targetRef | Out-Null
        if ((Invoke-Git rev-parse FETCH_HEAD) -ne $parent) { throw "$Branch moved during the fetch; run again." }
        $publishedTree = Invoke-Git rev-parse "$parent^{tree}"
        if ($publishedTree -eq $tree) { Write-Host "Already published: $Branch $parent has tree $tree."; return }
        # The published tree must be one that this commit's history already had;
        # otherwise GitHub has changes (for example a merged pull request) that local
        # main lacks, and publishing would silently revert them.
        $last = $null
        foreach ($line in Invoke-Git log --format='%H %T' $source) {
            $commit, $commitTree = $line -split ' '
            if ($commitTree -eq $publishedTree) { $last = $commit; break }
        }
        if (-not $last) {
            throw "Published $Branch ($parent) has a tree that $source never had. Bring those changes into local main first."
        }
        $message = 'Update to the current release'
    } else {
        $message = 'Initial commit'
    }
    foreach ($pattern in $patterns) {
        if ($message -match $pattern) {
            throw 'Refusing to publish: the generic commit message matches a private or secret pattern.'
        }
    }

    $messageFile = Join-Path $work 'message'
    [IO.File]::WriteAllText($messageFile, $message + "`n", [Text.UTF8Encoding]::new($false))
    $saved = @{}
    # UTC dates so the public history does not reveal the machine's time zone.
    $date = "$([DateTimeOffset]::UtcNow.ToUnixTimeSeconds()) +0000"
    $identity = @{
        GIT_AUTHOR_NAME = $AuthorName; GIT_AUTHOR_EMAIL = $AuthorEmail; GIT_AUTHOR_DATE = $date
        GIT_COMMITTER_NAME = $AuthorName; GIT_COMMITTER_EMAIL = $AuthorEmail; GIT_COMMITTER_DATE = $date
    }
    foreach ($name in $identity.Keys) {
        $saved[$name] = [Environment]::GetEnvironmentVariable($name)
        [Environment]::SetEnvironmentVariable($name, $identity[$name])
    }
    try {
        $parentArgs = if ($parent) { @('-p', $parent) } else { @() }
        $new = Invoke-Git commit-tree --no-gpg-sign $tree @parentArgs -F $messageFile
    } finally {
        foreach ($name in $saved.Keys) {
            if ($null -eq $saved[$name]) {
                Remove-Item -LiteralPath "Env:$name"
            } else {
                [Environment]::SetEnvironmentVariable($name, $saved[$name])
            }
        }
    }

    $header = Invoke-Git cat-file -p $new
    $expected = "$AuthorName <$AuthorEmail> $date"
    if (@($header | Where-Object { $_ -like 'author *' -or $_ -like 'committer *' } | Where-Object { $_ -notlike "* $expected" }).Count) {
        throw "Commit $new does not carry the public identity only."
    }
    if (@($header | Where-Object { $_ -like 'gpgsig*' }).Count) { throw "Commit $new is signed." }
    if (@($header | Where-Object { $_ -like 'parent *' }).Count -ne [int][bool]$parent) { throw "Commit $new has unexpected parents." }

    Write-Host "Source $source (tree $tree) -> $Branch commit $new$(if ($parent) { " on $parent" } else { ' (root)' })."
    if ($DryRun) { Write-Host 'Dry run; nothing pushed.'; return }
    # Keep normal pre-push safeguards, but never publish incidental tags or submodules.
    Invoke-Git @remoteArgs push --quiet --no-mirror --no-follow-tags --recurse-submodules=no -- $publicationRemote "${new}:$targetRef" | Out-Null
    Write-Host "Published $new to $RemoteUrl $Branch."
} finally {
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
}
