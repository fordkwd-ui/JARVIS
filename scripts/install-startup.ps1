<#
.SYNOPSIS
    Registers Windows Task Scheduler jobs for 24/7 JARVIS operation.
.DESCRIPTION
    Separates headless background automation from interactive desktop/microphone automation:
      1) JARVIS_BackgroundService: runs at system startup (AtStartup), restart-on-failure,
         no duplicate instances, non-interactive loopback service (JARVIS_RUNTIME_ROLE=background_service).
      2) JARVIS_InteractiveAgent: runs at user logon (AtLogOn) inside the interactive desktop
         session for wake-word/voice and Windows GUI automation (JARVIS_RUNTIME_ROLE=interactive_agent).

    SECURITY NOTE: This script NEVER enables insecure Windows automatic logon
    (AutoAdminLogon / plaintext password storage in Winlogon registry keys).
#>
[CmdletBinding()]
param(
    [string]$BackgroundTaskName = "JARVIS_BackgroundService",
    [string]$InteractiveTaskName = "JARVIS_InteractiveAgent",
    [string]$TaskUser = "$env:USERDOMAIN\$env:USERNAME",
    [switch]$WithDailyBackupTask
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $ProjectRoot

try {
    $VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $VenvPython)) {
        throw "Virtual environment Python not found at $VenvPython. Run .\scripts\install.ps1 first."
    }

    $StartScript = Join-Path $ProjectRoot "scripts\start.ps1"
    $BackupScript = Join-Path $ProjectRoot "scripts\backup.ps1"

    # 1. Background automation service (starts at system boot, headless, loopback-only)
    $BgArgs = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$StartScript`" -Mode service"
    $BgAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $BgArgs -WorkingDirectory $ProjectRoot
    $BgTrigger = New-ScheduledTaskTrigger -AtStartup
    $BgTrigger.Delay = "PT20S"
    $BgSettings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 5 `
        -RestartInterval (New-TimeSpan -Minutes 1)

    $BgPrincipal = New-ScheduledTaskPrincipal -UserId $TaskUser -LogonType S4U -RunLevel Limited
    try {
        Register-ScheduledTask `
            -TaskName $BackgroundTaskName `
            -Action $BgAction `
            -Trigger $BgTrigger `
            -Settings $BgSettings `
            -Principal $BgPrincipal `
            -Description "JARVIS 24/7 headless background service (API, scheduler, Telegram, Tailscale-local backend)." `
            -Force | Out-Null
    } catch {
        Write-Warning "[JARVIS] Could not register AtStartup with S4U principal without elevation ($($_.Exception.Message)). Falling back to current user AtLogOn trigger for background service."
        $FallbackTrigger = New-ScheduledTaskTrigger -AtLogOn -User $TaskUser
        $FallbackPrincipal = New-ScheduledTaskPrincipal -UserId $TaskUser -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask `
            -TaskName $BackgroundTaskName `
            -Action $BgAction `
            -Trigger $FallbackTrigger `
            -Settings $BgSettings `
            -Principal $FallbackPrincipal `
            -Description "JARVIS background service fallback (AtLogOn standard-user)." `
            -Force | Out-Null
    }

    # 2. Interactive desktop & microphone agent (starts strictly at user logon, Interactive session)
    $IntArgs = "-NoProfile -ExecutionPolicy Bypass -File `"$StartScript`" -Mode interactive"
    $IntAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $IntArgs -WorkingDirectory $ProjectRoot
    $IntTrigger = New-ScheduledTaskTrigger -AtLogOn -User $TaskUser
    $IntTrigger.Delay = "PT10S"
    $IntSettings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit ([TimeSpan]::Zero) `
        -RestartCount 5 `
        -RestartInterval (New-TimeSpan -Minutes 1)
    $IntPrincipal = New-ScheduledTaskPrincipal -UserId $TaskUser -LogonType Interactive -RunLevel Limited

    Register-ScheduledTask `
        -TaskName $InteractiveTaskName `
        -Action $IntAction `
        -Trigger $IntTrigger `
        -Settings $IntSettings `
        -Principal $IntPrincipal `
        -Description "JARVIS interactive microphone and Windows GUI automation agent (requires unlocked user session)." `
        -Force | Out-Null

    if ($WithDailyBackupTask) {
        $BkArgs = "-NoProfile -NonInteractive -ExecutionPolicy Bypass -File `"$BackupScript`" -Label scheduled_daily"
        $BkAction = New-ScheduledTaskAction -Execute "powershell.exe" -Argument $BkArgs -WorkingDirectory $ProjectRoot
        $BkTrigger = New-ScheduledTaskTrigger -Daily -At 03:30AM
        $BkSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -MultipleInstances IgnoreNew
        Register-ScheduledTask `
            -TaskName "JARVIS_DailyBackup" `
            -Action $BkAction `
            -Trigger $BkTrigger `
            -Settings $BkSettings `
            -Principal $BgPrincipal `
            -Description "JARVIS daily SQLite hot backup." `
            -Force | Out-Null
    }

    Write-Host "[JARVIS] Registered startup tasks:"
    Write-Host "  - $BackgroundTaskName (AtStartup / background_service, RestartCount=5, IgnoreNew)"
    Write-Host "  - $InteractiveTaskName (AtLogOn / interactive_agent, standard user, IgnoreNew)"
    Write-Host "[JARVIS] Reminder: Do NOT enable Windows AutoAdminLogon unless explicitly approved by the owner."
} finally {
    Pop-Location
}
