# Telegram Bot Setup for JARVIS

JARVIS uses the official `python-telegram-bot` (v22+) async API over TLS outbound long-polling—no inbound public webhook ports are needed.

---

## 1. Create Your Bot & Capture Your Numeric User ID

1. In Telegram, open **`@BotFather`**, send `/newbot`, choose a name & username, and save the bot token (`123456:ABC...`).
2. Message **`@userinfobot`** or **`@RawDataBot`** to retrieve your exact numeric Telegram user ID (for example `123456789`).
   - JARVIS authenticates **every update by exact numeric `from_user.id`**. Usernames are never trusted.
   - Group / supergroup / channel messages are **rejected by default** (`TELEGRAM_REJECT_GROUP_CHATS=true`).

---

## 2. Environment Configuration (`.env`)

```env
TELEGRAM_ENABLED=true
TELEGRAM_BOT_TOKEN=123456:ABC-your-bot-token
TELEGRAM_ALLOWED_USER_IDS=123456789
TELEGRAM_OWNER_CHAT_ID=123456789
TELEGRAM_REJECT_GROUP_CHATS=true
TELEGRAM_RATE_LIMIT_MAX_COMMANDS=20
TELEGRAM_RATE_LIMIT_WINDOW_SECONDS=60
TELEGRAM_APPROVAL_TTL_SECONDS=600
TELEGRAM_MAX_DOWNLOAD_BYTES=20971520
TELEGRAM_MAX_UPLOAD_BYTES=47185920
```

> Never store secrets inside git. Prefer storing `TELEGRAM_BOT_TOKEN` via the Dashboard **Providers -> Credentials** vault (Windows Credential Manager) or protected `.env`.

---

## 3. Supported Bot Commands

| Command | Description |
| :--- | :--- |
| `/start` | Initializes session, confirms authenticated owner ID, and reports NetBird/URL status |
| `/status` | Live PC telemetry, NetBird connection/IP/peer latency, active tasks, pending approvals |
| `/health` | Detailed system health report (CPU, RAM, disk, DB, AI providers, scheduler, NetBird, Telegram) |
| `/tasks` | Lists recent/active tasks and statuses |
| `/task <goal>` | Plans and executes an autonomous multi-step task with cancellation & progress updates |
| `/cancel [task_id]` | Requests cancellation of the specified or most recent task |
| `/agents` | Lists available agents and registered tools grouped by category & permission level |
| `/memory [list\|search <q>\|add <text>]` | Inspect, search, or store verified personal memories |
| `/schedule [pause <id>\|resume <id>]` | View or pause/resume scheduled jobs |
| `/history` | View recent unified remote commands across devices |
| `/screenshot` | Executes `windows.screenshot` through PermissionEngine and delivers PNG via `send_photo` |
| `/approvals` | Lists pending Level 3 approvals with inline **Approve / Deny** buttons |
| `/approve <id>` / `/deny <id>` | Explicitly approve or deny a bound approval ID |
| `/sendfile <path>` | Delivers a permitted workspace document with extension, size, and secret checks |
| `/stop` | **Emergency Stop** — cancels running tasks and denies all pending approvals immediately |
| `/help` | Shows command reference |

---

## 4. Natural-Language, Voice Messages & Files

- **Natural Language**: Any non-slash text message routes through `UnifiedGateway` -> `Orchestrator` -> `CloudAIManager` + `MemoryStore` + `PermissionEngine`.
- **Voice Messages**: Incoming `.ogg` / `.oga` / `.mp3` / `.wav` / `.m4a` voice messages are decoded in-memory (`av`/WAV), transcribed by local **Faster-Whisper** (EN / HI / Hinglish), processed through the Orchestrator, and optionally answered with a synthesized voice reply (`send_voice`) without using the Windows PC speaker/mic.
- **File Uploads & Magic-Byte Checks**: Incoming documents are validated by declared byte limit, extension allowlist, MIME type, and file header signatures before saving to `data/telegram_uploads/`.
- **Offline / Transient Resilience**: Duplicate Telegram `update_id` deliveries are ignored, rate limits bound bursts, and outbound messages/documents are persistently queued in SQLite (`telegram_notification_queue`) with exponential backoff on `RetryAfter` / `NetworkError`.
