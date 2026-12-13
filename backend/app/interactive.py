"""Interactive user-session agent for Windows logon voice & unlocked desktop control."""

from __future__ import annotations

import asyncio
import signal
from contextlib import suppress

import httpx
import structlog

from backend.app.config import Settings
from backend.app.events import EventBus
from backend.app.logging import configure_logging
from backend.app.runtime import DuplicateInstanceError, SingleInstanceLock
from backend.automation.windows_desktop import WindowsDesktopManager
from backend.core.permissions import PermissionEngine
from backend.integrations.voice import VoiceService
from backend.security.credentials import SecretRegistry, WindowsCredentialStore
from backend.storage.audit import AuditMonitor
from backend.storage.database import DatabaseManager

logger = structlog.get_logger(__name__)


async def run_interactive_agent(
    settings: Settings,
    *,
    stop_event: asyncio.Event | None = None,
) -> int:
    """Run local microphone/voice capture only in an unlocked interactive user session."""
    settings.ensure_directories()
    configure_logging(
        level=settings.jarvis_log_level,
        json_logs=settings.jarvis_log_json,
        log_dir=settings.jarvis_log_dir,
        log_filename="jarvis_interactive.log",
        max_bytes=settings.jarvis_log_max_bytes,
        backup_count=settings.jarvis_log_backup_count,
    )

    stop = stop_event or asyncio.Event()
    lock = SingleInstanceLock(settings.jarvis_data_dir, name="jarvis_interactive")
    lock.acquire()

    win_store = WindowsCredentialStore()
    secrets = SecretRegistry(win_store) if win_store.available else None
    api_token = settings.jarvis_api_token.strip()
    if not api_token and secrets is not None:
        api_token, _ = secrets.resolve("jarvis_api_token", "")

    event_bus = EventBus()
    db = DatabaseManager(settings.jarvis_db_path, backup_dir=settings.jarvis_backup_dir)
    audit = AuditMonitor(db, event_bus, data_dir=str(settings.jarvis_data_dir))
    permissions = PermissionEngine(settings, db, event_bus, audit)
    desktop = WindowsDesktopManager(settings, permissions)
    voice = VoiceService(settings, event_bus=event_bus, audit=audit)
    base_url = f"http://127.0.0.1:{settings.jarvis_port}"

    async with httpx.AsyncClient(timeout=settings.jarvis_request_timeout_seconds) as client:

        def _headers() -> dict[str, str]:
            hdrs = {"Content-Type": "application/json"}
            if api_token:
                hdrs["Authorization"] = f"Bearer {api_token}"
            return hdrs

        async def _on_command(
            session_id: str, text: str, request_id: str
        ) -> tuple[str, str | None]:
            try:
                resp = await client.post(
                    f"{base_url}/api/v1/chat",
                    headers=_headers(),
                    json={
                        "request_id": request_id,
                        "message": text,
                        "session_id": session_id,
                        "actor": "voice",
                    },
                )
                resp.raise_for_status()
                return str(resp.json().get("reply") or ""), None
            except Exception as exc:
                return f"Unable to reach JARVIS backend: {exc}", None

        async def _on_cancel(request_id: str | None, task_id: str | None) -> None:
            if request_id:
                with suppress(Exception):
                    await client.post(
                        f"{base_url}/api/v1/chat/cancel/{request_id}", headers=_headers()
                    )
            if task_id:
                with suppress(Exception):
                    await client.post(
                        f"{base_url}/api/v1/tasks/{task_id}/cancel",
                        headers=_headers(),
                        json={"actor": "voice"},
                    )

        voice.set_handlers(on_command=_on_command, on_cancel=_on_cancel)

        try:
            voice_started = False
            while not stop.is_set():
                # Never attempt GUI or mic capture while desktop is locked or non-interactive
                desktop_ok, detail = desktop.check_interactive_desktop()
                backend_ok = False
                try:
                    r = await client.get(f"{base_url}/health/ready", timeout=3.0)
                    backend_ok = r.status_code == 200
                except httpx.HTTPError:
                    backend_ok = False

                if desktop_ok and backend_ok and settings.jarvis_voice_enabled:
                    if not voice_started:
                        try:
                            await voice.start_listening()
                            voice_started = True
                            logger.info("interactive_agent.voice_started")
                        except Exception as exc:
                            logger.warning("interactive_agent.voice_start_failed", error=str(exc))
                else:
                    if voice_started:
                        await voice.stop_listening()
                        voice_started = False
                        logger.info(
                            "interactive_agent.paused",
                            desktop_ok=desktop_ok,
                            backend_ok=backend_ok,
                            detail=detail,
                        )
                with suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=5.0)
            return 0
        finally:
            await voice.stop()
            lock.release()


def main() -> int:
    settings = Settings()
    stop_event = asyncio.Event()

    async def _runner() -> int:
        loop = asyncio.get_running_loop()
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                with suppress(NotImplementedError):
                    loop.add_signal_handler(sig, stop_event.set)
        return await run_interactive_agent(settings, stop_event=stop_event)

    try:
        return asyncio.run(_runner())
    except DuplicateInstanceError as exc:
        logger.error("interactive_agent.duplicate_instance", error=str(exc))
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
