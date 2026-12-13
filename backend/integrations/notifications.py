"""Central Proactive Notification Service across Dashboard WebSocket and Telegram."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal
from zoneinfo import ZoneInfo

import structlog

from backend.app.config import Settings
from backend.app.events import EventBus, EventEnvelope
from backend.storage.audit import SystemTelemetry
from backend.storage.database import DatabaseManager

if TYPE_CHECKING:
    from backend.integrations.telegram import TelegramRemoteAdapter

logger = structlog.get_logger(__name__)

NotificationPriority = Literal["low", "normal", "high", "critical"]


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class NotificationService:
    """Proactive alert router with deduplication, priorities, quiet hours, and persistence."""

    def __init__(
        self,
        settings: Settings,
        db: DatabaseManager,
        event_bus: EventBus,
        *,
        telegram: TelegramRemoteAdapter | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._event_bus = event_bus
        self._telegram = telegram
        self._recent_dedup: dict[str, float] = {}
        self._sub_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._quiet_start: int | None = settings.jarvis_notify_quiet_start_hour
        self._quiet_end: int | None = settings.jarvis_notify_quiet_end_hour
        self._muted_categories: set[str] = set()

    def attach_telegram(self, telegram: TelegramRemoteAdapter) -> None:
        self._telegram = telegram

    def _in_quiet_hours(self) -> bool:
        if self._quiet_start is None or self._quiet_end is None:
            return False
        tz = ZoneInfo(self._settings.jarvis_timezone)
        hour = datetime.now(tz).hour
        if self._quiet_start <= self._quiet_end:
            return self._quiet_start <= hour < self._quiet_end
        return hour >= self._quiet_start or hour < self._quiet_end

    async def start(self) -> None:
        if not self._settings.jarvis_notifications_enabled:
            return
        await self._load_preferences()
        if self._sub_task is not None and not self._sub_task.done():
            return
        self._stop_event.clear()
        self._sub_task = asyncio.create_task(self._event_loop(), name="jarvis-notifications")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._sub_task is not None:
            self._sub_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._sub_task
            self._sub_task = None

    async def _load_preferences(self) -> None:
        rows = await self._db.fetch_all("SELECT key, value_json FROM notification_preferences")
        for row in rows:
            with suppress(Exception):
                val = json.loads(row["value_json"])
                if row["key"] == "quiet_start_hour":
                    self._quiet_start = val
                elif row["key"] == "quiet_end_hour":
                    self._quiet_end = val
                elif row["key"] == "muted_categories" and isinstance(val, list):
                    self._muted_categories = {str(x) for x in val}

    def get_preferences(self) -> dict[str, Any]:
        return {
            "enabled": self._settings.jarvis_notifications_enabled,
            "quiet_start_hour": self._quiet_start,
            "quiet_end_hour": self._quiet_end,
            "muted_categories": sorted(self._muted_categories),
            "cpu_threshold_percent": self._settings.jarvis_notify_cpu_threshold_percent,
            "ram_threshold_percent": self._settings.jarvis_notify_ram_threshold_percent,
            "disk_threshold_percent": self._settings.jarvis_notify_disk_threshold_percent,
            "dedup_window_seconds": self._settings.jarvis_notify_dedup_window_seconds,
        }

    async def update_preferences(
        self,
        *,
        quiet_start_hour: int | None = None,
        quiet_end_hour: int | None = None,
        muted_categories: list[str] | None = None,
    ) -> dict[str, Any]:
        now = _utc_now_iso()
        if quiet_start_hour is not None or quiet_end_hour is not None:
            self._quiet_start = quiet_start_hour
            self._quiet_end = quiet_end_hour
            sql = (
                "INSERT OR REPLACE INTO notification_preferences "
                "(key, value_json, updated_at) VALUES (?, ?, ?)"
            )
            await self._db.execute(
                sql,
                ("quiet_start_hour", json.dumps(quiet_start_hour), now),
            )
            await self._db.execute(
                sql,
                ("quiet_end_hour", json.dumps(quiet_end_hour), now),
            )
        if muted_categories is not None:
            self._muted_categories = {c.strip() for c in muted_categories if c.strip()}
            await self._db.execute(
                "INSERT OR REPLACE INTO notification_preferences "
                "(key, value_json, updated_at) VALUES (?, ?, ?)",
                ("muted_categories", json.dumps(sorted(self._muted_categories)), now),
            )
        return self.get_preferences()

    async def emit(
        self,
        *,
        category: str,
        title: str,
        message: str,
        priority: NotificationPriority = "normal",
        dedup_key: str | None = None,
        forward_telegram: bool = True,
    ) -> dict[str, Any] | None:
        if not self._settings.jarvis_notifications_enabled:
            return None
        if category in self._muted_categories and priority != "critical":
            return None

        now_mono = time.monotonic()
        if dedup_key:
            last_mono = self._recent_dedup.get(dedup_key)
            if (
                last_mono is not None
                and (now_mono - last_mono) < self._settings.jarvis_notify_dedup_window_seconds
            ):
                return None
            self._recent_dedup[dedup_key] = now_mono

        quiet_suppressed = (priority in {"low", "normal"}) and self._in_quiet_hours()
        notif_id = f"ntf_{uuid.uuid4().hex[:14]}"
        created_at = _utc_now_iso()

        delivered_ws = 0
        delivered_tg = 0
        channels = ["dashboard"]

        if not quiet_suppressed:
            await self._event_bus.publish(
                topic="notification.created",
                source="notification_service",
                payload={
                    "id": notif_id,
                    "category": category,
                    "priority": priority,
                    "title": title,
                    "message": message,
                    "created_at": created_at,
                },
            )
            delivered_ws = 1

            if (
                forward_telegram
                and self._telegram is not None
                and self._settings.telegram_enabled
                and self._settings.telegram_bot_token.strip()
            ):
                chats = self._telegram._target_chats_for_session(None)
                if chats:
                    channels.append("telegram")
                    prefix = f"[{priority.upper()}] {title}"
                    for cid in chats:
                        with suppress(Exception):
                            await self._telegram.enqueue_notification(
                                chat_id=cid,
                                kind="message",
                                text=f"{prefix}\n{message}",
                            )
                            delivered_tg += 1

        await self._db.execute(
            """
            INSERT INTO notifications (
                id, dedup_key, category, priority, title, message,
                channels_json, delivered_telegram, delivered_ws,
                suppressed_quiet_hours, acknowledged, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
            """,
            (
                notif_id,
                dedup_key,
                category,
                priority,
                title,
                message,
                json.dumps(channels),
                delivered_tg,
                delivered_ws,
                1 if quiet_suppressed else 0,
                created_at,
            ),
        )
        return {
            "id": notif_id,
            "category": category,
            "priority": priority,
            "title": title,
            "message": message,
            "suppressed_quiet_hours": quiet_suppressed,
            "created_at": created_at,
        }

    async def check_system_health_warnings(self, telemetry: SystemTelemetry) -> None:
        if telemetry.cpu_percent >= self._settings.jarvis_notify_cpu_threshold_percent:
            await self.emit(
                category="system_health",
                title="High CPU Utilization Warning",
                message=f"CPU usage reached {telemetry.cpu_percent:.1f}% on {telemetry.hostname}.",
                priority="high",
                dedup_key="health:cpu_high",
            )
        if telemetry.memory_percent >= self._settings.jarvis_notify_ram_threshold_percent:
            await self.emit(
                category="system_health",
                title="High RAM Utilization Warning",
                message=(
                    f"Memory usage is {telemetry.memory_percent:.1f}% "
                    f"({telemetry.memory_available_mb:.0f} MB free)."
                ),
                priority="high",
                dedup_key="health:ram_high",
            )
        if telemetry.disk_percent >= self._settings.jarvis_notify_disk_threshold_percent:
            await self.emit(
                category="system_health",
                title="Low Disk Space Warning",
                message=(
                    f"Disk usage is {telemetry.disk_percent:.1f}% "
                    f"({telemetry.disk_free_gb:.1f} GB free on {telemetry.disk_path})."
                ),
                priority="high",
                dedup_key="health:disk_high",
            )

    async def list_notifications(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = await self._db.fetch_all(
            "SELECT * FROM notifications ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        )
        return [dict(r) for r in rows]

    async def acknowledge(self, notification_id: str) -> bool:
        count = await self._db.execute(
            "UPDATE notifications SET acknowledged = 1 WHERE id = ?",
            (notification_id,),
        )
        return count > 0

    async def _event_loop(self) -> None:
        topics = {
            "security.",
            "system.",
            "scheduler.reminder",
            "network.",
            "ai.provider_",
            "ai.quota_",
        }
        async with self._event_bus.subscribe(topics) as queue:
            while not self._stop_event.is_set():
                try:
                    ev = await queue.get()
                    await self._handle_bus_event(ev)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("notifications.bus_error", error=str(exc))

    async def _handle_bus_event(self, ev: EventEnvelope) -> None:
        topic = ev.topic
        payload = ev.payload
        if topic.startswith("security."):
            await self.emit(
                category="security_alert",
                title=f"Security Event: {topic}",
                message=str(payload.get("summary") or payload.get("detail") or json.dumps(payload)),
                priority="critical",
                dedup_key=f"sec:{topic}",
            )
        elif topic == "system.memory_soft_limit_exceeded":
            await self.emit(
                category="system_health",
                title="JARVIS Process Memory Soft Limit",
                message=(
                    f"RSS {payload.get('rss_mb')} MB exceeded "
                    f"{payload.get('soft_limit_mb')} MB."
                ),
                priority="high",
                dedup_key="health:process_rss",
            )
        elif topic == "system.emergency_stop":
            await self.emit(
                category="security_alert",
                title="Emergency Stop Triggered",
                message=f"Triggered by {payload.get('actor', 'owner')}.",
                priority="critical",
                dedup_key=None,
            )
        elif topic == "network.netbird_disconnected":
            await self.emit(
                category="network",
                title="NetBird Mesh Disconnected",
                message=(
                    f"NetBird daemon disconnected ({payload.get('daemon_status')}). "
                    "Automatic reconnection scheduled."
                ),
                priority="high",
                dedup_key="network:netbird_down",
            )
        elif topic == "network.netbird_reconnected":
            await self.emit(
                category="network",
                title="NetBird Mesh Restored",
                message=f"Connected at {payload.get('private_ip')} ({payload.get('hostname')}).",
                priority="normal",
                dedup_key="network:netbird_up",
            )
        elif topic == "scheduler.reminder":
            await self.emit(
                category="reminder",
                title=str(payload.get("title") or "Scheduled Reminder"),
                message=str(payload.get("message") or json.dumps(payload)),
                priority="high",
                dedup_key=None,
            )
