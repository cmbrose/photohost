<#
.SYNOPSIS
Sets or clears the notice shown on the maintenance page while PhotoHost is unavailable.

.EXAMPLE
.\deploy\Set-PhotoHostMaintenance.ps1 -Message 'Moving the library to a larger disk.' -Until (Get-Date).AddHours(2)

.EXAMPLE
.\deploy\Set-PhotoHostMaintenance.ps1 -Clear

.NOTES
The notice is a small file the ingress serves, so it takes effect at once and needs no restart. It is shown only
while the application is down and the ingress is still up (an unavailable API, Start-PhotoHost.ps1 -Maintenance,
Stop-PhotoHost.ps1 -KeepIngress). While the whole distro is stopped nothing can serve it. Start-PhotoHost.ps1
clears any notice at the end of a start that took the app down, and never replaces one you set.
#>
[CmdletBinding(DefaultParameterSetName = 'Set')]
param(
    [Parameter(Mandatory, ParameterSetName = 'Set', Position = 0)][string]$Message,
    # When PhotoHost is expected back. Shown in the viewer's local time.
    [Parameter(ParameterSetName = 'Set')][datetime]$Until,
    [Parameter(Mandatory, ParameterSetName = 'Clear')][switch]$Clear
)
$ErrorActionPreference = 'Stop'
if ($Clear) {
    $arguments = @('clear')
} else {
    if ($Message.Length -lt 1 -or $Message.Length -gt 200 -or $Message -match '\p{Cc}') {
        throw 'The message must be 1 to 200 characters on a single line.'
    }
    $end = '-'
    if ($PSBoundParameters.ContainsKey('Until')) {
        $end = $Until.ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss'Z'", [cultureinfo]::InvariantCulture)
    }
    $arguments = @('set', [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($Message)), $end)
}
# Runs the deployed release's own helper from a protected path, like Start-PhotoHost.ps1 does for start.sh. No
# double quotes in this text: Windows PowerShell 5.1 passes them to wsl.exe unescaped.
$launch = @(
    'set -eu; export LC_ALL=C.UTF-8; r=/srv/photohost; c=$(head -n1 $r/deployed-commit);'
    '[[ $c =~ ^[0-9a-f]{40,64}$ ]] || { echo ''No deployed commit'' >&2; exit 1; };'
    'd=$r/releases/$c;'
    '[[ -f $d/deploy/unavailable.sh ]] || { echo ''The deployed release has no maintenance page yet'' >&2; exit 1; };'
    'for p in /srv $r $r/releases $d $d/deploy $d/deploy/unavailable.sh; do'
    '[[ ! -L $p && $(stat -c %u $p) == 0 ]] && (( (8#$(stat -c %a $p) & 0022) == 0 )) || { echo ''Unprotected release path; refusing'' >&2; exit 1; };'
    'done;'
    'exec bash $d/deploy/unavailable.sh $@'
) -join ' '
& wsl -d photohost -u root --exec bash -c $launch _ @arguments
if ($LASTEXITCODE -ne 0) { throw 'The maintenance notice was not changed.' }
if ($Clear) { Write-Host 'Maintenance notice cleared.' } else { Write-Host 'Maintenance notice set.' }
