# JARVIS Unified Remote Access, Live Voice & Multi-Device Guide

This guide covers end-to-end daily operation across **Windows PC**, **MacBook**, **iPhone**, and **Telegram** through the Unified Communication Gateway.

---

## 1. Unified Communication Gateway

Every communication channel converges into `backend/integrations/gateway.py` (`UnifiedGateway`), sharing:
- **Orchestrator & Cloud AI Providers** (Gemini, Groq, OpenRouter — strict free-tier only, no Ollama/local LLMs)
- **Personal Memory Store** (`data/jarvis.db` SQLite + FTS5)
- **Central Permission Engine** (`PermissionEngine`, Levels 1–4)
- **Proactive Notification Service** (`NotificationService`)

Features enforced across all channels:
- **Identifiable Device Sessions** (`device_sessions`): Tracked per browser/device on login and inspectable/revocable in **Dashboard -> Network & Devices**.
- **Shared Cross-Device Context**: Conversations share the owner's active context session cleanly across Telegram, MacBook, iPhone, and Desktop while tracking which physical channel sent each command (`remote_commands`).
- **Replay Deduplication**: `idempotency_key` deduplicates retransmitted commands on unreliable mobile networks.

---

## 2. Remote Live Voice Assistant (MacBook & iPhone)

Remote browser voice uses the client device's microphone (MacBook built-in mic / AirPods / iPhone mic) rather than the Windows PC's microphone.

### How it works:
1. Open the JARVIS dashboard over **NetBird HTTPS** (`https://<fqdn>/dashboard`).
2. In **Overview & Voice -> Neural Voice Core**:
   - **Remote Mic PTT**: Click once to capture browser WebAudio downsampled to 16 kHz PCM16, click again (`Send Remote Voice`) to send to `POST /api/v1/voice/remote-turn` (or live `/ws/voice`).
   - **Continuous: ON/OFF**: Automatically re-arms the browser mic after receiving a response for multi-turn hands-free sessions while the tab remains active in foreground.
   - **Interrupt (`VolumeX` button)**: Halts audio playback immediately and notifies `/api/v1/voice/stop-speaking` or WS `interrupt`.
3. Faster-Whisper on Windows transcribes English, Hindi, or Hinglish locally, routes to Cloud AI/Tools, and returns synthesized WAV audio (`audio_base64`) played on the MacBook/iPhone speaker.

### Platform Wake-Word vs Push-to-Talk Capabilities
- **Windows Host**: Full continuous `hey_jarvis` OpenWakeWord listening + host SAPI/Piper TTS (`Start Host Mic` / `Host PTT`).
- **MacBook Safari / Chrome**: Supports WebAudio capture & `Continuous` foreground turns over trusted HTTPS; OS-level sleep stops browser tabs.
- **iPhone iOS Safari**: Apple suspends background mic access automatically; always use **Remote Mic PTT** or **Telegram Voice Messages**.

---

## 3. Proactive Notifications

`NotificationService` routes deduplicated alerts (within `JARVIS_NOTIFY_DEDUP_WINDOW_SECONDS`, default `120s`) to both Dashboard WebSocket (`notification.created`) and Telegram:
- **Task completions & failures**
- **Level 3 Approval requests** (with inline Approve/Deny buttons)
- **Scheduled automation reminders**
- **System health warnings** (CPU >= `85%`, RAM >= `85%`, Disk >= `90%`, process RSS soft limit)
- **Cloud AI provider failures / cooldowns**
- **NetBird disconnects & reconnects** (delivered over Telegram while NetBird is offline)
- **Security alerts & Emergency Stop** (`critical` priority bypasses quiet hours)

Configure quiet hours (`quiet_start_hour` – `quiet_end_hour`, e.g. `23` to `7`) in **Network & Devices -> Proactive Notifications**.

---

## 4. Exact Startup Commands (24/7 Production on Windows)

1. Install & prepare environment:
   ```powershell
   .\scripts\install.ps1
   .\scripts\setup_netbird.ps1
   ```
2. Build production frontend (already compiled in `frontend\dist`, no Vite dev server needed at runtime):
   ```powershell
   cd frontend; npm run build; cd ..
   ```
3. Start background JARVIS services + verify health:
   ```powershell
   .\scripts\start.ps1
   .\scripts\healthcheck.ps1
   ```
4. Start Caddy HTTPS/WSS reverse proxy for NetBird:
   ```powershell
   caddy run --config .\scripts\Caddyfile.netbird
   ```
5. Register Windows Task Scheduler 24/7 auto-start (`JARVIS-Backend` headless at boot + `JARVIS-Interactive-Agent` desktop/mic on user login):
   ```powershell
   .\scripts\install-startup.ps1
   ```
