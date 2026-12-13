"""Dependency injection container wiring all 14 JARVIS subsystems and security layer."""

from __future__ import annotations

import asyncio
import gc
import os
import time
from contextlib import suppress
from dataclasses import dataclass, field

import psutil
import structlog

from backend.ai.manager import CloudAIManager
from backend.ai.usage import AIUsageTracker
from backend.app.config import Settings
from backend.app.events import EventBus
from backend.app.runtime import SingleInstanceLock
from backend.automation.browser import BrowserAutomation, register_browser_tools
from backend.automation.windows import WindowsAutomation, register_windows_tools
from backend.core.harness import AgentHarness
from backend.core.orchestrator import Orchestrator
from backend.core.permissions import PermissionEngine
from backend.core.planner import TaskPlanner
from backend.core.tools import ToolRegistry, register_core_tools
from backend.dev.agent import SoftwareDevAgent
from backend.dev.tools import register_dev_tools
from backend.integrations.gateway import UnifiedGateway
from backend.integrations.hermes import HermesAdapter
from backend.integrations.netbird import NetBirdRemoteManager
from backend.integrations.notifications import NotificationService
from backend.integrations.tailscale import TailscaleRemoteManager
from backend.integrations.telegram import TelegramRemoteAdapter
from backend.integrations.voice import VoiceService
from backend.office.agent import OfficeProductivityAgent
from backend.office.documents import OfficeDocumentEngine
from backend.office.google_workspace import GoogleWorkspaceClient
from backend.office.privacy import ConfidentialRecordGuard
from backend.office.tools import register_office_tools
from backend.scheduler.service import TaskSchedulerService
from backend.scheduler.tools import register_scheduler_tools
from backend.security.credentials import (
    CredentialStore,
    InMemoryCredentialStore,
    SecretRegistry,
    WindowsCredentialStore,
)
from backend.security.egress import CloudEgressGuard
from backend.storage.audit import AuditMonitor
from backend.storage.database import DatabaseManager
from backend.storage.memory import MemoryStore


@dataclass
class AppContainer:
    settings: Settings
    event_bus: EventBus
    db: DatabaseManager
    memory: MemoryStore
    audit: AuditMonitor
    secrets: SecretRegistry
    egress_guard: CloudEgressGuard
    usage_tracker: AIUsageTracker
    ai_manager: CloudAIManager
    hermes: HermesAdapter
    permissions: PermissionEngine
    tools: ToolRegistry
    windows: WindowsAutomation
    browser: BrowserAutomation
    voice: VoiceService
    planner: TaskPlanner
    harness: AgentHarness
    dev_agent: SoftwareDevAgent
    office_docs: OfficeDocumentEngine
    google_workspace: GoogleWorkspaceClient
    office: OfficeProductivityAgent
    orchestrator: Orchestrator
    scheduler: TaskSchedulerService
    netbird: NetBirdRemoteManager
    tailscale: TailscaleRemoteManager
    telegram: TelegramRemoteAdapter
    notifications: NotificationService
    gateway: UnifiedGateway
    _maintenance_task: asyncio.Task[None] | None = field(default=None, init=False, repr=False)
    _instance_lock: SingleInstanceLock | None = field(default=None, init=False, repr=False)
    _stop_maintenance: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)

    @classmethod
    def build(
        cls,
        settings: Settings,
        *,
        credential_store: CredentialStore | None = None,
    ) -> AppContainer:
        settings.ensure_directories()
        if credential_store is not None:
            resolved_store = credential_store
        elif settings.jarvis_use_windows_credential_manager:
            win_store = WindowsCredentialStore()
            resolved_store = win_store if win_store.available else InMemoryCredentialStore()
        else:
            resolved_store = InMemoryCredentialStore()

        secrets = SecretRegistry(resolved_store)
        event_bus = EventBus()
        db = DatabaseManager(
            settings.jarvis_db_path,
            backup_dir=settings.jarvis_backup_dir,
            backup_retain_count=settings.jarvis_backup_retain_count,
        )
        memory = MemoryStore(db, secrets=secrets)
        audit = AuditMonitor(db, event_bus, data_dir=str(settings.jarvis_data_dir))
        permissions = PermissionEngine(settings, db, event_bus, audit)
        egress_guard = CloudEgressGuard(
            enabled=settings.jarvis_block_sensitive_cloud_egress,
            permissions=permissions,
            secrets=secrets,
        )
        usage_tracker = AIUsageTracker(db)
        ai_manager = CloudAIManager(
            settings,
            event_bus,
            secrets=secrets,
            egress_guard=egress_guard,
            usage_tracker=usage_tracker,
        )

        # Resolve non-AI integration secrets cleanly through SecretRegistry
        hermes_key, _ = secrets.resolve("hermes_api_key", settings.hermes_api_key)
        tg_token, _ = secrets.resolve("telegram_bot_token", settings.telegram_bot_token)
        api_token, _ = secrets.resolve("jarvis_api_token", settings.jarvis_api_token)
        netbird_key, _ = secrets.resolve("netbird_setup_key", settings.netbird_setup_key)
        effective_settings = settings.model_copy(
            update={
                "hermes_api_key": hermes_key,
                "telegram_bot_token": tg_token,
                "jarvis_api_token": api_token,
                "netbird_setup_key": netbird_key,
            }
        )

        hermes = HermesAdapter(effective_settings, event_bus)
        tools = ToolRegistry(permissions, event_bus, audit, db=db, secrets=secrets)
        windows = WindowsAutomation(effective_settings, permissions)
        browser = BrowserAutomation(
            effective_settings,
            permissions=permissions,
            ai_manager=ai_manager,
            audit=audit,
        )
        voice = VoiceService(effective_settings, event_bus=event_bus, audit=audit)

        register_core_tools(tools, permissions=permissions, memory=memory, audit=audit)
        register_windows_tools(tools, windows)
        register_browser_tools(tools, browser)

        planner = TaskPlanner(
            db,
            ai_manager,
            tools,
            event_bus,
            audit,
            memory=memory,
            max_concurrent_tasks=effective_settings.jarvis_max_concurrent_tasks,
        )
        dev_agent = SoftwareDevAgent(
            settings=effective_settings,
            db=db,
            memory=memory,
            permissions=permissions,
            ai_manager=ai_manager,
            egress_guard=egress_guard,
            secrets=secrets,
            planner=planner,
            audit=audit,
            event_bus=event_bus,
        )
        register_dev_tools(tools, dev_agent)
        office_docs = OfficeDocumentEngine(effective_settings, permissions)
        privacy_guard = ConfidentialRecordGuard(
            permissions=permissions,
            egress_guard=egress_guard,
        )
        google_workspace = GoogleWorkspaceClient(
            settings=effective_settings,
            secrets=secrets,
            permissions=permissions,
            privacy_guard=privacy_guard,
        )
        office = OfficeProductivityAgent(
            settings=effective_settings,
            db=db,
            memory=memory,
            ai_manager=ai_manager,
            documents=office_docs,
            privacy_guard=privacy_guard,
            google=google_workspace,
            audit=audit,
            event_bus=event_bus,
        )
        register_office_tools(tools, office, google_workspace)
        harness = AgentHarness(
            db=db,
            planner=planner,
            hermes=hermes,
            memory=memory,
            tools=tools,
            permissions=permissions,
            audit=audit,
            event_bus=event_bus,
        )
        orchestrator = Orchestrator(
            memory=memory,
            ai_manager=ai_manager,
            hermes=hermes,
            tools=tools,
            audit=audit,
            event_bus=event_bus,
            secrets=secrets,
        )
        scheduler = TaskSchedulerService(
            settings=effective_settings,
            db=db,
            tools=tools,
            orchestrator=orchestrator,
            audit=audit,
            event_bus=event_bus,
        )
        register_scheduler_tools(tools, db=db, audit=audit, event_bus=event_bus)
        netbird = NetBirdRemoteManager(
            effective_settings, db=db, audit=audit, event_bus=event_bus
        )
        tailscale = TailscaleRemoteManager(effective_settings, audit=audit, event_bus=event_bus)
        notifications = NotificationService(effective_settings, db, event_bus)
        gateway = UnifiedGateway(db=db, orchestrator=orchestrator, audit=audit)
        telegram = TelegramRemoteAdapter(
            effective_settings,
            event_bus,
            audit,
            db=db,
            permissions=permissions,
            planner=planner,
            harness=harness,
            voice=voice,
            ai_manager=ai_manager,
            scheduler=scheduler,
            secrets=secrets,
            tailscale=tailscale,
            netbird=netbird,
            gateway=gateway,
            tools=tools,
            memory=memory,
        )
        notifications.attach_telegram(telegram)

        async def _telegram_handler(session_id: str, text: str) -> str:
            actor = session_id if session_id.startswith("telegram:") else "telegram"
            res = await gateway.dispatch_command(
                channel="telegram",
                session_id=session_id,
                actor=actor,
                message=text,
                shared_context_session=session_id,
            )
            return str(res.get("reply") or "")

        telegram.set_message_handler(_telegram_handler)

        async def _voice_command_handler(
            session_id: str, text: str, request_id: str
        ) -> tuple[str, str | None]:
            channel = "local_voice" if session_id.startswith("voice") else "remote_voice"
            res = await gateway.dispatch_command(
                channel=channel,
                session_id=session_id,
                actor="voice",
                message=text,
                idempotency_key=f"voice:{request_id}",
                shared_context_session=session_id,
            )
            return str(res.get("reply") or ""), None

        async def _voice_cancel_handler(request_id: str | None, task_id: str | None) -> None:
            if request_id:
                ai_manager.cancel_request(request_id)
            if task_id:
                await harness.cancel_task(task_id, actor="voice")

        voice.set_handlers(on_command=_voice_command_handler, on_cancel=_voice_cancel_handler)

        return cls(
            settings=effective_settings,
            event_bus=event_bus,
            db=db,
            memory=memory,
            audit=audit,
            secrets=secrets,
            egress_guard=egress_guard,
            usage_tracker=usage_tracker,
            ai_manager=ai_manager,
            hermes=hermes,
            permissions=permissions,
            tools=tools,
            windows=windows,
            browser=browser,
            voice=voice,
            planner=planner,
            harness=harness,
            dev_agent=dev_agent,
            office_docs=office_docs,
            google_workspace=google_workspace,
            office=office,
            orchestrator=orchestrator,
            scheduler=scheduler,
            netbird=netbird,
            tailscale=tailscale,
            telegram=telegram,
            notifications=notifications,
            gateway=gateway,
        )

    async def startup(self) -> None:
        if self.settings.jarvis_enforce_single_instance and self._instance_lock is None:
            lock = SingleInstanceLock(
                self.settings.jarvis_data_dir,
                name=f"jarvis_{self.settings.jarvis_runtime_role}",
            )
            lock.acquire()
            self._instance_lock = lock

        await self.db.initialize()
        await self.gateway.load_revoked_sessions()
        recovered = await self.planner.recover_interrupted_tasks()
        await self.scheduler.start()
        await self.netbird.validate_startup_security()
        await self.netbird.start_monitor()
        await self.tailscale.validate_startup_security()
        await self.notifications.start()
        await self.telegram.start()
        if recovered > 0:
            await self.notifications.emit(
                category="system_recovery",
                title="JARVIS Recovered From Unclean Shutdown",
                message=f"Marked {recovered} interrupted task(s) for safe owner inspection.",
                priority="high",
                dedup_key="startup:recovered",
            )
        if self.settings.jarvis_runtime_role != "background_service":
            await self.voice.start()
        self._stop_maintenance.clear()
        if self._maintenance_task is None or self._maintenance_task.done():
            self._maintenance_task = asyncio.create_task(
                self._maintenance_loop(), name="jarvis-maintenance"
            )
        await self.audit.record(
            event_type="system.startup",
            subsystem="container",
            summary="JARVIS backend started",
            details={
                "environment": self.settings.jarvis_environment,
                "runtime_role": self.settings.jarvis_runtime_role,
                "allow_paid_models": self.settings.jarvis_allow_paid_models,
                "tools_registered": len(self.tools.list_tools()),
                "credential_backend": self.secrets.store.backend_name,
                "interrupted_tasks_recovered": recovered,
            },
        )

    async def _maintenance_loop(self) -> None:
        """Unload idle browsers, enforce soft memory budget, and run periodic backups."""
        last_backup_mono = time.monotonic()
        proc = psutil.Process(os.getpid())
        log = structlog.get_logger(__name__)
        while not self._stop_maintenance.is_set():
            try:
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._stop_maintenance.wait(),
                        timeout=self.settings.jarvis_maintenance_interval_seconds,
                    )
                if self._stop_maintenance.is_set():
                    break

                unloaded = await self.browser.unload_idle_sessions()
                if unloaded:
                    log.info("maintenance.browser_sessions_unloaded", count=unloaded)

                rss_mb = proc.memory_info().rss / (1024 * 1024)
                if rss_mb > self.settings.jarvis_memory_soft_limit_mb:
                    await self.browser.unload_idle_sessions(max_idle_seconds=0.0)
                    gc.collect()
                    await self.audit.record(
                        event_type="system.memory_soft_limit_exceeded",
                        subsystem="maintenance",
                        severity="warning",
                        summary=f"Process RSS {rss_mb:.1f} MB exceeded soft limit",
                        details={
                            "rss_mb": round(rss_mb, 2),
                            "soft_limit_mb": self.settings.jarvis_memory_soft_limit_mb,
                        },
                    )
                await self.notifications.check_system_health_warnings(
                    self.audit.collect_system_telemetry()
                )

                now_mono = time.monotonic()
                if (now_mono - last_backup_mono) >= self.settings.jarvis_db_backup_interval_seconds:
                    last_backup_mono = now_mono
                    await self.db.create_backup(label="scheduled")
                    await self.memory.apply_retention(
                        memory_days=self.settings.jarvis_memory_retention_days,
                        turn_days=self.settings.jarvis_turn_retention_days,
                        audit_days=self.settings.jarvis_audit_retention_days,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("maintenance.loop_error", error=str(exc))

    async def shutdown(self) -> None:
        self._stop_maintenance.set()
        if self._maintenance_task is not None:
            self._maintenance_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._maintenance_task
            self._maintenance_task = None
        await self.audit.record(
            event_type="system.shutdown",
            subsystem="container",
            summary="JARVIS backend shutting down gracefully",
        )
        await self.voice.stop()
        await self.telegram.stop()
        await self.notifications.stop()
        await self.netbird.stop_monitor()
        await self.scheduler.stop()
        await self.browser.close_all()
        await self.hermes.close()
        await self.ai_manager.close()
        await self.db.close()
        if self._instance_lock is not None:
            self._instance_lock.release()
            self._instance_lock = None

    async def emergency_stop(self, *, actor: str = "owner") -> dict[str, object]:
        """Immediately halt all active AI requests, voice, tasks, jobs, and pending approvals."""
        from backend.core.planner import TaskStatus

        cancelled_ai = 0
        for req_id in list(getattr(self.ai_manager, "_active_requests", {}).keys()):
            if self.ai_manager.cancel_request(req_id):
                cancelled_ai += 1

        self.voice.stop_speaking()
        await self.voice.stop_listening()

        cancelled_tasks = 0
        tasks = await self.planner.list_tasks(limit=100)
        for task in tasks:
            if task.status in {
                TaskStatus.QUEUED,
                TaskStatus.PLANNING,
                TaskStatus.EXECUTING,
                TaskStatus.AWAITING_APPROVAL,
            }:
                await self.harness.cancel_task(task.id, actor=actor)
                cancelled_tasks += 1

        cancelled_jobs = 0
        for job_id in list(getattr(self.scheduler, "_running_tasks", {}).keys()):
            await self.scheduler.cancel_job_run(job_id, disable=False)
            cancelled_jobs += 1

        for tg_task in list(self.telegram._active_remote_tasks.values()):
            if not tg_task.done():
                tg_task.cancel()

        denied_approvals = await self.permissions.deny_all_pending(
            actor=actor, reason="Emergency stop triggered"
        )
        summary = {
            "emergency_stop": True,
            "actor": actor,
            "cancelled_ai_requests": cancelled_ai,
            "cancelled_tasks": cancelled_tasks,
            "cancelled_scheduler_jobs": cancelled_jobs,
            "denied_pending_approvals": denied_approvals,
        }
        await self.audit.record(
            event_type="system.emergency_stop",
            subsystem="security",
            actor=actor,
            severity="warning",
            summary="Emergency stop activated across all JARVIS subsystems",
            details=summary,
        )
        await self.event_bus.publish(
            topic="system.emergency_stop",
            source="security",
            payload=summary,
        )
        return summary
