<#
.SYNOPSIS
    Runs a production health check against the local JARVIS instance and .venv environment.
.DESCRIPTION
    Probes http://127.0.0.1:<Port>/health/ready, optionally fetches /health/detailed
    when JARVIS_API_TOKEN or -ApiToken is supplied, and verifies virtual environment presence.
    Exits 0 when healthy and non-zero otherwise.
#>
[CmdletBinding()]
param(
    [string]$HostAddress = "127.0.0.1",
    [int]$Port = 8000,
    [int]$TimeoutSeconds = 5,
    [string]$ApiToken = $env:JARVIS_API_TOKEN,
    [switch]$Detailed,
    [switch]$RestartIfUnhealthy
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $ProjectRoot

try {
    $VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $VenvPython)) {
        Write-Error "[JARVIS] Health check failed: missing $VenvPython."
        exit 2
    }

    $ReadyUri = "http://${HostAddress}:${Port}/health/ready"
    try {
        $Response = Invoke-RestMethod -Method Get -Uri $ReadyUri -TimeoutSec $TimeoutSeconds
        if ($Response.status -ne "ready" -or -not $Response.database.healthy) {
            throw "Unexpected health payload: $($Response | ConvertTo-Json -Compress)"
        }
        Write-Host "[JARVIS] READY: $($Response | ConvertTo-Json -Compress)" -ForegroundColor Green

        if ($ApiToken) {
            $Headers = @{ Authorization = "Bearer $ApiToken" }
        } else {
            $Headers = @{}
        }

        if ($Detailed) {
            $DetailedStatus = Invoke-RestMethod -Method Get -Uri "http://${HostAddress}:${Port}/health/detailed" -Headers $Headers -TimeoutSec $TimeoutSeconds
            $Checks = $DetailedStatus.checks
            Write-Host "[JARVIS] Database: $($Checks.database.healthy)"
            Write-Host "[JARVIS] Cloud providers:" 
            foreach ($Provider in $Checks.cloud_ai_providers) {
                Write-Host "  - $($Provider.name): configured=$($Provider.configured) status=$($Provider.status)"
            }
            Write-Host "[JARVIS] Hermes: available=$($Checks.hermes.available) mode=$($Checks.hermes.mode)"
            Write-Host "[JARVIS] Voice: enabled=$($Checks.voice.enabled) listening=$($Checks.voice.listening)"
            Write-Host "[JARVIS] Telegram: enabled=$($Checks.telegram.enabled) running=$($Checks.telegram.running)"
            Write-Host "[JARVIS] NetBird: enabled=$($Checks.netbird.enabled) connected=$($Checks.netbird.connected)"
            Write-Host "[JARVIS] Scheduler: $($Checks.scheduler.running)"
            Write-Host "[JARVIS] Tools registered: $($Checks.tools_registered)"
        }
        exit 0
    } catch {
        Write-Warning "[JARVIS] UNHEALTHY at ${ReadyUri}: $($_.Exception.Message)"
        if ($RestartIfUnhealthy) {
            Write-Host "[JARVIS] Attempting automatic service recovery via .\scripts\restart.ps1..."
            & (Join-Path $PSScriptRoot "restart.ps1") -Mode service -HostAddress $HostAddress -Port $Port -Detach
        }
        exit 1
    }
} finally {
    Pop-Location
}
