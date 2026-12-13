# JARVIS — Cloud-Powered Autonomous Personal AI Assistant

Production-grade modular backend foundation for JARVIS on Windows 10/11, designed for continuous 24/7 operation with zero paid AI API budget.

## Core Design Principles

- **Cloud-only AI reasoning**: Supports **Google Gemini**, **Groq**, **OpenRouter**, **Mistral**, and optional **HTTPS OpenAI-compatible** endpoints. Local LLMs and Ollama are strictly disallowed and rejected by configuration validation.
- **Zero-cost enforcement**: `JARVIS_ALLOW_PAID_MODELS=false` by default; rejects unknown or unapproved models, enforces `:free`/`openrouter/free` on OpenRouter and approved free-tier allowlists on Gemini, Groq, Mistral, and Custom endpoints.
- **Intelligent routing & safety**: Pre-checks model capabilities (native tool calling, structured JSON output, streaming), applies bounded exponential backoff on transient failures/429s, skips retries on 401/403 auth errors, cancels in-flight requests cleanly, and never retries already-executed side-effecting tools.
- **OS-protected secrets & egress guard**: Stores API keys in **Windows Credential Manager** (`JARVIS/<key_name>`), redacts active secrets from logs and memory, and blocks sensitive local documents/keys from leaving the host without explicit owner approval.
- **No fabricated telemetry or mock results**: Every subsystem reports real runtime state (`psutil`, SQLite FTS5, Windows Win32 APIs, live Hermes probes, real dependency availability).

## 14 Backend Subsystems

| # | Subsystem | Module |
|---|-----------|--------|
| 1 | Central orchestrator | `backend/core/orchestrator.py` |
| 2 | Cloud AI provider manager | `backend/ai/manager.py`, `base.py`, `gemini.py`, `groq.py`, `openrouter.py`, `mistral.py`, `custom.py`, `usage.py` |
| 3 | Hermes integration adapter | `backend/integrations/hermes.py` |
| 4 | Structured tool registry | `backend/core/tools.py` |
| 5 | Task planning & execution engine | `backend/core/planner.py` |
| 6 | Permission & approval engine | `backend/core/permissions.py` |
| 7 | Persistent memory (SQLite + FTS5) | `backend/storage/memory.py`, `database.py` |
| 8 | Voice processing (Windows SAPI / local STT) | `backend/integrations/voice.py` |
| 9 | Windows computer automation | `backend/automation/windows.py` |
| 10 | Browser automation (Playwright) | `backend/automation/browser.py` |
| 11 | Task scheduling | `backend/scheduler/service.py` |
| 12 | Remote communication (NetBird, Gateway, Telegram, Notifications) | `backend/integrations/netbird.py`, `gateway.py`, `telegram.py`, `notifications.py`, `tailscale.py` |
| 13 | Monitoring & audit logs | `backend/storage/audit.py` |
| 14 | REST API & WebSocket gateway | `backend/api/`, `backend/app/main.py` |
| — | Security (Credential Manager & Egress Guard) | `backend/security/credentials.py`, `egress.py` |

## Remote Access (NetBird, Telegram & Multi-Device Unified Gateway)

JARVIS supports authenticated multi-device remote control via **NetBird private mesh HTTPS/WSS** (`scripts/setup_netbird.ps1`, `scripts/setup_netbird.sh`, `scripts/Caddyfile.netbird.template`), the official **Telegram Bot API** (`python-telegram-bot`), **Remote Live Voice** (`/ws/voice` and `/api/v1/voice/remote-turn`), and proactive multi-channel **NotificationService** alerts while keeping internal AI services bound strictly to `127.0.0.1`.

See the setup and reference guides:
- [docs/NETBIRD_SETUP.md](docs/NETBIRD_SETUP.md) — NetBird mesh installation (`0.85.1`), Windows Firewall rules, Caddy HTTPS/WSS reverse proxy, MacBook & iPhone setup
- [docs/TELEGRAM_SETUP.md](docs/TELEGRAM_SETUP.md) — Telegram Bot commands (`/start`, `/status`, `/tasks`, `/cancel`, `/health`, `/agents`, `/memory`, `/schedule`, `/screenshot`, `/stop`), voice replies, and approvals
- [docs/REMOTE_ACCESS.md](docs/REMOTE_ACCESS.md) — Unified Communication Gateway, Remote Live Voice, proactive notifications, and exact 24/7 startup commands
- [docs/SECURITY.md](docs/SECURITY.md) — Central Permission Engine, session revocation, NetBird ACLs, and Cloud AI egress isolation
- [docs/TROUBLESHOOTING.md](docs/TROUBLESHOOTING.md) — NetBird, remote voice mic/TLS, Telegram, and 24/7 recovery troubleshooting
- Legacy/audit docs: [docs/REMOTE_ACCESS_GUIDE.md](docs/REMOTE_ACCESS_GUIDE.md), [docs/SECURITY_AUDIT_REPORT.md](docs/SECURITY_AUDIT_REPORT.md), [docs/PRODUCTION_WINDOWS_DEPLOYMENT.md](docs/PRODUCTION_WINDOWS_DEPLOYMENT.md), [docs/PRODUCTION_READINESS_REPORT.md](docs/PRODUCTION_READINESS_REPORT.md)

## Cloud AI Configuration Process

### Option A: Store API Keys in Windows Credential Manager (Recommended)

1. Start the JARVIS backend (see below).
2. Store one or more free-tier API keys via the REST API (never written to `.env` or logs):

```powershell
# Store Google Gemini free-tier API key in Windows Credential Manager
Invoke-RestMethod -Method Put -Uri "http://127.0.0.1:8000/api/v1/credentials/gemini" `
  -ContentType "application/json" `
  -Body '{"secret": "YOUR_GEMINI_API_KEY"}'

# Optional backups: groq, openrouter, mistral, custom
Invoke-RestMethod -Method Put -Uri "http://127.0.0.1:8000/api/v1/credentials/groq" `
  -ContentType "application/json" `
  -Body '{"secret": "YOUR_GROQ_API_KEY"}'
```

Or via Python directly without starting the HTTP server:

```powershell
.\.venv\Scripts\python.exe -c "from backend.security.credentials import WindowsCredentialStore; WindowsCredentialStore().set_secret('gemini_api_key', 'YOUR_GEMINI_API_KEY')"
```

Verify status (returns `configured` + `source`, never secret values):

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/credentials/status"
```

### Option B: Environment Variables / `.env`

Copy `.env.example` to `.env` and set `GEMINI_API_KEY`, `GROQ_API_KEY`, `OPENROUTER_API_KEY`, `MISTRAL_API_KEY`, or `CUSTOM_AI_*` (Windows Credential Manager takes precedence when populated).

### Provider Priority & Custom Endpoints

- Default routing order: `JARVIS_PROVIDER_PRIORITY=gemini,groq,openrouter`
- Add Mistral or custom HTTPS endpoint: `JARVIS_PROVIDER_PRIORITY=gemini,groq,openrouter,mistral,custom`
- Custom OpenAI-compatible endpoints require `CUSTOM_AI_ENABLED=true`, an `https://` non-local `CUSTOM_AI_BASE_URL`, `CUSTOM_AI_DEFAULT_MODEL`, and explicit `CUSTOM_AI_APPROVED_FREE_MODELS`.

## Running a Cloud-Powered Conversation

```powershell
# Standard completion
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/chat" `
  -ContentType "application/json" `
  -Body '{"message": "Summarize my current system architecture.", "session_id": "owner-main"}'

# Check token and request consumption
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/providers/usage"
```

Streaming SSE endpoint: `POST /api/v1/chat/stream`
Request cancellation: `POST /api/v1/chat/cancel/{request_id}`

## Setup & Running

```powershell
# 1. Activate Python 3.12 virtual environment
.\.venv\Scripts\Activate.ps1

# 2. Start backend server
.\.venv\Scripts\python.exe -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000
```

Or use the startup helper:
```powershell
.\scripts\start_backend.ps1
```

To register automatic startup on Windows logon via Task Scheduler:
```powershell
.\scripts\install_startup_task.ps1
```

## Verification & Tests

Mocked automated test suite (runs offline, never calls paid APIs):
```powershell
.\.venv\Scripts\python.exe -m pytest -m "not live_api" -v
.\.venv\Scripts\python.exe -m ruff check backend tests
```

Live external API smoke test (requires real free-tier credentials configured):
```powershell
$env:JARVIS_RUN_LIVE_API_TESTS = "1"
.\.venv\Scripts\python.exe -m pytest -m live_api -v
```
# JARVIS
# JARVIS
# JARVIS
# JARVIS
# JARVIS
