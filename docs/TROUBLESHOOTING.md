# JARVIS Remote Access & Operations Troubleshooting

---

## 1. NetBird Issues

| Symptom | Cause | Resolution |
| :--- | :--- | :--- |
| `netbird` CLI not found in dashboard | NetBird binary absent from PATH or installed after JARVIS started | Install NetBird, ensure `C:\Program Files\NetBird` or `/usr/local/bin` is on PATH, restart JARVIS, click **Run Diagnostics** |
| Dashboard reports NetBird `RECONNECTING` / `Disconnected` | Daemon sleep or ISP drop | Click **Reconnect Mesh** or run `netbird up` manually; confirm `Netbird` Windows service is `Running` |
| Cannot open `https://<fqdn>/dashboard` from MacBook or iPhone | Reverse proxy (`Caddy`) not running or Firewall blocking `100.64.0.0/10` | Start `caddy run --config .\scripts\Caddyfile.netbird` and re-run `.\scripts\setup_netbird.ps1` as Administrator |
| Peer connected but `403 Remote peer is not in the authorized peer allowlist` | Connecting device FQDN/IP omitted from `NETBIRD_ALLOWED_PEERS` | Add the peer's exact NetBird FQDN or IPv4 to `NETBIRD_ALLOWED_PEERS` in `.env` and restart JARVIS |

---

## 2. Remote Voice (Browser Mic / Audio Playback)

| Symptom | Cause | Resolution |
| :--- | :--- | :--- |
| **Remote Mic PTT** button disabled or throws mic permission error | Accessing over untrusted HTTPS or plain HTTP from non-localhost IP | Trust Caddy/mkcert root CA on MacBook/iPhone (see `docs/NETBIRD_SETUP.md` Step D) so `navigator.mediaDevices.getUserMedia` succeeds |
| Continuous listening stops when switching apps on iPhone | iOS Safari suspends WebAudio capture in background | Use **Remote Mic PTT** while Safari is active or send Telegram voice notes |
| Voice reply text appears without spoken WAV audio | Windows host TTS backend unavailable (e.g., headless Windows session without SAPI voice or offline test host) | Browser falls back to `window.speechSynthesis` if permitted, or check `JARVIS_VOICE_TTS_BACKEND` (`windows_sapi` / `piper`) |

---

## 3. Telegram Bot Issues

| Symptom | Cause | Resolution |
| :--- | :--- | :--- |
| Bot ignores messages completely | Sender's numeric Telegram user ID not in `TELEGRAM_ALLOWED_USER_IDS` or message sent inside a group chat | Verify numeric ID with `@userinfobot`, add to `TELEGRAM_ALLOWED_USER_IDS`, and message the bot in a 1:1 private chat |
| Approval button returns expired or rejected | Approval expired (`TELEGRAM_APPROVAL_TTL_SECONDS`) or already consumed | Re-run the task/action to generate a fresh approval prompt |
| `/screenshot` reports desktop session unavailable or blocked | Windows is locked, running inside Session 0 background service without interactive desktop, or missing `.png` in `telegram_allowed_upload_extensions` | Trigger screenshots only while unlocked user session (`JARVIS-Interactive-Agent`) is signed in; verify extension allowlist |

---

## 4. Session Revocation, Auth & 24/7 Services

- **`401 Unauthorized` after clicking Revoke Session**: Expected behavior—sign back in with `JARVIS_API_TOKEN` on that device to obtain a new session cookie.
- **Duplicate process prevented at startup**: Check `data\jarvis.pid.lock` and use `.\scripts\restart.ps1` instead of launching two uvicorn processes.
- **Inspecting detailed failures**: Check rotating logs in `logs\jarvis.log` and **Dashboard -> Audit & Logs**.
