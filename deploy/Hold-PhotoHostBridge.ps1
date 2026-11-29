#requires -Version 7.5
[CmdletBinding()]param(
    [Parameter(Mandatory)][ValidateSet('incident-poll','suggestion-poll','suggestion-metadata')][string]$Bridge,
    [Parameter(Mandatory)][int]$CallerPid
)
. "$PSScriptRoot\PhotoHostAdmission.ps1"
Invoke-WindowBridgePipe (Get-ProductionWindowStore) $Bridge $CallerPid
