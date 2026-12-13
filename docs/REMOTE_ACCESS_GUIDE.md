# JARVIS Secure Remote Access Guide (Telegram + Tailscale)

This guide covers exact, end-to-end configuration for **Windows (JARVIS host)**, **MacBook (client / optional host)**, and **iPhone (mobile client)** while keeping all internal AI and computer-control endpoints bound strictly to `127.0.0.1` (localhost) and never exposing public Funnel endpoints.

---

## Security Architecture Summary

- **Loopback-only backend**: Uvicorn binds only to `127.0.0.1:8000` (`JARVIS_HOST=127.0.0.1`). Hermes (`http://127.0.0.1:8642`) and internal automation subsystems never bind to `0.0.0.0`.
- **Private Tailscale Serve (no Funnel)**: `tailscale serve` provides private, MagicDNS-backed HTTPS inside your tailnet only (`TAILSCALE_ALLOW_FUNNEL=false` enforced in config and middleware).
- **Mandatory application-level auth**: Even inside Tailscale, JARVIS requires `JARVIS_API_TOKEN` (Bearer token or signed `HttpOnly` dashboard session cookie). Tailscale identity headers (`Tailscale-User-Login`) never bypass app auth.
- **Computer-control isolation**: Proxied/Tailscale requests are blocked (`403 Forbidden`) from calling `/api/v1/windows/*`, `/api/v1/browser/*`, `/api/v1/dev/*`, or executing `windows.*`, `fs.*`, `browser.*`, `dev.*` tools directly.
- **Telegram fail-closed security**: Every command, voice note, document, and callback is authenticated against numeric `TELEGRAM_ALLOWED_USER_IDS`. Group/channel commands are rejected by default (`TELEGRAM_ALLOW_GROUPS=false`). Approvals are cryptographically bound to `(task_id, tool_name, arguments, owner_id, nonce)`, expire automatically, and are single-use (replay-proof).

---

## 1. Windows Setup (JARVIS Host)

### A. Create Telegram Bot & Find Your Numeric User ID

1. Open Telegram and message **`@BotFather`**.
2. Send `/newbot`, choose a display name (e.g. `My JARVIS`) and username (e.g. `my_jarvis_remote_bot`), and copy the Bot Token (`123456789:ABC...`).
3. Find your numeric Telegram user ID by messaging **`@userinfobot`** or **`@RawDataBot`** (copy the numeric `id`, e.g. `123456789`).

### B. Configure Secrets & `.env` on Windows

1. Copy `.env.example` to `.env` if not already created:
   ```powershell
   Copy-Item .env.example .env
   ```
2. Generate a strong `JARVIS_API_TOKEN` (at least 32 random bytes):
   ```powershell
   $bytes = New-Object byte[] 32
   [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
   $ApiToken = [Convert]::ToBase64String($bytes)
   Write-Host "Save this JARVIS_API_TOKEN: $ApiToken"
   ```
3. Store secrets securely in **Windows Credential Manager** (recommended) using the JARVIS `.venv`:
   ```powershell
   .\.venv\Scripts\python.exe -c "from backend.security.credentials import WindowsCredentialStore; s = WindowsCredentialStore(); s.set_secret('telegram_bot_token', 'YOUR_BOT_TOKEN'); s.set_secret('jarvis_api_token', 'YOUR_JARVIS_API_TOKEN')"
   ```
4. Set non-secret remote settings in `.env`:
   ```dotenv
   JARVIS_HOST=127.0.0.1
   JARVIS_PORT=8000

   TELEGRAM_ENABLED=true
   TELEGRAM_ALLOWED_USER_IDS=123456789
   TELEGRAM_ALLOW_GROUPS=false
   TELEGRAM_NOTIFY_ON_TASK_PROGRESS=true
   TELEGRAM_NOTIFY_ON_TASK_COMPLETION=true
   TELEGRAM_NOTIFY_ON_APPROVALS=true

   TAILSCALE_ENABLED=true
   TAILSCALE_SERVE_PORT=443
   TAILSCALE_ALLOW_FUNNEL=false
   TAILSCALE_REQUIRE_APP_AUTH=true
   TAILSCALE_ALLOW_COMPUTER_CONTROL=false
   # Optional: restrict to specific Tailscale account email/login in addition to JARVIS_API_TOKEN
   TAILSCALE_ALLOWED_USERS=
   ```
5. Ensure Windows Firewall keeps TCP `8000` **blocked** on Public/Private profiles (only `127.0.0.1` loopback is used).

### C. Install & Configure Tailscale Serve on Windows

1. Download and install Tailscale for Windows from `https://tailscale.com/download/windows`.
2. Sign in to your tailnet (or run in elevated PowerShell):
   ```powershell
   tailscale up
   ```
3. In the Tailscale Admin Console (`https://login.tailscale.com/admin/dns`), enable **MagicDNS** and **HTTPS Certificates**.
4. Start the JARVIS backend (localhost-only):
   ```powershell
   .\scripts\start_backend.ps1
   ```
5. Enable private Tailscale Serve (never Funnel!) using the included script:
   ```powershell
   .\scripts\setup_tailscale_serve.ps1
   ```
   Or manually:
   ```powershell
   tailscale funnel --https=443 off
   tailscale serve --bg --https=443 http://127.0.0.1:8000
   tailscale serve status
   ```
6. Verify locally on Windows:
   ```powershell
   Invoke-RestMethod -Headers @{ Authorization = "Bearer YOUR_JARVIS_API_TOKEN" } `
     -Uri "http://127.0.0.1:8000/api/v1/remote/status"
   ```
   Confirm `tailscale.funnel_detected` is `false`, `tailscale.localhost_bound` is `true`, and `tailscale.security_compliant` is `true`.

---

## 2. MacBook Setup (Remote Client or Host)

### A. Accessing JARVIS on Windows from MacBook

1. Install Tailscale for macOS:
   - App Store (`Tailscale`) or Homebrew: `brew install --cask tailscale`
2. Open **Tailscale**, sign in with the **same tailnet account** as the Windows host, and ensure it shows **Connected**.
3. Verify MagicDNS resolution in Terminal:
   ```bash
   tailscale status
   ```
   Note your Windows machine's MagicDNS hostname, e.g. `jarvis-win.tail1234.ts.net`.
4. Open Safari or Chrome on your MacBook and navigate to:
   ```
   https://<windows-machine>.<tailnet>.ts.net/dashboard
   ```
5. Enter your `JARVIS_API_TOKEN` on the login gate to unlock the private dashboard (live health, tasks, approvals, chat, and WebSocket stream).
6. For Telegram control on MacBook, install **Telegram Desktop** from `https://desktop.telegram.org` (or Mac App Store), sign in with the owner account (`TELEGRAM_ALLOWED_USER_IDS`), and message your bot in a private chat (`/help`, `/health`, `/task ...`).

### B. Optional: Running JARVIS Host on MacBook

If running JARVIS directly on macOS during development/testing:
1. Bind Uvicorn strictly to loopback:
   ```bash
   uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
   ```
2. Configure private Tailscale Serve:
   ```bash
   chmod +x scripts/setup_tailscale_serve.sh
   ./scripts/setup_tailscale_serve.sh 8000 443
   ```

---

## 3. iPhone Setup (Mobile Client)

### A. Private Dashboard via Tailscale iOS

1. Install **Tailscale** from the Apple App Store on your iPhone.
2. Open the Tailscale app, sign in to the **same tailnet account**, and allow iOS to add the **Tailscale VPN Configuration** (toggle it **ON**).
3. Open **Safari** on your iPhone and go to:
   ```
   https://<windows-machine>.<tailnet>.ts.net/dashboard
   ```
4. Enter your `JARVIS_API_TOKEN` to sign in (issues an `HttpOnly; Secure; SameSite=Strict` session cookie).
5. *(Optional PWA shortcut)*: Tap Safari's **Share** icon -> **Add to Home Screen** -> name it **JARVIS** for one-tap mobile access.

### B. Telegram Control & Voice Notes on iPhone

1. Install **Telegram** from the Apple App Store and sign in with your owner Telegram account (matching `TELEGRAM_ALLOWED_USER_IDS`).
2. Open a **private chat** with your JARVIS bot (do **not** add it to group chats; group commands are rejected by default).
3. Supported iPhone actions:
   - **Text commands**: `/health`, `/status`, `/task <goal>`, `/tasks`, `/cancel <task_id>`, `/approvals`, `/approve <id>`, `/deny <id>`, `/sendfile <path>`
   - **Voice notes**: Hold the Telegram microphone button to record a voice note — JARVIS decodes it in memory and transcribes it using the existing Faster-Whisper STT engine (`LocalWhisperSTT`).
   - **Approvals**: Tap **Approve** or **Deny** directly on inline buttons (single-use, owner-bound, expiring).
   - **Documents**: Receive generated PDF/Word/Excel/CSV reports or send verified documents (`.pdf`, `.docx`, `.xlsx`, `.txt`, `.json`, `.png`, `.jpg`) up to configured size limits.
