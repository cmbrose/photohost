[CmdletBinding()]
param([switch]$Resume, [switch]$FromClipboard)

$ErrorActionPreference = 'Stop'
if ($Resume -and $FromClipboard) { throw 'Use -Resume or -FromClipboard, not both.' }

$setup = '/srv/photohost/app/deploy/enable-tailscale.sh'
if ($Resume) {
    & wsl -d photohost -u root --exec bash $setup --resume
} else {
    $secret = $null
    try {
        if ($FromClipboard) {
            $authKey = ([string](Get-Clipboard -Raw)).Trim()
        } else {
            $secret = Read-Host -Prompt 'Paste the one-time Tailscale auth key, then press Enter' -AsSecureString
            $authKey = [System.Net.NetworkCredential]::new('', $secret).Password.Trim()
        }
        if (-not [regex]::IsMatch($authKey, '\Atskey-auth-[A-Za-z0-9-]+\z')) {
            if ($FromClipboard) {
                throw 'The clipboard must contain only the full tskey-auth-... value. Use Copy when Tailscale displays the new key.'
            }
            throw 'The prompt did not receive a plain tskey-auth-... value. Copy the key and rerun with -FromClipboard.'
        }
        $authKey | & wsl -d photohost -u root --exec bash $setup
    } finally {
        $authKey = $null
        if ($null -ne $secret) { $secret.Dispose() }
    }
}
if ($LASTEXITCODE -ne 0) { throw 'PhotoHost Tailscale setup failed. Existing library data and Windows networking were not changed.' }
