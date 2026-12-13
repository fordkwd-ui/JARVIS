#Requires -Version 5.1
<#Creates a clean JARVIS Windows deployment ZIP from the source workspace.#>
[CmdletBinding()]
param(
    [string]$OutputZip = "",
    [string]$Version = "1.0.0"
)
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if (-not $OutputZip) { $OutputZip = Join-Path $ProjectRoot "JARVIS-Windows-$Version.zip" }
$OutputZip = [System.IO.Path]::GetFullPath($OutputZip)
$Stage = Join-Path ([System.IO.Path]::GetTempPath()) ("JARVIS-package-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $Stage -Force | Out-Null

$ExcludeDirs = @(".git", ".venv", "node_modules", "__pycache__", "dist", ".pytest_cache", ".ruff_cache", ".mypy_cache", "data", "logs", "backups", "htmlcov", ".idea", ".vscode")
$ExcludeFiles = @(".env", ".env.local", ".env.*.local", "*.db", "*.db-wal", "*.db-shm", "*.log", "*.pid", "*.pyc", "*.zip")

try {
    Write-Host "[JARVIS] Staging clean deployment package..."
    Get-ChildItem -LiteralPath $ProjectRoot -Force | Where-Object {
        $_.Name -notin $ExcludeDirs -and $_.Name -notmatch '^JARVIS-Windows-.*\.zip$'
    } | ForEach-Object {
        if ($_.PSIsContainer) {
            $Destination = Join-Path $Stage $_.Name
            robocopy $_.FullName $Destination /E /XD $ExcludeDirs /XF $ExcludeFiles /NFL /NDL /NJH /NJS /NP | Out-Null
            if ($LASTEXITCODE -gt 7) { throw "Failed to copy $($_.FullName)" }
        } else {
            $Excluded = $false
            foreach ($Pattern in $ExcludeFiles) { if ($_.Name -like $Pattern) { $Excluded = $true } }
            if (-not $Excluded) { Copy-Item -LiteralPath $_.FullName -Destination $Stage -Force }
        }
    }

    if (Test-Path $OutputZip) { Remove-Item -LiteralPath $OutputZip -Force }
    Write-Host "[JARVIS] Creating $OutputZip"
    Compress-Archive -Path (Join-Path $Stage '*') -DestinationPath $OutputZip -CompressionLevel Optimal
    Write-Host "[JARVIS] Deployment package created: $OutputZip"
    Write-Host "[JARVIS] Size: $([math]::Round((Get-Item $OutputZip).Length / 1MB, 2)) MB"
} finally {
    Remove-Item -LiteralPath $Stage -Recurse -Force -ErrorAction SilentlyContinue
}
