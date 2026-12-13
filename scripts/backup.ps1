#Requires -Version 5.1
<#
.SYNOPSIS
    Creates a hot, integrity-verified JARVIS backup including database and .env configuration.
.DESCRIPTION
    Uses SQLite online backup API via backend.storage.database.DatabaseManager so backups
    are consistent even while JARVIS is serving 24/7 traffic, then prunes old backups
    according to JARVIS_BACKUP_RETAIN_COUNT. Also backs up the .env configuration file
    and applies owner-only Windows ACL protection.
#>
[CmdletBinding()]
param(
    [string]$Label = "manual"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPython)) { throw "Virtual environment not found. Run .\scripts\install.ps1 first." }

$SafeLabel = ($Label -replace '[^A-Za-z0-9_-]', '_')
$PyCode = @"
import asyncio, json
from backend.app.config import get_settings
from backend.storage.database import DatabaseManager
async def run():
    s=get_settings(); s.ensure_directories()
    db=DatabaseManager(s.jarvis_db_path, backup_dir=s.jarvis_backup_dir, backup_retain_count=s.jarvis_backup_retain_count)
    await db.initialize()
    try:
        info=await db.create_backup(label="$SafeLabel")
        print(json.dumps(info))
    finally:
        await db.close()
asyncio.run(run())
"@

Push-Location $ProjectRoot
try {
    $Output = & $VenvPython -c $PyCode
    if ($LASTEXITCODE -ne 0) { throw "Database backup failed." }
    $Info = $Output | ConvertFrom-Json

    $EnvPath = Join-Path $ProjectRoot ".env"
    if (Test-Path $EnvPath) {
        $BackupDir = [System.IO.Path]::GetDirectoryName([string]$Info.path)
        $Stamp = [System.IO.Path]::GetFileNameWithoutExtension([string]$Info.filename)
        $ConfigBackup = Join-Path $BackupDir ("$Stamp.configuration.env")
        Copy-Item -LiteralPath $EnvPath -Destination $ConfigBackup -Force

        if (Get-Command icacls -ErrorAction SilentlyContinue) {
            & icacls $ConfigBackup /inheritance:r /grant:r ("$env:USERDOMAIN\$env:USERNAME:(R,W)") /c | Out-Null
        }
        Write-Host "[JARVIS] Protected configuration backup: $ConfigBackup"
    }

    if ($Info.verified) {
        Write-Host "[JARVIS] Backup complete and verified: $($Info.path)"
    } else {
        throw "Database backup failed integrity verification."
    }
} finally {
    Pop-Location
}
