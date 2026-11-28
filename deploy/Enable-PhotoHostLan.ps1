[CmdletBinding(SupportsShouldProcess)]
param([Parameter(Mandatory)][System.Net.IPAddress]$LanAddress)
$ErrorActionPreference = 'Stop'
$identity = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
if (!$identity.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'App-specific port forwarding and firewall configuration require an elevated PowerShell.'
}
$address = $LanAddress.IPAddressToString
if ($address -notmatch '^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)') {
    throw 'Specify a private LAN IPv4 address assigned to this PC.'
}
if (!(Get-NetIPAddress -IPAddress $address -ErrorAction SilentlyContinue)) {
    throw 'The supplied LAN address is not assigned to this PC.'
}
$helper = (& wsl -d photohost --exec wslpath -a (Join-Path $PSScriptRoot 'canonical-env.sh')).Trim()
if ($LASTEXITCODE -ne 0 -or !$helper) { throw 'Cannot locate the canonical configuration helper.' }
& wsl -d photohost -u root --exec bash $helper validate
if ($LASTEXITCODE -ne 0) { throw 'Validate the protected /srv/photohost/.env before configuring LAN access.' }
$wslAddresses = (& wsl -d photohost --exec hostname -I) -replace "`0", ''
if ($LASTEXITCODE -ne 0) { throw 'Could not read the photohost address.' }
$target = ($wslAddresses.Trim() -split '\s+')[0]
if ($target -notmatch '^\d{1,3}(\.\d{1,3}){3}$') { throw 'No WSL IPv4 address found.' }
$listeners = Get-NetTCPConnection -State Listen -LocalPort 80 -ErrorAction SilentlyContinue
if ($listeners | Where-Object { $_.LocalAddress -notin @('127.0.0.1', '::1') }) {
    throw 'Windows port 80 is already in use on a non-loopback interface. No existing listener will be replaced.'
}
$addresses = @($address)
if ($listeners) {
    $response = Invoke-WebRequest http://127.0.0.1/photos/ -TimeoutSec 10
    if ($response.Headers['X-PhotoHost'] -ne '1') {
        throw 'An unrelated loopback listener uses port 80. No listener will be replaced.'
    }
} else {
    $addresses += '127.0.0.1'
}
if (Get-NetFirewallRule -Name 'PhotoHost-LAN-HTTP' -ErrorAction SilentlyContinue) {
    throw 'PhotoHost firewall rule already exists; remove only that app rule before reconfiguring.'
}
if ($PSCmdlet.ShouldProcess("127.0.0.1:80 and ${address}:80", "Forward to photohost ${target}:80; open Private LocalSubnet only")) {
    $added = @()
    $createdFirewall = $false
    try {
        foreach ($listen in $addresses) {
            & netsh interface portproxy add v4tov4 "listenaddress=$listen" listenport=80 "connectaddress=$target" connectport=80
            if ($LASTEXITCODE -ne 0) { throw "Failed to forward $listen." }
            $added += $listen
        }
        New-NetFirewallRule -Name 'PhotoHost-LAN-HTTP' -DisplayName 'PhotoHost LAN HTTP' `
            -Direction Inbound -Action Allow -Protocol TCP -LocalPort 80 `
            -LocalAddress $address -Profile Private -RemoteAddress LocalSubnet | Out-Null
        $createdFirewall = $true
        & wsl -d photohost -u root --exec bash $helper add-lan-host $address
        if ($LASTEXITCODE -ne 0) { throw 'Could not add the LAN address to the protected PhotoHost configuration.' }
    } catch {
        if ($createdFirewall) { Remove-NetFirewallRule -Name 'PhotoHost-LAN-HTTP' }
        foreach ($listen in $added) {
            & netsh interface portproxy delete v4tov4 "listenaddress=$listen" listenport=80 | Out-Null
        }
        throw
    }
    Write-Host "Added $address to PHOTOHOST_ALLOWED_HOSTS. Run .\deploy\Start-PhotoHost.ps1 to apply it."
}
