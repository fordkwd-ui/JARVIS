param(
    [string]$TaskName = "JARVIS_Backend"
)

$ErrorActionPreference = "Stop"

$Root = Split-Path -Parent $PSScriptRoot
$TemplatePath = Join-Path $PSScriptRoot "jarvis_startup_task.xml.template"
$StartScript = Join-Path $PSScriptRoot "start_backend.ps1"

if (-not (Test-Path $TemplatePath)) {
    throw "Template not found: $TemplatePath"
}

$XmlContent = (Get-Content -Raw -Path $TemplatePath) `
    -replace "__START_SCRIPT__", [System.Security.SecurityElement]::Escape($StartScript) `
    -replace "__WORKDIR__", [System.Security.SecurityElement]::Escape($Root)

$TempXml = Join-Path $env:TEMP "$TaskName.xml"
[System.IO.File]::WriteAllText($TempXml, $XmlContent, [System.Text.Encoding]::Unicode)

try {
    schtasks /Create /TN $TaskName /XML $TempXml /F | Out-Null
    Write-Host "Registered Windows Task Scheduler job '$TaskName' -> $StartScript"
} finally {
    Remove-Item -Path $TempXml -ErrorAction SilentlyContinue
}
