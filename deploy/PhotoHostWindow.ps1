# Windows-side app-maintenance windows. Only participating launchers take admission.
# Only the explicitly requested inventory in Invoke-PhotoHostWindow.ps1 calls WSL.
#requires -Version 7.5
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\PhotoHostStorage.ps1"
$script:WindowParent = 'D:\PhotoHost\work\release-coordination'
$script:WindowProducers = @('app-optimization','recognition','mobile-review','job-health','suggestion-router',
    'suggestion-bridge','incident-triage','incident-bridge','verify-and-audit','startup-bundle','operators-and-other-sessions')

function Read-WindowJson([string]$Path) {
    # Readers never take the writer mutex or pin the old snapshot against atomic replacement.
    $stream = [IO.File]::Open($Path,'Open','Read',([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
    try {
        $reader = [IO.StreamReader]::new($stream)
        try { return ($reader.ReadToEnd() | ConvertFrom-Json -AsHashtable -DateKind String -ErrorAction Stop) }
        finally { $reader.Dispose() }
    } finally { $stream.Dispose() }
}

function Write-WindowJson([string]$Path,$Value,[switch]$Existing) {
    $tmp = "$Path.$([guid]::NewGuid().ToString('N')).tmp"
    $data = [Text.Encoding]::UTF8.GetBytes((ConvertTo-Json -InputObject $Value -Depth 16 -Compress) + "`n")
    $stream = [IO.File]::Open($tmp,'CreateNew','Write','None')
    try { $stream.Write($data,0,$data.Length); $stream.Flush($true) } finally { $stream.Dispose() }
    try {
        for ($attempt=0; ; $attempt++) {
            try {
                if ($Existing) { [IO.File]::Replace($tmp,$Path,[NullString]::Value) }
                else { [IO.File]::Move($tmp,$Path) }
                break
            } catch [IO.IOException] {
                if ($attempt -ge 4 -or ($_.Exception.GetBaseException().HResult -band 0xffff) -ne 32) { throw }
                Start-Sleep -Milliseconds 40
            }
        }
    } finally { [IO.File]::Delete($tmp) }
}

function Invoke-WindowLock($Store,[scriptblock]$Action) {
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $mutexName = "Global\PhotoHost-maintenance-$($sid.Value)-$($Store.namespace)"
    $security = [Security.AccessControl.MutexSecurity]::new()
    $security.SetOwner($sid)
    $security.AddAccessRule([Security.AccessControl.MutexAccessRule]::new($sid,'FullControl','Allow'))
    $created = $false
    $mutex = [Threading.MutexAcl]::Create($false,$mutexName,[ref]$created,$security)
    try {
        $actual = [Threading.ThreadingAclExtensions]::GetAccessControl($mutex)
        if ($actual.GetOwner([Security.Principal.SecurityIdentifier]) -ne $sid -or
            @($actual.GetAccessRules($true,$true,[Security.Principal.SecurityIdentifier]) | Where-Object {
                $_.IdentityReference -ne $sid -or $_.AccessControlType -ne 'Allow'
            }).Count) { throw 'Unexpected maintenance mutex ownership/access; refusing.' }
        try { $held = $mutex.WaitOne(5000) } catch [Threading.AbandonedMutexException] {
            # Windows transfers ownership. The last flushed snapshot (and any pending inspection) remains authoritative.
            $held = $true
        }
        if (-not $held) { throw 'The maintenance record is busy. No action was taken.' }
        try { & $Action } finally { $mutex.ReleaseMutex() }
    } finally { $mutex.Dispose() }
}

function New-WindowStoreDescriptor([string]$Parent,[string]$Namespace) {
    return @{parent=$Parent; root=(Join-Path $Parent 'maintenance'); pin=(Join-Path $Parent 'maintenance-enrollment.json'); namespace=$Namespace}
}

function Initialize-WindowStore($Store,[string]$Volume) {
    Invoke-WindowLock $Store {
        if ((Test-Path -LiteralPath $Store.root) -or (Test-Path -LiteralPath $Store.pin)) {
            throw 'Already or partially enrolled. Do not initialize over missing/corrupt state.'
        }
        $id = [guid]::NewGuid().ToString('N')
        $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        Write-WindowJson $Store.pin @{schema='photohost-window-pin/1'; id=$id; volume=$Volume; sid=$sid; distro='photohost'}
        $null = [IO.Directory]::CreateDirectory($Store.root)
        Write-WindowJson "$($Store.root)\windows.json" @{schema='photohost-windows/1'; enrollment=$id; windows=@()}
    }
}

function Get-WindowsSnapshot($Store) {
    $pin = Read-WindowJson $Store.pin
    $snapshot = Read-WindowJson "$($Store.root)\windows.json"
    if ($pin.schema -cne 'photohost-window-pin/1' -or $pin.id -cnotmatch '^[a-f0-9]{32}$' -or
        $pin.distro -cne 'photohost' -or $pin.sid -cne [Security.Principal.WindowsIdentity]::GetCurrent().User.Value -or
        $snapshot.schema -cne 'photohost-windows/1' -or $snapshot.enrollment -cne $pin.id -or $snapshot.windows -isnot [array]) {
        throw 'Invalid maintenance enrollment or snapshot.'
    }
    $open = $false
    $seen = @{}
    foreach ($w in $snapshot.windows) {
        if ($open -or $w.id -cnotmatch '^[a-f0-9]{32}$' -or $seen.ContainsKey($w.id) -or
            $w.release -cnotmatch '^[a-f0-9]{40}(?:[a-f0-9]{24})?$' -or $w.phase -cnotin 'planned','holding','active','ended','finished' -or
            $w.scope -cne 'app' -or $w.services -isnot [array] -or -not $w.services.Count -or
            [string]::IsNullOrWhiteSpace($w.owner) -or $w.required -isnot [array] -or $w.holds -isnot [array] -or $w.inspections -isnot [array] -or
            @($script:WindowProducers | Where-Object { $_ -cnotin $w.required }).Count -or
            -not $w.created -or -not $w.planned_start -or -not $w.planned_end -or ($w.phase -ne 'planned' -and -not $w.closed) -or
            ($w.phase -in 'ended','finished' -and ($w.outcome -cnotin 'succeeded','failed','cancelled' -or -not $w.actual_end -or -not $w.end_evidence)) -or
            ($w.phase -eq 'finished' -and (-not $w.reopened -or -not $w.release_evidence)) -or
            (($w.phase -eq 'active' -or $w.outcome -in 'succeeded','failed') -and (-not $w.actual_start -or -not $w.start_evidence))) {
            throw 'Malformed maintenance window; no effects are permitted.'
        }
        foreach ($h in $w.holds) {
            if ($h.window -cne $w.id -or $h.release -cne $w.release -or $h.producer -cnotin $w.required -or
                $h.state -cnotin 'held','unknown' -or -not $h.at) { throw 'Malformed producer hold.' }
            Assert-WindowEvidence $h.detail $h.evidence
        }
        foreach ($i in $w.inspections) {
            if ($i.id -cnotmatch '^[a-f0-9]{32}$' -or $i.state -cnotin 'pending','observed','failed','blocked' -or
                ($i.Contains('diagnostic') -and $i.diagnostic -isnot [bool]) -or
                -not $i.requested -or $i.holds -isnot [long] -or $i.holds -lt 0 -or $i.holds -gt $w.holds.Count -or
                ($i.state -ne 'pending' -and (-not $i.completed -or -not $i.result))) { throw 'Malformed runtime inspection.' }
        }
        $open = $w.phase -ne 'finished'
        $seen[$w.id] = $true
    }
    return $snapshot
}

function Assert-WindowVolume([string]$Guid) {
    # Query only D:, not all volumes via the slow Storage module on every ten-second poll.
    # MSFT_Volume DriveType 3 = fixed; HealthStatus 0 = healthy. Paths above reject reparse points.
    $volume = @(Get-CimInstance -Namespace root\Microsoft\Windows\Storage -ClassName MSFT_Volume -Filter "DriveLetter='D'" `
        -Property Path,DriveType,HealthStatus,FileSystem -ErrorAction Stop)
    # Importing Storage adds display properties ("Fixed"/"Healthy") to the same CIM
    # instance. Use provider values regardless of earlier commands in this PowerShell host.
    $raw = $null
    if ($volume.Count -eq 1) { $raw = $volume[0].CimInstanceProperties }
    if (-not $raw -or $Guid -cnotmatch '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$' -or
        $raw['Path'].Value -ine "\\?\Volume{$Guid}\" -or $raw['DriveType'].Value -ne 3 -or
        $raw['HealthStatus'].Value -ne 0 -or $raw['FileSystem'].Value -cne 'NTFS') {
        throw 'Maintenance volume is not the enrolled volume on D:.'
    }
}

function Get-ProductionWindowStore {
    $store = New-WindowStoreDescriptor $script:WindowParent 'photohost'
    foreach ($p in 'D:\','D:\PhotoHost','D:\PhotoHost\work','D:\PhotoHost\work\.photohost-work-root',
        $store.parent,$store.pin,$store.root,"$($store.root)\windows.json") { Assert-PhotoHostPrivateAuditPath $p }
    $pin = Read-WindowJson $store.pin
    Assert-WindowVolume $pin.volume
    $store.enrollment = $pin.id
    return $store
}

function Get-WindowJobs($Store,$Enrollment) {
    foreach ($path in [IO.Directory]::GetFiles($Store.root,'job-*.json')) {
        Assert-PhotoHostPrivateAuditPath $path
        $job = Read-WindowJson $path
        if ($job.enrollment -cne $Enrollment -or $job.id -cnotmatch '^[a-f0-9]{32}$' -or
            [IO.Path]::GetFileName($path) -cne "job-$($job.id).json" -or
            $job.participant -cnotin 'incident-poll','suggestion-poll','suggestion-metadata','verify','feedback' -or
            $job.holder_pid -isnot [long] -or $job.holder_pid -le 0 -or $job.caller_pid -isnot [long] -or
            $job.caller_pid -le 0 -or -not $job.caller_started -or -not $job.since -or
            -not $job.Contains('operation') -or ($null -ne $job.operation -and $job.operation -cnotmatch '^[A-Za-z0-9_-]{1,100}$')) {
            throw 'Invalid outstanding maintenance job; no effects are permitted.'
        }
        $job
    }
}

function Get-WindowStatus($Store) {
    $snapshot = Get-WindowsSnapshot $Store
    $w = if ($snapshot.windows.Count) { $snapshot.windows[-1] }
    return [ordered]@{
        status=$(if (-not $w -or $w.phase -in 'planned','finished') {'OPEN'} else {'HOLD'})
        enforcement='participating-code-only'; window=$w; enrollment=$snapshot.enrollment
        jobs=@(Get-WindowJobs $Store $snapshot.enrollment)
    }
}

function Assert-WindowEvidence($Detail,$Evidence) {
    if ([string]::IsNullOrWhiteSpace($Detail) -or $Detail.Length -gt 1600 -or
        $Evidence -cnotmatch '^(?:D:\\PhotoHost\\work\\[^\r\n]+|git:[0-9a-f]{7,64}|repo:[A-Za-z0-9_./-]+)$') {
        throw 'A factual detail and a private D:, git: or repo: evidence pointer are required.'
    }
}

function Get-MissingWindowHolds($Window) {
    foreach ($p in $Window.required) {
        $last = @($Window.holds | Where-Object { $_.producer -ceq $p }) | Select-Object -Last 1
        if (-not $last -or $last.state -cne 'held' -or $last.window -cne $Window.id -or $last.release -cne $Window.release) { $p }
    }
}

function Assert-WindowHandlesDrained($Store) {
    # ReadWrite/Share.Read conflicts with each Read/Share.Read participant but not read-only status
    # (Read/Share.ReadWrite|Delete). No bytes are written. Closure remains persisted after this check.
    try { $handle=[IO.File]::Open($Store.pin,'Open','ReadWrite','Read') }
    catch [IO.IOException] {
        if (($_.Exception.GetBaseException().HResult -band 0xffff) -ne 32) { throw }
        throw 'Participating transaction is still running; wait for its last effect/receipt.'
    }
    $handle.Dispose()
}

function Set-WindowRecord($Store,$Command,$Id,$Release,$Data) {
    Invoke-WindowLock $Store {
        $snapshot = Get-WindowsSnapshot $Store
        $outstanding = @(Get-WindowJobs $Store $snapshot.enrollment)
        $w = if ($snapshot.windows.Count) { $snapshot.windows[-1] }
        $now = [DateTimeOffset]::UtcNow.ToString('o')
        if ($Command -eq 'plan') {
            if ($w -and $w.phase -ne 'finished') { throw 'Another maintenance window is unfinished.' }
            if ($Release -cnotmatch '^[0-9a-f]{40}(?:[0-9a-f]{24})?$' -or $Data.scope -cne 'app' -or
                -not $Data.services.Count -or @($Data.services | Where-Object { $_ -cnotmatch '^[a-z][a-z0-9-]{0,40}$' }).Count -or
                [string]::IsNullOrWhiteSpace($Data.owner)) { throw 'Plan requires exact release, app scope, owner and service names.' }
            foreach ($value in $Data.from,$Data.until) {
                if ($value -notmatch '(Z|[+-]\d\d:\d\d)$') { throw 'Planned times must include a timezone.' }
            }
            $from = [DateTimeOffset]::Parse($Data.from)
            $until = [DateTimeOffset]::Parse($Data.until)
            if ($until -le $from) { throw 'Invalid planned interval.' }
            $roster = @($script:WindowProducers) + @($Data.additional_producers | Where-Object { $_ })
            if (@($roster | Where-Object { $_ -cnotmatch '^[a-z][a-z0-9-]{0,79}$' }).Count) { throw 'Invalid producer ID.' }
            $w = [ordered]@{id=[guid]::NewGuid().ToString('N'); release=$Release; scope='app'; services=@($Data.services)
                owner=$Data.owner; phase='planned'; created=$now; planned_start=$from.UtcDateTime.ToString('o'); planned_end=$until.UtcDateTime.ToString('o')
                required=@($roster | Select-Object -Unique); closed=$null; holds=@(); inspections=@(); actual_start=$null; actual_end=$null
                start_evidence=$null; end_evidence=$null; outcome=$null; reopened=$null}
            $snapshot.windows += $w
        } else {
            if (-not $Id -or -not $w -or $w.id -cne $Id -or $w.phase -eq 'finished') { throw 'Unknown or stale window.' }
            if ($w.release -cne $Release) { throw 'Window release mismatch.' }
            switch ($Command) {
                close {
                    if ($w.phase -ne 'planned') { throw 'Window is not planned.' }
                    $w.phase='holding'; $w.closed=$now
                }
                hold {
                    if ($w.phase -notin 'holding','active' -or $Data.producer -cnotin $w.required -or $Data.state -cnotin 'held','unknown') { throw 'Invalid hold phase, producer or hold state.' }
                    Assert-WindowEvidence $Data.detail $Data.evidence
                    $w.holds += @{window=$Id; release=$Release; at=$now; producer=$Data.producer; state=$Data.state; detail=$Data.detail; evidence=$Data.evidence}
                }
                'inspection-intent' {
                    if ($w.phase -ne 'holding') { throw 'Window is not holding.' }
                    Assert-WindowHandlesDrained $Store
                    if ($Data.purpose -and $Data.purpose -cnotin 'diagnostic','clearance') { throw 'Unknown inspection purpose.' }
                    $diagnostic = $Data.purpose -ceq 'diagnostic'
                    if (-not $diagnostic -and @(Get-MissingWindowHolds $w).Count) { throw 'Missing required producer holds.' }
                    if ($w.inspections.Count -and $w.inspections[-1].state -eq 'pending') { throw 'Prior inspection is pending; reconcile the process before retrying.' }
                    $w.inspections += @{id=[guid]::NewGuid().ToString('N'); requested=$now; holds=$w.holds.Count; diagnostic=$diagnostic; state='pending'; result=$null; completed=$null}
                }
                'inspection-result' {
                    $i = if ($w.inspections.Count) { $w.inspections[-1] }
                    if (-not $i -or $i.id -cne $Data.inspection -or $i.state -ne 'pending' -or $Data.state -cnotin 'observed','blocked','failed') { throw 'Invalid inspection receipt.' }
                    $i.state=$Data.state; $i.completed=$now; $i.result=$Data.result
                }
                begin {
                    if ($w.phase -ne 'holding' -or @(Get-MissingWindowHolds $w).Count -or -not $w.inspections.Count) { throw 'Missing producer holds or runtime inspection.' }
                    $i=$w.inspections[-1]
                    if ($i.diagnostic -or $i.state -ne 'observed' -or $i.id -cne $Data.inspection -or $i.holds -ne $w.holds.Count) {
                        throw 'Inspection blocked, stale or not reviewed by exact ID.'
                    }
                    Assert-WindowEvidence $Data.detail $Data.evidence
                    Assert-WindowHandlesDrained $Store
                    if ($outstanding.Count) { throw 'Unreconciled participant obligation; an exited parent does not establish quiescence.' }
                    $w.phase='active'; $w.actual_start=$now; $w.start_evidence=@{inspection=$i.id; detail=$Data.detail; evidence=$Data.evidence}
                }
                'reconcile-job' {
                    if ($w.phase -ne 'holding' -or -not $w.inspections.Count -or $Data.job -cnotmatch '^[0-9a-f]{32}$') { throw 'Reconcile an exact job during a closed window after inspecting runtime.' }
                    Assert-WindowHandlesDrained $Store
                    $i=$w.inspections[-1]
                    if ($i.state -ne 'observed' -or $i.id -cne $Data.inspection -or $i.holds -ne $w.holds.Count) { throw 'A completed current inventory with no blocked container is required.' }
                    Assert-WindowEvidence $Data.detail $Data.evidence
                    $path="$($Store.root)\job-$($Data.job).json"
                    $job=$outstanding | Where-Object { $_.id -ceq $Data.job }
                    if (-not $job -or $job.operation -cne $Data.operation) { throw 'Wrong outstanding job or external operation.' }
                    $producer = switch ($job.participant) {
                        'incident-poll' {'incident-bridge'}
                        'suggestion-poll' {'suggestion-bridge'}
                        'suggestion-metadata' {'suggestion-router'}
                        default {'verify-and-audit'}
                    }
                    if ($producer -cin @(Get-MissingWindowHolds $w)) { throw "Missing $producer hold: reconcile the caller, survivors and receipts first." }
                    if (-not $w.Contains('reconciled_jobs')) { $w.reconciled_jobs=@() }
                    if (-not @($w.reconciled_jobs | Where-Object { $_.job.id -ceq $job.id }).Count) {
                        $w.reconciled_jobs += @{at=$now;job=$job;inspection=$i.id;detail=$Data.detail;evidence=$Data.evidence}
                    }
                    # Preserve the evidence before retiring this exact obligation. A crash leaves a conservative blocker.
                    Write-WindowJson "$($Store.root)\windows.json" $snapshot -Existing
                    [IO.File]::Delete($path)
                    return $w
                }
                end {
                    if (($w.phase -ne 'active' -and -not ($w.phase -eq 'holding' -and $Data.outcome -eq 'cancelled')) -or
                        $Data.outcome -cnotin 'succeeded','failed','cancelled') { throw 'Invalid end phase or outcome.' }
                    if ($w.inspections.Count -and $w.inspections[-1].state -eq 'pending') { throw 'Inspection still pending.' }
                    Assert-WindowHandlesDrained $Store
                    if ($outstanding.Count) { throw 'Reconcile outstanding jobs before ending the window.' }
                    Assert-WindowEvidence $Data.detail $Data.evidence
                    $w.phase='ended'; $w.actual_end=$now; $w.outcome=$Data.outcome; $w.end_evidence=@{detail=$Data.detail; evidence=$Data.evidence}
                }
                reopen {
                    if ($w.phase -ne 'ended') { throw 'Cannot release a window without recording its actual outcome.' }
                    Assert-WindowEvidence $Data.detail $Data.evidence
                    $w.phase='finished'; $w.reopened=$now; $w.release_evidence=@{detail=$Data.detail; evidence=$Data.evidence}
                }
                default { throw "Unknown maintenance command: $Command" }
            }
        }
        Write-WindowJson "$($Store.root)\windows.json" $snapshot -Existing
        return $w
    }
}
