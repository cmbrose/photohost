# The Windows owner starts the offline audit; DrvFS's mode bits do not describe an NTFS DACL.
[CmdletBinding()]
param([switch]$CheckOnly)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\PhotoHostAdmission.ps1"

function Invoke-FeedbackAudit($Job) {
    $pin = Get-PhotoHostStorageConfig
    if (-not $pin -or (Find-PhotoHostVolume -Guid $pin.Guid).DriveLetter -ne 'D') { throw 'The pinned PhotoHost D: volume is unavailable.' }
    $work = 'D:\PhotoHost\work'
    $ownerRoot = Join-Path $work 'recognition-improvement'
    foreach ($p in 'D:\', 'D:\PhotoHost', $work, (Join-Path $work '.photohost-work-root')) { Assert-PhotoHostPrivateAuditPath $p }
    $repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
    $wslRepo = (& wsl -d photohost -u root --exec wslpath -a $repo).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $wslRepo) { throw 'Could not resolve the audit checkout.' }
    $resolved = & wsl -d photohost -u root --exec env -u PHOTOHOST_WORK_ROOT sh "$wslRepo/deploy/work-dir.sh" recognition-improvement
    if ($LASTEXITCODE -ne 0 -or $resolved -cne '/mnt/d/PhotoHost/work/recognition-improvement') { throw 'Recognition work directory unavailable.' }
    Assert-PhotoHostPrivateAuditPath $ownerRoot
    if ((Get-PhotoHostVolumeGuid (Get-Volume -FilePath $ownerRoot)) -cne $pin.Guid) { throw 'Audit directory is not on the pinned volume.' }
    $commit = (& git -C $repo rev-parse --verify HEAD).Trim()
    if ($LASTEXITCODE -ne 0 -or $commit -notmatch '^[0-9a-f]{40,64}$') { throw 'Could not identify the audit revision.' }
    if (-not $CheckOnly) {
        $dirty = & git -C $repo status --porcelain
        if ($LASTEXITCODE -ne 0 -or $dirty) { throw 'Snapshot-producing audits need a clean committed checkout.' }
    }

    $runId = [DateTime]::UtcNow.ToString('yyyyMMddTHHmmss') + '-' + [guid]::NewGuid().ToString('n').Substring(0,8)
    $folder = (New-Item -ItemType Directory -Path (Join-Path $ownerRoot $runId)).FullName
    $probe = Join-Path $folder '.audit-bind'
    $handle = $null
    try {
        Assert-PhotoHostPrivateAuditPath $folder
        $nonce = [guid]::NewGuid().ToString('n')
        # Check inheritance on a file created via DrvFS with the writer's umask.
        # Hold a Windows read handle denying writes/deletion through the audit.
        $writeProbe = 'set -euC; umask 077; cd "$1"; printf %s "$2" > .audit-bind'
        & wsl -d photohost -u root --exec sh -c $writeProbe sh "$resolved/$runId" $nonce
        if ($LASTEXITCODE -ne 0) { throw 'Could not create an exclusive DrvFS privacy probe.' }
        $handle = [IO.File]::Open($probe, [IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::Read)
        Assert-PhotoHostPrivateAuditPath $probe
        if ([IO.File]::ReadAllText($probe) -cne $nonce) { throw 'Windows and WSL do not see the same probe.' }
        $action = if ($CheckOnly) { 'check' } else { 'audit' }
        # Mint the writer's transient receipt only here, after the native checks. An
        # untrusted marker in the data directory alone must never authorize a snapshot.
        $launch = @'
set -eu
repo=$1 id=$2 nonce=$3 revision=$4 action=$5 job=$6
work=/mnt/d/PhotoHost/work/recognition-improvement/$id
state=/srv/photohost/run/recognition-improvement
[ "$(realpath "$work")" = "$work" ] && [ "$(findmnt -rn -T "$work" -o TARGET)" = /mnt/d ] &&
    [ ! -L "$work/.audit-bind" ] && [ "$(cat "$work/.audit-bind")" = "$nonce" ] ||
    { echo "Windows and WSL do not see the same audit directory" >&2; exit 1; }
[ "$(realpath "$state")" = "$state" ] && [ "$(stat -c '%u:%a' "$state")" = 0:700 ] ||
    { echo "Private audit state unavailable" >&2; exit 1; }
for f in run.lock ledger.sqlite context-current.json; do
    [ -f "$state/$f" ] && [ ! -L "$state/$f" ] || { echo "Missing or linked audit state: $f" >&2; exit 1; }
done
[ -s "$state/ledger.sqlite" ] || { echo "Existing feedback ledger is empty" >&2; exit 1; }
umask 077
proof=$(mktemp /dev/shm/photohost-audit.XXXXXXXX)
trap 'rm -f -- "$proof"' EXIT
printf '%s %s %s\n' "$id" "$(stat -c '%d:%i' "$work")" "$nonce" > "$proof"
set -- docker run --rm --name "photohost-feedback-$job" --user 0:0 --read-only --log-driver none --network none --cpus 1 --memory 2g \
    --mount "type=bind,src=$repo,dst=/code,readonly" \
    --mount "type=bind,src=$work,dst=/audit-run" \
    --mount "type=bind,src=$proof,dst=/run/photohost-audit-proof,readonly" \
    -w /code -e PYTHONPATH=/code -e PYTHONDONTWRITEBYTECODE=1 -e TMPDIR=/audit-run -e SQLITE_TMPDIR=/audit-run \
    --entrypoint python
case "$action" in
    check) "$@" --mount "type=bind,src=$state,dst=/private,readonly" photohost-worker:local \
        -m worker.audit_feedback --private-root /private --check-storage ;;
    audit) "$@" --mount "type=bind,src=$state,dst=/private" \
        --mount type=bind,src=/srv/photohost/db,dst=/db,readonly photohost-worker:local \
        -m worker.audit_feedback --private-root /private --source /db/photos.sqlite --context /private/context-current.json \
        --code-version "$revision" --deployed-version "$(head -n 1 /srv/photohost/deployed-commit)" ;;
    *) exit 2 ;;
esac
# End of script (Windows PowerShell can append a CRLF to stdin).
'@
        ($launch -replace "`r", '') | & wsl -d photohost -u root --exec sh -s -- $wslRepo $runId $nonce $commit $action $Job.record.id
        if ($LASTEXITCODE -ne 0) { throw 'Feedback audit refused or failed; no alternate storage was used.' }
        if (-not $CheckOnly) {
            foreach ($name in 'intent.json', 'snapshot.sqlite', 'report.json') { Assert-PhotoHostPrivateAuditPath (Join-Path $folder $name) }
        }
    } finally {
        if ($handle) {
            $handle.Dispose()
            [IO.File]::Delete($probe)
        }
        # Keep incomplete run evidence; remove only our own empty reservation.
        if (-not [IO.Directory]::EnumerateFileSystemEntries($folder).GetEnumerator().MoveNext()) { [IO.Directory]::Delete($folder) }
    }
}

$job = Enter-WindowJob (Get-ProductionWindowStore) feedback
$certain = $false
try {
    Invoke-FeedbackAudit $job
    $certain = $true
} finally { Complete-WindowJob $job $certain }
