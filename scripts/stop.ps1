<#
.SYNOPSIS
    Gracefully stops running JARVIS production processes on Windows.
.DESCRIPTION
    Triggers emergency-stop over loopback HTTP if a bearer token is supplied or present
    in JARVIS_API_TOKEN / .env, then terminates tracked JARVIS PIDs gracefully and waits
    for clean exit before forcing termination.
#>
[CmdletBinding()]
param(
    [ValidateSet("all", "service", "interactive")]
    [string]$Mode = "all",
    [string]$HostAddress = "127.0.0.1",
    [int]$Port = 8000,
    [int]$GraceSeconds = 15,
    [string]$ApiToken = $env:JARVIS_API_TOKEN
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $ProjectRoot

try {
    $VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    $DataDir = Join-Path $ProjectRoot "data"

    if ($Mode -ne "interactive" -and (Test-Path $VenvPython)) {
        Write-Host "[JARVIS] Requesting graceful shutdown / task cancellation check on http://${HostAddress}:${Port}..."
        try {
            $Headers = @{}
            if ($ApiToken) {
                $Headers["Authorization"] = "Bearer $ApiToken"
                Invoke-RestMethod -Method Post -Uri "http://${HostAddress}:${Port}/api/v1/system/emergency-stop" -Headers $Headers -TimeoutSec 5 | Out-Null
                Write-Host "[JARVIS] Emergency-stop / safe task cancellation acknowledged by API."
            }
        } catch {
            Write-Host "[JARVIS] API stop hook skipped or unreachable ($($_.Exception.Message)); proceeding with process termination."
        }
    }

    $PidTargets = @()
    if ($Mode -eq "all" -or $Mode -eq "service") {
        $PidTargets += @(
            (Join-Path $DataDir "jarvis_supervisor.pid"),
            (Join-Path $DataDir "jarvis_background_service.pid"),
            (Join-Path $DataDir "jarvis_unified.pid")
        )
    }
    if ($Mode -eq "all" -or $Mode -eq "interactive") {
        $PidTargets += @((Join-Path $DataDir "jarvis_interactive.pid"))
    }

    $StoppedAny = $false
    foreach ($PidFile in $PidTargets) {
        if (-not (Test-Path $PidFile)) {
            continue
        }
        $RawPid = (Get-Content -Path $PidFile -ErrorAction SilentlyContinue | Select-Object -First 1).Trim()
        if ($RawPid -match '^\d+$') {
            $TargetPid = [int]$RawPid
            $Proc = Get-Process -Id $TargetPid -ErrorAction SilentlyContinue
            if ($null -ne $Proc) {
                Write-Host "[JARVIS] Stopping PID=$TargetPid ($PidFile)..."
                $StoppedAny = $true
                try {
                    Stop-Process -Id $TargetPid -ErrorAction SilentlyContinue
                    $Deadline = (Get-Date).AddSeconds($GraceSeconds)
                    while ((Get-Date) -lt $Deadline) {
                        if (-not (Get-Process -Id $TargetPid -ErrorAction SilentlyContinue)) {
                            break
                        }
                        Start-Sleep -Milliseconds 500
                    }
                    if (Get-Process -Id $TargetPid -ErrorAction SilentlyContinue) {
                        Write-Warning "[JARVIS] PID=$TargetPid did not exit within ${GraceSeconds}s; forcing termination."
                        Stop-Process -Id $TargetPid -Force -ErrorAction SilentlyContinue
                    }
                } catch {
                    Write-Warning "[JARVIS] Failed stopping PID=${TargetPid}: $($_.Exception.Message)"
                }
            }
        }
        Remove-Item -Path $PidFile -Force -ErrorAction SilentlyContinue
    }

    if (Test-Path $VenvPython) {
        # Ensure any remaining project-scoped JARVIS python workers are cleaned up if orphaned.
        $Orphans = Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue |
            Where-Object {
                $_.CommandLine -and (
                    $_.CommandLine -match 'backend\.app\.supervisor' -or
                    $_.CommandLine -match 'uvicorn\s+backend\.app\.main:app' -or
                    $_.CommandLine -match 'backend\.app\.interactive'
                )
            }
        foreach ($Orphan in $Orphans) {
            if (($Mode -eq "service" -and $Orphan.CommandLine -match 'backend\.app\.interactive') -or
                ($Mode -eq "interactive" -and $Orphan.CommandLine -notmatch 'backend\.app\.interactive')) {
                continue
            }
            Write-Host "[JARVIS] Stopping matching JARVIS process PID=$($Orphan.ProcessId)..."
            $StoppedAny = $true
            Stop-Process -Id $Orphan.ProcessId -Force -ErrorAction SilentlyContinue
        }
    }

    if (-not $StoppedAny) {
        Write-Host "[JARVIS] No active JARVIS processes were found for mode '$Mode'."
    } else {
        Write-Host "[JARVIS] Stop completed."
    }
} finally {
    Pop-Location
}
