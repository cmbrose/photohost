#requires -Version 7.5
. "$PSScriptRoot\PhotoHostWindow.ps1"

function Enter-WindowJob($Store,[string]$Name,[int]$CallerPid=$PID) {
    if ($Name -cnotin 'incident-poll','suggestion-poll','suggestion-metadata','verify','feedback') { throw 'Invalid participant.' }
    Invoke-WindowLock $Store {
        # The immutable enrollment file doubles as the gate. Read/Share.Read denies a writer, delete or replacement.
        $handle = [IO.File]::Open($Store.pin,'Open','Read','Read')
        try {
            $status = Get-WindowStatus $Store
            if ($status.status -cne 'OPEN') { throw "Maintenance HOLD $($status.window.id); no participant effect started." }
            if ($Store.enrollment -and $Store.enrollment -cne $status.enrollment) { throw 'Maintenance enrollment changed.' }
            if ($Name -like '*-poll' -and @($status.jobs | Where-Object { $_.participant -ceq $Name }).Count) {
                throw "Outstanding $Name transaction. Inspect its job, claim and receipt before another poll."
            }
            $id = [guid]::NewGuid().ToString('N')
            $path = "$($Store.root)\job-$id.json"
            $caller = Get-Process -Id $CallerPid -ErrorAction Stop
            $entry = @{enrollment=$status.enrollment; id=$id; participant=$Name; since=[DateTimeOffset]::UtcNow.ToString('o')
                holder_pid=$PID; caller_pid=$CallerPid; caller_started=$caller.StartTime.ToUniversalTime().ToString('o'); operation=$null}
            Write-WindowJson $path $entry
            return @{handle=$handle; path=$path; record=$entry; store=$Store}
        } catch { $handle.Dispose(); throw }
    }
}

function Complete-WindowJob($Job,[bool]$Certain) {
    try {
        if ($Certain) {
            Invoke-WindowLock $Job.store {
                $entry = Read-WindowJson $Job.path
                if ($entry.id -cne $Job.record.id -or $entry.enrollment -cne $Job.record.enrollment) { throw 'Cannot retire a changed obligation.' }
                [IO.File]::Delete($Job.path)
            }
        }
    }
    finally { $Job.handle.Dispose() }
}

function Invoke-WindowBridgePipe($Store,$Name,[int]$CallerPid=$PID) {
    $job = Enter-WindowJob $Store $Name $CallerPid
    $certain=$false
    try {
        [Console]::Out.WriteLine('admitted')
        [Console]::Out.Flush()
        while ($null -ne ($line=[Console]::In.ReadLine())) {
            if ($line -ceq 'finished') { $certain=$true; return }
            if ($line -cnotmatch '^operation ([A-Za-z0-9_-]{1,100})$') { throw 'Invalid operation receipt.' }
            $job.record.operation=$Matches[1]
            Write-WindowJson $job.path $job.record -Existing
            [Console]::Out.WriteLine('recorded')
            [Console]::Out.Flush()
        }
        throw "Bridge disconnected before completion. Reconcile job $($job.record.id)."
    } finally { Complete-WindowJob $job $certain }
}
