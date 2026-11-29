# Inert regression tests. No Pester, tasks, WSL, elevation, ACL changes or networking.
# Run on Windows PowerShell 5.1 and PowerShell 7 with -NoProfile.
[CmdletBinding()]
param([Parameter(Mandatory)][string]$ScratchRoot)
$ErrorActionPreference = 'Stop'
$deploy = Split-Path -Parent $PSScriptRoot
if (-not (Test-Path -LiteralPath $ScratchRoot -PathType Container)) { throw 'An existing D: scratch folder is required.' }
if ([IO.Path]::GetPathRoot((Resolve-Path -LiteralPath $ScratchRoot).Path) -ine 'D:\') { throw 'Scratch must be on D:.' }
$scratch = Join-Path $ScratchRoot ('startup-guards-' + [guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($scratch)
$script:Passed = 0
$script:TaskRows = @()
$script:TaskWrites = 0
$script:FileWrites = 0
$script:NativeCalls = 0
$script:ReadFailure = $false
$script:TaskCallFailure = $false
$script:Sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value

function Assert-True($Condition, [string]$Message) {
    if (-not $Condition) { throw "FAIL: $Message" }
    $script:Passed++
}
function Assert-Refused([scriptblock]$Action, [string]$Pattern) {
    $failure = $null
    try { & $Action | Out-Null } catch { $failure = $_.Exception.Message }
    Assert-True ($failure -and $failure -match $Pattern) "Expected refusal '$Pattern', got '$failure'"
}
function Get-ScheduledTask {
    [CmdletBinding()]param($TaskPath)
    if ($script:ReadFailure) { throw 'inert task lookup denied' }
    $script:TaskRows
}
function New-OwnedTask {
    [pscustomobject]@{
        TaskName = 'PhotoHost startup'; TaskPath = '\'; Description = Get-PhotoHostStartupDescription
        Principal = [pscustomobject]@{ UserId = $script:Sid; RunLevel = 'Limited'; LogonType = 'Interactive'; GroupId = $null }
        Actions = @([pscustomobject]@{
            Execute = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
            Arguments = Get-PhotoHostStartupActionArguments -StartupDir $script:StartupDir
            WorkingDirectory = ''
        })
        Settings = [pscustomobject]@{ ExecutionTimeLimit = 'PT0S' }
        Triggers = @([pscustomobject]@{ Kind = 'Logon' }); State = 'Ready'
    }
}
function Invoke-Process { $script:NativeCalls++; throw 'No native process may run in these tests.' }
# Like the real ScheduledTasks module, a failure only stops the caller when the call passes -ErrorAction Stop.
function Write-TaskFailure($Bound, [string]$Message) {
    if ($Bound['ErrorAction'] -eq 'Stop') { throw $Message }
    Write-Error -Message $Message -ErrorAction Continue
}
function Register-ScheduledTask {
    [CmdletBinding()]param($TaskName, $TaskPath, $Action, $Settings, $Description, $Trigger, $Principal, $User, $Password, $RunLevel, [switch]$Force)
    if ($script:TaskCallFailure) { Write-TaskFailure $PSBoundParameters 'The user name or password is incorrect.'; return }
    $script:TaskWrites++
    Assert-True ($TaskName -ceq 'PhotoHost startup') 'Only the startup task is registered'
    Assert-True ($Principal.RunLevel -ceq 'Limited' -or $RunLevel -ceq 'Limited') 'Registration is always Limited'
    $script:TaskRows = @(New-OwnedTask)
    if ($User) {
        $script:TaskRows[0].Principal.LogonType = 'Password'
        $script:TaskRows[0].Triggers = @($Trigger)
    }
}
function New-ScheduledTaskAction { param($Execute, $Argument) [pscustomobject]@{ Execute = $Execute; Arguments = $Argument; WorkingDirectory = '' } }
function New-ScheduledTaskSettingsSet {
    param([switch]$AllowStartIfOnBatteries, [switch]$DontStopIfGoingOnBatteries, $MultipleInstances, $ExecutionTimeLimit)
    [pscustomobject]@{ ExecutionTimeLimit = [Xml.XmlConvert]::ToString($ExecutionTimeLimit) }
}
function New-ScheduledTaskPrincipal { param($UserId, $LogonType, $RunLevel) [pscustomobject]@{ UserId = $UserId; LogonType = $LogonType; RunLevel = $RunLevel } }
function New-ScheduledTaskTrigger { param([switch]$AtLogOn, [switch]$AtStartup, $User) [pscustomobject]@{ Delay = ''; Kind = $(if ($AtStartup) { 'Boot' } else { 'Logon' }) } }
function Stop-ScheduledTask {
    [CmdletBinding()]param($TaskName, $TaskPath)
    if ($script:TaskCallFailure) { Write-TaskFailure $PSBoundParameters 'inert stop denied'; return }
    $script:TaskWrites++; $script:TaskRows[0].State = 'Ready'
}
function Unregister-ScheduledTask {
    [CmdletBinding()]param($TaskName, $TaskPath, [switch]$Confirm)
    if ($script:TaskCallFailure) { Write-TaskFailure $PSBoundParameters 'inert removal denied'; return }
    $script:TaskWrites++; $script:TaskRows = @()
}

try {
    & {
        . (Join-Path $deploy 'Register-PhotoHostStartup.ps1')
        function Invoke-Process { $script:NativeCalls++; throw 'Native process forbidden' }
        function Test-Elevated { $true }
        Assert-Refused { Export-StartupBundle -Path (Join-Path $scratch 'export') } 'non-elevated'
        Assert-Refused { Invoke-Wsl '-l --running -q' } 'non-elevated'
        Assert-Refused { Read-DistroFile '/inert' } 'non-elevated'
        Assert-True ($script:NativeCalls -eq 0) 'Elevated preparation must not launch WSL, even for a read'

        # Bundle code is inert text; reading it must not execute it. Altered files and foreign SIDs refuse.
        $bundleDir = Join-Path $scratch 'bundle'
        [void][IO.Directory]::CreateDirectory($bundleDir)
        $items = @()
        foreach ($name in $script:RequiredScripts) {
            $bytes = [Text.Encoding]::ASCII.GetBytes("throw 'exported code must never execute in the installer'")
            [IO.File]::WriteAllBytes((Join-Path $bundleDir $name), $bytes)
            $items += @{ Name = $name; Hash = Get-Sha256 $bytes }
        }
        $manifest = @{ Version = 1; Commit = ('a' * 40); UserSid = $script:Sid; Scripts = $items }
        $manifestPath = Join-Path $bundleDir 'bundle.json'
        [IO.File]::WriteAllText($manifestPath, ($manifest | ConvertTo-Json -Depth 4))
        $read = Read-StartupBundle -Path $bundleDir -UserSid $script:Sid
        Assert-True ($read.Scripts.Count -eq 2) 'Installer reads the limited-task bundle as bytes without executing it'
        Assert-Refused { Read-StartupBundle -Path $bundleDir -UserSid 'S-1-5-18' } 'different Windows account'
        [IO.File]::AppendAllText((Join-Path $bundleDir $items[0].Name), '# altered')
        Assert-Refused { Read-StartupBundle -Path $bundleDir -UserSid $script:Sid } 'changed'

        function Test-Elevated { $false }
        function Test-DistroRunning { $true }
        function Get-DeployedCommit { 'a' * 40 }
        function Test-DistroFile { $true }
        function Read-DistroFile { ,([Text.Encoding]::ASCII.GetBytes("throw 'inert exported program, never execute'")) }
        function Confirm-Change { $true }
        $exported = Join-Path $scratch 'exported'
        Export-StartupBundle -Path $exported
        $roundTrip = Read-StartupBundle -Path $exported -UserSid $script:Sid
        Assert-True ($roundTrip.Scripts.Count -eq 2 -and $roundTrip.Commit -ceq ('a' * 40)) 'Normal-user export round-trips into a data-only bundle'
        Assert-Refused { Export-StartupBundle -Path $exported } 'does not overwrite'
        function Test-DistroFile { param($Path) $Path -notmatch '/schema-preflight/.+/check$' }
        Assert-Refused { Export-StartupBundle -Path (Join-Path $scratch 'missing-checker') } 'no staged native schema checker'
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $scratch 'missing-checker'))) 'A release without its cold-boot checker is not exported'
        function Test-DistroFile { $true }
        function Confirm-Change { $false }
        Export-StartupBundle -Path (Join-Path $scratch 'declined-export')
        Assert-True (-not (Test-Path -LiteralPath (Join-Path $scratch 'declined-export'))) 'Declined/WhatIf export writes no bundle'
        function Test-Elevated { $true }
        function Read-StartupBundle { param($Path, $UserSid) $read }
        function Get-InstalledHash { param($Name) $null }
        function Confirm-Change { $true }
        function Assert-PhotoHostInstallFolders { }
        function Initialize-AdminDirectory { $script:FileWrites++ }
        function Initialize-LogDirectory { $script:FileWrites++ }
        function Install-Script { $script:FileWrites++ }
        function Get-TaskCredentialPassword { 'inert-not-a-password' }
        $PreparedScripts = $bundleDir
        $AtLogonOnly = $true
        $ScriptsOnly = $false

        # Each single-field mismatch used to be silently replaced by name or refreshed in place.
        $mutations = @(
            { param($t) $t.Description = 'another application' },
            { param($t) $t.Actions[0].Execute = 'foreign.exe' },
            { param($t) $t.Actions[0].Arguments += ' -Foreign' },
            { param($t) $t.Actions[0].WorkingDirectory = 'D:\other' },
            { param($t) $t.Actions += $t.Actions[0] },
            { param($t) $t.Principal.UserId = 'S-1-5-18' },
            { param($t) $t.Principal.RunLevel = 'Highest' },
            { param($t) $t.Principal.LogonType = 'ServiceAccount' }
        )
        foreach ($mutate in $mutations) {
            $task = New-OwnedTask
            & $mutate $task
            $script:TaskRows = @($task)
            foreach ($refresh in @($false, $true)) {
                $ScriptsOnly = $refresh
                Assert-Refused { Invoke-Register } 'foreign or modified'
                Assert-True ($script:TaskWrites -eq 0 -and $script:FileWrites -eq 0) 'Foreign task preflight has no writes, including ScriptsOnly'
            }
        }
        $script:TaskRows = @([pscustomobject]@{ TaskName = 'PhotoHost LAN refresh' })
        Assert-Refused { Invoke-Register } 'foreign or legacy'
        $script:TaskRows = @()
        $script:ReadFailure = $true
        Assert-Refused { Invoke-Register } 'lookup denied'
        $script:ReadFailure = $false

        # Both supported registration modes succeed entirely through inert task/filesystem stubs.
        $ScriptsOnly = $false
        Invoke-Register
        Assert-True ($script:TaskWrites -eq 1) 'New logon-only task is registered once'
        $AtLogonOnly = $false
        Invoke-Register
        Assert-True ($script:TaskWrites -eq 2) 'Owned task can be updated to startup/password mode'
        $ScriptsOnly = $true
        $writes = $script:TaskWrites
        Invoke-Register
        Assert-True ($script:TaskWrites -eq $writes) 'Owned ScriptsOnly refresh leaves task definition unchanged'
        Assert-True ($script:NativeCalls -eq 0) 'Install and refresh never invoke WSL or bundle programs'
        function Confirm-Change { $false }
        $beforeFiles = $script:FileWrites
        # The real folder initializers contain their own ShouldProcess calls; model that in the stub.
        function Initialize-AdminDirectory { if (Confirm-Change) { $script:FileWrites++ } }
        Invoke-Register
        Assert-True ($script:TaskWrites -eq $writes -and $script:FileWrites -eq $beforeFiles) 'Declined/WhatIf ScriptsOnly writes nothing'
        function Confirm-Change { $true }
        function Initialize-AdminDirectory { $script:FileWrites++ }

        # Guard again at the mutation boundary, not just once at initial planning.
        $task = New-OwnedTask
        $task.Description = 'replaced after preflight'
        $script:TaskRows = @($task)
        Assert-Refused {
            Register-OneTask -Name 'PhotoHost startup' -Action @{} -Settings @{} -RunLevel Limited -Description (Get-PhotoHostStartupDescription) -User $script:Sid -NoPassword
        } 'foreign or modified'
        Assert-True ($script:TaskWrites -eq $writes) 'A swapped task is not force-replaced'

        # A rejected password used to be reported as a registered task that then failed its read-back.
        $script:TaskRows = @()
        $ScriptsOnly = $false
        $AtLogonOnly = $false
        $script:TaskCallFailure = $true
        Assert-Refused { Invoke-Register } "would not register 'PhotoHost startup': The user name or password is incorrect\. .*not the PIN"
        $script:TaskCallFailure = $false
        Assert-True ($script:TaskWrites -eq $writes -and $script:TaskRows.Count -eq 0) 'A rejected registration leaves no task'
    }

    & {
        . (Join-Path $deploy 'Unregister-PhotoHostStartup.ps1')
        function Assert-PhotoHostInstallFolders { }
        function Get-FolderContents { param($Path) [pscustomobject]@{ Path = $Path; Exists = $false; Owned = @(); Other = @(); Link = $false } }
        function Remove-EmptyFolder { }
        function Remove-OwnedFile { $script:FileWrites++; $true }
        $script:TaskWrites = 0
        $script:FileWrites = 0
        $task = New-OwnedTask
        $task.Actions[0].Execute = 'foreign.exe'
        $script:TaskRows = @($task)
        Assert-Refused { Get-Removal } 'foreign or modified'
        Assert-True ($script:TaskWrites -eq 0 -and $script:FileWrites -eq 0) 'Foreign task removal changes nothing'
        $script:TaskRows = @(New-OwnedTask)
        $removal = Get-Removal
        $script:TaskRows[0].Principal.RunLevel = 'Highest'
        Assert-Refused { Invoke-Removal $removal } 'foreign or modified'
        Assert-True ($script:TaskWrites -eq 0) 'Task changed after confirmation is not stopped or deleted'
        $script:TaskRows = @([pscustomobject]@{ TaskName = 'PhotoHost LAN refresh' })
        Assert-Refused { Get-Removal } 'foreign or legacy'

        $script:TaskRows = @(New-OwnedTask)
        $removal = Get-Removal
        $script:TaskRows[0].State = 'Running'
        Assert-True ((Invoke-Removal $removal) -eq 1 -and $script:TaskWrites -eq 0) 'A task that starts after planning needs fresh stop consent'
        $StopRunning = $true
        Assert-True ((Invoke-Removal $removal) -eq 0 -and $script:TaskWrites -eq 2) 'Owned running task can be stopped and removed with explicit consent'
        $script:TaskRows = @(New-OwnedTask)
        $removal = Get-Removal
        $script:TaskCallFailure = $true
        $files = $script:FileWrites
        Assert-True ((Invoke-Removal $removal) -eq 1 -and $script:FileWrites -eq $files -and $script:TaskRows.Count -eq 1) 'A task Windows refuses to remove is reported and keeps its scripts'
        $script:TaskCallFailure = $false
        $script:TaskRows = @(New-OwnedTask)
        $removal.Tasks = @()
        Assert-Refused { Invoke-Removal $removal } 'appeared after confirmation'
    }

    & {
        . (Join-Path $deploy 'PhotoHostStartupTasks.ps1')
        function Test-Path { $true }
        function Get-AdminOnlyProblem { 'is a link or junction' }
        Assert-Refused { Assert-PhotoHostInstallFolders -Root 'D:\inert' -StartupDir 'D:\inert\startup' } 'link or junction'
    }

    & {
        . (Join-Path $deploy 'Start-PhotoHostOnBoot.ps1')
        function Invoke-Process { $script:NativeCalls++; throw 'Native process forbidden' }
        function Test-Elevated { $true }
        function Show-Plan { throw 'Dry-run WSL checks must not run elevated' }
        function Write-BootLog { param($Level, $Message) }
        Invoke-BootMain -DryRun
        Assert-True ($script:ExitCode -eq 1) 'Elevated dry-run refuses before probing WSL'
        Assert-Refused { Invoke-Wsl '-l --running -q' } 'elevated'
        function Get-LanRules { [pscustomobject]@{ Listen = '192.0.2.1'; Target = '172.20.0.1' } }
        function Get-NatAddress { '172.20.0.2' }
        $script:Warnings = @()
        function Write-BootLog { param($Level, $Message) if ($Level -eq 'WARN') { $script:Warnings += $Message } }
        Update-LanForwarding
        Assert-True ($script:Warnings.Count -eq 1 -and $script:Warnings[0] -match 'manually') 'Stale LAN forwarding reports manual action without invoking a task'
        Assert-True ($script:NativeCalls -eq 0) 'Startup guards and stale LAN handling never launch a privileged process'
    }
    "Startup guard tests: $script:Passed passed (all OS mutations stubbed)"
} finally {
    Remove-Item -LiteralPath $scratch -Recurse -Force
}
