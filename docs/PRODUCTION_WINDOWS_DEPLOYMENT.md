# JARVIS 24/7 Production Windows Deployment Guide

This guide covers continuous 24/7 production deployment, service supervision, resource bounds, Task Scheduler separation, BIOS power restoration, backup/recovery, and troubleshooting for JARVIS on a **Windows 10/11 PC (Intel Core i7, 16 GB RAM)**.

---

## 1. Architecture & Session Separation

JARVIS explicitly separates headless background automation from interactive desktop/microphone automation so background capabilities keep running across reboots while desktop/audio components run only inside an unlocked user session:

| Component | Entrypoint | `JARVIS_RUNTIME_ROLE` | Task Scheduler Trigger | Responsibilities & Session Constraints |
| :--- | :--- | :--- | :--- | :--- |
| **Background Automation Service** | `.\.venv\Scripts\python.exe -m backend.app.supervisor` -> single-worker `uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 --workers 1` | `background_service` | `AtStartup` (Standard User / `S4U` with fallback) | FastAPI dashboard (`frontend/dist` or `frontend/dashboard.html`), REST/WebSocket API, SQLite state, APScheduler, Telegram bot, Tailscale Serve loopback target, maintenance loop. Skips microphone initialization. |
| **Interactive Desktop & Voice Agent** | `.\.venv\Scripts\python.exe -m backend.app.interactive` | `interactive_agent` | `AtLogOn` (Interactive Session, Standard User) | Wake-word / microphone capture (`VoiceService`) and unlocked Windows GUI actions (`WindowsDesktopManager`), forwarding authenticated voice commands to `http://127.0.0.1:8000/api/v1/chat`. Pauses safely when workstation is locked or desktop is unavailable. |

> **Security & Lock-Screen Policy:** Do **NOT** assume GUI automation (`pywinauto`, window focus, mouse/keyboard simulation) or microphone capture works before logon or while Windows is locked. Headless tasks should use API tools, filesystem tools, or Playwright headless browser automation via the background service.
> **No Insecure Auto-Logon:** `scripts/install-startup.ps1` NEVER enables Windows `AutoAdminLogon` or stores plaintext Windows passwords in the registry. Do not enable automatic Windows login without explicit owner approval.

---

## 2. Exact Startup & Operations Commands

All PowerShell scripts execute inside the project directory and explicitly invoke **`.\.venv\Scripts\python.exe`** without spawning Node/Vite dev servers:

### Initial Installation
```powershell
cd C:\JARVIS
.\scripts\install.ps1
```
Optional flags:
- `-PythonExecutable "C:\Python312\python.exe"` to specify Python 3.12 when creating `.venv`.
- `-UpgradePip` to upgrade `pip`, `setuptools`, and `wheel` first.
- `-SkipFrontendBuild` to skip `npm run build` even if `frontend\package.json` exists.

When `frontend\dist\index.html` and `frontend\dist\assets\*` are present, FastAPI serves them directly at `/dashboard` and `/assets/*` (plus `/manifest.webmanifest` if present). If `frontend\dist` has not been built, `/dashboard` automatically falls back to `frontend\dashboard.html`.

### Start, Stop, Restart
```powershell
# Start supervised background service in foreground (used by Task Scheduler)
.\scripts\start.ps1 -Mode service

# Start supervised background service + interactive desktop/voice agent in background
.\scripts\start.ps1 -Mode all -Detach

# Start only the interactive voice/desktop agent (user desktop session)
.\scripts\start.ps1 -Mode interactive -Detach

# Run single-worker Uvicorn directly without Python supervisor wrapper
.\scripts\start.ps1 -Mode service -Unsupervised -Detach

# Gracefully stop (emergency-stop API hook + tracked PID shutdown + orphan cleanup)
.\scripts\stop.ps1 -Mode all

# Graceful restart
.\scripts\restart.ps1 -Mode service -Detach
```
Duplicate instance prevention is enforced twice:
1. PowerShell pre-flight PID check in `scripts/start.ps1` (`data/jarvis_supervisor.pid`, `jarvis_background_service.pid`, `jarvis_interactive.pid`).
2. OS-level non-blocking exclusive file locking (`msvcrt.locking` on Windows) in `backend/app/runtime.py` (`SingleInstanceLock`), paired with Task Scheduler `MultipleInstances IgnoreNew`.

### Health Checks & Hot Backups
```powershell
# Probe loopback readiness (/health/ready); exits 0 when ready, non-zero otherwise
.\scripts\healthcheck.ps1

# Include /health/detailed check and trigger automatic restart if unhealthy
.\scripts\healthcheck.ps1 -ApiToken $env:JARVIS_API_TOKEN -RestartIfUnhealthy

# Create an integrity-verified online SQLite backup via .\.venv\Scripts\python.exe
.\scripts\backup.ps1 -Label manual
```

---

## 3. Configuration (16 GB RAM / Intel Core i7 Production Baseline)

Configure secrets cleanly in Windows Credential Manager (using `jarvis` secret registry or API `/api/v1/credentials`) and runtime limits in `.env` (copied from `.env.example`):

```dotenv
JARVIS_ENVIRONMENT=production
JARVIS_HOST=127.0.0.1
JARVIS_PORT=8000
JARVIS_RUNTIME_ROLE=background_service
JARVIS_ENFORCE_SINGLE_INSTANCE=true

# Resource budgets tuned for Intel Core i7 + 16 GB RAM
JARVIS_MAX_CONCURRENT_TASKS=1
JARVIS_MEMORY_SOFT_LIMIT_MB=1536
JARVIS_BROWSER_MAX_SESSIONS=3
JARVIS_BROWSER_IDLE_TTL_SECONDS=300
JARVIS_MAINTENANCE_INTERVAL_SECONDS=60
JARVIS_DB_BACKUP_INTERVAL_SECONDS=21600
JARVIS_SCHEDULER_MAX_CONCURRENT_AI=2

# Rotating structured JSON logs (secrets automatically redacted)
JARVIS_LOG_DIR=logs
JARVIS_LOG_JSON=true
JARVIS_LOG_MAX_BYTES=10485760
JARVIS_LOG_BACKUP_COUNT=7
```

Key runtime resource safeguards (`backend/app/container.py`, `backend/core/planner.py`, `backend/automation/browser.py`):
- **Single primary task executor**: `TaskPlanner` serializes task execution with `asyncio.Semaphore(JARVIS_MAX_CONCURRENT_TASKS)` (default `1`).
- **Playwright session cap & idle eviction**: `BrowserAutomation` caps open contexts at `JARVIS_BROWSER_MAX_SESSIONS` (default `3`, evicting LRU) and unloads idle sessions past `JARVIS_BROWSER_IDLE_TTL_SECONDS` (default `300s`) during every `JARVIS_MAINTENANCE_INTERVAL_SECONDS` sweep.
- **Memory soft-limit relief**: When process RSS exceeds `JARVIS_MEMORY_SOFT_LIMIT_MB` (`1536 MB`), JARVIS force-unloads all idle browser sessions, runs `gc.collect()`, and records a `system.memory_soft_limit_exceeded` warning audit event.
- **Bounded cloud requests**: `CloudAIManager` uses provider circuit breakers (`cooldown` + exponential backoff) to fail over across configured providers instead of tight retry storms.

---

## 4. Windows Task Scheduler Setup

Register the dual-task startup architecture using:
```powershell
cd C:\JARVIS
.\scripts\install-startup.ps1 -WithDailyBackupTask
```
To remove all scheduled tasks (including legacy `JARVIS_Backend`):
```powershell
.\scripts\uninstall-startup.ps1
```

What `install-startup.ps1` configures:
1. **`JARVIS_BackgroundService`**:
   - Trigger: `AtStartup` (with 20s boot delay; falls back to `AtLogOn` if registered without elevation for S4U).
   - Settings: `RestartCount=5`, `RestartInterval=1 minute`, `MultipleInstances=IgnoreNew`, `ExecutionTimeLimit=0` (unlimited 24/7 uptime), runs on AC or battery (`AllowStartIfOnBatteries`).
   - Action: `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -File "...\scripts\start.ps1" -Mode service`.
2. **`JARVIS_InteractiveAgent`**:
   - Trigger: `AtLogOn` for the owner account (Interactive logon type, `RunLevel Limited` — standard user, never Administrator).
   - Settings: `RestartCount=5`, `RestartInterval=1 minute`, `MultipleInstances=IgnoreNew`, `ExecutionTimeLimit=0`.
   - Action: `powershell.exe -NoProfile -ExecutionPolicy Bypass -File "...\scripts\start.ps1" -Mode interactive`.
3. **`JARVIS_DailyBackup`** (when `-WithDailyBackupTask` is passed):
   - Daily `03:30 AM` execution of `.\scripts\backup.ps1 -Label scheduled_daily`.

> Note on standard-user S4U startup: On Windows Home or non-elevated shells, registering a startup `S4U` task can require one-time local admin confirmation or the **"Log on as a batch job"** local security policy right (`secpol.msc`). `install-startup.ps1` automatically falls back cleanly to standard-user `AtLogOn` if S4U registration is denied, or you can run `install-startup.ps1` once from an elevated prompt so `JARVIS_BackgroundService` starts pre-logon under your standard account.

---

## 5. BIOS / UEFI Power-Restoration & OS Power Settings

For true 24/7 recovery after electrical outages:

1. **Enter UEFI/BIOS setup** at boot (`F2`, `F10`, `Del`, or `F12` depending on motherboard/OEM).
2. Locate **Power Management / Advanced -> AC Power Recovery / Restore on AC Power Loss**:
   - Set to **`Power On`** (recommended so the machine boots immediately when mains power returns) or **`Last State`** (restores power if it was running before the outage).
3. Disable deep-sleep PCIe/USB selective suspend for USB microphones if continuous voice listening is used while unlocked.
4. **Windows Power Options** (Control Panel -> Power Options / `powercfg`):
   - Set **Sleep after** to `Never` on Plugged In (`powercfg /change standby-timeout-ac 0`) so background scheduled tasks and Telegram notifications never pause mid-run.
   - Keep **Screen lock / Require sign-in** enabled for physical security (do NOT disable lock screen or enable automatic logon).
5. **UPS Recommendation**: Connect the PC to a pure-sine-wave UPS configured to trigger clean Windows shutdown at low battery so SQLite checkpoints flush cleanly before power cutoff.

---

## 6. Reliability, Failure & Reboot Recovery Mechanics

- **Process Supervision (`backend/app/supervisor.py`)**: Probes `http://127.0.0.1:8000/health/ready` every `15s` (after `30s` startup grace). After `3` consecutive probe failures or an unexpected non-zero child exit, terminates cleanly (`terminate` -> `12s` grace -> `kill`) and restarts with exponential jittered backoff (`2s`..`60s`).
- **Unclean Reboot / Power Loss Recovery**:
  - **SQLite integrity recovery (`backend/storage/database.py`)**: On every startup, `DatabaseManager.initialize()` runs SQLite `integrity_check`. If corruption is detected (e.g., power loss mid-write), the corrupt file is quarantined (`*.corrupt*`) and automatically restored from the latest verified backup in `data/backups/`.
  - **No automatic external side-effect replay (`backend/core/planner.py`)**: `recover_interrupted_tasks()` marks any `PLANNING`, `EXECUTING`, or `VERIFYING` tasks (and `EXECUTING` steps) left mid-flight as `INTERRUPTED`. Attempting to re-execute an `INTERRUPTED` step whose `SideEffectClass` is `EXTERNAL_SIDE_EFFECT` refuses automatic replay (remains `INTERRUPTED`) unless explicitly authorized with `allow_external_retry=True`.
  - **Missed job reconciliation (`backend/scheduler/service.py`)**: `reconcile_missed_jobs()` marks missed external/destructive or `misfire_policy="skip"` scheduled jobs as `missed_skipped` without replaying stale side effects.
- **Audio & Network Recovery**: `VoiceEngine._listening_loop` catches microphone/PortAudio glitches and retries with exponential backoff; `CloudAIManager` rotates providers on HTTP 429/5xx timeouts; `TelegramRemoteAdapter` drains queued notifications with bounded exponential retry when connectivity returns.
- **Rotating Logs (`backend/app/logging.py`)**: JSON logs are written to `logs/jarvis.log`, `logs/jarvis_supervisor.log`, and `logs/jarvis_interactive.log` with automatic secret/token redaction and rotation (`JARVIS_LOG_MAX_BYTES`, `JARVIS_LOG_BACKUP_COUNT`).

---

## 7. Troubleshooting Runbook

| Symptom | Diagnosis | Resolution |
| :--- | :--- | :--- |
| `DuplicateInstanceError` on start | Stale or active process holds `data/jarvis_*.lock` | Run `.\scripts\healthcheck.ps1`; if hung, run `.\scripts\stop.ps1 -Mode all` and `.\scripts\start.ps1 -Mode service -Detach`. |
| Dashboard shows fallback HTML instead of React UI | `frontend\dist\index.html` missing | Run `npm run build` in `frontend\` (or re-run `.\scripts\install.ps1`), then verify `frontend\dist\index.html`. |
| Voice commands unresponsive while desktop locked | Expected security design (`desktop` unavailable while locked) | Unlock the Windows session; use Telegram (`/ask`, `/approve`, `/status`) or Tailscale `/dashboard` remotely while away. |
| Corrupt SQLite DB error after outage | Disk write interrupted at power loss | Check `data/` for `*.corrupt*` quarantine files and verify automatic backup restore via `.\scripts\healthcheck.ps1`; restore manually with `DatabaseManager.restore_backup()` if needed. |
| High RAM usage (>1.5 GB) | Long-lived Chromium/Playwright contexts | Wait <=60s for automatic `jarvis-maintenance` sweep, or restart cleanly with `.\scripts\restart.ps1 -Mode service -Detach`. |

---

## 8. Reboot Recovery & Production Reliability Test Results

Verified with `ruff check backend tests` and automated pytest execution in a Python 3.12.13 environment (`tests/test_production_reliability.py` alongside the full 15-file regression suite; run on macOS arm64 host — Windows Task Scheduler, Win32 Credential Manager, and physical AC power-cycle reboot remain to be executed directly on the target Windows hardware):

| Test Case (`tests/test_production_reliability.py`) | Scenario Tested | Observed Result |
| :--- | :--- | :--- |
| `test_rotating_logs_redact_secrets_and_rotate` | Size rotation (`1024 B`, `backup_count=3`) + API key redaction in `logs/jarvis.log` & `.1` | **PASSED** (`[REDACTED]` present, raw secret absent) |
| `test_single_instance_lock_prevents_duplicates_and_recovers` | Concurrent `SingleInstanceLock` raises `DuplicateInstanceError`; post-release re-acquires cleanly | **PASSED** |
| `test_fastapi_serves_compiled_react_dist_and_fallback` | Serves `frontend/dist/index.html` + `/assets/app.js`; falls back to `frontend/dashboard.html` when absent | **PASSED** |
| `test_browser_lru_eviction_and_idle_unloading` | Enforces `jarvis_browser_max_sessions=2` LRU eviction + `unload_idle_sessions(30s)` | **PASSED** |
| `test_single_primary_task_executor_serializes_execution` | Concurrent `execute_task()` calls under `jarvis_max_concurrent_tasks=1` reach peak concurrency `1` | **PASSED** |
| `test_reboot_recovery_prevents_external_replay_and_recovers_corrupt_db` | Abrupt shutdown mid-external-step -> reboot marks `INTERRUPTED` & blocks external replay (`0` calls); corrupt DB quarantined & restored from verified hot backup | **PASSED** |
| `test_scheduler_skips_missed_external_jobs_on_reboot` | Past-due external/skip job after downtime -> `reconcile_missed_jobs()` marks `missed_skipped` (`skipped=1, replayed=0`) | **PASSED** |
| `test_supervisor_restarts_crashed_and_unhealthy_backend` | `supervise_backend()` restarts immediate crash exit and terminates/restarts after 2 consecutive `/health/ready` failures | **PASSED** |
| `test_background_service_role_skips_voice_subsystem` | `jarvis_runtime_role="background_service"` leaves `VoiceService.start()` uncalled on startup | **PASSED** |

Regression suite run (`15` test files): **`62 passed, 1 skipped`** (`test_windows_credential_manager_roundtrip` skipped cleanly on non-Windows host).
