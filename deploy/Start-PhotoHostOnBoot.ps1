# Resumes the already-deployed PhotoHost release after Windows starts, then stays resident. Registered by
# Register-PhotoHostStartup.ps1 (installed copy: %ProgramData%\PhotoHost\startup) and run by Task Scheduler as the
# owner's own non-elevated account: the distro belongs to that account, and an elevated start would also put Docker
# and its containers in WSL's elevated mount namespace.
#
# It only resumes. It never deploys, syncs, builds, migrates or changes WSL or Windows settings; a release that
# needs a normal or maintenance start is reported and left alone. It stays resident on purpose: its
# `wsl.exe ... sleep infinity` client is what keeps the distro (and with it Docker and the app) from idling out,
# so stopping the scheduled task ends the keep-alive. Create /srv/photohost/boot-hold in the distro to make it do
# nothing at all.
#
# Exit code: 0 resumed, on hold or already running; 1 not resumed (see the log).
[CmdletBinding(SupportsShouldProcess)]
param(
    [ValidateRange(30, 3600)][int]$DistroWaitSeconds = 300,
    [string]$LogPath = (Join-Path $env:ProgramData 'PhotoHost\logs\boot.log'),
    [string]$WslPath = (Join-Path $env:SystemRoot 'System32\wsl.exe')
)
$ErrorActionPreference = 'Stop'

$script:Distro = 'photohost'
$script:Holder = $null
$script:ExitCode = 0
$script:NoLogFile = [bool]$WhatIfPreference

# Runs as root in the distro: refuse unless the release path is root-owned and not group/world writable, then
# hand over to the release's own boot.sh. It contains no double quotes because Windows PowerShell 5.1 does not
# escape them in native arguments; the commit and the path are validated before they reach it.
$script:Launcher = (@(
        'set -eu; r=/srv/photohost; d=$r/releases/$1;'
        'for p in /srv $r $r/releases $d $d/deploy $d/deploy/boot.sh $d/deploy/canonical-env.sh $d/deploy/handover.sh $d/deploy/schema-preflight.sh $d/deploy/storage.sh; do'
        '[[ $p == */storage.sh && ! -e $p && ! -L $p ]] && continue;'
        '[[ ! -L $p && $(stat -c %u $p) == 0 ]] && (( (8#$(stat -c %a $p) & 0022) == 0 )) ||'
        '{ echo ''Unprotected release path; refusing start'' >&2; exit 1; };'
        'done; exec bash $d/deploy/boot.sh $1 $2'
    ) -join ' ')

# Runs as root in a fresh wsl.exe session, after the session that resumed the release has closed. Closing that
# session used to hang up the process group of a Docker it had started, which killed docker-proxy and left port 80
# refusing connections although the readiness check inside the session had passed. It probes the web container's
# published port the way start.sh does. Exit 0 answers; 1 refuses; 2 no web container; 3 no published port; 4 no Docker.
# Same restrictions as $script:Launcher; Start-PhotoHost.ps1 carries an identical copy.
$script:PortProbe = (@(
        'set -u; sleep 3;'
        'docker info >/dev/null 2>&1 || { echo ''Docker is not answering'' >&2; exit 4; };'
        'c=$(docker ps -q --filter label=com.docker.compose.project=photohost --filter label=com.docker.compose.service=web --filter label=com.docker.compose.oneoff=False | head -n 1);'
        '[[ -n $c ]] || { echo ''No running PhotoHost web container'' >&2; exit 2; };'
        'p=$(docker port $c 8080 | head -n 1); p=${p##*:};'
        '[[ $p =~ ^[0-9]+$ ]] || { echo ''The web container publishes no port 8080'' >&2; exit 3; };'
        'for i in 1 2 3 4 5 6; do'
        '[[ $(curl -fsS --max-time 3 --noproxy ''*'' -H ''Host: localhost'' http://127.0.0.1:$p/photos/api/health 2>/dev/null) == *status*ok* ]] && { echo published port $p answers; exit 0; };'
        'sleep 2; done;'
        'echo published port $p does not answer >&2; exit 1'
    ) -join ' ')

function Write-BootLog {
    param([ValidateSet('INFO', 'WARN', 'ERROR')][string]$Level, [Parameter(Mandatory)][string]$Message)
    $line = '{0} {1,-5} {2}' -f [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ'), $Level, $Message
    Write-Host $line
    # The directory is created, with its permissions, by Register-PhotoHostStartup.ps1; never here.
    $directory = Split-Path -Parent $LogPath
    if (-not $script:NoLogFile -and $directory -and (Test-Path -LiteralPath $directory -PathType Container)) {
        try { [IO.File]::AppendAllText($LogPath, $line + "`r`n", (New-Object Text.UTF8Encoding($false))) } catch { }
    }
}

function Limit-BootLog {
    try {
        if ((Get-Item -LiteralPath $LogPath -ErrorAction Stop).Length -gt 1MB) {
            [IO.File]::Delete("$LogPath.1")
            [IO.File]::Move($LogPath, "$LogPath.1")
        }
    } catch { }
}

function Test-Elevated {
    ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Test-PrivateIPv4 {
    param([string]$Address)
    $Address -match '^(10\.\d{1,3}|192\.168|172\.(1[6-9]|2\d|3[01]))\.\d{1,3}\.\d{1,3}\z'
}

function Get-Now { [DateTime]::UtcNow }

# Arguments is a hand-built string (see $script:Launcher); output is stdout plus stderr with the NULs of wsl.exe's
# own UTF-16 messages removed.
function Invoke-Process {
    param([Parameter(Mandatory)][string]$FilePath, [string]$Arguments = '', [int]$TimeoutSeconds = 60)
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $FilePath
    $info.Arguments = $Arguments
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = [Text.Encoding]::UTF8
    $info.StandardErrorEncoding = [Text.Encoding]::UTF8
    $process = [Diagnostics.Process]::Start($info)
    try {
        $stdout = $process.StandardOutput.ReadToEndAsync()
        $stderr = $process.StandardError.ReadToEndAsync()
        $finished = $process.WaitForExit($TimeoutSeconds * 1000)
        if (-not $finished) {
            try { $process.Kill() } catch { }
            $null = $process.WaitForExit(10000)
        }
        $null = [Threading.Tasks.Task]::WaitAll([Threading.Tasks.Task[]]@($stdout, $stderr), 10000)
        $text = ''
        if ($stdout.IsCompleted) { $text += $stdout.Result }
        if ($stderr.IsCompleted) { $text += $stderr.Result }
        $text = $text.Replace([string][char]0, '').Replace([string][char]0xFEFF, '')
        $code = -1
        if ($finished) { $code = $process.ExitCode }
        [pscustomobject]@{ ExitCode = $code; Text = $text; TimedOut = (-not $finished) }
    } finally {
        $process.Dispose()
    }
}

function Invoke-Wsl {
    param([Parameter(Mandatory)][string]$Arguments, [int]$TimeoutSeconds = 60)
    if (Test-Elevated) { throw 'Refusing to execute WSL from an elevated startup process.' }
    Invoke-Process -FilePath $WslPath -Arguments $Arguments -TimeoutSeconds $TimeoutSeconds
}

function Test-DistroRunning {
    $result = Invoke-Wsl -Arguments '-l --running -q' -TimeoutSeconds 30
    $names = @($result.Text -split '[\r\n]+' | ForEach-Object { $_.Trim() })
    $names -contains $script:Distro
}

function Start-KeepAlive {
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $WslPath
    $info.Arguments = "-d $script:Distro -u root --exec sleep infinity"
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    [Diagnostics.Process]::Start($info)
}

function Stop-KeepAlive {
    if ($null -ne $script:Holder) {
        try { if (-not $script:Holder.HasExited) { $script:Holder.Kill() } } catch { }
        $script:Holder = $null
    }
}

# The client must be attached before the distro is probed or started: a distro with no client stops within seconds.
function Wait-Distro {
    $deadline = (Get-Now).AddSeconds($DistroWaitSeconds)
    while ((Get-Now) -lt $deadline) {
        if ($null -eq $script:Holder -or $script:Holder.HasExited) {
            if ($null -ne $script:Holder) { Write-BootLog WARN 'The keep-alive client exited; starting it again' }
            $script:Holder = Start-KeepAlive
        }
        Start-Sleep -Seconds 3
        if (-not $script:Holder.HasExited) {
            $probe = Invoke-Wsl -Arguments "-d $script:Distro -u root --exec true" -TimeoutSeconds 30
            if ($probe.ExitCode -eq 0 -and -not $script:Holder.HasExited) { return $true }
        }
        Start-Sleep -Seconds 5
    }
    $false
}

# 'present', 'absent' or 'error' (wsl.exe itself failed).
function Get-DistroPathState {
    param([Parameter(Mandatory)][string]$Path)
    $result = Invoke-Wsl -Arguments "-d $script:Distro -u root --exec test -e $Path" -TimeoutSeconds 30
    if ($result.TimedOut) { return 'error' }
    if ($result.ExitCode -eq 0) { return 'present' }
    if ($result.ExitCode -eq 1) { return 'absent' }
    'error'
}

function Get-DeployedCommit {
    $result = Invoke-Wsl -Arguments "-d $script:Distro -u root --exec head -n 1 /srv/photohost/deployed-commit" -TimeoutSeconds 30
    if ($result.ExitCode -ne 0) { return $null }
    $commit = $result.Text.Trim()
    if ($commit -cmatch '^[0-9a-f]{40,64}\z') { $commit } else { $null }
}

# Ok with Value '-' (originals on the distro disk) or the Windows path of the pinned originals volume. Anything
# else means: start nothing. The volume may need a moment after Windows starts, so retry for a few minutes.
function Resolve-OriginalsPath {
    param([switch]$Once)
    $conf = Get-DistroPathState '/srv/photohost/storage.conf'
    if ($conf -eq 'error') { return @{ Ok = $false; Reason = 'Could not check /srv/photohost/storage.conf. Nothing was started' } }
    if ($conf -eq 'absent') { return @{ Ok = $true; Value = '-' } }
    if (-not (Get-Command Get-PhotoHostOriginalsPath -ErrorAction SilentlyContinue)) {
        return @{ Ok = $false; Reason = 'The originals are on external storage but PhotoHostStorage.ps1 is not installed beside this script; run Register-PhotoHostStartup.ps1 again. Nothing was started' }
    }
    $deadline = (Get-Now).AddMinutes(5)
    while ($true) {
        try {
            $found = @(Get-PhotoHostOriginalsPath)
            if ($found.Count -eq 1 -and $found[0] -is [string] -and $found[0] -cmatch '^[A-Za-z]:(\\[A-Za-z0-9._-]+)+\z') {
                return @{ Ok = $true; Value = $found[0] }
            }
            return @{ Ok = $false; Reason = 'The originals path is missing or unexpected. Nothing was started' }
        } catch {
            $why = $_.Exception.Message
        }
        if ($Once -or (Get-Now) -ge $deadline) {
            return @{ Ok = $false; Reason = "The originals volume is not available ($why). Nothing was started" }
        }
        Write-BootLog WARN "The originals volume is not available yet ($why); retrying"
        Start-Sleep -Seconds 15
    }
}

# 'healthy', 'hold' or 'failed'.
function Resume-Release {
    $originals = Resolve-OriginalsPath
    if (-not $originals.Ok) { Write-BootLog ERROR $originals.Reason; return 'failed' }
    $transient = 0
    $failures = 0
    while ($true) {
        $commit = Get-DeployedCommit
        if (-not $commit) {
            $failures = $failures + 1
            if ($failures -gt 1) { Write-BootLog ERROR 'Could not read a valid deployed commit from /srv/photohost/deployed-commit'; return 'failed' }
            Write-BootLog WARN 'Could not read the deployed commit; retrying in 10 s'
            Start-Sleep -Seconds 10
            continue
        }
        $short = $commit.Substring(0, 12)
        if ((Get-DistroPathState "/srv/photohost/releases/$commit/deploy/boot.sh") -eq 'absent') {
            Write-BootLog ERROR "Deployed release $short predates automatic start (it has no deploy/boot.sh). Nothing was started; run .\deploy\Start-PhotoHost.ps1 from main after the next deploy"
            return 'failed'
        }
        Write-BootLog INFO "Resuming release $short (live log in the distro: /srv/photohost/logs/boot.log)"
        $result = Invoke-Wsl -Arguments "-d $script:Distro -u root --exec bash -c `"$script:Launcher`" _ $commit $($originals.Value)" -TimeoutSeconds 1800
        foreach ($line in ($result.Text -split '\r?\n')) {
            if ($line.Trim()) { Write-BootLog INFO "  | $line" }
        }
        if ($result.TimedOut) { Write-BootLog ERROR 'The resume did not finish within 30 minutes and was stopped'; return 'failed' }
        $code = $result.ExitCode
        if ($code -eq 0) { Write-BootLog INFO "PhotoHost release $short is running and healthy"; return 'healthy' }
        if ($code -eq 79) { Write-BootLog WARN 'boot-hold appeared during the resume; automatic start is on hold'; return 'hold' }
        if ($code -eq 77) { Write-BootLog ERROR 'A maintenance start is required (a pending schema change or interrupted maintenance). Run .\deploy\Start-PhotoHost.ps1 -Maintenance'; return 'failed' }
        if ($code -eq 78) { Write-BootLog ERROR 'No PhotoHost containers exist to resume (the app was stopped on purpose or never started). Run .\deploy\Start-PhotoHost.ps1'; return 'failed' }
        if ($code -eq 75 -or $code -eq 76) {
            $transient = $transient + 1
            if ($transient -gt 5) { Write-BootLog ERROR 'The resume was still blocked by a concurrent deploy after 5 attempts'; return 'failed' }
            $pause = 30
            if ($code -eq 75) { $pause = 10 }
            Write-BootLog WARN "A deploy changed or holds the release (exit $code); retrying in $pause s"
            Start-Sleep -Seconds $pause
            continue
        }
        $failures = $failures + 1
        if ($failures -gt 1) { Write-BootLog ERROR "The resume failed (exit $code); see the lines above and /srv/photohost/logs/boot.log"; return 'failed' }
        Write-BootLog WARN "The resume failed (exit $code); retrying once in 60 s"
        Start-Sleep -Seconds 60
    }
}

function Get-LanRules {
    $result = Invoke-Process -FilePath (Join-Path $env:SystemRoot 'System32\netsh.exe') -Arguments 'interface portproxy show v4tov4' -TimeoutSeconds 30
    foreach ($line in ($result.Text -split '\r?\n')) {
        if ($line -match '^\s*(\d{1,3}(?:\.\d{1,3}){3})\s+(\d+)\s+(\d{1,3}(?:\.\d{1,3}){3})\s+(\d+)\s*$') {
            if ([int]$Matches[2] -eq 80 -and [int]$Matches[4] -eq 80 -and (Test-PrivateIPv4 $Matches[3])) {
                [pscustomobject]@{ Listen = $Matches[1]; Target = $Matches[3] }
            }
        }
    }
}

function Get-NatAddress {
    $result = Invoke-Wsl -Arguments "-d $script:Distro --exec hostname -I" -TimeoutSeconds 30
    if ($result.ExitCode -ne 0) { return $null }
    $first = ($result.Text.Trim() -split '\s+')[0]
    if ($first -match '^\d{1,3}(\.\d{1,3}){3}$') { $first } else { $null }
}

# Check only. Never launch a privileged task or turn distro-provided text into an elevated command.
function Update-LanForwarding {
    $rules = @(Get-LanRules)
    if ($rules.Count -eq 0) { Write-BootLog INFO 'No port 80 forwarding exists (LAN access is not enabled); nothing to refresh'; return }
    $nat = Get-NatAddress
    if (-not $nat) { Write-BootLog WARN 'Could not read the distro address; LAN forwarding was not checked'; return }
    if (@($rules | Where-Object { $_.Target -ne $nat }).Count -eq 0) { Write-BootLog INFO "LAN forwarding already points at the distro address ($nat)"; return }
    Write-BootLog WARN "LAN forwarding is stale (the distro reports $nat). No automatic privileged refresh is installed. The owner must verify the address and update the existing rule manually; see README."
}

# True when the web container's published port answers from a fresh session (see $script:PortProbe).
function Test-PublishedPort {
    $result = Invoke-Wsl -Arguments "-d $script:Distro -u root --exec bash -c `"$script:PortProbe`"" -TimeoutSeconds 120
    foreach ($line in ($result.Text -split '\r?\n')) {
        if ($line.Trim()) { Write-BootLog INFO "  | $line" }
    }
    if ($result.TimedOut) {
        Write-BootLog ERROR 'The published-port check did not finish within 120 s and was stopped'
        return $false
    }
    $result.ExitCode -eq 0
}

# Only a warning: the WSL localhost relay may not work from a background session.
function Test-LocalHealth {
    for ($try = 1; $try -le 3; $try++) {
        if ($try -gt 1) { Start-Sleep -Seconds 5 }
        try {
            $response = Invoke-WebRequest -Uri 'http://localhost/photos/api/health' -UseBasicParsing -TimeoutSec 5
            if ($response.StatusCode -eq 200 -and $response.Content -match '"status"\s*:\s*"ok"') { return $true }
        } catch { }
    }
    $false
}

function Show-Plan {
    Write-BootLog INFO 'Dry run: nothing is started or changed.'
    Write-BootLog INFO "A real run holds the $script:Distro distro awake with a resident wsl.exe client, resumes the deployed release with its deploy/boot.sh and reports stale LAN forwarding without changing it."
    if (-not (Test-DistroRunning)) { Write-BootLog INFO "The $script:Distro distro is not running, so the read-only checks are skipped."; return }
    Write-BootLog INFO ('boot-hold: ' + (Get-DistroPathState '/srv/photohost/boot-hold'))
    $commit = Get-DeployedCommit
    if ($commit) {
        Write-BootLog INFO ('deployed release: ' + $commit.Substring(0, 12) + ', deploy/boot.sh ' + (Get-DistroPathState "/srv/photohost/releases/$commit/deploy/boot.sh"))
    } else {
        Write-BootLog WARN 'deployed release: unreadable'
    }
    $originals = Resolve-OriginalsPath -Once
    if ($originals.Ok) { Write-BootLog INFO ('originals: ' + $originals.Value) } else { Write-BootLog WARN $originals.Reason }
    $rules = @(Get-LanRules)
    Write-BootLog INFO ('port 80 forwarding rules: ' + $rules.Count + '; distro address: ' + (Get-NatAddress))
}

function Invoke-Boot {
    Write-BootLog INFO 'PhotoHost startup begins'
    if (-not (Wait-Distro)) {
        Write-BootLog ERROR "The $script:Distro distro did not become ready within $DistroWaitSeconds s"
        $script:ExitCode = 1
        return 'unready'
    }
    Write-BootLog INFO "The $script:Distro distro is running; a keep-alive client holds it awake"
    $hold = Get-DistroPathState '/srv/photohost/boot-hold'
    if ($hold -eq 'present') {
        Write-BootLog WARN '/srv/photohost/boot-hold exists: automatic start is on hold (remove the file to enable it)'
        return 'hold'
    }
    $verdict = 'failed'
    if ($hold -eq 'absent') {
        try { $verdict = Resume-Release } catch { Write-BootLog ERROR "Unexpected failure while resuming: $($_.Exception.Message)" }
    } else {
        Write-BootLog ERROR 'Could not check for /srv/photohost/boot-hold; nothing was started'
    }
    if ($verdict -eq 'hold') { return 'hold' }
    try { Update-LanForwarding } catch { Write-BootLog WARN "LAN forwarding was not refreshed: $($_.Exception.Message)" }
    if ($verdict -eq 'healthy') {
        $answers = $false
        try { $answers = Test-PublishedPort } catch { Write-BootLog ERROR "The published-port check failed: $($_.Exception.Message)" }
        if (-not $answers) {
            Write-BootLog ERROR 'The release was resumed, but its published port does not answer from a new session. See /srv/photohost/logs/docker.log in the distro; restarting the web container under /srv/photohost/deploy.lock restores a lost port proxy.'
            $script:ExitCode = 1
            $verdict = 'failed'
        } elseif (Test-LocalHealth) {
            Write-BootLog INFO 'http://localhost/photos/api/health answers'
        } else {
            Write-BootLog WARN 'http://localhost/photos/api/health did not answer from this session (the localhost relay may need a login); the in-distro checks passed'
        }
    } else {
        $script:ExitCode = 1
    }
    $verdict
}

function Invoke-BootMain {
    param([switch]$DryRun)
    if (Test-Elevated) {
        Write-BootLog ERROR 'Refusing to run elevated: an elevated start would put Docker in the elevated WSL mount namespace. Run it from a normal PowerShell or the scheduled task.'
        $script:ExitCode = 1
        return
    }
    if ($DryRun) { Show-Plan; return }
    Limit-BootLog
    $mutex = $null
    $owned = $false
    try {
        $mutex = New-Object Threading.Mutex($false, 'Global\PhotoHostStartup')
        try { $owned = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $owned = $true }
    } catch {
        Write-BootLog ERROR "Could not check for a running startup: $($_.Exception.Message)"
        $script:ExitCode = 1
        return
    }
    if (-not $owned) {
        Write-BootLog INFO 'Another PhotoHost startup is already running; nothing to do'
        $mutex.Dispose()
        return
    }
    try {
        $verdict = 'failed'
        try { $verdict = Invoke-Boot } catch {
            Write-BootLog ERROR "Unexpected failure: $($_.Exception.Message)"
            $script:ExitCode = 1
        }
        if ($verdict -eq 'hold' -or $verdict -eq 'unready' -or $null -eq $script:Holder) { return }
        Write-BootLog INFO 'Staying resident to keep the distro awake; stop the scheduled task to end this'
        while (-not $script:Holder.WaitForExit(2000)) { }
        Write-BootLog WARN 'The keep-alive client ended (the distro was stopped or the task was stopped)'
    } finally {
        Stop-KeepAlive
        $mutex.ReleaseMutex()
        $mutex.Dispose()
    }
}

# Dot-sourcing (for tests) only defines the functions.
if ($MyInvocation.InvocationName -eq '.') { return }

# Refuse before loading the storage helper, importing modules or doing even dry-run WSL checks.
if (Test-Elevated) {
    Write-Host 'ERROR: Run PhotoHost startup only from a non-elevated PowerShell, including -WhatIf.'
    exit 1
}

# Provides Get-PhotoHostOriginalsPath when the originals live on external storage.
$storageScript = Join-Path $PSScriptRoot 'PhotoHostStorage.ps1'
if (Test-Path -LiteralPath $storageScript -PathType Leaf) { . $storageScript }

# Loading a module while -WhatIf is on prints a "New Alias" line per alias, so load the one the storage check
# uses with it off.
if ($WhatIfPreference) {
    $WhatIfPreference = $false
    try { Import-Module -Name Storage -ErrorAction SilentlyContinue } finally { $WhatIfPreference = $true }
}

$proceed = $PSCmdlet.ShouldProcess("PhotoHost (WSL distro $script:Distro)", 'Resume the deployed release and keep the distro awake')
Invoke-BootMain -DryRun:(-not $proceed) | Out-Null
exit $script:ExitCode
