#Requires -Version 5.1
<#
.SYNOPSIS
Configure NetBird private mesh networking, Windows Firewall isolation, and HTTPS/WSS Caddy config for JARVIS.
.DESCRIPTION
1. Checks that NetBird CLI (`netbird`) and the NetBird Windows service are installed.
2. Runs `netbird status --json` (and optional `netbird up` when setup key / parameters are provided).
3. Enforces Windows Defender Firewall isolation:
   - Allows inbound TCP on ProxyPort (default 443) ONLY from NetBird private CGNAT range 100.64.0.0/10.
   - Blocks inbound TCP on AppPort (default 8000) so FastAPI stays strictly loopback-only (127.0.0.1).
4. Generates `scripts\Caddyfile.netbird` from `scripts\Caddyfile.netbird.template`.
#>
[CmdletBinding()]
param(
    [string]$SetupKey = "",
    [string]$ManagementUrl = "",
    [string]$Hostname = "",
    [int]$ProxyPort = 443,
    [int]$AppPort = 8000,
    [switch]$SkipFirewall,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"

Write-Host "=== JARVIS NetBird Remote Setup ===" -ForegroundColor Cyan

$netbirdCmd = Get-Command netbird -ErrorAction SilentlyContinue
if (-not $netbirdCmd) {
    $fallbackExe = "C:\Program Files\NetBird\netbird.exe"
    if (Test-Path $fallbackExe) {
        $netbirdBin = $fallbackExe
    } else {
        throw "NetBird CLI not found. Install NetBird from https://netbird.io/docs/getting-started/installation"
    }
} else {
    $netbirdBin = $netbirdCmd.Source
}
Write-Host "Using NetBird binary: $netbirdBin"

$nbService = Get-Service -Name "Netbird" -ErrorAction SilentlyContinue
if ($nbService) {
    Write-Host "NetBird Windows service status: $($nbService.Status) (StartType: $($nbService.StartType))"
    if ($nbService.Status -ne "Running" -and -not $DryRun) {
        Start-Service -Name "Netbird"
    }
}

if ($SetupKey -or $ManagementUrl -or $Hostname) {
    $upArgs = @("up")
    if ($ManagementUrl) { $upArgs += @("--management-url", $ManagementUrl) }
    if ($SetupKey) { $upArgs += @("--setup-key", $SetupKey) }
    if ($Hostname) { $upArgs += @("--hostname", $Hostname) }
    Write-Host "Running: $netbirdBin up ..."
    if (-not $DryRun) {
        & $netbirdBin @upArgs
    }
}

$rawStatus = & $netbirdBin status --json 2>$null
$nbHost = "127.0.0.1"
$nbIp = ""
$nbFqdn = ""
if ($LASTEXITCODE -eq 0 -and $rawStatus) {
    $statusObj = $rawStatus | ConvertFrom-Json
    $nbIpRaw = [string]$statusObj.netbirdIp
    if ($nbIpRaw) {
        $nbIp = ($nbIpRaw -split "/")[0]
        $nbHost = $nbIp
    }
    if ($statusObj.fqdn) {
        $nbFqdn = ([string]$statusObj.fqdn).TrimEnd(".")
        $nbHost = $nbFqdn
    }
    Write-Host "NetBird IP: $nbIp | FQDN: $nbFqdn | Management connected: $($statusObj.management.connected)" -ForegroundColor Green
} else {
    Write-Warning "NetBird is not currently connected. Run 'netbird up' and re-run setup_netbird.ps1 to stamp the private host."
}

$templatePath = Join-Path $PSScriptRoot "Caddyfile.netbird.template"
$renderedPath = Join-Path $PSScriptRoot "Caddyfile.netbird"
if (Test-Path $templatePath) {
    $content = (Get-Content -Raw -Path $templatePath) `
        -replace "__NETBIRD_HOST__", $nbHost `
        -replace "__PROXY_PORT__", [string]$ProxyPort `
        -replace "__APP_PORT__", [string]$AppPort
    if (-not $DryRun) {
        Set-Content -Path $renderedPath -Value $content -Encoding UTF8
        Write-Host "Wrote NetBird HTTPS proxy config: $renderedPath" -ForegroundColor Green
    } else {
        Write-Host "[DryRun] Would write $renderedPath for host $nbHost`:$ProxyPort -> 127.0.0.1:$AppPort"
    }
}

if (-not $SkipFirewall) {
    $allowRuleName = "JARVIS-NetBird-HTTPS-Inbound"
    $blockRuleName = "JARVIS-Block-Direct-Backend"
    if ($DryRun) {
        Write-Host "[DryRun] Would configure Windows Firewall rules '$allowRuleName' (100.64.0.0/10 -> TCP $ProxyPort) and '$blockRuleName' (Block TCP $AppPort)."
    } else {
        $existingAllow = Get-NetFirewallRule -DisplayName $allowRuleName -ErrorAction SilentlyContinue
        if ($existingAllow) { Remove-NetFirewallRule -DisplayName $allowRuleName }
        New-NetFirewallRule `
            -DisplayName $allowRuleName `
            -Direction Inbound `
            -Action Allow `
            -Protocol TCP `
            -LocalPort $ProxyPort `
            -RemoteAddress "100.64.0.0/10" `
            -Profile Any | Out-Null

        $existingBlock = Get-NetFirewallRule -DisplayName $blockRuleName -ErrorAction SilentlyContinue
        if ($existingBlock) { Remove-NetFirewallRule -DisplayName $blockRuleName }
        New-NetFirewallRule `
            -DisplayName $blockRuleName `
            -Direction Inbound `
            -Action Block `
            -Protocol TCP `
            -LocalPort $AppPort `
            -RemoteAddress Any `
            -Profile Any | Out-Null

        Write-Host "Configured Windows Firewall isolation rules cleanly." -ForegroundColor Green
    }
}

if (Test-Path $VenvPython) {
    Write-Host "Verified project Python venv: $VenvPython"
}

Write-Host ""
Write-Host "Next steps:" -ForegroundColor Cyan
Write-Host "  1. Set NETBIRD_ENABLED=true and JARVIS_HOST=127.0.0.1 in .env"
Write-Host "  2. Install Caddy (`winget install CaddyServer.Caddy`) and run:"
Write-Host "     caddy run --config `"$renderedPath`""
Write-Host "  3. Start JARVIS: .\scripts\start.ps1"
if ($nbFqdn) {
    Write-Host "  4. Open https://$nbFqdn`:$ProxyPort/dashboard on MacBook/iPhone"
} elseif ($nbIp) {
    Write-Host "  4. Open https://$nbIp`:$ProxyPort/dashboard on MacBook/iPhone"
}
