# JARVIS Windows 10/11 Production Installation

## Supported target

- Windows 10 or 11, 64-bit
- Intel Core i7-class CPU
- 16 GB RAM
- Integrated graphics (no dedicated GPU required)
- Python 3.12 64-bit
- Internet access for cloud providers and package installation

JARVIS is independent of VS Code, Antigravity and npm development servers. Normal operation uses the compiled React dashboard through FastAPI.

## 1. Extract the deployment

Unzip `JARVIS-Windows-<version>.zip` to a short path such as:

```text
C:\JARVIS
```

The directory must remain in place for Task Scheduler startup. Do not place it in a synced OneDrive folder or on a network share.

Open PowerShell in the extracted directory. If scripts are blocked:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
```

## 2. Install dependencies

```powershell
cd C:\JARVIS
.\scripts\install.ps1 -CreateDesktopShortcut
```

The installer is idempotent. It verifies Windows and 64-bit Python 3.12, creates `.venv`, installs pinned dependencies, downloads the Playwright Chromium browser, installs the Faster-Whisper `base` speech model, creates runtime directories, copies `.env.example` to `.env`, and builds `frontend/dist`.

Optional:

```powershell
.\scripts\install.ps1 -PythonExecutable "C:\Users\<owner>\AppData\Local\Programs\Python\Python312\python.exe"
.\scripts\install.ps1 -UpgradePip -CreateDesktopShortcut
```

The installer does not install Ollama or a local LLM.

## 3. Configure JARVIS

Run:

```powershell
.\scripts\configure.ps1
```

Enter only free cloud provider keys that are needed. Configure Telegram only if a bot is available, and enter a numeric Telegram user ID. API keys and Telegram/NetBird setup secrets are stored in Windows Credential Manager. Non-secret settings are written to `.env`.

Cloud model policy remains `JARVIS_ALLOW_PAID_MODELS=false`. Confirm that custom provider models are approved free-tier models before enabling custom AI.

Optional NetBird setup:

```powershell
.\scripts\setup_netbird.ps1
```

Pass a setup key if one is required:

```powershell
.\scripts\setup_netbird.ps1 -SetupKey "<setup-key>" -Hostname "<optional-hostname>"
```

Keep FastAPI bound to `127.0.0.1`; access it remotely only through NetBird/Caddy or Telegram.

## 4. Start JARVIS

For a normal interactive PC session:

```powershell
.\scripts\start.ps1 -Mode all -Detach
```

This starts:

- `background_service`: API, dashboard, scheduler, Telegram, memory, notifications and remote communication
- `interactive_agent`: wake-word, microphone/STT/TTS and unlocked desktop automation

To run only the background service:

```powershell
.\scripts\start.ps1 -Mode service -Detach
```

To run only the interactive voice/desktop agent:

```powershell
.\scripts\start.ps1 -Mode interactive -Detach
```

Open:

```text
http://127.0.0.1:8000/dashboard
```

If an API bearer token is configured, the dashboard login gate is used automatically.

## 5. Health and component status

```powershell
.\scripts\healthcheck.ps1
.\scripts\healthcheck.ps1 -Detailed
```

Health output includes database, cloud providers, Hermes, voice, Windows automation, Telegram and NetBird status. Exit code is `0` when ready and `1` for unhealthy readiness.

Hermes is optional. It is detected through `HERMES_INTEGRATION_MODE=auto` and `HERMES_API_BASE_URL` from `.env`.

## 6. Automatic startup

```powershell
.\scripts\install-startup.ps1 -WithDailyBackupTask
```

Tasks created:

- `JARVIS_BackgroundService`: restart-on-failure 24/7 backend
- `JARVIS_InteractiveAgent`: at user logon for microphone and desktop automation
- `JARVIS_DailyBackup`: optional 03:30 database backup

Run the command once in an elevated PowerShell if Windows denies an AtStartup S4U task. The script safely falls back to an AtLogOn task. Do not enable Windows automatic logon or store a password in the registry.

Remove startup tasks:

```powershell
.\scripts\uninstall-startup.ps1
```

## 7. Stop, restart and backup

```powershell
.\scripts\stop.ps1 -Mode all
.\scripts\restart.ps1 -Mode all -Detach
.\scripts\backup.ps1 -Label manual
```

Backups include an integrity-verified SQLite copy and the protected `.env` configuration. Backups are written under `data\backups`. Windows Credential Manager values are not exportable from JARVIS; retain the original API keys or rerun `configure.ps1` after a complete credential-store loss.

## 8. Updates

From a release ZIP:

```powershell
.\scripts\update.ps1 -SourceZip "C:\Downloads\JARVIS-Windows-1.1.0.zip"
```

The update creates a pre-update backup and preserves `.env`, `data` and `logs`.

For a Git checkout:

```powershell
git pull --ff-only
.\scripts\update.ps1
```

## 9. Create a clean deployment package

On the prepared build workspace:

```powershell
.\scripts\create_deployment_package.ps1 -Version "1.0.0"
```

The script excludes `.env`, credential files, private `data`, logs, virtual environments, `node_modules`, caches, Git data and existing archives.

## Troubleshooting

| Symptom | Resolution |
|---|---|
| Python 3.12 not found | Install from `winget install -e --id Python.Python.3.12`, reopen PowerShell, rerun installer |
| `npm` not found | Install Node.js LTS with `winget install OpenJS.NodeJS.LTS`, reopen PowerShell |
| Dashboard missing React UI | Run `npm ci; npm run build` in `frontend`, or rerun installer |
| Port 8000 is unavailable | Run `Get-NetTCPConnection -LocalPort 8000`; stop the conflicting process or set `JARVIS_PORT` |
| Telegram does not respond | Verify the bot token, numeric user ID, `TELEGRAM_ENABLED=true`, internet access and `/start` |
| No microphone | Use `configure.ps1`, select a valid input device and unlock Windows desktop |
| Speech model download fails | Verify internet/DNS access and rerun installer; no local LLM is downloaded |
| NetBird unavailable | Run `netbird status --json`, rerun `setup_netbird.ps1`, and verify Caddy/private peer ACLs |
| Credential not detected | Rerun `configure.ps1`; OS credential entries only apply to the Windows user that created them |
| GUI automation paused | Unlock the Windows desktop. GUI automation intentionally stops while locked |
| Duplicate instance | Run `stop.ps1 -Mode all`, then `start.ps1 -Mode all -Detach` |

## Windows physical-hardware tests requiring the target PC

A macOS or CI host cannot prove the following:

- Windows Credential Manager persistence and Win32 APIs
- Microphone enumeration, wake-word detection and SAPI/PortAudio output
- Desktop, mouse, keyboard and window automation
- Windows Task Scheduler startup and restart-on-failure
- AtStartup under S4U without AutoAdminLogon
- NetBird Windows service/firewall and Caddy private HTTPS
- Telegram bot polling on a real Windows network
- Clean reboot, power restoration and interrupted-task recovery
- Integrated GPU/CPU/RAM resource behavior over 24/7 operation

The unit and static suites remain verifiable on macOS/Linux, but a clean Windows installation test must be run on the physical target.