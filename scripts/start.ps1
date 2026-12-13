<#
.SYNOPSIS
    Starts JARVIS in production mode using the project's virtual environment.
.DESCRIPTION
    Supports starting the supervised loopback backend service, the interactive
    user-logon voice/GUI agent, or the unified local runtime while preventing
    duplicate application instances and avoiding unnecessary dev servers.
#>
[CmdletBinding()]
param(
    [ValidateSet("service", "interactive", "all")]
    [string]$Mode = "service",
    [string]$HostAddress = "127.0.0.1",
    [int]$Port = 8000,
    [switch]$Unsupervised,
    [switch]$Detach
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $ProjectRoot

function Test-PidRunning {
    param([string]$PidFilePath)
    if (-not (Test-Path $PidFilePath)) {
        return $false
    }
    $RawPid = (Get-Content -Path $PidFilePath -ErrorAction SilentlyContinue | Select-Object -First 1).Trim()
    if (-not ($RawPid -match '^\d+$')) {
        return $false
    }
    $Existing = Get-Process -Id ([int]$RawPid) -ErrorAction SilentlyContinue
    return $null -ne $Existing
}

try {
    $VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $VenvPython)) {
        throw "Virtual environment Python not found at $VenvPython. Run .\scripts\install.ps1 first."
    }

    if ($HostAddress -ne "127.0.0.1" -and $HostAddress -ne "localhost" -and $HostAddress -ne "::1") {
        throw "Refusing to bind JARVIS directly to '$HostAddress'. Use loopback 127.0.0.1 with Tailscale Serve for remote dashboard access."
    }

    $env:JARVIS_ENVIRONMENT = "production"
    $env:JARVIS_HOST = $HostAddress
    $env:JARVIS_PORT = "$Port"
    $env:JARVIS_ENFORCE_SINGLE_INSTANCE = "true"
    $env:JARVIS_MAX_CONCURRENT_TASKS = if ($env:JARVIS_MAX_CONCURRENT_TASKS) { $env:JARVIS_MAX_CONCURRENT_TASKS } else { "1" }

    $DataDir = Join-Path $ProjectRoot "data"
    $LogDir = Join-Path $ProjectRoot "logs"
    New-Item -ItemType Directory -Path $DataDir, $LogDir -Force | Out-Null

    if ($Mode -eq "service" -or $Mode -eq "all") {
        $ServiceLockName = if ($Mode -eq "service") { "jarvis_background_service" } else { "jarvis_unified" }
        $ServicePidFiles = @(
            (Join-Path $DataDir "jarvis_supervisor.pid"),
            (Join-Path $DataDir "$ServiceLockName.pid")
        )
        foreach ($Pf in $ServicePidFiles) {
            if (Test-PidRunning -PidFilePath $Pf) {
                throw "JARVIS backend instance appears to already be running (PID file: $Pf). Stop it before starting a duplicate instance."
            }
        }

        $env:JARVIS_RUNTIME_ROLE = if ($Mode -eq "service") { "background_service" } else { "unified" }
        $BackendArgs = if ($Unsupervised) {
            @("-m", "uvicorn", "backend.app.main:app", "--host", $HostAddress, "--port", "$Port", "--workers", "1", "--log-level", "info")
        } else {
            @("-m", "backend.app.supervisor")
        }

        if ($Detach -or $Mode -eq "all") {
            $StdoutLog = Join-Path $LogDir "service_stdout.log"
            $StderrLog = Join-Path $LogDir "service_stderr.log"
            $Proc = Start-Process -FilePath $VenvPython `
                -ArgumentList $BackendArgs `
                -WorkingDirectory $ProjectRoot `
                -RedirectStandardOutput $StdoutLog `
                -RedirectStandardError $StderrLog `
                -WindowStyle Hidden `
                -PassThru
            Write-Host "[JARVIS] Started backend ($($env:JARVIS_RUNTIME_ROLE)) PID=$($Proc.Id) bound to http://${HostAddress}:${Port}"
        } else {
            Write-Host "[JARVIS] Running backend ($($env:JARVIS_RUNTIME_ROLE)) in foreground on http://${HostAddress}:${Port}..."
            & $VenvPython @BackendArgs
            exit $LASTEXITCODE
        }
    }

    if ($Mode -eq "interactive" -or $Mode -eq "all") {
        $InteractivePidFile = Join-Path $DataDir "jarvis_interactive.pid"
        if (Test-PidRunning -PidFilePath $InteractivePidFile) {
            throw "JARVIS interactive agent is already running (PID file: $InteractivePidFile)."
        }

        $env:JARVIS_RUNTIME_ROLE = "interactive_agent"
        $InteractiveArgs = @("-m", "backend.app.interactive")

        if ($Detach) {
            $StdoutLog = Join-Path $LogDir "interactive_stdout.log"
            $StderrLog = Join-Path $LogDir "interactive_stderr.log"
            $Proc = Start-Process -FilePath $VenvPython `
                -ArgumentList $InteractiveArgs `
                -WorkingDirectory $ProjectRoot `
                -RedirectStandardOutput $StdoutLog `
                -RedirectStandardError $StderrLog `
                -WindowStyle Hidden `
                -PassThru
            Write-Host "[JARVIS] Started interactive user-session agent PID=$($Proc.Id)."
        } else {
            Write-Host "[JARVIS] Running interactive user-session agent in foreground..."
            & $VenvPython @InteractiveArgs
            exit $LASTEXITCODE
        }
    }
} finally {
    Pop-Location
}
