#Requires -Version 5.1
<#
.SYNOPSIS
Updates JARVIS while preserving data, .env, credentials and browser profiles.
#>
[CmdletBinding()]
param(
    [string]$SourceZip = "",
    [switch]$SkipBackup,
    [switch]$SkipFrontendBuild
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Preserved = @(".env", "data", "logs")

if (-not $SkipBackup) {
    Write-Host "[JARVIS] Creating pre-update backup..."
    & (Join-Path $PSScriptRoot "backup.ps1") -Label pre_update
}

if ($SourceZip) {
    if (-not (Test-Path $SourceZip)) { throw "Source ZIP not found: $SourceZip" }
    $Staging = Join-Path ([System.IO.Path]::GetTempPath()) ("JARVIS-update-" + [guid]::NewGuid().ToString("N"))
    $StateBackup = Join-Path ([System.IO.Path]::GetTempPath()) ("JARVIS-state-" + [guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Path $Staging, $StateBackup -Force | Out-Null
    try {
        Write-Host "[JARVIS] Extracting verified update package..."
        Expand-Archive -LiteralPath $SourceZip -DestinationPath $Staging -Force
        $SourceRoot = $Staging
        $Nested = Get-ChildItem -Path $Staging -Directory | Where-Object { Test-Path (Join-Path $_.FullName "pyproject.toml") } | Select-Object -First 1
        if ($Nested) { $SourceRoot = $Nested.FullName }

        foreach ($Name in $Preserved) {
            $Source = Join-Path $ProjectRoot $Name
            if (Test-Path $Source) { Copy-Item -LiteralPath $Source -Destination (Join-Path $StateBackup $Name) -Recurse -Force }
        }

        Write-Host "[JARVIS] Applying source update..."
        Get-ChildItem -LiteralPath $SourceRoot -Force | Where-Object { $_.Name -notin @(".env","data","logs",".venv","node_modules","frontend\node_modules") } |
            ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination $ProjectRoot -Recurse -Force }

        foreach ($Name in $Preserved) {
            $StateSource = Join-Path $StateBackup $Name
            if (Test-Path $StateSource) { Copy-Item -LiteralPath $StateSource -Destination (Join-Path $ProjectRoot $Name) -Recurse -Force }
        }
    } finally {
        Remove-Item -LiteralPath $Staging, $StateBackup -Recurse -Force -ErrorAction SilentlyContinue
    }
} elseif (Test-Path (Join-Path $ProjectRoot ".git")) {
    Write-Host "[JARVIS] Updating repository with git pull --ff-only..."
    Push-Location $ProjectRoot
    try { & git pull --ff-only } finally { Pop-Location }
} else {
    throw "No update source specified. Pass -SourceZip C:\path\to\JARVIS-update.zip or use a Git checkout."
}

$InstallParams = @{}
if ($SkipFrontendBuild) { $InstallParams["SkipFrontendBuild"] = $true }
& (Join-Path $PSScriptRoot "install.ps1") @InstallParams
Write-Host "[JARVIS] Update complete. Restart JARVIS with .\scripts\restart.ps1 -Mode all -Detach"
