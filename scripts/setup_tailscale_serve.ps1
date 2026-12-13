param(
    [int]$JarvisPort = 8000,
    [int]$HttpsPort = 443
)

$ErrorActionPreference = "Stop"

if (-not (Get-Command tailscale -ErrorAction SilentlyContinue)) {
    throw "Tailscale CLI not found. Install Tailscale for Windows from https://tailscale.com/download/windows first."
}

# Verify Tailscale is connected
$StatusJson = tailscale status --json | ConvertFrom-Json
if ($StatusJson.BackendState -ne "Running") {
    throw "Tailscale is not running (state=$($StatusJson.BackendState)). Run 'tailscale up' first."
}

# Explicitly prohibit Tailscale Funnel (public exposure is forbidden)
try {
    tailscale funnel --https=$HttpsPort off 2>$null | Out-Null
} catch {
    # Ignore if Funnel was never enabled
}

# Configure private tailnet-only HTTPS reverse proxy to localhost JARVIS
tailscale serve --bg --https=$HttpsPort "http://127.0.0.1:$JarvisPort"

Write-Host ""
Write-Host "Tailscale Serve status (private tailnet only):" -ForegroundColor Cyan
tailscale serve status

$DnsName = ($StatusJson.Self.DNSName).TrimEnd('.')
if ($DnsName) {
    $PortSuffix = if ($HttpsPort -eq 443) { "" } else { ":$HttpsPort" }
    Write-Host ""
    Write-Host "Private JARVIS Dashboard URL: https://$DnsName$PortSuffix/dashboard" -ForegroundColor Green
    Write-Host "Reminder: Ensure JARVIS_API_TOKEN is set and TAILSCALE_ENABLED=true in .env or Windows Credential Manager." -ForegroundColor Yellow
}
