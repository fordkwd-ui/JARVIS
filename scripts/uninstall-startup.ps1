<#
.SYNOPSIS
    Unregisters JARVIS Windows Task Scheduler startup tasks.
#>
[CmdletBinding()]
param(
    [string[]]$TaskNames = @(
        "JARVIS_BackgroundService",
        "JARVIS_InteractiveAgent",
        "JARVIS_DailyBackup",
        "JARVIS_Backend"
    )
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

foreach ($TaskName in $TaskNames) {
    $Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($null -ne $Existing) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "[JARVIS] Unregistered scheduled task: $TaskName"
    } else {
        Write-Host "[JARVIS] Scheduled task not present (skipping): $TaskName"
    }
}
