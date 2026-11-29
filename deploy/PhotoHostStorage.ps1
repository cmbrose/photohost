# Finds the Windows volume that holds the PhotoHost originals. Dot-sourced by Start-PhotoHost.ps1 and
# Move-PhotoHostOriginals.ps1.
#
# /srv/photohost/storage.conf pins the volume by its Windows volume GUID. Drive letters and labels can
# change (or be taken by another disk), so they are never trusted: the letter is looked up again at
# every start, and the distro then checks a store id inside the folder before mounting it for use.

function Get-PhotoHostStorageConfig {
    # $null when storage.conf is absent (the originals stay on the distro disk).
    $lines = @(& wsl -d photohost -u root --exec bash -c 'cat /srv/photohost/storage.conf 2>/dev/null || true')
    if ($LASTEXITCODE -ne 0) { throw 'Could not read /srv/photohost/storage.conf; PhotoHost was not touched.' }
    if (-not ($lines -match '\S')) { return $null }
    $guid = $lines | ForEach-Object { if ($_ -match '^originals_volume_guid=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$') { $Matches[1] } } | Select-Object -First 1
    $folder = $lines | ForEach-Object { if ($_ -match '^originals_path=([A-Za-z0-9._-]+(\\[A-Za-z0-9._-]+)*)$') { $Matches[1] } } | Select-Object -First 1
    if (-not $guid -or -not $folder) { throw '/srv/photohost/storage.conf is incomplete; PhotoHost was not touched.' }
    [pscustomobject]@{ Guid = $guid; Path = $folder }
}

function Find-PhotoHostVolume {
    # Exactly one healthy, fixed NTFS volume with a drive letter, found by GUID (normal use) or by
    # label (only to choose the volume when the move is first set up).
    param([string]$Guid, [string]$Label)
    if ((-not $Guid) -eq (-not $Label)) { throw 'Give either a volume GUID or a label.' }
    $volumes = @(Get-Volume -ErrorAction Stop)
    $matched = if ($Guid) { @($volumes | Where-Object { $_.UniqueId -ieq "\\?\Volume{$Guid}\" }) }
               else { @($volumes | Where-Object { $_.FileSystemLabel -ceq $Label }) }
    $usable = @($matched | Where-Object {
            $_.DriveType -eq 'Fixed' -and $_.FileSystemType -eq 'NTFS' -and $_.DriveLetter -and $_.HealthStatus -eq 'Healthy' })
    if ($usable.Count -ne 1) {
        $what = if ($Guid) { "volume $Guid" } else { "volume labelled '$Label'" }
        throw "Expected exactly one healthy NTFS $what with a drive letter but found $($usable.Count). Connect it and retry; PhotoHost was not touched."
    }
    $usable[0]
}

function Get-PhotoHostVolumeGuid {
    param([Parameter(Mandatory)]$Volume)
    if ($Volume.UniqueId -notmatch '^\\\\\?\\Volume\{([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\}\\$') {
        throw "Unexpected volume id '$($Volume.UniqueId)'."
    }
    $Matches[1].ToLowerInvariant()
}

function Get-PhotoHostOriginalsPath {
    # '' when the originals live on the distro disk, else X:\folder on the pinned volume.
    # Throws (so callers start nothing) when the volume or folder is missing.
    $config = Get-PhotoHostStorageConfig
    if (-not $config) { return '' }
    $volume = Find-PhotoHostVolume -Guid $config.Guid
    $path = "$($volume.DriveLetter):\$($config.Path)"
    if (-not (Test-Path -LiteralPath $path -PathType Container)) { throw "$path does not exist; PhotoHost was not touched." }
    $path
}

# The feedback audit uses this check on every component below the pinned volume
# and on an actual new directory/file, not just on a sibling with a similar ACL.
function Assert-PhotoHostPrivateAuditPath([string]$Path) {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Reparse point in audit path: $Path" }
    $trusted = @([Security.Principal.WindowsIdentity]::GetCurrent().User.Value, 'S-1-5-18', 'S-1-5-32-544')
    $acl = Get-Acl -LiteralPath $Path -ErrorAction Stop
    $sd = [Security.AccessControl.RawSecurityDescriptor]::new($acl.Sddl)
    $volumeRoot = $item.FullName -eq 'D:\'
    if ($null -eq $sd.DiscretionaryAcl -or (-not $volumeRoot -and $sd.Owner.Value -notin $trusted)) {
        throw "Unprotected owner or DACL: $Path"
    }
    foreach ($ace in $sd.DiscretionaryAcl) {
        # Include inherited and inherit-only grants; reject unfamiliar or callback ACEs.
        if ($ace.AceType -eq 'AccessDenied') { continue }
        if ($ace.AceType -eq 'AccessAllowed') {
            if ($ace.SecurityIdentifier.Value -in $trusted) { continue }
            # D:\ need not itself be private, but others must not be granted
            # delete-child, write-DACL, write-owner or generic-all on that parent.
            if ($volumeRoot -and (($ace.AceFlags -band [Security.AccessControl.AceFlags]::InheritOnly) -or
                -not ($ace.AccessMask -band (0x40 -bor 0x40000 -bor 0x80000 -bor 0x10000000)))) { continue }
        }
        throw "Audit path is not private to the owner, SYSTEM and local Administrators: $Path"
    }
}
