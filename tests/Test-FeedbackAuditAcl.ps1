# Windows-only companion to the Linux feedback audit tests. Uses an empty, disposable D: fixture.
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\deploy\PhotoHostStorage.ps1')
$pin = Get-PhotoHostStorageConfig
if (-not $pin -or (Find-PhotoHostVolume -Guid $pin.Guid).DriveLetter -ne 'D') { throw 'Private D: storage unavailable.' }
$work = 'D:\PhotoHost\work\recognition-improvement'
foreach ($p in 'D:\', 'D:\PhotoHost', 'D:\PhotoHost\work', $work) { Assert-PhotoHostPrivateAuditPath $p }
$dir = (New-Item -ItemType Directory -Path (Join-Path $work ('acl-test-' + [guid]::NewGuid().ToString('n')))).FullName
$file = Join-Path $dir 'empty'
$link = Join-Path $dir 'junction'
function Assert-Refused([string]$Path, [string]$Reason) {
    try { Assert-PhotoHostPrivateAuditPath $Path }
    catch { if ($_.Exception.Message -like "$Reason*") { return }; throw }
    throw "Accepted an unsafe fixture: $Path"
}
try {
    $null = New-Item -ItemType File -Path $file
    Assert-PhotoHostPrivateAuditPath $dir
    Assert-PhotoHostPrivateAuditPath $file
    $acl = Get-Acl -LiteralPath $file
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
        [Security.Principal.SecurityIdentifier]::new('S-1-5-32-545'), 'Read', 'Allow'))
    Set-Acl -LiteralPath $file -AclObject $acl
    Assert-Refused $file 'Audit path is not private'
    $null = New-Item -ItemType Junction -Path $link -Target $dir
    Assert-Refused $link 'Reparse point'
} finally {
    if (Test-Path -LiteralPath $link) { [IO.Directory]::Delete($link) }
    [IO.File]::Delete($file)
    [IO.Directory]::Delete($dir)
}
