# Shared task identity checks for the owner-run registration and removal scripts.
# A name alone never establishes ownership. Unknown or modified tasks are left alone.
function Get-PhotoHostStartupDescription {
    'PhotoHost startup v2. Limited, resume-only task installed by Register-PhotoHostStartup.ps1; remove with Unregister-PhotoHostStartup.ps1.'
}

function Get-PhotoHostStartupActionArguments {
    param([Parameter(Mandatory)][string]$StartupDir)
    '-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy RemoteSigned -File "{0}"' -f (Join-Path $StartupDir 'Start-PhotoHostOnBoot.ps1')
}

function Get-PhotoHostTaskUserSid {
    param([Parameter(Mandatory)][string]$User)
    if ($User -match '^S-1-\d+(-\d+)+$') {
        return (New-Object Security.Principal.SecurityIdentifier $User).Value
    }
    (New-Object Security.Principal.NTAccount $User).Translate([Security.Principal.SecurityIdentifier]).Value
}

function Assert-PhotoHostStartupTask {
    param([Parameter(Mandatory)]$Task, [Parameter(Mandatory)][string]$UserSid, [Parameter(Mandatory)][string]$StartupDir)
    $actions = @($Task.Actions)
    $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $owned = $Task.TaskName -ceq 'PhotoHost startup' -and $Task.TaskPath -ceq '\' -and
        $Task.Description -ceq (Get-PhotoHostStartupDescription) -and
        [string]$Task.Principal.RunLevel -ceq 'Limited' -and
        [string]$Task.Principal.LogonType -cin @('Password', 'Interactive') -and
        -not $Task.Principal.GroupId -and $actions.Count -eq 1
    if ($owned) {
        $owned = [string]::Equals([string]$actions[0].Execute, $powershell, [StringComparison]::OrdinalIgnoreCase) -and
            $actions[0].Arguments -ceq (Get-PhotoHostStartupActionArguments -StartupDir $StartupDir) -and
            -not $actions[0].WorkingDirectory
    }
    if ($owned) {
        try { $owned = (Get-PhotoHostTaskUserSid -User $Task.Principal.UserId) -ceq $UserSid } catch { $owned = $false }
    }
    if (-not $owned) {
        throw "Refusing foreign or modified task '$($Task.TaskName)': its ownership marker, action, account or privilege level does not match. Inspect it in Task Scheduler; nothing will replace, refresh, stop or remove it."
    }
}

function Get-PhotoHostOwnedStartupTask {
    param([Parameter(Mandatory)][string]$UserSid, [Parameter(Mandatory)][string]$StartupDir)
    # Enumerate rather than suppressing a failed named lookup: access errors are not absence.
    $tasks = @(Get-ScheduledTask -TaskPath '\' -ErrorAction Stop)
    if (@($tasks | Where-Object { $_.TaskName -ieq 'PhotoHost LAN refresh' }).Count) {
        throw "Refusing existing 'PhotoHost LAN refresh' task. This version installs no elevated LAN task; inspect that foreign or legacy task manually."
    }
    $startup = @($tasks | Where-Object { $_.TaskName -ieq 'PhotoHost startup' })
    if ($startup.Count -gt 1) { throw 'Ambiguous PhotoHost startup tasks; nothing was changed.' }
    if ($startup.Count -eq 1) {
        Assert-PhotoHostStartupTask -Task $startup[0] -UserSid $UserSid -StartupDir $StartupDir
        $startup[0]
    }
}

function Import-PhotoHostScheduledTasks {
    # Never search the user-controlled PSModulePath while elevated.
    Import-Module -Name (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\Modules\ScheduledTasks\ScheduledTasks.psd1') -ErrorAction Stop
}

function Get-AdminOnlyProblem {
    param([Parameter(Mandatory)][string]$Path)
    $item = Get-Item -LiteralPath $Path -Force
    if (-not $item.PSIsContainer) { return 'is not a folder' }
    if ($item.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) { return 'is a link or junction' }
    $trusted = @('S-1-5-18', 'S-1-5-32-544', 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464')
    $acl = Get-Acl -LiteralPath $Path
    $owner = $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value
    if ($trusted -notcontains $owner) { return "is owned by $owner, not by an administrator account" }
    $writeBits = 0x2 -bor 0x4 -bor 0x10 -bor 0x40 -bor 0x100 -bor 0x10000 -bor 0x40000 -bor 0x80000 -bor 0x10000000 -bor 0x40000000
    foreach ($rule in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
        if ($rule.AccessControlType -ne [Security.AccessControl.AccessControlType]::Allow) { continue }
        $sid = $rule.IdentityReference.Value
        if ($trusted -contains $sid -or $sid -eq 'S-1-3-0') { continue }
        if (([int]$rule.FileSystemRights -band $writeBits) -ne 0) { return "lets $sid change it" }
    }
    $null
}

function Assert-PhotoHostInstallFolders {
    param([Parameter(Mandatory)][string]$Root, [Parameter(Mandatory)][string]$StartupDir)
    foreach ($path in @($Root, $StartupDir)) {
        if (Test-Path -LiteralPath $path) {
            $problem = Get-AdminOnlyProblem -Path $path
            if ($problem) { throw "Refusing installation folder: $path $problem." }
        }
    }
}
