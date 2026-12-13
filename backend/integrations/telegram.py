"""Subsystem 12: Remote Communication (python-telegram-bot with strict security & reliability)."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import mimetypes
import random
import re
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from telegram import (
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter, TelegramError, TimedOut
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from telegram.request import HTTPXRequest

from backend.app.config import Settings
from backend.app.events import EventBus, EventEnvelope
from backend.core.permissions import (
    ApprovalStatus,
    PermissionEngine,
    PolicyViolationError,
)
from backend.core.planner import TaskRecord, TaskStatus
from backend.storage.audit import AuditMonitor
from backend.storage.database import DatabaseManager
from backend.voice.audio import decode_audio_bytes_to_pcm16
from backend.voice.models import is_stop_or_cancel_phrase

if TYPE_CHECKING:
    from backend.ai.manager import CloudAIManager
    from backend.core.harness import AgentHarness
    from backend.core.planner import TaskPlanner
    from backend.core.tools import ToolRegistry
    from backend.integrations.gateway import UnifiedGateway
    from backend.integrations.netbird import NetBirdRemoteManager
    from backend.integrations.tailscale import TailscaleRemoteManager
    from backend.integrations.voice import VoiceService
    from backend.scheduler.service import TaskSchedulerService
    from backend.security.credentials import SecretRegistry
    from backend.storage.memory import MemoryStore

logger = structlog.get_logger(__name__)

MessageHandlerFn = Callable[[str, str], Awaitable[str]]

_MAX_TELEGRAM_TEXT = 4096
_MAX_CALLBACK_DATA = 64

_ALLOWED_VOICE_MIME_TYPES = frozenset(
    {
        "audio/ogg",
        "audio/opus",
        "audio/mpeg",
        "audio/mp3",
        "audio/mp4",
        "audio/x-m4a",
        "audio/m4a",
        "audio/wav",
        "audio/x-wav",
        "audio/aac",
        "audio/flac",
        "application/ogg",
    }
)

_ALLOWED_DOCUMENT_MIME_TYPES = frozenset(
    {
        "text/plain",
        "text/markdown",
        "text/x-markdown",
        "text/csv",
        "application/csv",
        "application/json",
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        "image/png",
        "image/jpeg",
        "image/webp",
    }
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


def _sanitize_filename(name: str, default_ext: str = ".bin") -> str:
    raw_name = Path(name or f"upload{default_ext}").name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw_name).strip("._")
    if not cleaned:
        cleaned = f"upload_{uuid.uuid4().hex[:8]}{default_ext}"
    if "." not in cleaned and default_ext:
        cleaned = f"{cleaned}{default_ext}"
    return cleaned[:120]


def _verify_file_magic(ext: str, data: bytes) -> bool:
    """Validate file signature / encoding matches the declared extension."""
    low = ext.lower()
    if low == ".pdf":
        return data.startswith(b"%PDF-")
    if low in {".docx", ".xlsx", ".pptx"}:
        return data.startswith(b"PK\x03\x04") or data.startswith(b"PK\x05\x06")
    if low == ".png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if low in {".jpg", ".jpeg"}:
        return data.startswith(b"\xff\xd8\xff")
    if low == ".webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    if low in {".ogg", ".oga"}:
        return data.startswith(b"OggS")
    if low == ".wav":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if low == ".mp3":
        return data.startswith(b"ID3") or (
            len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0
        )
    if low == ".m4a":
        return len(data) >= 8 and data[4:8] == b"ftyp"
    if low == ".json":
        try:
            json.loads(data.decode("utf-8"))
            return True
        except Exception:
            return False
    if low in {".txt", ".md", ".csv", ".log"}:
        try:
            data.decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False
    return False


class TelegramRemoteAdapter:
    """Official python-telegram-bot remote control gateway with strict security & reliability."""

    def __init__(
        self,
        settings: Settings,
        event_bus: EventBus,
        audit: AuditMonitor,
        *,
        db: DatabaseManager | None = None,
        permissions: PermissionEngine | None = None,
        planner: TaskPlanner | None = None,
        harness: AgentHarness | None = None,
        voice: VoiceService | None = None,
        ai_manager: CloudAIManager | None = None,
        scheduler: TaskSchedulerService | None = None,
        secrets: SecretRegistry | None = None,
        tailscale: TailscaleRemoteManager | None = None,
        netbird: NetBirdRemoteManager | None = None,
        gateway: UnifiedGateway | None = None,
        tools: ToolRegistry | None = None,
        memory: MemoryStore | None = None,
        bot_override: Bot | None = None,
    ) -> None:
        self._settings = settings
        self._event_bus = event_bus
        self._audit = audit
        self._db = db
        self._permissions = permissions
        self._planner = planner
        self._harness = harness
        self._voice = voice
        self._ai_manager = ai_manager
        self._scheduler = scheduler
        self._secrets = secrets
        self._tailscale = tailscale
        self._netbird = netbird
        self._gateway = gateway
        self._tools = tools
        self._memory = memory
        self._bot_override = bot_override

        self._handler: MessageHandlerFn | None = None
        self._application: Application | None = None
        self._stop_event = asyncio.Event()
        self._supervisor_task: asyncio.Task[None] | None = None
        self._queue_task: asyncio.Task[None] | None = None
        self._events_task: asyncio.Task[None] | None = None
        self._queue_wakeup = asyncio.Event()

        # Reliability & security state
        self._seen_updates: OrderedDict[int, float] = OrderedDict()
        self._rate_windows: dict[int, deque[float]] = {}
        self._known_owner_chats: set[int] = set()
        self._active_remote_tasks: dict[str, asyncio.Task[Any]] = {}
        self._chat_last_task: dict[int, str] = {}
        self._last_outbound_mono: float = 0.0
        self._outbound_lock = asyncio.Lock()

        # Observability metrics (all real counters)
        self._connected: bool = False
        self._polling_active: bool = False
        self._reconnect_count: int = 0
        self._last_connected_at: str | None = None
        self._last_error: str | None = None
        self._duplicate_updates_skipped: int = 0
        self._unauthorized_attempts_rejected: int = 0
        self._group_commands_rejected: int = 0
        self._rate_limited_requests: int = 0
        self._delivered_notifications: int = 0
        self._failed_notifications: int = 0
        self._retried_notifications: int = 0

    def set_message_handler(self, handler: MessageHandlerFn) -> None:
        self._handler = handler

    @property
    def is_configured(self) -> bool:
        return (
            self._settings.telegram_enabled
            and (bool(self._settings.telegram_bot_token.strip()) or self._bot_override is not None)
            and bool(self._settings.telegram_allowed_ids)
        )

    @property
    def bot(self) -> Bot | None:
        if self._bot_override is not None:
            return self._bot_override
        if self._application is not None:
            return self._application.bot
        return None

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self._settings.telegram_enabled,
            "configured": self.is_configured,
            "token_configured": bool(self._settings.telegram_bot_token.strip()),
            "allowed_user_count": len(self._settings.telegram_allowed_ids),
            "allow_groups": self._settings.telegram_allow_groups,
            "connected": self._connected,
            "polling_active": self._polling_active,
            "reconnect_count": self._reconnect_count,
            "last_connected_at": self._last_connected_at,
            "last_error": self._last_error,
            "duplicate_updates_skipped": self._duplicate_updates_skipped,
            "unauthorized_attempts_rejected": self._unauthorized_attempts_rejected,
            "group_commands_rejected": self._group_commands_rejected,
            "rate_limited_requests": self._rate_limited_requests,
            "delivered_notifications": self._delivered_notifications,
            "failed_notifications": self._failed_notifications,
            "retried_notifications": self._retried_notifications,
            "active_remote_tasks": len(self._active_remote_tasks),
            "known_owner_chats": sorted(self._known_owner_chats),
        }

    def _build_application(self) -> Application:
        if self._bot_override is not None:
            builder = ApplicationBuilder().bot(self._bot_override)
        else:
            req = HTTPXRequest(
                connection_pool_size=8,
                connect_timeout=15.0,
                read_timeout=float(self._settings.telegram_poll_timeout_seconds) + 15.0,
                write_timeout=30.0,
                pool_timeout=15.0,
            )
            builder = (
                ApplicationBuilder()
                .token(self._settings.telegram_bot_token.strip())
                .request(req)
                .get_updates_request(req)
            )
        app = builder.build()
        app.add_handler(CommandHandler("start", self._cmd_start))
        app.add_handler(CommandHandler("help", self._cmd_help))
        app.add_handler(CommandHandler("status", self._cmd_status))
        app.add_handler(CommandHandler("health", self._cmd_health))
        app.add_handler(CommandHandler("tasks", self._cmd_tasks))
        app.add_handler(CommandHandler("task", self._cmd_run_task))
        app.add_handler(CommandHandler("cancel", self._cmd_cancel))
        app.add_handler(CommandHandler("agents", self._cmd_agents))
        app.add_handler(CommandHandler("memory", self._cmd_memory))
        app.add_handler(CommandHandler("schedule", self._cmd_schedule))
        app.add_handler(CommandHandler("history", self._cmd_history))
        app.add_handler(CommandHandler("screenshot", self._cmd_screenshot))
        app.add_handler(CommandHandler("approvals", self._cmd_approvals))
        app.add_handler(CommandHandler("approve", self._cmd_approve))
        app.add_handler(CommandHandler("deny", self._cmd_deny))
        app.add_handler(CommandHandler(["sendfile", "doc"], self._cmd_sendfile))
        app.add_handler(CommandHandler(["stop", "estop", "stopall"], self._cmd_emergency_stop))
        app.add_handler(CallbackQueryHandler(self._handle_callback_query))
        app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, self._handle_voice_message))
        app.add_handler(MessageHandler(filters.Document.ALL, self._handle_document_message))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self._handle_text_message))
        return app

    async def initialize_application(self) -> Application:
        """Create and initialize the python-telegram-bot Application (without starting polling)."""
        if self._application is None:
            self._application = self._build_application()
        await self._application.initialize()
        return self._application

    async def start(self) -> None:
        if not self._settings.telegram_enabled:
            return
        if not self._settings.telegram_bot_token.strip() and self._bot_override is None:
            logger.warning("telegram.disabled_missing_token")
            return
        if not self._settings.telegram_allowed_ids:
            logger.warning("telegram.disabled_empty_allowlist")
            return

        self._stop_event.clear()
        if self._settings.telegram_owner_chat_id is not None:
            self._known_owner_chats.add(int(self._settings.telegram_owner_chat_id))
        else:
            # In Telegram private chats, chat_id == numeric user_id
            self._known_owner_chats.update(self._settings.telegram_allowed_ids)

        if self._events_task is None or self._events_task.done():
            self._events_task = asyncio.create_task(
                self._event_subscriber_loop(), name="jarvis-telegram-events"
            )
        if self._queue_task is None or self._queue_task.done():
            self._queue_task = asyncio.create_task(
                self._notification_worker_loop(), name="jarvis-telegram-queue"
            )
        if self._supervisor_task is None or self._supervisor_task.done():
            self._supervisor_task = asyncio.create_task(
                self._supervisor_loop(), name="jarvis-telegram-supervisor"
            )
        logger.info("telegram.adapter_started")

    async def stop(self) -> None:
        self._stop_event.set()
        self._queue_wakeup.set()

        for t in list(self._active_remote_tasks.values()):
            t.cancel()
        for t in list(self._active_remote_tasks.values()):
            with suppress(asyncio.CancelledError):
                await t
        self._active_remote_tasks.clear()

        for bg in (self._supervisor_task, self._queue_task, self._events_task):
            if bg is not None:
                bg.cancel()
                with suppress(asyncio.CancelledError):
                    await bg
        self._supervisor_task = None
        self._queue_task = None
        self._events_task = None

        await self._shutdown_application()
        self._connected = False
        self._polling_active = False

    async def _shutdown_application(self) -> None:
        app = self._application
        if app is None:
            return
        with suppress(Exception):
            if app.updater is not None and app.updater.running:
                await app.updater.stop()
        with suppress(Exception):
            if app.running:
                await app.stop()
        with suppress(Exception):
            await app.shutdown()
        self._application = None

    async def _supervisor_loop(self) -> None:
        """Manage python-telegram-bot polling lifecycle with automatic reconnection & backoff."""
        attempt = 0
        while not self._stop_event.is_set():
            try:
                app = await self.initialize_application()
                await app.start()
                if app.updater is not None:
                    await app.updater.start_polling(
                        poll_interval=self._settings.telegram_poll_interval_seconds,
                        timeout=self._settings.telegram_poll_timeout_seconds,
                        drop_pending_updates=self._settings.telegram_drop_pending_updates,
                        allowed_updates=Update.ALL_TYPES,
                        error_callback=self._on_polling_error,
                    )
                self._connected = True
                self._polling_active = True
                self._last_connected_at = _utc_now_iso()
                self._last_error = None
                attempt = 0

                await self._audit_record(
                    event_type="remote.telegram_connected",
                    summary="Telegram Bot API polling connected",
                )

                # Monitor updater health until stop or unexpected drop
                while not self._stop_event.is_set():
                    if app.updater is not None and not app.updater.running:
                        raise NetworkError("Telegram updater stopped unexpectedly.")
                    await asyncio.sleep(1.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._connected = False
                self._polling_active = False
                self._last_error = str(exc)
                self._reconnect_count += 1
                attempt += 1
                await self._shutdown_application()
                delay = min(
                    self._settings.telegram_reconnect_max_seconds,
                    self._settings.telegram_reconnect_base_seconds * (2 ** min(attempt - 1, 6)),
                )
                delay *= 0.8 + 0.4 * random.random()
                logger.warning(
                    "telegram.reconnect_scheduled",
                    attempt=attempt,
                    delay_seconds=round(delay, 2),
                    error=str(exc),
                )
                await asyncio.sleep(delay)

    def _on_polling_error(self, error: TelegramError) -> None:
        self._last_error = str(error)
        if isinstance(error, (NetworkError, TimedOut)):
            self._connected = False
            logger.warning("telegram.polling_network_error", error=str(error))
        else:
            logger.error("telegram.polling_error", error=str(error))

    async def process_update(self, update: Update) -> None:
        """Process a single python-telegram-bot Update through registered handlers."""
        if self._application is None:
            await self.initialize_application()
        assert self._application is not None
        await self._application.process_update(update)

    async def process_update_dict(self, payload: dict[str, Any]) -> None:
        """Deserialize raw Telegram update JSON using python-telegram-bot and process it."""
        if self._application is None:
            await self.initialize_application()
        assert self._application is not None
        update = Update.de_json(payload, self._application.bot)
        if update is not None:
            await self.process_update(update)

    # ------------------------------------------------------------------
    # Security: Owner Auth, Group Rejection, Deduplication, Rate Limiting
    # ------------------------------------------------------------------

    async def _audit_record(
        self,
        *,
        event_type: str,
        summary: str,
        actor: str = "telegram",
        severity: str = "info",
        details: dict[str, Any] | None = None,
    ) -> None:
        try:
            await self._audit.record(
                event_type=event_type,
                subsystem="telegram",
                actor=actor,
                severity=severity,
                summary=summary,
                details=details or {},
            )
        except Exception:
            pass

    def _check_inbound_rate_limit(self, user_id: int) -> bool:
        now = time.monotonic()
        window = self._settings.telegram_rate_limit_window_seconds
        limit = self._settings.telegram_rate_limit_max_requests
        bucket = self._rate_windows.setdefault(user_id, deque())
        while bucket and (now - bucket[0]) > window:
            bucket.popleft()
        if len(bucket) >= limit:
            return False
        bucket.append(now)
        return True

    async def _claim_update_id(
        self,
        update: Update,
        *,
        user_id: int | None,
        chat_id: int | None,
        kind: str,
    ) -> bool:
        uid = int(update.update_id)
        if uid in self._seen_updates:
            self._duplicate_updates_skipped += 1
            return False
        if self._db is not None:
            try:
                inserted = await self._db.execute(
                    """
                    INSERT OR IGNORE INTO telegram_processed_updates (
                        update_id, chat_id, user_id, kind, processed_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (uid, chat_id, user_id, kind, _utc_now_iso()),
                )
                if inserted == 0:
                    self._duplicate_updates_skipped += 1
                    self._seen_updates[uid] = time.monotonic()
                    return False
            except RuntimeError:
                pass
        self._seen_updates[uid] = time.monotonic()
        while len(self._seen_updates) > 2048:
            self._seen_updates.popitem(last=False)
        return True

    async def _authorize_and_dedup(
        self,
        update: Update,
        *,
        kind: str,
    ) -> tuple[bool, int | None, int | None]:
        """Enforce numeric owner allowlist, group rejection, dedup, and rate limit."""
        user = update.effective_user
        chat = update.effective_chat
        user_id = int(user.id) if user is not None else None
        chat_id = int(chat.id) if chat is not None else None
        chat_type = getattr(chat, "type", "") if chat is not None else ""

        # Reject duplicate updates first (idempotency)
        if not await self._claim_update_id(update, user_id=user_id, chat_id=chat_id, kind=kind):
            logger.debug("telegram.duplicate_update_skipped", update_id=update.update_id)
            return False, user_id, chat_id

        # Reject bots or missing user/chat
        if user is None or chat is None or getattr(user, "is_bot", False):
            self._unauthorized_attempts_rejected += 1
            await self._audit_record(
                event_type="remote.unauthorized_attempt",
                actor="telegram:unknown",
                severity="warning",
                summary="Rejected Telegram update with missing or bot sender",
                details={"update_id": update.update_id, "chat_id": chat_id, "kind": kind},
            )
            await self._event_bus.publish(
                topic="remote.unauthorized_rejected",
                source="telegram",
                payload={"reason": "missing_or_bot_sender", "update_id": update.update_id},
            )
            return False, user_id, chat_id

        # Reject groups / supergroups / channels by default
        if chat_type != "private" and not self._settings.telegram_allow_groups:
            self._group_commands_rejected += 1
            self._unauthorized_attempts_rejected += 1
            await self._audit_record(
                event_type="remote.group_command_rejected",
                actor=f"telegram:{user_id}",
                severity="warning",
                summary=f"Rejected Telegram {chat_type} command/message by default policy",
                details={
                    "user_id": user_id,
                    "chat_id": chat_id,
                    "chat_type": chat_type,
                    "update_id": update.update_id,
                },
            )
            await self._event_bus.publish(
                topic="remote.unauthorized_rejected",
                source="telegram",
                payload={
                    "reason": "group_rejected",
                    "user_id": user_id,
                    "chat_id": chat_id,
                    "chat_type": chat_type,
                },
            )
            return False, user_id, chat_id

        # Fail-closed numeric owner ID check
        allowed = self._settings.telegram_allowed_ids
        if not allowed or user_id not in allowed:
            self._unauthorized_attempts_rejected += 1
            await self._audit_record(
                event_type="remote.unauthorized_attempt",
                actor=f"telegram:{user_id}",
                severity="warning",
                summary="Rejected unauthorized Telegram user",
                details={
                    "user_id": user_id,
                    "username": getattr(user, "username", None),
                    "chat_id": chat_id,
                    "chat_type": chat_type,
                    "update_id": update.update_id,
                },
            )
            await self._event_bus.publish(
                topic="remote.unauthorized_rejected",
                source="telegram",
                payload={"reason": "unauthorized_user", "user_id": user_id, "chat_id": chat_id},
            )
            return False, user_id, chat_id

        if not self._check_inbound_rate_limit(user_id):
            self._rate_limited_requests += 1
            await self._audit_record(
                event_type="remote.rate_limited",
                actor=f"telegram:{user_id}",
                severity="warning",
                summary="Telegram inbound command rate limit exceeded",
                details={"user_id": user_id, "chat_id": chat_id},
            )
            if chat_id is not None:
                await self._safe_send_direct(
                    chat_id,
                    "Rate limit exceeded. Please wait a moment before sending more commands.",
                )
            return False, user_id, chat_id

        if chat_type == "private" and chat_id is not None:
            self._known_owner_chats.add(chat_id)
        return True, user_id, chat_id

    # ------------------------------------------------------------------
    # Outbound Delivery, Rate Limiting & Persistent Notification Queue
    # ------------------------------------------------------------------

    def _redact(self, text: str) -> str:
        if self._secrets is not None:
            return self._secrets.redact(text)
        return text

    async def _pace_outbound(self) -> None:
        async with self._outbound_lock:
            min_gap = self._settings.telegram_outbound_min_interval_seconds
            if min_gap > 0:
                elapsed = time.monotonic() - self._last_outbound_mono
                if elapsed < min_gap:
                    await asyncio.sleep(min_gap - elapsed)
            self._last_outbound_mono = time.monotonic()

    async def _safe_send_direct(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> dict[str, Any] | None:
        bot = self.bot
        if bot is None:
            return None
        safe_text = self._redact(text).strip() or "(empty)"
        chunks = [
            safe_text[i : i + _MAX_TELEGRAM_TEXT]
            for i in range(0, len(safe_text), _MAX_TELEGRAM_TEXT)
        ]
        last_res: dict[str, Any] | None = None
        for idx, chunk in enumerate(chunks):
            await self._pace_outbound()
            markup = reply_markup if idx == len(chunks) - 1 else None
            msg = await bot.send_message(chat_id=chat_id, text=chunk, reply_markup=markup)
            last_res = (
                msg.to_dict()
                if hasattr(msg, "to_dict")
                else {"message_id": getattr(msg, "message_id", None)}
            )
        return last_res

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> dict[str, Any]:
        """Send a message immediately, or queue on transient network/rate-limit failure."""
        if self.bot is None and not self._settings.telegram_bot_token.strip():
            raise RuntimeError("Telegram bot token is not configured.")
        try:
            res = await self._safe_send_direct(chat_id, text, reply_markup=reply_markup)
            self._delivered_notifications += 1
            return res or {}
        except (RetryAfter, NetworkError, TimedOut) as exc:
            self._last_error = str(exc)
            await self.enqueue_notification(
                chat_id=chat_id,
                kind="message",
                text=text,
                reply_markup=reply_markup,
            )
            return {"queued": True, "reason": str(exc)}

    async def enqueue_notification(
        self,
        *,
        chat_id: int,
        kind: str,
        text: str | None = None,
        file_path: str | None = None,
        caption: str | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> str:
        """Persistently enqueue an outbound Telegram message or document for reliable delivery."""
        item_id = f"tgn_{uuid.uuid4().hex[:16]}"
        now_iso = _utc_now_iso()
        markup_json = json.dumps(reply_markup.to_dict()) if reply_markup is not None else None
        safe_text = self._redact(text) if text else None
        safe_caption = self._redact(caption) if caption else None

        if self._db is not None:
            try:
                count_row = await self._db.fetch_one(
                    "SELECT COUNT(*) AS cnt FROM telegram_notification_queue "
                    "WHERE status = 'pending'"
                )
                pending = int(count_row["cnt"]) if count_row else 0
                if pending >= self._settings.telegram_notification_queue_max_size:
                    # Drop oldest pending item to keep queue strictly bounded
                    await self._db.execute(
                        """
                        DELETE FROM telegram_notification_queue
                        WHERE id IN (
                            SELECT id FROM telegram_notification_queue
                            WHERE status = 'pending'
                            ORDER BY created_at ASC LIMIT 1
                        )
                        """
                    )
                await self._db.execute(
                    """
                    INSERT INTO telegram_notification_queue (
                        id, chat_id, kind, text, file_path, caption, reply_markup_json,
                        status, attempts, max_attempts, next_attempt_at, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
                    """,
                    (
                        item_id,
                        chat_id,
                        kind,
                        safe_text,
                        file_path,
                        safe_caption,
                        markup_json,
                        self._settings.telegram_notification_max_retries,
                        now_iso,
                        now_iso,
                    ),
                )
            except RuntimeError:
                pass
        self._queue_wakeup.set()
        return item_id

    async def flush_notification_queue_once(self) -> int:
        """Attempt delivery of due pending notifications once (useful in tests & worker loop)."""
        if self._db is None or self.bot is None:
            return 0
        now_iso = _utc_now_iso()
        rows = await self._db.fetch_all(
            """
            SELECT * FROM telegram_notification_queue
            WHERE status = 'pending' AND next_attempt_at <= ?
            ORDER BY created_at ASC
            LIMIT 20
            """,
            (now_iso,),
        )
        processed = 0
        for row in rows:
            processed += 1
            item_id = row["id"]
            chat_id = int(row["chat_id"])
            kind = row["kind"]
            attempts = int(row["attempts"])
            max_attempts = int(row["max_attempts"])
            markup: InlineKeyboardMarkup | None = None
            if row["reply_markup_json"]:
                raw_markup = json.loads(row["reply_markup_json"])
                keyboard = [
                    [
                        InlineKeyboardButton(
                            text=btn["text"],
                            callback_data=btn.get("callback_data"),
                            url=btn.get("url"),
                        )
                        for btn in kb_row
                    ]
                    for kb_row in raw_markup.get("inline_keyboard", [])
                ]
                markup = InlineKeyboardMarkup(keyboard)

            try:
                if kind == "document" and row["file_path"]:
                    await self._send_document_direct(
                        chat_id=chat_id,
                        file_path=row["file_path"],
                        caption=row["caption"] or "",
                    )
                else:
                    await self._safe_send_direct(
                        chat_id,
                        row["text"] or "",
                        reply_markup=markup,
                    )
                await self._db.execute(
                    "UPDATE telegram_notification_queue SET status = 'delivered', delivered_at = ? "
                    "WHERE id = ?",
                    (_utc_now_iso(), item_id),
                )
                self._delivered_notifications += 1
            except RetryAfter as exc:
                raw_retry = getattr(exc, "retry_after", 5.0)
                retry_sec = (
                    raw_retry.total_seconds()
                    if isinstance(raw_retry, timedelta)
                    else float(raw_retry)
                ) + 0.5
                self._retried_notifications += 1
                next_at = (_utc_now() + timedelta(seconds=retry_sec)).isoformat()
                await self._db.execute(
                    "UPDATE telegram_notification_queue SET attempts = ?, next_attempt_at = ?, "
                    "last_error = ? WHERE id = ?",
                    (attempts + 1, next_at, str(exc), item_id),
                )
            except (NetworkError, TimedOut) as exc:
                self._retried_notifications += 1
                next_attempts = attempts + 1
                if next_attempts > max_attempts:
                    self._failed_notifications += 1
                    await self._db.execute(
                        "UPDATE telegram_notification_queue SET status = 'failed', attempts = ?, "
                        "last_error = ? WHERE id = ?",
                        (next_attempts, str(exc), item_id),
                    )
                else:
                    backoff = min(60.0, 2.0 ** min(next_attempts, 6))
                    next_at = (_utc_now() + timedelta(seconds=backoff)).isoformat()
                    await self._db.execute(
                        "UPDATE telegram_notification_queue SET attempts = ?, next_attempt_at = ?, "
                        "last_error = ? WHERE id = ?",
                        (next_attempts, next_at, str(exc), item_id),
                    )
            except (
                BadRequest,
                Forbidden,
                PolicyViolationError,
                FileNotFoundError,
                ValueError,
            ) as exc:
                self._failed_notifications += 1
                await self._db.execute(
                    "UPDATE telegram_notification_queue SET status = 'failed', attempts = ?, "
                    "last_error = ? WHERE id = ?",
                    (attempts + 1, str(exc), item_id),
                )
        return processed

    async def _notification_worker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.flush_notification_queue_once()
                self._queue_wakeup.clear()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._queue_wakeup.wait(), timeout=2.0)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_error = str(exc)
                logger.warning("telegram.queue_worker_error", error=str(exc))
                await asyncio.sleep(2.0)

    def _target_chats_for_session(self, session_id: str | None = None) -> list[int]:
        if session_id and session_id.startswith("telegram:"):
            suffix = session_id.split(":", 1)[1]
            with suppress(ValueError):
                return [int(suffix)]
        if self._known_owner_chats:
            return sorted(self._known_owner_chats)
        if self._settings.telegram_owner_chat_id is not None:
            return [int(self._settings.telegram_owner_chat_id)]
        return sorted(self._settings.telegram_allowed_ids)

    async def _notify_chats(
        self,
        chat_ids: list[int],
        text: str,
        *,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        for cid in chat_ids:
            await self.enqueue_notification(
                chat_id=cid,
                kind="message",
                text=text,
                reply_markup=reply_markup,
            )

    # ------------------------------------------------------------------
    # EventBus Subscriber: Task Progress, Completion & Approval Prompts
    # ------------------------------------------------------------------

    async def _event_subscriber_loop(self) -> None:
        topics = {"task.", "approval.", "scheduler.job_notified"}
        async with self._event_bus.subscribe(topics) as queue:
            while not self._stop_event.is_set():
                try:
                    envelope = await queue.get()
                    await self._handle_event(envelope)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("telegram.event_handler_error", error=str(exc))

    async def _handle_event(self, envelope: EventEnvelope) -> None:
        topic = envelope.topic
        payload = envelope.payload

        if topic == "approval.requested" and self._settings.telegram_notify_on_approvals:
            approval_id = str(payload.get("id") or "")
            if not approval_id:
                return
            task_id = payload.get("task_id")
            owner_id = str(payload.get("owner_id") or "")
            session_id = (
                f"telegram:{owner_id.split(':', 1)[1]}"
                if owner_id.startswith("telegram:")
                else None
            )
            if session_id is None and task_id and self._planner is not None:
                task = await self._planner.get_task(str(task_id))
                if task is not None:
                    session_id = task.session_id
            chats = self._target_chats_for_session(session_id)
            if not chats:
                return
            nonce = str(payload.get("nonce") or "")
            tool_name = str(payload.get("tool_name") or "unknown")
            action = str(payload.get("action") or "")
            risk = str(payload.get("risk_level") or "high")
            expires_at = str(payload.get("expires_at") or "")
            args_preview = self._redact(json.dumps(payload.get("arguments") or {}, default=str))[
                :400
            ]
            msg_lines = [
                f"Approval Required [{risk.upper()}]",
                f"ID: {approval_id}",
            ]
            if task_id:
                msg_lines.append(f"Task: {task_id}")
            msg_lines.extend(
                [
                    f"Tool: {tool_name}",
                    f"Action: {action}",
                    f"Args: {args_preview}",
                    f"Expires: {expires_at}",
                ]
            )
            markup = self._approval_keyboard(approval_id, nonce)
            await self._notify_chats(chats, "\n".join(msg_lines), reply_markup=markup)
            return

        if topic == "task.state_changed":
            task_id = str(payload.get("task_id") or "")
            status_str = str(payload.get("status") or "")
            if not task_id or self._planner is None:
                return
            task = await self._planner.get_task(task_id)
            if task is None:
                return
            chats = self._target_chats_for_session(task.session_id)
            if not chats:
                return
            if status_str in {
                TaskStatus.COMPLETED.value,
                TaskStatus.FAILED.value,
                TaskStatus.CANCELLED.value,
            }:
                if not self._settings.telegram_notify_on_task_completion:
                    return
                if status_str == TaskStatus.COMPLETED.value:
                    summary = task.result_summary or "Task completed."
                    text = f"Task Completed ({task.id})\nGoal: {task.goal}\nResult: {summary}"
                elif status_str == TaskStatus.CANCELLED.value:
                    text = f"Task Cancelled ({task.id})\nGoal: {task.goal}"
                else:
                    err = task.error or "Unknown failure"
                    text = f"Task Failed ({task.id})\nGoal: {task.goal}\nError: {err}"
                await self._notify_chats(chats, text)
            elif (
                status_str == TaskStatus.EXECUTING.value
                and self._settings.telegram_notify_on_task_progress
            ):
                markup = InlineKeyboardMarkup(
                    [[InlineKeyboardButton("Cancel Task", callback_data=f"tsk:cancel:{task.id}")]]
                )
                await self._notify_chats(
                    chats,
                    f"Task Executing ({task.id}): {task.goal}",
                    reply_markup=markup,
                )
            return

        if topic == "task.step_completed" and self._settings.telegram_notify_on_task_progress:
            task_id = str(payload.get("task_id") or "")
            title = str(payload.get("title") or "")
            if not task_id or self._planner is None:
                return
            task = await self._planner.get_task(task_id)
            if task is None or not task.session_id.startswith("telegram:"):
                return
            done_count = sum(1 for s in task.steps if s.status.value == "COMPLETED")
            total_count = len(task.steps)
            chats = self._target_chats_for_session(task.session_id)
            await self._notify_chats(
                chats,
                f"Progress ({task.id}) [{done_count}/{total_count}]: {title}",
            )
            return

        if topic == "scheduler.job_notified":
            job_name = str(payload.get("name") or payload.get("job_id") or "Scheduled Job")
            summary = str(payload.get("summary") or payload.get("output") or "")
            chats = self._target_chats_for_session(None)
            if chats:
                await self._notify_chats(chats, f"Scheduled Alert [{job_name}]: {summary}")

    @staticmethod
    def _approval_keyboard(approval_id: str, nonce: str) -> InlineKeyboardMarkup:
        approve_data = f"apr:1:{approval_id}:{nonce}"[:_MAX_CALLBACK_DATA]
        deny_data = f"apr:0:{approval_id}:{nonce}"[:_MAX_CALLBACK_DATA]
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Approve", callback_data=approve_data),
                    InlineKeyboardButton("Deny", callback_data=deny_data),
                ]
            ]
        )

    # ------------------------------------------------------------------
    # Document Upload & Download Verification + Delivery
    # ------------------------------------------------------------------

    def verify_outgoing_document(self, file_path: str) -> tuple[Path, int, str]:
        """Validate path, permissions, size, and allowed file type before Telegram upload."""
        if self._permissions is not None:
            resolved = self._permissions.validate_read_path(file_path)
            self._permissions._assert_not_protected_path(resolved)
        else:
            resolved = Path(file_path).resolve()

        if not resolved.exists() or not resolved.is_file():
            raise FileNotFoundError(f"Document '{file_path}' does not exist.")
        if resolved.is_symlink():
            # Ensure symlink target is also validated
            target = resolved.resolve()
            if self._permissions is not None:
                self._permissions.validate_read_path(str(target))

        ext = resolved.suffix.lower()
        if ext not in self._settings.telegram_upload_extensions:
            raise PolicyViolationError(
                f"File extension '{ext or '<none>'}' is not allowed for Telegram delivery."
            )

        size = resolved.stat().st_size
        if size <= 0:
            raise ValueError(f"Cannot send empty file '{resolved.name}'.")
        if size > self._settings.telegram_max_upload_bytes:
            raise ValueError(
                f"File '{resolved.name}' ({size} bytes) exceeds Telegram upload limit "
                f"({self._settings.telegram_max_upload_bytes} bytes)."
            )
        mime_type = mimetypes.guess_type(resolved.name)[0] or "application/octet-stream"
        return resolved, size, mime_type

    async def _send_document_direct(
        self,
        *,
        chat_id: int,
        file_path: str,
        caption: str = "",
    ) -> dict[str, Any]:
        bot = self.bot
        if bot is None:
            raise RuntimeError("Telegram bot is not initialized.")
        resolved, size, _mime = self.verify_outgoing_document(file_path)
        await self._pace_outbound()
        safe_caption = self._redact(caption)[:1024] if caption else None
        with resolved.open("rb") as fh:
            msg = await bot.send_document(
                chat_id=chat_id,
                document=fh,
                filename=resolved.name,
                caption=safe_caption,
            )
        await self._audit_record(
            event_type="remote.document_sent",
            summary=f"Delivered document '{resolved.name}' ({size} bytes) to Telegram",
            details={"chat_id": chat_id, "file": resolved.name, "size_bytes": size},
        )
        return msg.to_dict() if hasattr(msg, "to_dict") else {"sent": True, "size_bytes": size}

    async def send_photo(
        self,
        chat_id: int,
        file_path: str,
        *,
        caption: str = "",
    ) -> dict[str, Any]:
        """Validate an allowed workspace/artifact image and deliver via Telegram send_photo."""
        bot = self.bot
        if bot is None:
            raise RuntimeError("Telegram bot is not initialized.")
        resolved, size, _mime = await asyncio.to_thread(self.verify_outgoing_document, file_path)
        await self._pace_outbound()
        safe_caption = self._redact(caption)[:1024] if caption else None
        raw = await asyncio.to_thread(resolved.read_bytes)
        msg = await bot.send_photo(
            chat_id=chat_id,
            photo=io.BytesIO(raw),
            filename=resolved.name,
            caption=safe_caption,
        )
        await self._audit_record(
            event_type="remote.photo_sent",
            summary=f"Delivered photo '{resolved.name}' ({size} bytes) to Telegram",
            details={"chat_id": chat_id, "file": resolved.name, "size_bytes": size},
        )
        self._delivered_notifications += 1
        return msg.to_dict() if hasattr(msg, "to_dict") else {"sent": True, "size_bytes": size}

    async def send_document(
        self,
        chat_id: int,
        file_path: str,
        *,
        caption: str = "",
    ) -> dict[str, Any]:
        """Validate and send a document to Telegram, queuing on transient network errors."""
        resolved, size, _ = self.verify_outgoing_document(file_path)
        try:
            res = await self._send_document_direct(
                chat_id=chat_id, file_path=str(resolved), caption=caption
            )
            self._delivered_notifications += 1
            return res
        except (RetryAfter, NetworkError, TimedOut) as exc:
            self._last_error = str(exc)
            qid = await self.enqueue_notification(
                chat_id=chat_id,
                kind="document",
                file_path=str(resolved),
                caption=caption,
            )
            return {"queued": True, "queue_id": qid, "size_bytes": size, "reason": str(exc)}

    async def verify_and_save_incoming_document(
        self,
        *,
        filename: str,
        mime_type: str | None,
        declared_size: int | None,
        data: bytes,
    ) -> Path:
        """Verify downloaded Telegram document size, extension, MIME type, and signature."""
        max_bytes = self._settings.telegram_max_download_bytes
        if declared_size is not None and declared_size > max_bytes:
            raise ValueError(
                f"Document size ({declared_size} bytes) exceeds download limit ({max_bytes} bytes)."
            )
        if not data:
            raise ValueError("Downloaded document is empty.")
        if len(data) > max_bytes:
            raise ValueError(
                f"Downloaded document ({len(data)} bytes) exceeds "
                f"download limit ({max_bytes} bytes)."
            )

        clean_name = _sanitize_filename(filename, default_ext="")
        ext = Path(clean_name).suffix.lower()
        if ext not in self._settings.telegram_download_extensions:
            raise PolicyViolationError(
                f"Document type '{ext or '<none>'}' is not allowed for Telegram uploads."
            )
        if mime_type and mime_type.lower() not in _ALLOWED_DOCUMENT_MIME_TYPES:
            raise PolicyViolationError(f"Unsupported document MIME type '{mime_type}'.")
        if not _verify_file_magic(ext, data):
            raise ValueError(f"File contents do not match declared extension '{ext}'.")

        uploads_dir = self._settings.telegram_uploads_dir.resolve()
        uploads_dir.mkdir(parents=True, exist_ok=True)
        dest = (uploads_dir / f"{uuid.uuid4().hex[:8]}_{clean_name}").resolve()
        if self._permissions is not None:
            self._permissions._assert_not_protected_path(dest)
        dest.write_bytes(data)
        return dest

    # ------------------------------------------------------------------
    # Command & Message Handlers
    # ------------------------------------------------------------------

    async def _cmd_start(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, user_id, chat_id = await self._authorize_and_dedup(update, kind="cmd_start")
        if not ok or chat_id is None:
            return
        net_line = "NetBird: disabled"
        if self._netbird is not None:
            nb = await self._netbird.get_status()
            if nb.get("connected"):
                net_line = (
                    f"NetBird: connected ({nb.get('private_ip') or '-'}) | "
                    f"URL: {nb.get('access_url') or 'local'}"
                )
            elif nb.get("enabled"):
                net_line = f"NetBird: offline ({nb.get('error') or 'reconnecting'})"
        greeting = (
            "JARVIS Remote Gateway Online.\n"
            f"Authenticated Owner ID: {user_id}\n"
            f"{net_line}\n"
            "Send natural-language commands, voice notes, documents, or /help for commands."
        )
        await self.send_message(chat_id, greeting)

    async def _cmd_help(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, _uid, chat_id = await self._authorize_and_dedup(update, kind="cmd_help")
        if not ok or chat_id is None:
            return
        help_text = (
            "JARVIS Remote Control\n"
            "Commands:\n"
            "/start - Initialise JARVIS session\n"
            "/status - System & NetBird network status\n"
            "/health - Detailed PC health report\n"
            "/tasks - List active & recent tasks\n"
            "/task <goal> - Plan and execute an autonomous task\n"
            "/cancel [task_id] - Cancel a selected/recent task\n"
            "/agents - Available agents & permitted tools\n"
            "/memory [list|search <q>|add <text>] - Personal memory\n"
            "/schedule [pause <id>|resume <id>] - Scheduled automations\n"
            "/history - Recent remote commands & context\n"
            "/screenshot - Capture & inspect desktop screenshot\n"
            "/approvals | /approve <id> | /deny <id>\n"
            "/sendfile <path> - Send an allowed document\n"
            "/stop - Emergency stop (halts active tasks & pending approvals)\n"
            "/help - Show this reference\n"
            "Or send any natural-language text, document, or voice message."
        )
        await self.send_message(chat_id, help_text)

    async def _cmd_status(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, _uid, chat_id = await self._authorize_and_dedup(update, kind="cmd_status")
        if not ok or chat_id is None:
            return
        telemetry = self._audit.collect_system_telemetry()
        lines = [
            "JARVIS Status & Network Overview",
            f"Host: {telemetry.hostname} ({telemetry.platform}) | "
            f"CPU {telemetry.cpu_percent:.1f}% | RAM {telemetry.memory_percent:.1f}%",
        ]
        if self._netbird is not None:
            nb = await self._netbird.get_status(refresh=True)
            lines.append(
                f"NetBird: connected={nb.get('connected')} ip={nb.get('private_ip') or '-'} "
                f"peers={nb.get('peers_connected', 0)}/{nb.get('peers_total', 0)} "
                f"latency_ms={nb.get('avg_latency_ms')}"
            )
            if nb.get("access_url"):
                lines.append(f"Dashboard URL: {nb.get('access_url')}")
        if self._planner is not None:
            tasks = await self._planner.list_tasks(limit=5)
            active = [t for t in tasks if t.status in {TaskStatus.QUEUED, TaskStatus.EXECUTING}]
            lines.append(f"Tasks: active={len(active)} total_recent={len(tasks)}")
        if self._permissions is not None:
            pending = await self._permissions.list_approvals(
                status=ApprovalStatus.PENDING, limit=10
            )
            lines.append(f"Pending Approvals: {len(pending)}")
        await self.send_message(chat_id, "\n".join(lines))

    async def _build_health_report(self) -> str:
        telemetry = self._audit.collect_system_telemetry()
        db_health = await self._db.health_check() if self._db is not None else {"healthy": None}
        providers = self._ai_manager.get_statuses() if self._ai_manager is not None else []
        configured_providers = [p.provider for p in providers if p.configured]
        tg_status = self.get_status()
        lines = [
            "JARVIS System Health Report",
            f"Host: {telemetry.hostname} ({telemetry.platform})",
            f"CPU: {telemetry.cpu_percent:.1f}% | RAM: {telemetry.memory_percent:.1f}% "
            f"({telemetry.memory_available_mb:.0f} MB free)",
            f"Disk: {telemetry.disk_percent:.1f}% ({telemetry.disk_free_gb:.1f} GB free)",
            f"Uptime: {telemetry.process_uptime_seconds:.0f}s | "
            f"DB healthy: {db_health.get('healthy')}",
            f"AI Providers configured: {', '.join(configured_providers) or 'none'}",
            f"Telegram: connected={tg_status['connected']} "
            f"reconnects={tg_status['reconnect_count']} "
            f"delivered={tg_status['delivered_notifications']} "
            f"dups_skipped={tg_status['duplicate_updates_skipped']}",
        ]
        if self._scheduler is not None:
            sched = self._scheduler.get_status()
            lines.append(
                f"Scheduler: running={sched.get('running')} jobs={sched.get('job_count')}"
            )
        if self._netbird is not None:
            nb = await self._netbird.get_status()
            lines.append(
                f"NetBird: enabled={nb.get('enabled')} connected={nb.get('connected')} "
                f"ip={nb.get('private_ip') or '-'} "
                f"peers={nb.get('peers_connected', 0)}/{nb.get('peers_total', 0)} "
                f"latency_ms={nb.get('avg_latency_ms')}"
            )
        if self._tailscale is not None:
            ts = await self._tailscale.get_status()
            lines.append(
                f"Tailscale: enabled={ts.get('enabled')} "
                f"funnel_detected={ts.get('funnel_detected')} "
                f"compliant={ts.get('security_compliant')}"
            )
        return "\n".join(lines)

    async def _cmd_health(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, _uid, chat_id = await self._authorize_and_dedup(update, kind="cmd_health")
        if not ok or chat_id is None:
            return
        report = await self._build_health_report()
        await self.send_message(chat_id, report)

    async def _cmd_tasks(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, _uid, chat_id = await self._authorize_and_dedup(update, kind="cmd_tasks")
        if not ok or chat_id is None:
            return
        if self._planner is None:
            await self.send_message(chat_id, "Task planner is not available.")
            return
        tasks = await self._planner.list_tasks(limit=8)
        if not tasks:
            await self.send_message(chat_id, "No tasks recorded yet.")
            return
        lines = ["Recent Tasks:"]
        for t in tasks:
            lines.append(f"- {t.id} [{t.status.value}] {t.goal[:70]}")
        await self.send_message(chat_id, "\n".join(lines))

    async def _cmd_agents(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, _uid, chat_id = await self._authorize_and_dedup(update, kind="cmd_agents")
        if not ok or chat_id is None:
            return
        if self._tools is None:
            await self.send_message(chat_id, "Tool registry is not available.")
            return
        tools = self._tools.list_tools()
        by_cat: dict[str, list[str]] = {}
        for tool in tools:
            by_cat.setdefault(tool.category, []).append(
                f"{tool.name}(L{tool.permission_level.value})"
            )
        lines = [f"Available Agents & Tools ({len(tools)} total):"]
        for cat, items in sorted(by_cat.items()):
            lines.append(f"- {cat}: {', '.join(items[:8])}")
        await self.send_message(chat_id, "\n".join(lines))

    async def _cmd_memory(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, user_id, chat_id = await self._authorize_and_dedup(update, kind="cmd_memory")
        if not ok or chat_id is None:
            return
        if self._memory is None:
            await self.send_message(chat_id, "Personal memory service is unavailable.")
            return
        args = list(context.args or [])
        if not args and update.effective_message and update.effective_message.text:
            raw_tail = update.effective_message.text.partition(" ")[2].strip()
            args = raw_tail.split() if raw_tail else []
        sub = args[0].lower() if args else "list"
        if sub == "search" and len(args) > 1:
            query = " ".join(args[1:])
            hits = await self._memory.search(query, limit=6)
            if not hits:
                await self.send_message(chat_id, f"No memory matches for '{query}'.")
                return
            lines = [f"Memory matches ({len(hits)}):"]
            for h in hits:
                lines.append(f"- [{h.namespace}] {h.key or h.id}: {h.content[:100]}")
            await self.send_message(chat_id, "\n".join(lines))
            return
        if sub == "add" and len(args) > 1:
            content = " ".join(args[1:])
            try:
                rec = await self._memory.store(
                    content,
                    namespace="personal",
                    source_ref=f"telegram:{user_id}",
                    user_confirmed=True,
                )
            except Exception as exc:
                await self.send_message(chat_id, f"Memory storage rejected: {exc}")
                return
            await self.send_message(chat_id, f"Saved memory {rec.id} ({rec.namespace}).")
            return
        recent = await self._memory.list_recent(limit=6)
        if not recent:
            await self.send_message(chat_id, "No personal memories stored yet.")
            return
        lines = [
            "Recent Personal Memories (use `/memory search <q>` or `/memory add <text>`):"
        ]
        for rec in recent:
            lines.append(f"- [{rec.namespace}] {rec.key or rec.id}: {rec.content[:95]}")
        await self.send_message(chat_id, "\n".join(lines))

    async def _cmd_schedule(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, _uid, chat_id = await self._authorize_and_dedup(update, kind="cmd_schedule")
        if not ok or chat_id is None:
            return
        if self._scheduler is None:
            await self.send_message(chat_id, "Task scheduler is unavailable.")
            return
        args = list(context.args or [])
        if not args and update.effective_message and update.effective_message.text:
            raw_tail = update.effective_message.text.partition(" ")[2].strip()
            args = raw_tail.split() if raw_tail else []
        if len(args) >= 2 and args[0].lower() in {"pause", "resume"}:
            action = args[0].lower()
            job_id = args[1]
            try:
                job = await self._scheduler.set_enabled(job_id, action == "resume")
            except KeyError:
                await self.send_message(chat_id, f"Scheduled job '{job_id}' not found.")
                return
            await self.send_message(
                chat_id,
                f"Job '{job.name}' ({job.id}) enabled={job.enabled}.",
            )
            return
        jobs = await self._scheduler.list_jobs()
        if not jobs:
            await self.send_message(chat_id, "No scheduled jobs configured.")
            return
        lines = ["Scheduled Automations (use `/schedule pause|resume <id>`):"]
        for job in jobs[:10]:
            lines.append(
                f"- {job.id}: {job.name} | enabled={job.enabled} | cron={job.cron_expr or '-'}"
            )
        await self.send_message(chat_id, "\n".join(lines))

    async def _cmd_history(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, _uid, chat_id = await self._authorize_and_dedup(update, kind="cmd_history")
        if not ok or chat_id is None:
            return
        if self._gateway is None:
            await self.send_message(chat_id, "Gateway history is unavailable.")
            return
        cmds = await self._gateway.list_recent_commands(limit=8)
        if not cmds:
            await self.send_message(chat_id, "No recent remote commands recorded.")
            return
        lines = ["Recent Remote Commands:"]
        for item in cmds:
            lines.append(
                f"- [{item.get('channel')}] {item.get('status')}: "
                f"{str(item.get('command_text') or '')[:80]}"
            )
        await self.send_message(chat_id, "\n".join(lines))

    async def _cmd_screenshot(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, user_id, chat_id = await self._authorize_and_dedup(update, kind="cmd_screenshot")
        if not ok or chat_id is None:
            return
        if self._tools is None:
            await self.send_message(chat_id, "Tool registry is unavailable for screenshots.")
            return
        try:
            execution = await self._tools.execute(
                "windows.screenshot",
                {},
                actor=f"telegram:{user_id}",
                ai_generated=False,
            )
        except Exception as exc:
            await self.send_message(chat_id, f"Screenshot capture failed: {exc}")
            return
        out = execution.output or {}
        path_str = str(out.get("path") or out.get("output_path") or "")
        if not execution.success or not path_str:
            await self.send_message(
                chat_id,
                f"Screenshot did not complete: {execution.error or out.get('error') or 'no file'}",
            )
            return
        try:
            await self.send_photo(chat_id, path_str, caption="Desktop screenshot")
        except Exception:
            try:
                await self.send_document(chat_id, path_str, caption="Desktop screenshot")
            except Exception as exc:
                await self.send_message(
                    chat_id, f"Captured screenshot at {path_str}, upload blocked: {exc}"
                )

    async def _execute_remote_task(
        self,
        *,
        goal: str,
        chat_id: int,
        user_id: int,
    ) -> TaskRecord | None:
        if self._planner is None:
            await self.send_message(chat_id, "Task planner is not configured.")
            return None
        session_id = f"telegram:{chat_id}"
        actor = f"telegram:{user_id}"
        if self._harness is not None:
            task = await self._planner.create_task(
                goal,
                session_id=session_id,
                use_ai=True,
                actor=actor,
                harness="jarvis",
            )
            self._chat_last_task[chat_id] = task.id
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("Cancel Task", callback_data=f"tsk:cancel:{task.id}")]]
            )
            await self.send_message(
                chat_id,
                f"Task Queued ({task.id})\nGoal: {task.goal}\nSteps: {len(task.steps)}",
                reply_markup=markup,
            )

            async def _runner() -> None:
                try:
                    if task.status == TaskStatus.QUEUED:
                        await self._planner.execute_task(task.id, actor=actor)
                except asyncio.CancelledError:
                    await self._harness.cancel_task(task.id, actor=actor)  # type: ignore[union-attr]
                finally:
                    self._active_remote_tasks.pop(task.id, None)

            bg = asyncio.create_task(_runner(), name=f"jarvis-tg-task-{task.id}")
            self._active_remote_tasks[task.id] = bg
            return task

        task = await self._planner.create_task(goal, session_id=session_id, actor=actor)
        self._chat_last_task[chat_id] = task.id
        return await self._planner.execute_task(task.id, actor=actor)

    async def _cmd_run_task(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, user_id, chat_id = await self._authorize_and_dedup(update, kind="cmd_task")
        if not ok or chat_id is None or user_id is None:
            return
        goal = " ".join(context.args or []).strip()
        if not goal and update.effective_message and update.effective_message.text:
            goal = update.effective_message.text.partition(" ")[2].strip()
        if not goal:
            await self.send_message(chat_id, "Usage: /task <goal description>")
            return
        await self._execute_remote_task(goal=goal, chat_id=chat_id, user_id=user_id)

    async def _cancel_task_by_id(
        self,
        *,
        task_id: str | None,
        chat_id: int,
        user_id: int,
    ) -> None:
        resolved_id = (task_id or "").strip() or self._chat_last_task.get(chat_id, "")
        if not resolved_id:
            await self.send_message(chat_id, "Specify a task ID: /cancel <task_id>")
            return
        actor = f"telegram:{user_id}"
        try:
            if self._harness is not None:
                task = await self._harness.cancel_task(resolved_id, actor=actor)
            elif self._planner is not None:
                task = await self._planner.cancel_task(resolved_id, actor=actor)
            else:
                await self.send_message(chat_id, "Task cancellation is not available.")
                return
            bg = self._active_remote_tasks.get(resolved_id)
            if bg is not None and not bg.done():
                bg.cancel()
            await self._audit_record(
                event_type="remote.task_cancelled",
                actor=actor,
                summary=f"Cancelled task {resolved_id} via Telegram",
                details={"task_id": resolved_id, "status": task.status.value},
            )
            await self.send_message(
                chat_id, f"Cancellation requested for {resolved_id} (status: {task.status.value})."
            )
        except KeyError:
            await self.send_message(chat_id, f"Task '{resolved_id}' not found.")

    async def _cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, user_id, chat_id = await self._authorize_and_dedup(update, kind="cmd_cancel")
        if not ok or chat_id is None or user_id is None:
            return
        arg = context.args[0] if context.args else None
        if not arg and update.effective_message and update.effective_message.text:
            arg = update.effective_message.text.partition(" ")[2].strip() or None
        await self._cancel_task_by_id(task_id=arg, chat_id=chat_id, user_id=user_id)

    async def _cmd_approvals(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, _uid, chat_id = await self._authorize_and_dedup(update, kind="cmd_approvals")
        if not ok or chat_id is None:
            return
        if self._permissions is None:
            await self.send_message(chat_id, "Permission engine is not available.")
            return
        pending = await self._permissions.list_approvals(status=ApprovalStatus.PENDING, limit=10)
        if not pending:
            await self.send_message(chat_id, "No pending approvals.")
            return
        for apr in pending:
            refreshed = await self._permissions.get_approval(apr.id)
            if refreshed is None or refreshed.status != ApprovalStatus.PENDING:
                continue
            await self.send_message(
                chat_id,
                f"Pending Approval {refreshed.id}\n"
                f"Task: {refreshed.task_id or 'none'}\n"
                f"Tool: {refreshed.tool_name}\n"
                f"Action: {refreshed.action}\n"
                f"Expires: {refreshed.expires_at}",
                reply_markup=self._approval_keyboard(refreshed.id, refreshed.nonce),
            )

    async def _process_approval_decision(
        self,
        *,
        approval_id: str,
        approve: bool,
        user_id: int,
        chat_id: int,
        expected_nonce: str | None = None,
    ) -> str:
        if self._permissions is None:
            return "Permission engine is unavailable."
        actor = f"telegram:{user_id}"
        existing = await self._permissions.get_approval(approval_id)
        if existing is None:
            return f"Approval '{approval_id}' not found."
        if existing.status == ApprovalStatus.EXPIRED:
            return f"Approval '{approval_id}' has expired."
        if existing.status != ApprovalStatus.PENDING or existing.consumed_at is not None:
            await self._audit_record(
                event_type="remote.approval_replay_blocked",
                actor=actor,
                severity="warning",
                summary=f"Blocked replay of already resolved approval {approval_id}",
                details={"approval_id": approval_id, "status": existing.status.value},
            )
            return f"Approval '{approval_id}' is already {existing.status.value} (replay blocked)."

        try:
            decided = await self._permissions.decide(
                approval_id,
                approve=approve,
                decision_by=actor,
                note="Decided via Telegram",
                expected_owner_id=actor if existing.owner_id else None,
                expected_task_id=existing.task_id,
                expected_nonce=expected_nonce,
                expected_action_hash=existing.action_hash or None,
            )
        except (PolicyViolationError, ValueError, KeyError) as exc:
            await self._audit_record(
                event_type="remote.approval_rejected",
                actor=actor,
                severity="warning",
                summary=f"Rejected approval decision for {approval_id}: {exc}",
                details={"approval_id": approval_id},
            )
            return f"Approval rejected: {exc}"

        if decided.task_id and self._planner is not None:
            if approve:

                async def _resume() -> None:
                    try:
                        await self._planner.execute_task(  # type: ignore[union-attr]
                            decided.task_id,  # type: ignore[arg-type]
                            actor=actor,
                            approval_id=decided.id,
                        )
                    finally:
                        self._active_remote_tasks.pop(decided.task_id or "", None)

                bg = asyncio.create_task(_resume(), name=f"jarvis-tg-resume-{decided.task_id}")
                self._active_remote_tasks[decided.task_id] = bg
                return (
                    f"Approved {decided.id} for tool '{decided.tool_name}'. "
                    f"Resuming task {decided.task_id}."
                )
            await self._planner.cancel_task(decided.task_id, actor=actor)
            return f"Denied {decided.id}. Cancelled task {decided.task_id}."

        verb = "Approved" if approve else "Denied"
        return f"{verb} {decided.id} ({decided.tool_name})."

    async def _cmd_approve(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, user_id, chat_id = await self._authorize_and_dedup(update, kind="cmd_approve")
        if not ok or chat_id is None or user_id is None:
            return
        apr_id = (context.args[0] if context.args else "").strip()
        if not apr_id and update.effective_message and update.effective_message.text:
            apr_id = update.effective_message.text.partition(" ")[2].strip()
        if not apr_id:
            await self.send_message(chat_id, "Usage: /approve <approval_id>")
            return
        msg = await self._process_approval_decision(
            approval_id=apr_id, approve=True, user_id=user_id, chat_id=chat_id
        )
        await self.send_message(chat_id, msg)

    async def _cmd_deny(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, user_id, chat_id = await self._authorize_and_dedup(update, kind="cmd_deny")
        if not ok or chat_id is None or user_id is None:
            return
        apr_id = (context.args[0] if context.args else "").strip()
        if not apr_id and update.effective_message and update.effective_message.text:
            apr_id = update.effective_message.text.partition(" ")[2].strip()
        if not apr_id:
            await self.send_message(chat_id, "Usage: /deny <approval_id>")
            return
        msg = await self._process_approval_decision(
            approval_id=apr_id, approve=False, user_id=user_id, chat_id=chat_id
        )
        await self.send_message(chat_id, msg)

    async def _cmd_sendfile(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        ok, _uid, chat_id = await self._authorize_and_dedup(update, kind="cmd_sendfile")
        if not ok or chat_id is None:
            return
        path_arg = " ".join(context.args or []).strip()
        if not path_arg and update.effective_message and update.effective_message.text:
            path_arg = update.effective_message.text.partition(" ")[2].strip()
        if not path_arg:
            await self.send_message(chat_id, "Usage: /sendfile <relative_or_allowed_path>")
            return
        try:
            await self.send_document(chat_id, path_arg, caption=f"Document: {Path(path_arg).name}")
        except Exception as exc:
            await self.send_message(chat_id, f"Document delivery blocked/failed: {exc}")

    async def _cmd_emergency_stop(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        ok, user_id, chat_id = await self._authorize_and_dedup(update, kind="cmd_estop")
        if not ok or chat_id is None or user_id is None:
            return
        actor = f"telegram:{user_id}"
        cancelled = 0
        for tid, bg in list(self._active_remote_tasks.items()):
            if not bg.done():
                bg.cancel()
            if self._harness is not None:
                with suppress(Exception):
                    await self._harness.cancel_task(tid, actor=actor)
                    cancelled += 1
        denied = 0
        if self._permissions is not None:
            denied = await self._permissions.deny_all_pending(
                actor=actor, reason="Telegram emergency stop"
            )
        await self._audit_record(
            event_type="system.emergency_stop",
            actor=actor,
            severity="warning",
            summary="Emergency stop triggered via Telegram",
            details={"cancelled_tasks": cancelled, "denied_approvals": denied},
        )
        await self.send_message(
            chat_id,
            f"EMERGENCY STOP activated. Cancelled tasks={cancelled}, "
            f"denied pending approvals={denied}.",
        )

    async def _handle_callback_query(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        ok, user_id, chat_id = await self._authorize_and_dedup(update, kind="callback_query")
        query = update.callback_query
        if query is None:
            return
        if not ok or user_id is None or chat_id is None:
            with suppress(Exception):
                await query.answer("Unauthorized.", show_alert=True)
            return

        data = (query.data or "").strip()
        parts = data.split(":")
        result_text = "Unsupported action."
        if len(parts) == 4 and parts[0] == "apr" and parts[1] in {"1", "0"}:
            approve = parts[1] == "1"
            approval_id = parts[2]
            nonce = parts[3]
            result_text = await self._process_approval_decision(
                approval_id=approval_id,
                approve=approve,
                user_id=user_id,
                chat_id=chat_id,
                expected_nonce=nonce,
            )
            with suppress(Exception):
                await query.edit_message_reply_markup(reply_markup=None)
        elif len(parts) == 3 and parts[0] == "tsk" and parts[1] == "cancel":
            await self._cancel_task_by_id(task_id=parts[2], chat_id=chat_id, user_id=user_id)
            result_text = f"Cancel requested for {parts[2]}."
            with suppress(Exception):
                await query.edit_message_reply_markup(reply_markup=None)

        with suppress(Exception):
            await query.answer(result_text[:200])
        await self.send_message(chat_id, result_text)

    async def _handle_text_message(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        ok, user_id, chat_id = await self._authorize_and_dedup(update, kind="text")
        if not ok or user_id is None or chat_id is None or update.effective_message is None:
            return
        text = (update.effective_message.text or "").strip()
        if not text:
            return

        await self._event_bus.publish(
            topic="remote.message_received",
            source="telegram",
            payload={"user_id": user_id, "chat_id": chat_id, "kind": "text"},
        )
        if is_stop_or_cancel_phrase(text) and chat_id in self._chat_last_task:
            await self._cancel_task_by_id(
                task_id=self._chat_last_task[chat_id], chat_id=chat_id, user_id=user_id
            )
            return

        if self._handler is not None:
            reply = await self._handler(f"telegram:{chat_id}", text)
            await self.send_message(chat_id, reply)

    async def _handle_voice_message(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        ok, user_id, chat_id = await self._authorize_and_dedup(update, kind="voice")
        if not ok or user_id is None or chat_id is None or update.effective_message is None:
            return
        if self._voice is None:
            await self.send_message(chat_id, "Voice transcription engine is unavailable.")
            return

        msg = update.effective_message
        media = msg.voice or msg.audio
        if media is None:
            return

        max_bytes = self._settings.telegram_max_download_bytes
        declared_size = getattr(media, "file_size", None)
        if declared_size is not None and int(declared_size) > max_bytes:
            await self.send_message(
                chat_id,
                f"Voice file rejected: size {declared_size} bytes "
                f"exceeds limit ({max_bytes} bytes).",
            )
            return

        mime_type = (getattr(media, "mime_type", None) or "").lower().strip()
        if mime_type and mime_type not in _ALLOWED_VOICE_MIME_TYPES:
            await self.send_message(chat_id, f"Rejected unsupported voice MIME type '{mime_type}'.")
            return

        ext = Path(getattr(media, "file_name", None) or "voice.ogg").suffix.lower() or ".ogg"
        if ext not in self._settings.telegram_download_extensions:
            await self.send_message(chat_id, f"Rejected unsupported audio extension '{ext}'.")
            return

        bot = self.bot
        if bot is None:
            await self.send_message(chat_id, "Telegram bot client unavailable.")
            return

        try:
            tg_file = await bot.get_file(media.file_id)
            raw_ba = await tg_file.download_as_bytearray()
            audio_bytes = bytes(raw_ba)
            if not audio_bytes or len(audio_bytes) > max_bytes:
                raise ValueError(
                    f"Voice audio size ({len(audio_bytes)} bytes) outside allowed bounds."
                )

            pcm16 = await asyncio.to_thread(decode_audio_bytes_to_pcm16, audio_bytes, ext=ext)
            if not self._settings.jarvis_voice_retain_audio:
                del audio_bytes
            transcript, lang, _prob, _stt_ms = await self._voice.transcribe_pcm16(
                pcm16, source="telegram_voice"
            )
        except Exception as exc:
            await self.send_message(chat_id, f"Voice transcription failed: {exc}")
            return

        if not transcript:
            await self.send_message(chat_id, "Could not transcribe any speech from voice message.")
            return

        await self._audit_record(
            event_type="remote.voice_transcribed",
            actor=f"telegram:{user_id}",
            summary=f"Transcribed Telegram voice message ({lang})",
            details={"chat_id": chat_id, "language": lang, "chars": len(transcript)},
        )

        if is_stop_or_cancel_phrase(transcript) and chat_id in self._chat_last_task:
            await self.send_message(chat_id, f"Transcript ({lang}): {transcript}")
            await self._cancel_task_by_id(
                task_id=self._chat_last_task[chat_id], chat_id=chat_id, user_id=user_id
            )
            return

        if self._handler is not None:
            reply = await self._handler(f"telegram:{chat_id}", transcript)
            await self.send_message(chat_id, f"Transcript ({lang}): {transcript}\n\n{reply}")
            if self._voice is not None and reply:
                with suppress(Exception):
                    b64_audio, _mime = await self._voice.synthesize_reply_audio(reply)
                    if b64_audio:
                        audio_raw = base64.b64decode(b64_audio)
                        bot = self.bot
                        if bot is not None:
                            await self._pace_outbound()
                            await bot.send_voice(
                                chat_id=chat_id,
                                voice=io.BytesIO(audio_raw),
                                filename="jarvis-reply.wav",
                            )
        else:
            await self.send_message(chat_id, f"Transcript ({lang}): {transcript}")

    async def _handle_document_message(
        self, update: Update, _context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        ok, user_id, chat_id = await self._authorize_and_dedup(update, kind="document")
        if not ok or user_id is None or chat_id is None or update.effective_message is None:
            return
        doc = update.effective_message.document
        if doc is None:
            return

        bot = self.bot
        if bot is None:
            return

        max_bytes = self._settings.telegram_max_download_bytes
        if doc.file_size is not None and int(doc.file_size) > max_bytes:
            await self.send_message(
                chat_id,
                f"Rejected file '{doc.file_name}': {doc.file_size} bytes "
                f"exceeds {max_bytes} byte limit.",
            )
            return

        pre_ext = Path(
            _sanitize_filename(doc.file_name or "document", default_ext="")
        ).suffix.lower()
        if pre_ext not in self._settings.telegram_download_extensions:
            await self.send_message(
                chat_id,
                f"Document rejected: extension '{pre_ext or '<none>'}' is not allowed.",
            )
            return
        if doc.mime_type and doc.mime_type.lower() not in _ALLOWED_DOCUMENT_MIME_TYPES:
            await self.send_message(
                chat_id,
                f"Document rejected: unsupported MIME type '{doc.mime_type}'.",
            )
            return

        try:
            tg_file = await bot.get_file(doc.file_id)
            data = bytes(await tg_file.download_as_bytearray())
            saved = await self.verify_and_save_incoming_document(
                filename=doc.file_name or "document.txt",
                mime_type=doc.mime_type,
                declared_size=doc.file_size,
                data=data,
            )
        except Exception as exc:
            await self._audit_record(
                event_type="remote.document_rejected",
                actor=f"telegram:{user_id}",
                severity="warning",
                summary=f"Rejected Telegram document upload: {exc}",
                details={"file_name": doc.file_name, "mime_type": doc.mime_type},
            )
            await self.send_message(chat_id, f"Document rejected: {exc}")
            return

        await self._audit_record(
            event_type="remote.document_received",
            actor=f"telegram:{user_id}",
            summary=f"Saved verified Telegram document '{saved.name}'",
            details={"path": str(saved), "size_bytes": len(data)},
        )
        caption = (update.effective_message.caption or "").strip()
        if caption and self._handler is not None:
            reply = await self._handler(
                f"telegram:{chat_id}",
                f"User uploaded verified document saved at '{saved}'. User note: {caption}",
            )
            await self.send_message(chat_id, f"Saved document: {saved.name}\n\n{reply}")
        else:
            await self.send_message(
                chat_id,
                f"Verified and saved document: {saved.name} ({len(data)} bytes).",
            )
