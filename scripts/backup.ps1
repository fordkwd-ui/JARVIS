<#
.SYNOPSIS
    Creates a verified hot SQLite backup of JARVIS state using the project's .venv.
.DESCRIPTION
    Uses SQLite online backup API via backend.storage.database.DatabaseManager so backups
    are consistent even while JARVIS is serving 24/7 traffic, then prunes old backups
    according to JARVIS_BACKUP_RETAIN_COUNT.
#>
[CmdletBinding()]
param(
    [string]$Label = "manual"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
Push-Location $ProjectRoot

try {
    $VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $VenvPython)) {
        throw "Virtual environment Python not found at $VenvPython. Run .\scripts\install.ps1 first."
    }

    $SafeLabel = ($Label -replace '[^A-Za-z0-9_-]', '_')
    $PyCode = @"
import asyncio
import json
from backend.app.config import get_settings
from backend.storage.database import DatabaseManager

async def run() -> None:
    settings = get_settings()
    settings.ensure_directories()
    db = DatabaseManager(
        settings.jarvis_db_path,
        backup_dir=settings.jarvis_backup_dir,
        backup_retain_count=settings.jarvis_backup_retain_count,
    )
    await db.initialize()
    try:
        backup_info = await db.create_backup(label="$SafeLabel")
        backups = await db.list_backups()
        print(json.dumps({
            "backup_path": backup_info["path"],
            "filename": backup_info["filename"],
            "size_bytes": backup_info["size_bytes"],
            "verified": backup_info["verified"],
            "pruned_count": backup_info["pruned_count"],
            "retained_backups": len(backups),
        }))
    finally:
        await db.close()

asyncio.run(run())
"@

    $Output = & $VenvPython -c $PyCode
    if ($LASTEXITCODE -ne 0) {
        throw "Database backup command failed."
    }
    Write-Host "[JARVIS] Backup complete: $Output"
} finally {
    Pop-Location
}
