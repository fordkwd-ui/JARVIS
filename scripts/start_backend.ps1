$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

$PythonExe = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $PythonExe)) {
    throw "Virtual environment python not found at $PythonExe"
}

$BindHost = if ($env:JARVIS_HOST) { $env:JARVIS_HOST } else { "127.0.0.1" }
$Port = if ($env:JARVIS_PORT) { $env:JARVIS_PORT } else { "8000" }

& $PythonExe -m uvicorn backend.app.main:app --host $BindHost --port $Port
