#Requires -Version 5.1
<#
.SYNOPSIS
Interactively configures JARVIS credentials and runtime settings.
#>
[CmdletBinding()]
param(
    [switch]$NonInteractive,
    [switch]$SkipNetBird
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$VenvPython = Join-Path $ProjectRoot ".venv\Scripts\python.exe"
$EnvPath = Join-Path $ProjectRoot ".env"
$EnvExample = Join-Path $ProjectRoot ".env.example"

function Read-SecurePlainText([string]$Prompt) {
    $Secure = Read-Host -Prompt $Prompt -AsSecureString
    $Bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($Secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($Bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($Bstr) }
}

function Set-EnvValue([string]$Path, [string]$Name, [string]$Value) {
    $Lines = if (Test-Path $Path) { [System.Collections.Generic.List[string]]@(Get-Content -Path $Path) } else { [System.Collections.Generic.List[string]]@() }
    $Found = $false
    for ($i = 0; $i -lt $Lines.Count; $i++) {
        if ($Lines[$i] -match "^\s*$([regex]::Escape($Name))\s*=") {
            $Lines[$i] = "$Name=$Value"
            $Found = $true
            break
        }
    }
    if (-not $Found) { $Lines.Add("$Name=$Value") }
    [System.IO.File]::WriteAllLines($Path, $Lines, [System.Text.UTF8Encoding]::new($false))
}

if (-not (Test-Path $VenvPython)) { throw "JARVIS is not installed. Run .\scripts\install.ps1 first." }
if (-not (Test-Path $EnvPath)) {
    if (-not (Test-Path $EnvExample)) { throw "Missing .env.example at $EnvExample" }
    Copy-Item $EnvExample $EnvPath
}
Set-EnvValue $EnvPath "JARVIS_ENVIRONMENT" "production"
Set-EnvValue $EnvPath "JARVIS_HOST" "127.0.0.1"
Set-EnvValue $EnvPath "JARVIS_ALLOW_PAID_MODELS" "false"
Set-EnvValue $EnvPath "JARVIS_USE_WINDOWS_CREDENTIAL_MANAGER" "true"
Set-EnvValue $EnvPath "JARVIS_BLOCK_SENSITIVE_CLOUD_EGRESS" "true"

if ($NonInteractive) {
    Write-Host "[JARVIS] Non-interactive mode: existing configuration and credential entries are unchanged."
    exit 0
}

Write-Host "=== JARVIS Interactive Configuration ===" -ForegroundColor Cyan
$CredentialStoreCode = @"
import json, sys
from backend.security.credentials import WindowsCredentialStore
store = WindowsCredentialStore()
if not store.available:
    raise SystemExit("Windows Credential Manager is unavailable")
payload = json.loads(sys.stdin.read())
for name, secret in payload.items():
    if secret:
        store.set_secret(name, secret)
print(json.dumps({"stored": sorted(payload.keys())}))
"@

$Secrets = @{}
foreach ($Provider in @(
    @{Name="gemini"; Key="gemini_api_key"; Prompt="Gemini API key (Enter to keep unchanged)"},
    @{Name="groq"; Key="groq_api_key"; Prompt="Groq API key (Enter to keep unchanged)"},
    @{Name="openrouter"; Key="openrouter_api_key"; Prompt="OpenRouter API key (Enter to keep unchanged)"},
    @{Name="mistral"; Key="mistral_api_key"; Prompt="Mistral API key (Enter to keep unchanged)"},
    @{Name="custom"; Key="custom_ai_api_key"; Prompt="Optional custom HTTPS cloud API key (Enter to skip)"},
    @{Name="telegram"; Key="telegram_bot_token"; Prompt="Telegram bot token (Enter to keep disabled)"},
    @{Name="api_token"; Key="jarvis_api_token"; Prompt="Optional JARVIS API bearer token (Enter to keep empty)"}
)) {
    $Answer = Read-SecurePlainText $Provider.Prompt
    if ($Answer) { $Secrets[$Provider.Key] = $Answer }
}

if ($Secrets.Count -gt 0) {
    $Json = $Secrets | ConvertTo-Json -Compress
    $Json | & $VenvPython -c $CredentialStoreCode
    if ($LASTEXITCODE -ne 0) { throw "Failed to store credentials in Windows Credential Manager." }
}

$TelegramEnabled = Read-Host "Enable Telegram? (y/N)"
if ($TelegramEnabled -match "^[yY]") {
    $TelegramUser = Read-Host "Authorised Telegram numeric user ID (required)"
    if (-not ($TelegramUser -match '^\d+$')) { throw "Telegram user ID must contain digits only." }
    Set-EnvValue $EnvPath "TELEGRAM_ENABLED" "true"
    Set-EnvValue $EnvPath "TELEGRAM_ALLOWED_USER_IDS" $TelegramUser
    Set-EnvValue $EnvPath "TELEGRAM_OWNER_CHAT_ID" $TelegramUser
} else {
    Set-EnvValue $EnvPath "TELEGRAM_ENABLED" "false"
}

Write-Host "[JARVIS] Available audio devices:" -ForegroundColor Cyan
& $VenvPython -c "import sounddevice as sd; print(sd.query_devices())"
$Mic = Read-Host "Microphone device name or index (Enter for default)"
$Speaker = Read-Host "Speaker/output device name or index (Enter for default)"
if ($Mic) { Set-EnvValue $EnvPath "JARVIS_VOICE_INPUT_DEVICE" $Mic }
if ($Speaker) { Set-EnvValue $EnvPath "JARVIS_VOICE_OUTPUT_DEVICE" $Speaker }

if (-not $SkipNetBird) {
    $EnableNetBird = Read-Host "Enable NetBird private remote access? (y/N)"
    if ($EnableNetBird -match "^[yY]") {
        Set-EnvValue $EnvPath "NETBIRD_ENABLED" "true"
        $NetBirdKey = Read-SecurePlainText "NetBird setup key (Enter to configure interactively later)"
        if ($NetBirdKey) {
            $NbJson = @{ netbird_setup_key = $NetBirdKey } | ConvertTo-Json -Compress
            $NbJson | & $VenvPython -c $CredentialStoreCode
        }
        $Hostname = Read-Host "Optional NetBird hostname (Enter to use account/default)"
        if ($Hostname) { Set-EnvValue $EnvPath "NETBIRD_HOSTNAME" $Hostname }
    } else {
        Set-EnvValue $EnvPath "NETBIRD_ENABLED" "false"
    }
}

Write-Host "[JARVIS] Configuration complete. Secrets are stored in Windows Credential Manager."
Write-Host "Review .env for non-secret settings, then run: .\scripts\start.ps1 -Mode all -Detach"
