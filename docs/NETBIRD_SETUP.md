# NetBird Private Mesh Setup for JARVIS

JARVIS uses **NetBird** as its primary private zero-trust mesh network to connect your Windows server, MacBook, and iPhone without exposing public IP addresses or router port forwarding.

All NetBird CLI behavior in JARVIS is verified against **NetBird `0.85.1`**:
- `netbird status --json` (`-j/--json`, `-d/--detail`, `-t/--table`, `-C/--check`, `-4/--ipv4`)
- `netbird up [--management-url <url>] [--setup-key <key>] [--hostname <name>] [--foreground-mode]`

---

## 1. Architecture & Isolation Rules

1. **Loopback Binding (`127.0.0.1`)**: FastAPI always binds exclusively to loop-local `127.0.0.1:8000` (`JARVIS_HOST=127.0.0.1`).
2. **Private Reverse Proxy (HTTPS + WSS)**: Caddy (see [scripts/Caddyfile.netbird.template](file:///Users/mohitbaghel/Desktop/JARVIS/scripts/Caddyfile.netbird.template)) terminates TLS on port `443` for the NetBird IP/FQDN and proxies HTTP + WebSocket (`/ws/events`, `/ws/voice`, `/api/*`, `/dashboard`) to `127.0.0.1:8000`.
3. **Zero Public Exposure**: No router port forwarding, no public IP listeners, and Tailscale Funnel remains explicitly forbidden (`TAILSCALE_ALLOW_FUNNEL=false`).
4. **Windows Firewall Isolation**: Inbound TCP `443` is restricted strictly to NetBird CGNAT addresses (`100.64.0.0/10`), and direct inbound TCP `8000` is blocked.
5. **Dual Authentication**: Every HTTP and WebSocket request over NetBird still requires application-level authentication (`JARVIS_API_TOKEN` + HMAC `jarvis_session` cookie) and allowed peer identity (`NETBIRD_ALLOWED_PEERS`).

---

## 2. Windows Host Setup (JARVIS Server)

### Step A — Install NetBird & Caddy
Run in elevated PowerShell:
```powershell
winget install NetBird.NetBird
winget install CaddyServer.Caddy
```
Enroll the Windows PC using a reusable or one-time setup key from NetBird Dashboard (or interactively via browser login):
```powershell
netbird up --hostname mohit-win-jarvis
```
Verify status:
```powershell
netbird status --json
```

### Step B — Run JARVIS NetBird & Firewall Script
```powershell
.\scripts\setup_netbird.ps1
```
Optional flags:
- `-SetupKey "<key>"` / `-ManagementUrl "<url>"` / `-Hostname "<name>"` to join during setup
- `-ProxyPort 443` (default) / `-AppPort 8000` (default)
- `-DryRun` to preview Firewall rules and `Caddyfile.netbird` without applying changes

This creates:
- `scripts\Caddyfile.netbird`
- Windows Firewall Allow rule `JARVIS-NetBird-HTTPS-Inbound` (TCP `443`, RemoteAddress `100.64.0.0/10`)
- Windows Firewall Block rule `JARVIS-Block-Direct-Backend` (TCP `8000`, RemoteAddress `Any`)

### Step C — Configure `.env`
```env
JARVIS_HOST=127.0.0.1
JARVIS_PORT=8000
JARVIS_API_TOKEN=<strong-random-64-char-token>

NETBIRD_ENABLED=true
NETBIRD_HTTPS_ENABLED=true
NETBIRD_REVERSE_PROXY_PORT=443
NETBIRD_REQUIRE_APP_AUTH=true
NETBIRD_ALLOW_COMPUTER_CONTROL=true
NETBIRD_ALLOWED_PEERS=mohit-macbook.netbird.cloud,mohit-iphone.netbird.cloud
NETBIRD_AUTO_RECONNECT=true
NETBIRD_RECONNECT_INTERVAL_SECONDS=30
```

### Step D — Start Reverse Proxy & Trusted TLS Certificate
Browsers (Safari/Chrome on MacBook & iPhone) require a **trusted HTTPS certificate** to grant `navigator.mediaDevices.getUserMedia()` for Remote Live Voice:
```powershell
caddy run --config .\scripts\Caddyfile.netbird
```
Option 1 (Recommended — `mkcert`): generate locally trusted certs for `<netbird-fqdn>` and `<netbird-ip>`, install root CA on Windows/MacBook/iPhone, and set `tls path\to\cert.pem path\to\key.pem` in `scripts\Caddyfile.netbird`.
Option 2 (`tls internal`): export Caddy's root certificate (`%AppData%\Caddy\pki\authorities\local\root.crt`) and trust it in macOS Keychain & iPhone **Settings -> General -> About -> Certificate Trust Settings**.

---

## 3. MacBook Client Setup

```bash
brew install netbirdio/tap/netbird
sudo brew services start netbird
netbird up --hostname mohit-macbook
netbird status --json
```
Helper script to generate a companion local reverse proxy config if needed:
```bash
./scripts/setup_netbird.sh
```
Open `https://<windows-netbird-fqdn>/dashboard` in Safari or Chrome and sign in with `JARVIS_API_TOKEN`.

---

## 4. iPhone Client Setup

1. Install **NetBird** from the iOS App Store and enable the VPN profile.
2. Confirm both the Windows host and iPhone appear under **NetBird Peers** (`Connected`).
3. Trust the local root CA if using self-signed/internal Caddy TLS.
4. Open Safari to `https://<windows-netbird-fqdn>/dashboard` (or add to Home Screen as a Web App) and sign in with `JARVIS_API_TOKEN`.
5. Use **Remote Mic PTT** for voice commands in Safari (iOS suspends continuous background microphone access when Safari is backgrounded).

---

## 5. NetBird Access Policies (Zero-Trust ACL)

In **NetBird Dashboard -> Access Control -> Policies**:
- Create a strict policy **Source Group: `mohit-personal-devices` (MacBook, iPhone)** -> **Destination Group: `jarvis-server` (Windows PC)** allowing **TCP `443` only**.
- Remove any default `All -> All` permissive rule once verified.
