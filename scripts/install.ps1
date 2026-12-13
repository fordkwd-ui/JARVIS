<#
.SYNOPSIS
    Installs and prepares JARVIS for continuous 24/7 production operation on Windows.
.DESCRIPTION
    - Verifies Python 3.12+ and creates/reuses the project-local .venv
    - Installs Python dependencies explicitly with .\.venv\Scripts\python.exe
    - Builds compiled React frontend into frontend/dist if frontend/package.json exists
    - Creates data/, data/backups/, and logs/ directories
    - Copies .env.example to .env when missing and verifies Settings import
#>
[CmdletBinding()]
param(
    [string]$PythonExecutable = "python",
    [switch]$UpgradePip,
    [switch]$SkipFrontendBuild
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $ProjectRoot

try {
    $VenvDir = Join-Path $ProjectRoot ".venv"
    $VenvPython = Join-Path $VenvDir "Scripts\python.exe"

    if (-not (Test-Path $VenvPython)) {
        Write-Host "[JARVIS] Creating Python virtual environment in .venv..."
        & $PythonExecutable -m venv $VenvDir
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPython)) {
            throw "Failed to create virtual environment at $VenvDir using '$PythonExecutable'."
        }
    } else {
        Write-Host "[JARVIS] Using existing virtual environment: $VenvPython"
    }

    $VersionCheck = & $VenvPython -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}'); sys.exit(0 if sys.version_info[:2] == (3, 12) else 1)"
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "[JARVIS] Recommended Python version is 3.12 (found $VersionCheck)."
    } else {
        Write-Host "[JARVIS] Verified Python $VersionCheck inside .venv."
    }

    if ($UpgradePip) {
        Write-Host "[JARVIS] Upgrading pip tooling in .venv..."
        & $VenvPython -m pip install --upgrade pip setuptools wheel
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to upgrade pip inside .venv."
        }
    }

    Write-Host "[JARVIS] Installing JARVIS package and dependencies into .venv..."
    & $VenvPython -m pip install -e .
    if ($LASTEXITCODE -ne 0) {
        throw "pip install -e . failed."
    }

    if (-not $SkipFrontendBuild) {
        $FrontendPkg = Join-Path $ProjectRoot "frontend\package.json"
        if (Test-Path $FrontendPkg) {
            if (Get-Command npm -ErrorAction SilentlyContinue) {
                Write-Host "[JARVIS] Building compiled React frontend (frontend/dist)..."
                Push-Location (Join-Path $ProjectRoot "frontend")
                try {
                    npm ci
                    if ($LASTEXITCODE -ne 0) {
                        npm install
                    }
                    npm run build
                    if ($LASTEXITCODE -ne 0) {
                        throw "Frontend build failed."
                    }
                } finally {
                    Pop-Location
                }
            } else {
                Write-Warning "[JARVIS] frontend/package.json found but 'npm' is unavailable. FastAPI will serve frontend/dashboard.html until frontend/dist is built."
            }
        } else {
            Write-Host "[JARVIS] No frontend/package.json detected; FastAPI will serve frontend/dist (when present) or frontend/dashboard.html."
        }
    }

    foreach ($Dir in @("data", "data\backups", "logs")) {
        $FullPath = Join-Path $ProjectRoot $Dir
        if (-not (Test-Path $FullPath)) {
            New-Item -ItemType Directory -Path $FullPath -Force | Out-Null
            Write-Host "[JARVIS] Created directory: $FullPath"
        }
    }

    $EnvPath = Join-Path $ProjectRoot ".env"
    $EnvExamplePath = Join-Path $ProjectRoot ".env.example"
    if (-not (Test-Path $EnvPath) -and (Test-Path $EnvExamplePath)) {
        Copy-Item -Path $EnvExamplePath -Destination $EnvPath
        Write-Host "[JARVIS] Created .env from .env.example. Populate API keys and Telegram/Tailscale tokens via Windows Credential Manager or .env."
    }

    Write-Host "[JARVIS] Validating JARVIS production configuration via .\.venv\Scripts\python.exe..."
    & $VenvPython -c "from backend.app.config import get_settings; s = get_settings(); s.ensure_directories(); print(f'Config OK: host={s.jarvis_host}:{s.jarvis_port}, db={s.jarvis_db_path}, logs={s.jarvis_log_dir}')"
    if ($LASTEXITCODE -ne 0) {
        throw "JARVIS configuration validation failed."
    }

    Write-Host "[JARVIS] Installation complete."
} finally {
    Pop-Location
}
