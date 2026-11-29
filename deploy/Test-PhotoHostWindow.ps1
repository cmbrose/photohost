#requires -Version 7.5
[CmdletBinding()]param()
$ErrorActionPreference='Stop'
. "$PSScriptRoot\PhotoHostRelease.ps1"
. "$PSScriptRoot\PhotoHostWindow.ps1"
. "$PSScriptRoot\PhotoHostAdmission.ps1"
$repo=(Resolve-Path "$PSScriptRoot\..").Path
$wslRepo=(& wsl -d photohost -u root --exec wslpath -a $repo).Trim()
if ($LASTEXITCODE -ne 0 -or -not $wslRepo) { throw 'Fixture checkout unavailable.' }
$dir=Get-PhotoHostReleaseWorkDir maintenance-contract-fixture $wslRepo
$logs=Get-PhotoHostReleaseWorkDir release-coordination-evidence $wslRepo
$name=[guid]::NewGuid().ToString('N')
$fixture=(New-Item -ItemType Directory -Path "$($dir.Windows)\$name").FullName
$store=New-WindowStoreDescriptor $fixture "fixture-$name"
$log="$($logs.Windows)\window-$([DateTimeOffset]::UtcNow.ToString('yyyyMMddTHHmmssZ')).log"
$sha=(& git -C $repo rev-parse HEAD).Trim()
$proof=@{detail='Fixture observation; no external effects.';evidence="git:$sha"}
function Pass($Text) { [IO.File]::AppendAllText($log,"PASS $Text`n"); Write-Host "PASS $Text" }
function Refuses([scriptblock]$Action,[string]$Pattern) {
    try { & $Action | Out-Null } catch { if ($_.Exception.Message -notmatch $Pattern) { throw }; return }
    throw "Expected refusal: $Pattern"
}
function Run($Command,$Data=@{}) { Set-WindowRecord $store $Command $id $sha $Data }
function Test-LauncherRefusal($Pattern) {
    function wsl { throw 'WSL CALLED BEFORE ADMISSION' }
    function wsl.exe { throw 'WSL CALLED BEFORE ADMISSION' }
    foreach ($entry in 'Test-PhotoHostTree','Invoke-PhotoHostFeedbackAudit') {
        Refuses { & "$fixture\$entry.ps1" -CheckOnly } $Pattern
    }
    foreach ($bridge in 'incident-poll','suggestion-poll','suggestion-metadata') {
        Refuses { & "$fixture\Hold-PhotoHostBridge.ps1" -Bridge $bridge -CallerPid $PID } $Pattern
    }
}
function Read-PipeLine($Process,$Expected) {
    $read = $Process.StandardOutput.ReadLineAsync()
    if (-not $read.Wait(10000) -or $read.Result -cne $Expected) { throw "Missing holder response '$Expected'." }
}
$pipe=$null; $container=$null
try {
    Write-Host "Evidence: $log"
    [IO.File]::AppendAllText($log,"tree source $sha; fixture $name`n")
    # Export the actual entry scripts and replace only their fixed store lookup in the fixture copy.
    foreach ($file in 'PhotoHostAdmission','PhotoHostWindow','PhotoHostStorage','PhotoHostVerify','PhotoHostRelease',
        'Test-PhotoHostTree','Invoke-PhotoHostFeedbackAudit','Hold-PhotoHostBridge') {
        Copy-Item -LiteralPath "$PSScriptRoot\$file.ps1" -Destination $fixture
    }
    [IO.File]::AppendAllText("$fixture\PhotoHostWindow.ps1","`nfunction Get-ProductionWindowStore { New-WindowStoreDescriptor `$PSScriptRoot 'fixture-$name' }`n")
    Test-LauncherRefusal 'exist|find|found'
    Refuses { Get-WindowStatus $store } 'exist|find|found'
    $guid=Get-PhotoHostVolumeGuid (Get-Volume -FilePath $fixture)
    Assert-WindowVolume $guid
    Refuses { Assert-WindowVolume ([guid]::NewGuid().ToString()) } 'not the enrolled volume'
    Pass 'with the Storage module loaded, the real D: volume matches and a different GUID refuses'
    Initialize-WindowStore $store $guid
    if ((Get-WindowStatus $store).status -ne 'OPEN') { throw 'New window store not open.' }
    Refuses { Initialize-WindowStore $store 'another' } 'enrolled'
    $plan=@{scope='app';owner='main';services=@('api','worker');from='2025-01-01T00:00:00Z';until='2025-01-01T00:10:00Z'}
    Refuses { Run plan ($plan + @{} | ForEach-Object {$_.scope='distro-off';$_}) } 'app scope'
    $w=Run plan $plan; $id=$w.id
    $start=[Diagnostics.ProcessStartInfo]::new((Get-Process -Id $PID).Path)
    foreach ($arg in '-NoProfile','-File',"$fixture\Hold-PhotoHostBridge.ps1",'-Bridge','suggestion-poll','-CallerPid',"$PID") {
        $start.ArgumentList.Add($arg)
    }
    $start.UseShellExecute=$false; $start.RedirectStandardInput=$true; $start.RedirectStandardOutput=$true
    $pipe=[Diagnostics.Process]::Start($start)
    Read-PipeLine $pipe admitted
    $op="wake-1-$name"
    $pipe.StandardInput.WriteLine("operation $op")
    Read-PipeLine $pipe recorded
    $job=(Get-WindowStatus $store).jobs[0]
    if ($job.holder_pid -ne $pipe.Id -or $job.caller_pid -ne $PID -or $job.operation -cne $op) { throw 'Wrong holder, caller or persisted operation.' }
    # An offline, bounded stand-in for a surviving raw Docker effect. No ports, mounts or live data.
    $container=& wsl -d photohost -u root --exec docker run --rm --detach --pull=never --network none --read-only --memory 48m --pids-limit 8 --name "window-fixture-$name" --entrypoint sleep photohost-duplicate-eval-test:latest 90
    if ($LASTEXITCODE -ne 0 -or $container -cnotmatch '^[0-9a-f]{64}$') { throw 'Isolated survivor fixture did not start.' }
    Run close | Out-Null
    if ((Get-WindowStatus $store).status -ne 'HOLD') { throw 'Expired estimate cleared the hold.' }
    Refuses { Enter-WindowJob $store 'incident-poll' } 'HOLD'
    Refuses { Run inspection-intent } 'transaction is still running'
    Refuses { [IO.File]::Move($store.pin,"$fixture\displaced-pin") } 'used by another process'
    Test-LauncherRefusal 'Maintenance HOLD'
    Stop-Process -Id $pipe.Id -ErrorAction Stop
    if (-not $pipe.WaitForExit(5000)) { throw 'Fixture holder did not exit.' }
    $running=& wsl -d photohost -u root --exec docker inspect --format '{{.State.Running}}' $container
    if ($LASTEXITCODE -ne 0 -or $running -cne 'true') { throw 'Independent fixture container did not survive holder exit.' }
    $null=& wsl -d photohost -u root --exec docker rm -f $container
    if ($LASTEXITCODE -ne 0) { throw 'Could not retire the isolated fixture container.' }
    $container=$null
    Refuses { Run inspection-intent } 'required producer holds'
    $i=(Run inspection-intent @{purpose='diagnostic'}).inspections[-1].id
    Run inspection-result @{inspection=$i;state='observed';result='fixture survivor removed'} | Out-Null
    Refuses { Run reconcile-job ($proof + @{job=$job.id;operation=$op;inspection=$i}) } 'Missing suggestion-bridge hold'
    Pass 'real pipe grant and operation ack; killing holder retained keyed obligation and running offline container'
    Pass 'verify, feedback and all three bridge holders refused before throwing WSL shim (missing and HOLD)'
    Pass 'pre-close job counted through its last effect; post-close launches denied and gate cannot be replaced'
    Refuses { Set-WindowRecord $store hold $id ('0'*40) @{} } 'release mismatch'
    Refuses { Set-WindowRecord $store hold ('0'*32) $sha @{} } 'stale window'
    Pass 'planned/actual separated; no expiry, distro-off, stale ID/release or implicit reset'

    $jobs = foreach ($group in 0,1) {
        Start-Job {
            param($library,$store,$id,$sha,$producers,$group)
            $ErrorActionPreference='Stop'
            . $library
            for ($n=$group;$n -lt $producers.Count;$n+=2) {
                Set-WindowRecord $store hold $id $sha @{producer=$producers[$n];state='held';detail='No in-flight work; held until this window ends.';evidence="git:$sha"} | Out-Null
            }
        } -ArgumentList "$PSScriptRoot\PhotoHostWindow.ps1",$store,$id,$sha,$script:WindowProducers,$group
    }
    try {
        if (@(Wait-Job $jobs -Timeout 45).Count -ne 2) { throw 'Concurrent holds timed out.' }
        $jobs | Receive-Job -ErrorAction Stop
    } finally { $jobs | Remove-Job -Force }
    if (@(Get-MissingWindowHolds (Get-WindowStatus $store).window).Count) { throw 'Concurrent holds were lost.' }
    Pass 'two Windows producers appended every hold without overwriting each other'

    $i=(Run inspection-intent).inspections[-1].id
    $holder=Start-Job {
        param($library,$store)
        . $library
        Invoke-WindowLock $store {
            [IO.File]::WriteAllText("$($store.parent)\locked",'ready')
            $limit=[DateTime]::UtcNow.AddSeconds(20)
            while (-not [IO.File]::Exists("$($store.parent)\exit") -and [DateTime]::UtcNow -lt $limit) { Start-Sleep -Milliseconds 25 }
            [Environment]::Exit(0)
        }
    } -ArgumentList "$PSScriptRoot\PhotoHostWindow.ps1",$store
    $anchor=$null
    try {
        $limit=[DateTime]::UtcNow.AddSeconds(15)
        while (-not [IO.File]::Exists("$fixture\locked")) {
            if ([DateTime]::UtcNow -gt $limit) { throw 'Fixture mutex was not acquired.' }; Start-Sleep -Milliseconds 25
        }
        $sid=[Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        $anchor=[Threading.Mutex]::OpenExisting("Global\PhotoHost-maintenance-$sid-$($store.namespace)")
        if ((Get-WindowStatus $store).status -ne 'HOLD') { throw 'Status depended on the writer.' }
        [IO.File]::WriteAllText("$fixture\exit",'ok')
        $null=Wait-Job $holder -Timeout 10
        Refuses { Run inspection-intent } 'pending'
    } finally { if ($anchor) { $anchor.Dispose() }; Remove-Job $holder -Force }
    Pass 'status remains readable during writer ownership; abandoned mutex does not clear a pending inspection'
    Refuses { Run inspection-intent } 'pending'
    Refuses { Run begin ($proof + @{inspection=$i}) } 'blocked|stale'
    Run inspection-result @{inspection=$i;state='failed';result='fixture disconnected'} | Out-Null
    $i=(Run inspection-intent).inspections[-1].id
    Run inspection-result @{inspection=$i;state='blocked';result='fixture unexpected one-off'} | Out-Null
    Refuses { Run begin ($proof + @{inspection=$i}) } 'blocked'
    $i=(Run inspection-intent).inspections[-1].id
    Run inspection-result @{inspection=$i;state='observed';result='fixture checked'} | Out-Null
    Refuses { Run begin ($proof + @{inspection=$i}) } 'Unreconciled participant'
    Refuses { Run reconcile-job ($proof + @{inspection=$i;job=$job.id;operation='other'}) } 'Wrong outstanding'
    Run reconcile-job ($proof + @{inspection=$i;job=$job.id;operation=$op}) | Out-Null
    Pass 'surviving obligation blocks even after handle loss; reconciliation requires exact operation and runtime evidence'
    Run hold ($proof + @{producer='incident-bridge';state='unknown'}) | Out-Null
    Refuses { Run begin ($proof + @{inspection=$i}) } 'Missing producer'
    Run hold ($proof + @{producer='incident-bridge';state='held'}) | Out-Null
    Refuses { Run begin ($proof + @{inspection=$i}) } 'stale'
    Pass 'lost receipt, outstanding runtime work and revised holds all block begin'

    $i=(Run inspection-intent).inspections[-1].id
    Run inspection-result @{inspection=$i;state='observed';result='fixture checked'} | Out-Null
    Run begin ($proof + @{inspection=$i}) | Out-Null
    Refuses { Run reopen $proof } 'outcome'
    Run end ($proof + @{outcome='failed'}) | Out-Null
    if ((Get-WindowStatus $store).status -ne 'HOLD') { throw 'Failure cleared hold.' }
    $w=Run reopen $proof
    if (-not $w.actual_start -or -not $w.actual_end -or $w.outcome -ne 'failed' -or (Get-WindowStatus $store).status -ne 'OPEN') { throw 'Actuals or final state missing.' }
    $again=Enter-WindowJob $store 'suggestion-poll'
    Complete-WindowJob $again $true
    if ((Get-WindowStatus $store).jobs.Count) { throw 'Finished job not retired.' }
    Pass 'failure remains held until separately evidenced reopen; actuals and outcome preserved'

    $path="$($store.root)\windows.json"
    $original=[IO.File]::ReadAllBytes($path)
    [IO.File]::WriteAllText($path,'{}')
    Refuses { Get-WindowStatus $store } 'Invalid'
    Refuses { Run plan $plan } 'Invalid'
    Test-LauncherRefusal 'Invalid'
    if ([IO.File]::ReadAllText($path) -ne '{}') { throw 'Corrupt state was overwritten.' }
    [IO.File]::WriteAllBytes($path,$original)
    $bad="$($store.root)\job-$name.json"
    [IO.File]::WriteAllText($bad,'{}')
    Test-LauncherRefusal 'Invalid outstanding'
    if ([IO.File]::ReadAllText($bad) -ne '{}') { throw 'Corrupt obligation was overwritten.' }
    Pass 'unreadable/malformed state is not open and is never repaired implicitly'
} finally {
    if ($pipe) {
        if (-not $pipe.HasExited) { $pipe.StandardInput.Close(); if (-not $pipe.WaitForExit(5000)) { Stop-Process -Id $pipe.Id } }
        $pipe.Dispose()
    }
    if ($container -cmatch '^[0-9a-f]{64}$') { $null=& wsl -d photohost -u root --exec docker rm -f $container }
    [IO.Directory]::Delete($fixture,$true)
}
