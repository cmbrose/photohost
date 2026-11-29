# Owner opt-in, in two separate processes:
# 1. NORMAL PowerShell: -PrepareTo <new folder> exports the deployed release's boot helpers as data.
# 2. ELEVATED PowerShell, same account: -PreparedScripts <folder> installs those bytes for ONE LIMITED task.
# The installer never executes WSL or the exported code. Hashes detect an inconsistent bundle, not trusted code;
# the task is deliberately non-elevated regardless of what bytes the distro or bundle supplies.
# Scripts live in %ProgramData%\PhotoHost\startup with admin-only write access; boot.log is in the logs subfolder.
# The task runs at startup (after a minute) and logon and stays resident to keep WSL awake. Its stored password
# goes only to Task Scheduler. -AtLogonOnly needs no password. -ScriptsOnly refreshes an owned task's scripts.
# No elevated LAN task is created: stale port forwarding requires the owner's manual intervention.
#
# It never starts or stops a task, deploys, or changes WSL or Windows settings, firewall rules or port forwarding.
# Unregister-PhotoHostStartup.ps1 removes everything it creates.
#
# Exit code: 0 done (or a dry run); 1 failed (see the message).
[CmdletBinding(SupportsShouldProcess, DefaultParameterSetName = 'Full')]
param(
    [Parameter(ParameterSetName = 'Prepare', Mandatory)][string]$PrepareTo,
    [Parameter(ParameterSetName = 'Full')]
    [Parameter(ParameterSetName = 'ScriptsOnly')][string]$PreparedScripts,
    [Parameter(ParameterSetName = 'Full')][switch]$AtLogonOnly,
    [Parameter(ParameterSetName = 'Full')][System.Management.Automation.PSCredential]$Credential,
    [Parameter(ParameterSetName = 'ScriptsOnly', Mandatory)][switch]$ScriptsOnly
)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'PhotoHostStartupTasks.ps1')

$script:Distro = 'photohost'
$script:StartupTaskName = 'PhotoHost startup'
$script:RequiredScripts = @('Start-PhotoHostOnBoot.ps1', 'PhotoHostStorage.ps1')
$script:Root = Join-Path $env:ProgramData 'PhotoHost'
$script:StartupDir = Join-Path $script:Root 'startup'
$script:LogDir = Join-Path $script:Root 'logs'
$script:SystemSid = 'S-1-5-18'
$script:AdministratorsSid = 'S-1-5-32-544'
$script:UsersSid = 'S-1-5-32-545'
$script:Cmdlet = $null
$script:DryRun = $false
$script:ExitCode = 0

function Test-Elevated {
    ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

# -WhatIf and -Confirm for the changes below; true when there is no cmdlet context (the tests).
function Confirm-Change {
    param([Parameter(Mandatory)][string]$Target, [Parameter(Mandatory)][string]$Action)
    if ($script:Cmdlet) { return $script:Cmdlet.ShouldProcess($Target, $Action) }
    $true
}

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
    if (Test-Elevated) { throw 'WSL export must run in a non-elevated PowerShell.' }
    Invoke-Process -FilePath (Join-Path $env:SystemRoot 'System32\wsl.exe') -Arguments $Arguments -TimeoutSeconds $TimeoutSeconds
}

function Test-DistroRunning {
    $result = Invoke-Wsl -Arguments '-l --running -q' -TimeoutSeconds 30
    @($result.Text -split '[\r\n]+' | ForEach-Object { $_.Trim() }) -contains $script:Distro
}

function Get-DeployedCommit {
    $result = Invoke-Wsl -Arguments "-d $script:Distro -u root --exec head -n 1 /srv/photohost/deployed-commit" -TimeoutSeconds 30
    $commit = $result.Text.Trim()
    if ($result.ExitCode -ne 0 -or $commit -cnotmatch '^[0-9a-f]{40,64}\z') {
        throw 'Could not read the deployed commit from /srv/photohost/deployed-commit; deploy the app first.'
    }
    $commit
}

function Test-DistroFile {
    param([Parameter(Mandatory)][string]$Path)
    (Invoke-Wsl -Arguments "-d $script:Distro -u root --exec test -f $Path" -TimeoutSeconds 30).ExitCode -eq 0
}

# A distro file's exact bytes, or $null when it is missing, empty, too large or unreadable. wsl.exe passes a
# redirected stream through unchanged.
function Read-DistroFile {
    param([Parameter(Mandatory)][string]$Path, [int]$MaxBytes = 524288)
    if (Test-Elevated) { throw 'WSL export must run in a non-elevated PowerShell.' }
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = Join-Path $env:SystemRoot 'System32\wsl.exe'
    $info.Arguments = "-d $script:Distro -u root --exec cat $Path"
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $process = [Diagnostics.Process]::Start($info)
    try {
        $buffer = New-Object IO.MemoryStream
        $copy = $process.StandardOutput.BaseStream.CopyToAsync($buffer)
        $stderr = $process.StandardError.ReadToEndAsync()
        $finished = $process.WaitForExit(60000)
        if (-not $finished) {
            try { $process.Kill() } catch { }
            $null = $process.WaitForExit(10000)
        }
        $null = [Threading.Tasks.Task]::WaitAll([Threading.Tasks.Task[]]@($copy, $stderr), 10000)
        if (-not $finished -or -not $copy.IsCompleted -or $process.ExitCode -ne 0) { return $null }
        if ($buffer.Length -eq 0 -or $buffer.Length -gt $MaxBytes) { return $null }
        , $buffer.ToArray()
    } finally {
        $process.Dispose()
    }
}

function Get-Sha256 {
    param([Parameter(Mandatory)][AllowEmptyCollection()][byte[]]$Bytes)
    $sha = [Security.Cryptography.SHA256]::Create()
    try { ([BitConverter]::ToString($sha.ComputeHash($Bytes)) -replace '-', '').ToLowerInvariant() } finally { $sha.Dispose() }
}

# $null when Windows PowerShell 5.1, the engine the tasks use, parses the file; otherwise what it complained about.
function Test-WindowsPowerShellSyntax {
    param([Parameter(Mandatory)][string]$Path)
    $check = @'
$errors = $null; $tokens = $null
[void][Management.Automation.Language.Parser]::ParseFile('__PATH__', [ref]$tokens, [ref]$errors)
foreach ($e in $errors) { 'line {0}: {1}' -f $e.Extent.StartLineNumber, $e.Message }
if ($errors.Count) { exit 1 }
'@.Replace('__PATH__', $Path.Replace("'", "''"))
    $encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($check))
    $result = Invoke-Process -FilePath (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') -Arguments "-NoProfile -NonInteractive -EncodedCommand $encoded" -TimeoutSeconds 60
    if ($result.ExitCode -eq 0) { return $null }
    $text = $result.Text.Trim()
    if (-not $text) { $text = 'Windows PowerShell 5.1 could not check it' }
    $text
}

# Everything Start-PhotoHostOnBoot.ps1 needs from the deployed release, read from the distro so it is exactly the
# code that release's deploy/boot.sh was shipped with.
function Get-ReleaseScripts {
    param([Parameter(Mandatory)][string]$Commit)
    $release = "/srv/photohost/releases/$Commit/deploy"
    if (-not (Test-DistroFile "$release/boot.sh")) {
        throw "The deployed release ($($Commit.Substring(0, 8))) has no deploy/boot.sh, so it cannot be resumed at startup. Deploy a release that includes it first."
    }
    if (-not (Test-DistroFile "$release/schema-preflight.sh") -or
        -not (Test-DistroFile "/srv/photohost/run/schema-preflight/$Commit/check")) {
        throw 'The deployed release has no staged native schema checker; finish its normal deployment before preparing startup.'
    }
    $found = @()
    foreach ($name in $script:RequiredScripts) {
        $bytes = Read-DistroFile -Path "$release/$name"
        if ($null -eq $bytes) {
            throw "The deployed release has no readable deploy/$name."
        }
        if ([Text.Encoding]::UTF8.GetString($bytes) -cmatch '[^\x00-\x7F]') {
            throw "deploy/$name contains non-ASCII characters, which Windows PowerShell 5.1 would misread; nothing was installed."
        }
        $found += [pscustomobject]@{ Name = $name; Bytes = $bytes; Hash = (Get-Sha256 -Bytes $bytes); State = '' }
    }
    $found
}

# Export only as the normal Windows user. No credential or task operation belongs in this phase.
function Export-StartupBundle {
    param([Parameter(Mandatory)][string]$Path)
    if (Test-Elevated) { throw 'Run -PrepareTo from a non-elevated PowerShell; no elevated WSL execution is allowed.' }
    if (-not (Test-DistroRunning)) { throw 'Start PhotoHost normally first; preparation needs the photohost distro running.' }
    if (Test-Path -LiteralPath $Path) { throw 'Choose a new, empty bundle path; preparation does not overwrite existing files.' }
    $commit = Get-DeployedCommit
    $scripts = @(Get-ReleaseScripts -Commit $commit)
    if ((Get-DeployedCommit) -cne $commit) { throw 'The deployed release changed during export; prepare again.' }
    if (-not (Confirm-Change $Path "Export startup scripts from deployed release $commit (data only)")) { return }
    [void][IO.Directory]::CreateDirectory($Path)
    foreach ($item in $scripts) {
        [IO.File]::WriteAllBytes((Join-Path $Path $item.Name), $item.Bytes)
    }
    $bundle = @{
        Version = 1
        Commit = $commit
        UserSid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        Scripts = @($scripts | ForEach-Object { @{ Name = $_.Name; Hash = $_.Hash } })
    }
    [IO.File]::WriteAllText((Join-Path $Path 'bundle.json'), ($bundle | ConvertTo-Json -Depth 4), (New-Object Text.UTF8Encoding($false)))
    Write-Host "Prepared data-only startup bundle at $Path. Review it, then use -PreparedScripts from an elevated, -NoProfile PowerShell in this same Windows account."
}

# Never dot-source, execute or import any bundle file in the installer. The schema is data only;
# action, account, privilege level and task name are defined by this Windows installer, not the bundle.
function Read-StartupBundle {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][string]$UserSid)
    $manifest = Join-Path $Path 'bundle.json'
    if ((Get-Item -LiteralPath $manifest).Length -gt 16KB) { throw 'Startup bundle manifest is too large.' }
    $bundle = [IO.File]::ReadAllText($manifest) | ConvertFrom-Json
    if ($bundle.Version -ne 1 -or $bundle.Commit -cnotmatch '^[0-9a-f]{40,64}\z' -or $bundle.UserSid -cne $UserSid) {
        throw 'Invalid startup bundle or different Windows account; prepare again as the task owner.'
    }
    $scripts = @()
    if (@($bundle.Scripts).Count -ne $script:RequiredScripts.Count) { throw 'Unexpected startup bundle script set.' }
    foreach ($name in $script:RequiredScripts) {
        $entries = @($bundle.Scripts | Where-Object { $_.Name -ceq $name })
        if ($entries.Count -ne 1 -or $entries[0].Hash -cnotmatch '^[0-9a-f]{64}\z') { throw "Invalid bundle entry for $name." }
        $file = Join-Path $Path $name
        $length = (Get-Item -LiteralPath $file).Length
        if ($length -eq 0 -or $length -gt 512KB) { throw "Invalid bundle file size for $name." }
        $bytes = [IO.File]::ReadAllBytes($file)
        $hash = Get-Sha256 -Bytes $bytes
        if ($hash -cne $entries[0].Hash -or [Text.Encoding]::UTF8.GetString($bytes) -cmatch '[^\x00-\x7F]') {
            throw "Bundle file $name changed or is not ASCII; prepare again."
        }
        $scripts += [pscustomobject]@{ Name = $name; Bytes = $bytes; Hash = $hash; State = '' }
    }
    [pscustomobject]@{ Commit = $bundle.Commit; Scripts = $scripts }
}

# Replaces the folder's permissions with exactly these entries (Sid, Rights), inherited by what it holds, and stops it
# inheriting from its parent. -AdminOwner also makes Administrators the owner.
function Set-DirectoryAcl {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][object[]]$Entries, [switch]$AdminOwner)
    $acl = New-Object Security.AccessControl.DirectorySecurity
    if ($AdminOwner) { $acl.SetOwner((New-Object Security.Principal.SecurityIdentifier $script:AdministratorsSid)) }
    $acl.SetAccessRuleProtection($true, $false)
    foreach ($entry in $Entries) {
        $sid = New-Object Security.Principal.SecurityIdentifier $entry.Sid
        $rule = New-Object Security.AccessControl.FileSystemAccessRule($sid, $entry.Rights, 'ContainerInherit, ObjectInherit', 'None', 'Allow')
        $acl.AddAccessRule($rule)
    }
    Set-Acl -LiteralPath $Path -AclObject $acl
}

function Get-AdminEntries {
    @(
        @{ Sid = $script:SystemSid; Rights = 'FullControl' }
        @{ Sid = $script:AdministratorsSid; Rights = 'FullControl' }
        @{ Sid = $script:UsersSid; Rights = 'ReadAndExecute' }
    )
}

# A folder only administrators can write to. One that already exists must first pass Get-AdminOnlyProblem: a folder
# someone else owns or can write to could be changed behind this script's back, so it is refused, not taken over.
# Its permissions are then set to exactly these entries, which also makes sure the task account can read it.
function Initialize-AdminDirectory {
    param([Parameter(Mandatory)][string]$Path)
    $exists = Test-Path -LiteralPath $Path
    if ($exists) {
        $problem = Get-AdminOnlyProblem -Path $Path
        if ($problem) {
            throw "$Path $problem, so it cannot be used for the startup installation. Inspect it from an elevated PowerShell before retrying."
        }
    }
    if (-not (Confirm-Change $Path 'Set administrators-only write permissions')) { return }
    if (-not $exists) { [void][IO.Directory]::CreateDirectory($Path) }
    try {
        Set-DirectoryAcl -Path $Path -Entries (Get-AdminEntries) -AdminOwner
        $problem = Get-AdminOnlyProblem -Path $Path
        if ($problem) { throw "$Path $problem even after its permissions were set; nothing was installed." }
        if (-not $exists -and @(Get-ChildItem -LiteralPath $Path -Force).Count -ne 0) {
            throw "$Path was not empty right after it was created; another program is writing there. Delete it and run this again."
        }
    } catch {
        # A folder this run created but could not secure keeps the permissions it inherited, which the next run would
        # refuse; remove it again (only if it is empty) so that run starts clean.
        if (-not $exists) { try { [IO.Directory]::Delete($Path) } catch { $null = $_ } }
        throw
    }
}

# The logs folder lives under the administrators-only root and is the one place the non-elevated startup task writes.
function Initialize-LogDirectory {
    param([Parameter(Mandatory)][string]$Path, [Parameter(Mandatory)][string]$UserSid)
    if (Test-Path -LiteralPath $Path) {
        if ((Get-Item -LiteralPath $Path -Force).Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
            throw "$Path is a link or junction; delete it from an elevated PowerShell and run this again."
        }
    }
    if (-not (Confirm-Change $Path 'Create the log folder (the task account may write there)')) { return }
    if (-not (Test-Path -LiteralPath $Path)) { [void][IO.Directory]::CreateDirectory($Path) }
    $entries = @(
        @{ Sid = $script:SystemSid; Rights = 'FullControl' }
        @{ Sid = $script:AdministratorsSid; Rights = 'FullControl' }
        @{ Sid = $UserSid; Rights = 'Modify' }
    )
    Set-DirectoryAcl -Path $Path -Entries $entries -AdminOwner
}

function Get-InstalledHash {
    param([Parameter(Mandatory)][string]$Name)
    $path = Join-Path $script:StartupDir $Name
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $null }
    Get-Sha256 -Bytes ([IO.File]::ReadAllBytes($path))
}

# Writes the script next to its destination, has Windows PowerShell 5.1 parse it, then swaps it in.
function Install-Script {
    param([Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)][byte[]]$Bytes, [Parameter(Mandatory)][string]$Hash)
    $destination = Join-Path $script:StartupDir $Name
    $temporary = Join-Path $script:StartupDir ('.new-' + [Guid]::NewGuid().ToString('N') + '.ps1')
    try {
        [IO.File]::WriteAllBytes($temporary, $Bytes)
        $problem = Test-WindowsPowerShellSyntax -Path $temporary
        if ($problem) { throw "$Name does not parse in Windows PowerShell 5.1, so it was not installed: $problem" }
        # A plain $null reaches .NET as an empty path; [NullString]::Value means "no backup file".
        if (Test-Path -LiteralPath $destination) { [void][IO.File]::Replace($temporary, $destination, [NullString]::Value) } else { [IO.File]::Move($temporary, $destination) }
    } finally {
        if (Test-Path -LiteralPath $temporary) { Remove-Item -LiteralPath $temporary -Force -ErrorAction SilentlyContinue }
    }
    if ((Get-InstalledHash -Name $Name) -ne $Hash) { throw "$Name was written but does not match the deployed copy." }
}

function Register-OneTask {
    param(
        [Parameter(Mandatory)][string]$Name, [Parameter(Mandatory)]$Action, $Trigger, [Parameter(Mandatory)]$Settings,
        [Parameter(Mandatory)][ValidateSet('Limited')][string]$RunLevel, [Parameter(Mandatory)][string]$Description,
        [Parameter(Mandatory)][string]$User, [string]$Password, [switch]$NoPassword
    )
    $owned = Get-PhotoHostOwnedStartupTask -UserSid (Get-PhotoHostTaskUserSid -User $User) -StartupDir $script:StartupDir
    $parameters = @{ TaskName = $Name; TaskPath = '\'; Action = $Action; Settings = $Settings; Description = $Description }
    # For a new task, omitting -Force also prevents taking over a task created after the lookup.
    if ($owned) { $parameters.Force = $true }
    if ($Trigger) { $parameters.Trigger = $Trigger }
    if ($NoPassword) {
        $parameters.Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel $RunLevel
    } else {
        $parameters.User = $User
        $parameters.Password = $Password
        $parameters.RunLevel = $RunLevel
    }
    try {
        # ScheduledTasks commands run in module scope and ignore this script's $ErrorActionPreference.
        $null = Register-ScheduledTask @parameters -ErrorAction Stop
    } catch {
        $hint = ''
        if (-not $NoPassword) { $hint = ' If Windows rejected the password, check it (a Microsoft account needs its account password, not the PIN) and run this again; -AtLogonOnly registers without storing a password.' }
        throw "Task Scheduler would not register '$Name': $($_.Exception.Message)$hint"
    }
}

function Register-StartupTasks {
    param([Parameter(Mandatory)][string]$User, [string]$Password, [switch]$NoPassword)
    $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    $startupAction = New-ScheduledTaskAction -Execute $powershell -Argument (Get-PhotoHostStartupActionArguments -StartupDir $script:StartupDir)
    $startupSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
    $triggers = @(New-ScheduledTaskTrigger -AtLogOn -User $User)
    if (-not $NoPassword) {
        $boot = New-ScheduledTaskTrigger -AtStartup
        $boot.Delay = 'PT1M'
        $triggers = @($boot) + $triggers
    }

    Register-OneTask -Name $script:StartupTaskName -Action $startupAction -Trigger $triggers -Settings $startupSettings -RunLevel Limited -User $User -Password $Password -NoPassword:$NoPassword `
        -Description (Get-PhotoHostStartupDescription)
}

# Read back the owned task: not elevated, no timeout, and the requested triggers.
function Assert-RegisteredTasks {
    param([switch]$NoPassword)
    $startupTriggers = 2
    if ($NoPassword) { $startupTriggers = 1 }
    $checks = @(
        @{ Name = $script:StartupTaskName; RunLevel = 'Limited'; Limit = [TimeSpan]::Zero; Triggers = $startupTriggers }
    )
    foreach ($check in $checks) {
        $name = $check.Name
        $task = Get-PhotoHostOwnedStartupTask -UserSid ([Security.Principal.WindowsIdentity]::GetCurrent().User.Value) -StartupDir $script:StartupDir
        if (-not $task) { throw "The '$name' task is not registered." }
        if ([string]$task.Principal.RunLevel -ne $check.RunLevel) { throw "The '$name' task runs at $($task.Principal.RunLevel) instead of $($check.RunLevel)." }
        $limit = [Xml.XmlConvert]::ToTimeSpan([string]$task.Settings.ExecutionTimeLimit)
        if ($limit -ne $check.Limit) { throw "The '$name' task has a time limit of $($task.Settings.ExecutionTimeLimit) instead of $([Xml.XmlConvert]::ToString($check.Limit))." }
        $count = @($task.Triggers | Where-Object { $_ }).Count
        if ($count -ne $check.Triggers) { throw "The '$name' task has $count trigger(s) instead of $($check.Triggers)." }
        if ([string]$task.State -eq 'Disabled') { throw "The '$name' task was registered disabled." }
        Write-Host ("  {0,-24} {1}, {2}, {3} trigger(s)" -f $name, $task.Principal.LogonType, $task.Principal.RunLevel, $count)
    }
}

function Get-TaskCredentialPassword {
    param([Parameter(Mandatory)][string]$User)
    $supplied = $Credential
    if (-not $supplied) {
        $supplied = Get-Credential -UserName $User -Message "Windows password for $User (for a Microsoft account, the account password, not the PIN). It is used only to register the tasks and is not saved."
    }
    if (-not $supplied) { throw 'No password was supplied; nothing was changed.' }
    $bare = ($User -split '\\')[-1]
    $given = $supplied.UserName
    if (-not ([string]::Equals($given, $User, [StringComparison]::OrdinalIgnoreCase) -or [string]::Equals($given, $bare, [StringComparison]::OrdinalIgnoreCase) -or [string]::Equals($given, ".\$bare", [StringComparison]::OrdinalIgnoreCase))) {
        throw "The credential is for '$given', but the tasks must run as '$User', the account that owns the $script:Distro distro; nothing was changed."
    }
    $supplied.GetNetworkCredential().Password
}

function Show-Plan {
    param([Parameter(Mandatory)][string]$User, [Parameter(Mandatory)][string]$Commit, [Parameter(Mandatory)][object[]]$Scripts, [bool]$ReplacesStartup)
    Write-Host ''
    Write-Host ('Account           {0}' -f $User)
    Write-Host ('Prepared release  {0} (bundle metadata, not a trusted attestation)' -f $Commit.Substring(0, 8))
    Write-Host ('Scripts           {0} (only administrators can write there)' -f $script:StartupDir)
    foreach ($item in $Scripts) { Write-Host ('  {0,-30} {1}' -f $item.Name, $item.State) }
    if ($ScriptsOnly) {
        Write-Host 'Tasks             left as they are (-ScriptsOnly)'
    } else {
        Write-Host ('Log folder        {0}' -f $script:LogDir)
        $mode = 'at startup (after a minute) and at logon, stored password'
        if ($AtLogonOnly) { $mode = 'at logon only, no stored password' }
        $replace = ''
        if ($ReplacesStartup) { $replace = ' (replaces the existing task)' }
        Write-Host ("Task              '{0}': not elevated, {1}, no time limit{2}" -f $script:StartupTaskName, $mode, $replace)
    }
    Write-Host ''
}

function Invoke-Register {
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent()
    $user = $identity.Name
    if ($AtLogonOnly -and $Credential) { throw 'Use either -AtLogonOnly or -Credential, not both.' }
    $startup = Get-PhotoHostOwnedStartupTask -UserSid $identity.User.Value -StartupDir $script:StartupDir
    if ($ScriptsOnly -and -not $startup) {
        throw "-ScriptsOnly requires an existing owned '$script:StartupTaskName' task; run this without -ScriptsOnly."
    }
    if (-not $PreparedScripts) { throw 'First run -PrepareTo <new folder> in a normal PowerShell, then pass that folder with -PreparedScripts.' }
    $bundle = Read-StartupBundle -Path $PreparedScripts -UserSid $identity.User.Value
    $commit = $bundle.Commit
    $scripts = @($bundle.Scripts)
    Assert-PhotoHostInstallFolders -Root $script:Root -StartupDir $script:StartupDir
    foreach ($item in $scripts) {
        $installed = Get-InstalledHash -Name $item.Name
        if ($null -eq $installed) { $item.State = 'new' } elseif ($installed -eq $item.Hash) { $item.State = 'unchanged' } else { $item.State = 'updated' }
    }
    Show-Plan -User $user -Commit $commit -Scripts $scripts -ReplacesStartup ([bool]$startup)

    $password = $null
    $registerTasks = (-not $ScriptsOnly) -and (Confirm-Change $script:StartupTaskName "Register non-elevated scheduled task for $user")
    # Ask first, so cancelling the prompt leaves nothing half done.
    if ($registerTasks -and -not $AtLogonOnly) { $password = Get-TaskCredentialPassword -User $user }
    try {
        $null = Get-PhotoHostOwnedStartupTask -UserSid $identity.User.Value -StartupDir $script:StartupDir
        Initialize-AdminDirectory -Path $script:Root
        Initialize-AdminDirectory -Path $script:StartupDir
        if (-not $ScriptsOnly) { Initialize-LogDirectory -Path $script:LogDir -UserSid $identity.User.Value }
        foreach ($item in $scripts) {
            if ($item.State -eq 'unchanged') { continue }
            if (Confirm-Change (Join-Path $script:StartupDir $item.Name) "Install the prepared $($item.Name) ($($item.State)) for the Limited task") {
                $now = Get-PhotoHostOwnedStartupTask -UserSid $identity.User.Value -StartupDir $script:StartupDir
                if ($ScriptsOnly -and -not $now) { throw 'The startup task disappeared; no script refresh was performed.' }
                Install-Script -Name $item.Name -Bytes $item.Bytes -Hash $item.Hash
                Write-Host ("Installed {0} ({1})" -f $item.Name, $item.State)
            }
        }
        if ($registerTasks) {
            Register-StartupTasks -User $user -Password $password -NoPassword:$AtLogonOnly
            Write-Host 'Registered:'
            try {
                Assert-RegisteredTasks -NoPassword:$AtLogonOnly
            } catch {
                throw "The tasks were registered, but reading them back found a problem: $($_.Exception.Message) Run Unregister-PhotoHostStartup.ps1 and register again."
            }
        }
    } finally {
        $password = $null
    }
    if ($script:DryRun) { return }
    Write-Host ''
    if ($ScriptsOnly) {
        Write-Host 'The task keeps running the copy it started with. To switch it to the new scripts:  Stop-ScheduledTask -TaskName ''PhotoHost startup''; Start-ScheduledTask -TaskName ''PhotoHost startup'''
        return
    }
    Write-Host 'Nothing was started. To start the keep-alive without restarting Windows:  Start-ScheduledTask -TaskName ''PhotoHost startup'''
    Write-Host 'LAN forwarding is not automatically updated. The task warns if it is stale; see README for the owner-only manual refresh.'
    Write-Host ('After a restart the app resumes by itself; its log is {0}' -f (Join-Path $script:LogDir 'boot.log'))
    Write-Host 'To remove all of this: .\deploy\Unregister-PhotoHostStartup.ps1'
}

if ($MyInvocation.InvocationName -eq '.') { return }

try {
    $script:Cmdlet = $PSCmdlet
    $script:DryRun = [bool]$WhatIfPreference
    if ($PSCmdlet.ParameterSetName -eq 'Prepare') {
        Export-StartupBundle -Path $PrepareTo
        exit 0
    }
    # Loading a module while -WhatIf is on prints a "New Alias" line per alias, so load it with -WhatIf off.
    $dryRun = [bool]$WhatIfPreference
    $WhatIfPreference = $false
    try { Import-PhotoHostScheduledTasks } finally { $WhatIfPreference = $dryRun }
    if (-not $dryRun -and -not (Test-Elevated)) {
        throw 'Registering the startup tasks requires an elevated PowerShell (-WhatIf shows the plan without one).'
    }
    Invoke-Register
} catch {
    Write-Host ('ERROR: ' + $_.Exception.Message) -ForegroundColor Red
    $script:ExitCode = 1
}
exit $script:ExitCode
