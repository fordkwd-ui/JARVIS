#Requires -Version 5.1
<#
.SYNOPSIS
Installs JARVIS on Windows 10/11 for independent production operation.
#>
[CmdletBinding()]
param(
    [string]$PythonExecutable = "",
    [switch]$UpgradePip,
    [switch]$SkipFrontendBuild,
    [switch]$CreateDesktopShortcut
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Push-Location $ProjectRoot

try {
    if (-not ([Environment]::Is64BitOperatingSystem)) { throw "JARVIS requires a 64-bit Windows operating system." }
    Write-Host "[JARVIS] Checking Windows deployment prerequisites..." -ForegroundColor Cyan

    $VenvDir = Join-Path $ProjectRoot ".venv"
    $VenvPython = Join-Path $VenvDir "Scripts\python.exe"

    if (-not $PythonExecutable) {
        $PythonExecutable = (Get-Command py -ErrorAction SilentlyContinue | Select-Object -First 1).Source
        if ($PythonExecutable) { $PythonExecutableArgs = @("-3.12") } else {
            $PythonExecutable = (Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1).Source
            $PythonExecutableArgs = @()
        }
    } else {
        $PythonExecutableArgs = @()
    }
    if (-not $PythonExecutable) { throw "Python not found. Install Python 3.12 with: winget install -e --id Python.Python.3.12" }

    if (-not (Test-Path $VenvPython)) {
        Write-Host "[JARVIS] Creating Python 3.12 virtual environment..."
        & $PythonExecutable @($PythonExecutableArgs + @("-m", "venv", $VenvDir))
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $VenvPython)) { throw "Failed to create $VenvDir" }
    }

    $Version = & $VenvPython -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}'); raise SystemExit(0 if sys.version_info[:2] == (3, 12) else 1)"
    if ($LASTEXITCODE -ne 0) { throw "The JARVIS virtual environment must use Python 3.12; found $Version." }
    if (-not ([Environment]::Is64BitProcess)) {
        $Is64 = & $VenvPython -c "import struct; print(struct.calcsize('P') == 8)"
        if ($Is64 -ne "True") { throw "JARVIS requires 64-bit Python 3.12." }
    }

    if ($UpgradePip) {
        & $VenvPython -m pip install --upgrade pip setuptools wheel
        if ($LASTEXITCODE -ne 0) { throw "Failed to upgrade pip tooling." }
    }

    Write-Host "[JARVIS] Installing locked Python dependencies..."
    $LockFile = Join-Path $ProjectRoot "requirements-lock.txt"
    if (-not (Test-Path $LockFile)) { throw "Missing requirements-lock.txt" }
    & $VenvPython -m pip install -r $LockFile
    if ($LASTEXITCODE -ne 0) { throw "Locked dependency installation failed." }
    & $VenvPython -m pip install --editable .
    if ($LASTEXITCODE -ne 0) { throw "JARVIS package installation failed." }

    Write-Host "[JARVIS] Installing Playwright Chromium (headless browser automation)..."
    & $VenvPython -m playwright install chromium
    if ($LASTEXITCODE -ne 0) { throw "Playwright Chromium installation failed." }

    Write-Host "[JARVIS] Preparing Faster-Whisper speech model cache..."
    & $VenvPython -c "from faster_whisper import WhisperModel; WhisperModel('base', device='cpu', compute_type='int8')"
    if ($LASTEXITCODE -ne 0) { throw "Faster-Whisper model preparation failed." }

    foreach ($Dir in @("data", "data\backups", "logs", "data\browser_profile", "data\browser_downloads", "data\telegram_uploads")) {
        New-Item -ItemType Directory -Path (Join-Path $ProjectRoot $Dir) -Force | Out-Null
    }

    $EnvPath = Join-Path $ProjectRoot ".env"
    $EnvExample = Join-Path $ProjectRoot ".env.example"
    if (-not (Test-Path $EnvPath)) {
        if (-not (Test-Path $EnvExample)) { throw "Missing .env.example" }
        Copy-Item $EnvExample $EnvPath
        Write-Host "[JARVIS] Created .env from .env.example."
    }

    if (-not $SkipFrontendBuild) {
        $Npm = Get-Command npm -ErrorAction SilentlyContinue
        if (-not $Npm) { throw "npm was not found. Install Node.js LTS, reopen PowerShell, and rerun install.ps1." }
        $Frontend = Join-Path $ProjectRoot "frontend"
        Push-Location $Frontend
        try {
            Write-Host "[JARVIS] Installing frontend dependencies and compiling React dashboard..."
            npm ci
            if ($LASTEXITCODE -ne 0) { throw "npm ci failed; delete frontend\node_modules and rerun if necessary." }
            npm run build
            if ($LASTEXITCODE -ne 0) { throw "React dashboard build failed." }
        } finally { Pop-Location }
    }

    & $VenvPython -c "from backend.app.config import get_settings; s=get_settings(); s.ensure_directories(); print(f'CONFIG_OK host={s.jarvis_host}:{s.jarvis_port} db={s.jarvis_db_path}')"
    if ($LASTEXITCODE -ne 0) { throw "JARVIS configuration validation failed." }

    if ($CreateDesktopShortcut) {
        $Desktop = [Environment]::GetFolderPath("Desktop")
        $ShortcutPath = Join-Path $Desktop "JARVIS Control Centre.lnk"
        $Wsh = New-Object -ComObject WScript.Shell
        $Shortcut = $Wsh.CreateShortcut($ShortcutPath)
        $Shortcut.TargetPath = "powershell.exe"
        $Shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$ProjectRoot\scripts\start.ps1`" -Mode all -Detach"
        $Shortcut.WorkingDirectory = $ProjectRoot
        $Shortcut.WindowStyle = 1
        $Shortcut.Description = "Start JARVIS Control Centre"
        $Shortcut.Save()
        Write-Host "[JARVIS] Desktop shortcut created: $ShortcutPath"
    }

    Write-Host "[JARVIS] Installation complete." -ForegroundColor Green
    Write-Host "Next: .\scripts\configure.ps1"
    Write-Host "Start: .\scripts\start.ps1 -Mode all -Detach"
} finally {
    Pop-Location
}
