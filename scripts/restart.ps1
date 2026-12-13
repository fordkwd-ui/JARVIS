<#
.SYNOPSIS
    Gracefully stops and restarts JARVIS production processes on Windows.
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

$StopScript = Join-Path $PSScriptRoot "stop.ps1"
$StartScript = Join-Path $PSScriptRoot "start.ps1"

& $StopScript -Mode $Mode -HostAddress $HostAddress -Port $Port
Start-Sleep -Seconds 2

$StartParams = @{
    Mode        = $Mode
    HostAddress = $HostAddress
    Port        = $Port
}
if ($Unsupervised) { $StartParams["Unsupervised"] = $true }
if ($Detach) { $StartParams["Detach"] = $true }

& $StartScript @StartParams
