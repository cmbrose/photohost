[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Rootfs,
    [string]$InstallDirectory = "$env:LOCALAPPDATA\PhotoHost\wsl"
)
$ErrorActionPreference = 'Stop'
$Rootfs = (Resolve-Path -LiteralPath $Rootfs).Path
$existing = (& wsl --list --quiet) -replace "`0", ''
if ($existing -contains 'photohost') { throw 'photohost already exists; refusing to replace it.' }
if (Test-Path -LiteralPath $InstallDirectory) {
    if (Get-ChildItem -LiteralPath $InstallDirectory -Force) { throw 'Choose an empty, dedicated install directory.' }
} else {
    New-Item -ItemType Directory -Path $InstallDirectory | Out-Null
}
& wsl --import photohost $InstallDirectory $Rootfs --version 2
if ($LASTEXITCODE -ne 0) {
    throw 'WSL import failed. No Windows feature or global WSL settings were changed. Check virtualization/Virtual Machine Platform with the PC owner.'
}
& (Join-Path $PSScriptRoot 'Sync-PhotoHostCode.ps1') -Initialize
& wsl -d photohost -u root --exec bash /srv/photohost/app/deploy/provision.sh
if ($LASTEXITCODE -ne 0) { throw 'Dedicated distro provisioning failed; inspect output before retrying.' }
