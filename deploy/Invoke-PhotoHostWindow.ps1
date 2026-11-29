#requires -Version 7.5
[CmdletBinding()]
param(
    [Parameter(Mandatory,Position=0)]
    [ValidateSet('status','enroll','plan','close','hold','inspect','reconcile-inspection','reconcile-job','begin','end','reopen')][string]$Command,
    [string]$Window,[string]$Release,[hashtable]$Data=@{}
)
$ErrorActionPreference = 'Stop'
. "$PSScriptRoot\PhotoHostWindow.ps1"
try {
    if ($Command -eq 'status') {
        Get-WindowStatus (Get-ProductionWindowStore) | ConvertTo-Json -Depth 16
        return
    }
    if ($Command -ne 'hold') {
        $repo = (Resolve-Path "$PSScriptRoot\..").Path
        $branch = & git -C $repo branch --show-current
        if ($LASTEXITCODE -ne 0 -or $branch -cne 'main') { throw 'Only the coordinator on main manages windows.' }
        $dirty = & git -C $repo status --porcelain
        if ($LASTEXITCODE -ne 0 -or $dirty) { throw 'The main checkout must be clean.' }
    }
    if ($Command -eq 'enroll') {
        $store = New-WindowStoreDescriptor $script:WindowParent 'photohost'
        if ((Test-Path -LiteralPath $store.pin) -or (Test-Path -LiteralPath $store.root)) { throw 'Already or partially enrolled. Refusing reinitialization.' }
        . "$PSScriptRoot\PhotoHostRelease.ps1"
        $wslRepo = (& wsl -d photohost -u root --exec wslpath -a $repo).Trim()
        if ($LASTEXITCODE -ne 0 -or -not $wslRepo) { throw 'Could not resolve enrollment checkout.' }
        $reserved = Get-PhotoHostReleaseWorkDir release-coordination $wslRepo
        if ($reserved.Windows -cne $store.parent) { throw 'Wrong maintenance parent.' }
        Initialize-WindowStore $store (Get-PhotoHostVolumeGuid (Get-Volume -FilePath $store.parent))
        Get-WindowStatus (Get-ProductionWindowStore) | ConvertTo-Json -Depth 16
        return
    }
    $store = Get-ProductionWindowStore
    if ($Command -eq 'plan') {
        $resolved = & git -C $repo rev-parse --verify "$Release^{commit}"
        if ($LASTEXITCODE -ne 0 -or $resolved -cne $Release) { throw 'Plan requires the exact local release commit.' }
    }
    if ($Command -eq 'inspect') {
        $w = Set-WindowRecord $store inspection-intent $Window $Release $Data
        $id = $w.inspections[-1].id
        $evidence = "$($store.root)\inspection-$id.log"
        try {
            # The checked-in fixed collector has no mutations or user-supplied shell arguments.
            $script = [IO.File]::ReadAllText("$PSScriptRoot\window-inventory.sh").Replace("`r",'')
            $lines = @($script | & wsl -d photohost -u root --exec bash -s 2>&1 | ForEach-Object { "$_" })
            $code = $LASTEXITCODE
            [IO.File]::WriteAllText($evidence,($lines -join "`n") + "`n")
            Assert-PhotoHostPrivateAuditPath $evidence
            if ($code -ne 0 -or -not $lines.Count -or $lines[-1] -cne 'END runtime inventory') { throw "Inventory failed or incomplete (exit $code): $evidence" }
            $state = if (@($lines -cmatch '^BLOCK ').Count) { 'blocked' } else { 'observed' }
        } catch {
            $null = Set-WindowRecord $store inspection-result $Window $Release @{inspection=$id;state='failed';result=$_.Exception.Message}
            throw
        }
        $null = Set-WindowRecord $store inspection-result $Window $Release @{inspection=$id;state=$state;result=$evidence}
        if ($state -eq 'blocked') { throw "Runtime inventory found outstanding work: $evidence" }
        @{state=$state;inspection=$id;evidence=$evidence;scope='Snapshot only. Main must review processes, mounts and producer holds.'} | ConvertTo-Json
    } elseif ($Command -eq 'reconcile-inspection') {
        Assert-WindowEvidence $Data.detail $Data.evidence
        Set-WindowRecord $store inspection-result $Window $Release @{inspection=$Data.inspection;state='failed';result=@{detail=$Data.detail;evidence=$Data.evidence}} | ConvertTo-Json -Depth 16
    } else {
        Set-WindowRecord $store $Command $Window $Release $Data | ConvertTo-Json -Depth 16
    }
} catch {
    [ordered]@{status='UNKNOWN/UNAVAILABLE';error=$_.Exception.Message} | ConvertTo-Json
    exit 1
}
