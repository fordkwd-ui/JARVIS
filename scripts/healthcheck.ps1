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
        Write-Host "[JARVIS] READY: $($Response | ConvertTo-Json -Compress)"

        if ($ApiToken) {
            $Headers = @{ Authorization = "Bearer $ApiToken" }
            $Detailed = Invoke-RestMethod -Method Get -Uri "http://${HostAddress}:${Port}/health/detailed" -Headers $Headers -TimeoutSec $TimeoutSeconds
            Write-Host "[JARVIS] DETAILED: providers=$($Detailed.providers.Count) interrupted_tasks=$($Detailed.interrupted_tasks)"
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
