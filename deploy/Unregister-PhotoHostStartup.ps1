# Removes the owned Limited 'PhotoHost startup' task and its installed scripts.
# Foreign/modified tasks, including the retired 'PhotoHost LAN refresh' name, are refused, not taken over.
# Run it from an elevated, -NoProfile PowerShell in the task owner's Windows account.
# -WhatIf prints what would be removed and changes nothing; otherwise it asks once before removing anything.
#
# Only the files Register creates are deleted, by name, and a folder is removed only when it ends up empty; anything
# else found there is left alone and listed. The boot log is kept unless -RemoveLogs is given.
#
# The startup task stays resident to keep the photohost distro awake, so a task that is running is not removed unless
# -StopRunning says it may be stopped. That ends the keep-alive: unless something else keeps the distro running, WSL
# stops it after a short idle time and the app goes down with it, as it did before the tasks existed. Run
# .\deploy\Stop-PhotoHost.ps1 first for a clean stop; .\deploy\Start-PhotoHost.ps1 starts the app again.
#
# It never touches the app, the distro, WSL or Windows settings, firewall rules or the port 80 forwarding.
#
# Exit code: 0 done (or a dry run); 1 failed (see the message).
[CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
param(
    [switch]$StopRunning,
    [switch]$RemoveLogs
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'PhotoHostStartupTasks.ps1')

$script:StartupTaskName = 'PhotoHost startup'
$script:Root = Join-Path $env:ProgramData 'PhotoHost'
$script:StartupDir = Join-Path $script:Root 'startup'
$script:LogDir = Join-Path $script:Root 'logs'
$script:StartupFiles = @('Start-PhotoHostOnBoot.ps1', 'PhotoHostStorage.ps1')
$script:LogFiles = @('boot.log', 'boot.log.1')
$script:TempScript = '\A\.new-[0-9a-f]{32}\.ps1\z'
$script:ExitCode = 0

function Test-Elevated {
    ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Test-ReparsePoint {
    param([Parameter(Mandatory)][string]$Path)
    (([int][IO.File]::GetAttributes($Path)) -band [int][IO.FileAttributes]::ReparsePoint) -ne 0
}

# What one of our folders holds: the plain files this script owns (by name) and anything else. A link or junction is
# never looked inside.
function Get-FolderContents {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][string[]]$Known, [string]$TempPattern = '')
    $contents = [pscustomobject]@{ Path = $Path; Exists = $false; Link = $false; Owned = @(); Other = @() }
    if (-not (Test-Path -LiteralPath $Path)) { return $contents }
    $contents.Exists = $true
    if (Test-ReparsePoint -Path $Path) { $contents.Link = $true; return $contents }
    foreach ($entry in @(Get-ChildItem -LiteralPath $Path -Force)) {
        $named = ($Known -contains $entry.Name) -or ($TempPattern -and ($entry.Name -cmatch $TempPattern))
        $plain = (-not $entry.PSIsContainer) -and ((([int]$entry.Attributes) -band [int][IO.FileAttributes]::ReparsePoint) -eq 0)
        if ($named -and $plain) { $contents.Owned += $entry.Name } else { $contents.Other += $entry.Name }
    }
    $contents
}

# Everything a run would remove. Refuse foreign task identities before inspecting or changing installed files.
function Get-Removal {
    $tasks = @()
    $task = Get-PhotoHostOwnedStartupTask -UserSid ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value) -StartupDir $script:StartupDir
    if ($task) { $tasks += [pscustomobject]@{ Name = $task.TaskName; State = [string]$task.State } }
    Assert-PhotoHostInstallFolders -Root $script:Root -StartupDir $script:StartupDir
    [pscustomobject]@{
        Tasks = $tasks
        Startup = Get-FolderContents -Path $script:StartupDir -Known $script:StartupFiles -TempPattern $script:TempScript
        Logs = Get-FolderContents -Path $script:LogDir -Known $script:LogFiles
    }
}

function Show-Folder {
    param([Parameter(Mandatory)][string]$Label, [Parameter(Mandatory)]$Contents, [Parameter(Mandatory)][bool]$Remove, [string]$Kept = '')
    if (-not $Contents.Exists) { Write-Host ('{0,-17} {1} (not there)' -f $Label, $Contents.Path); return }
    if ($Contents.Link) { Write-Host ('{0,-17} {1} is a link or junction, so it is left alone' -f $Label, $Contents.Path); return }
    $what = $Kept
    if ($Remove) {
        $what = @($Contents.Owned) -join ', '
        if (-not $what) { $what = 'no files of ours' }
    }
    Write-Host ('{0,-17} {1}: {2}' -f $Label, $Contents.Path, $what)
    if (@($Contents.Other).Count -gt 0) { Write-Host ('{0,-17} left alone, not created by Register: {1}' -f '', (@($Contents.Other) -join ', ')) }
}

function Show-Removal {
    param([Parameter(Mandatory)]$Removal)
    Write-Host ''
    if (@($Removal.Tasks).Count -eq 0) { Write-Host 'Scheduled tasks   none registered' }
    foreach ($task in $Removal.Tasks) { Write-Host ("Scheduled task    '{0}' ({1})" -f $task.Name, $task.State) }
    Show-Folder -Label 'Scripts folder' -Contents $Removal.Startup -Remove $true
    Show-Folder -Label 'Log folder' -Contents $Removal.Logs -Remove ([bool]$RemoveLogs) -Kept 'kept (-RemoveLogs removes the boot log)'
    Write-Host ''
}

function Assert-CanRemove {
    param([Parameter(Mandatory)]$Removal)
    $running = @($Removal.Tasks | Where-Object { $_.State -eq 'Running' } | ForEach-Object { "'{0}'" -f $_.Name })
    if ($running.Count -eq 0 -or $StopRunning) { return }
    $verb = 'is'
    if ($running.Count -gt 1) { $verb = 'are' }
    throw ("{0} {1} running. The startup task keeps the photohost distro awake, so stopping it can let WSL stop the distro and the app with it. Stop the app cleanly first (.\deploy\Stop-PhotoHost.ps1), or add -StopRunning to remove the task anyway." -f ($running -join ' and '), $verb)
}

function Remove-OwnedFile {
    param([Parameter(Mandatory)][string]$Folder, [Parameter(Mandatory)][string]$Name)
    $path = Join-Path $Folder $Name
    try {
        [IO.File]::Delete($path)
        Write-Host ('Removed {0}' -f $path)
        $true
    } catch {
        Write-Warning ('Could not remove {0}: {1}' -f $path, $_.Exception.Message)
        $false
    }
}

# Removes a folder only when it is a real folder with nothing in it.
function Remove-EmptyFolder {
    param([Parameter(Mandatory)][string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) { return }
    if (Test-ReparsePoint -Path $Path) { return }
    if (@(Get-ChildItem -LiteralPath $Path -Force).Count -ne 0) { return }
    try {
        [IO.Directory]::Delete($Path)
        Write-Host ('Removed {0}' -f $Path)
    } catch {
        Write-Warning ('Could not remove {0}: {1}' -f $Path, $_.Exception.Message)
    }
}

# Returns how many things could not be removed. Scripts are only deleted once the task is gone, so a task that is
# still registered never points at a missing file.
function Invoke-Removal {
    param([Parameter(Mandatory)]$Removal)
    $failures = 0
    $userSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $current = Get-PhotoHostOwnedStartupTask -UserSid $userSid -StartupDir $script:StartupDir
    Assert-PhotoHostInstallFolders -Root $script:Root -StartupDir $script:StartupDir
    if ($current -and @($Removal.Tasks).Count -eq 0) { throw 'A startup task appeared after confirmation; inspect again before removing anything.' }
    foreach ($task in $Removal.Tasks) {
        try {
            $current = Get-PhotoHostOwnedStartupTask -UserSid $userSid -StartupDir $script:StartupDir
            if (-not $current) { continue }
            if ([string]$current.State -eq 'Running') {
                if (-not $StopRunning) { throw 'The startup task is now running; -StopRunning is required.' }
                # ScheduledTasks commands run in module scope and ignore this script's $ErrorActionPreference.
                $null = Stop-ScheduledTask -TaskName $task.Name -TaskPath '\' -ErrorAction Stop
            }
            $null = Get-PhotoHostOwnedStartupTask -UserSid $userSid -StartupDir $script:StartupDir
            $null = Unregister-ScheduledTask -TaskName $task.Name -TaskPath '\' -Confirm:$false -ErrorAction Stop
            Write-Host ("Removed task '{0}'" -f $task.Name)
        } catch {
            Write-Warning ("Could not remove task '{0}': {1}" -f $task.Name, $_.Exception.Message)
            $failures++
        }
    }
    if ($failures -gt 0) {
        Write-Warning 'The scripts were left in place because a task could not be removed.'
        return $failures
    }
    if (Get-PhotoHostOwnedStartupTask -UserSid $userSid -StartupDir $script:StartupDir) {
        throw 'A startup task is still registered; its scripts were left in place.'
    }
    foreach ($name in @($Removal.Startup.Owned)) {
        if (-not (Remove-OwnedFile -Folder $Removal.Startup.Path -Name $name)) { $failures++ }
    }
    if ($RemoveLogs) {
        foreach ($name in @($Removal.Logs.Owned)) {
            if (-not (Remove-OwnedFile -Folder $Removal.Logs.Path -Name $name)) { $failures++ }
        }
    }
    Remove-EmptyFolder -Path $script:StartupDir
    if ($RemoveLogs) { Remove-EmptyFolder -Path $script:LogDir }
    Remove-EmptyFolder -Path $script:Root
    foreach ($path in @($script:StartupDir, $script:LogDir, $script:Root)) {
        if (Test-Path -LiteralPath $path) { Write-Host ('Left in place: {0}' -f $path) }
    }
    Write-Host ''
    Write-Host 'The app, the distro, WSL, the firewall rule and the port 80 forwarding were not touched.'
    Write-Host 'Nothing starts PhotoHost after a Windows restart now; .\deploy\Start-PhotoHost.ps1 starts it by hand.'
    $failures
}

if ($MyInvocation.InvocationName -eq '.') { return }

try {
    # Loading a module while -WhatIf is on prints a "New Alias" line per alias, so load it with -WhatIf off.
    $dryRun = [bool]$WhatIfPreference
    $WhatIfPreference = $false
    try { Import-PhotoHostScheduledTasks } finally { $WhatIfPreference = $dryRun }
    if (-not $dryRun -and -not (Test-Elevated)) {
        throw 'Removing the startup tasks requires an elevated PowerShell (-WhatIf shows the plan without one).'
    }
    $removal = Get-Removal
    if (@($removal.Tasks).Count -eq 0 -and -not (Test-Path -LiteralPath $script:Root)) {
        Write-Host 'Nothing to remove: the startup tasks and their folder are not there.'
    } else {
        Show-Removal -Removal $removal
        Assert-CanRemove -Removal $removal
        if ($PSCmdlet.ShouldProcess('the PhotoHost startup tasks and their scripts', 'Remove')) {
            if ((Invoke-Removal -Removal $removal) -gt 0) { $script:ExitCode = 1 }
        }
    }
} catch {
    Write-Host ('ERROR: ' + $_.Exception.Message) -ForegroundColor Red
    $script:ExitCode = 1
}
exit $script:ExitCode
