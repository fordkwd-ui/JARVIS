"""Proactive monitoring, reminder, and scheduling tools registered in ToolRegistry."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

import httpx
from pydantic import BaseModel, Field

from backend.app.events import EventBus
from backend.core.permissions import RiskLevel
from backend.core.tools import (
    GenericToolOutput,
    SideEffectClass,
    ToolContext,
    ToolDefinition,
    ToolRegistry,
)
from backend.storage.audit import AuditMonitor
from backend.storage.database import DatabaseManager


class SystemHealthInput(BaseModel):
    cpu_warn: float = Field(default=90.0, ge=1.0, le=100.0)
    memory_warn: float = Field(default=90.0, ge=1.0, le=100.0)
    disk_warn: float = Field(default=95.0, ge=1.0, le=100.0)


class WebsiteUptimeInput(BaseModel):
    url: str = Field(min_length=8)
    timeout_seconds: float = Field(default=5.0, ge=1.0, le=30.0)


class ProjectStatusCheckInput(BaseModel):
    project_id: str | None = None


class ReminderInput(BaseModel):
    message: str = Field(min_length=1)
    title: str = "JARVIS Reminder"


def register_scheduler_tools(
    registry: ToolRegistry,
    *,
    db: DatabaseManager,
    audit: AuditMonitor,
    event_bus: EventBus,
) -> None:
    """Register zero-AI-cost deterministic monitoring and reminder tools."""

    async def handle_system_health(args: SystemHealthInput, _ctx: ToolContext) -> dict[str, Any]:
        tel = audit.collect_system_telemetry()
        alerts: list[str] = []
        if tel.cpu_percent >= args.cpu_warn:
            alerts.append(f"CPU {tel.cpu_percent:.1f}% >= {args.cpu_warn:.1f}%")
        if tel.memory_percent >= args.memory_warn:
            alerts.append(f"Memory {tel.memory_percent:.1f}% >= {args.memory_warn:.1f}%")
        if tel.disk_percent >= args.disk_warn:
            alerts.append(f"Disk {tel.disk_percent:.1f}% >= {args.disk_warn:.1f}%")
        return {
            "cpu_percent": tel.cpu_percent,
            "memory_percent": tel.memory_percent,
            "disk_percent": tel.disk_percent,
            "process_rss_mb": tel.process_rss_mb,
            "alerts": alerts,
            "healthy": len(alerts) == 0,
            "collected_at_utc": tel.collected_at_utc,
        }

    async def handle_website_uptime(args: WebsiteUptimeInput, _ctx: ToolContext) -> dict[str, Any]:
        url = args.url.strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            raise ValueError("URL must start with http:// or https://.")
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(timeout=args.timeout_seconds, follow_redirects=True) as cl:
                resp = await cl.get(url)
            available = resp.status_code < 400
            return {
                "url": str(resp.url),
                "available": available,
                "status_code": resp.status_code,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "checked_at_utc": datetime.now(UTC).isoformat(),
            }
        except httpx.HTTPError as exc:
            return {
                "url": url,
                "available": False,
                "status_code": None,
                "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                "error": str(exc),
                "checked_at_utc": datetime.now(UTC).isoformat(),
            }

    async def handle_project_status(
        args: ProjectStatusCheckInput, _ctx: ToolContext
    ) -> dict[str, Any]:
        if args.project_id:
            projects = await db.fetch_all(
                "SELECT id, name, root_path, updated_at FROM dev_projects WHERE id = ?",
                (args.project_id,),
            )
        else:
            projects = await db.fetch_all(
                "SELECT id, name, root_path, updated_at "
                "FROM dev_projects ORDER BY updated_at DESC LIMIT 10"
            )
        failed_tasks = await db.fetch_all(
            "SELECT id, objective, status, updated_at FROM tasks WHERE status = 'failed' LIMIT 10"
        )
        return {
            "project_count": len(projects),
            "projects": projects,
            "failed_tasks_count": len(failed_tasks),
            "failed_tasks": failed_tasks,
            "healthy": len(failed_tasks) == 0,
        }

    async def handle_reminder(args: ReminderInput, ctx: ToolContext) -> dict[str, Any]:
        now_iso = datetime.now(UTC).isoformat()
        payload = {
            "title": args.title,
            "message": args.message,
            "actor": ctx.actor,
            "sent_at_utc": now_iso,
        }
        await event_bus.publish(topic="scheduler.reminder", source="scheduler", payload=payload)
        await audit.record(
            event_type="scheduler.reminder_delivered",
            subsystem="scheduler",
            actor=ctx.actor,
            summary=f"Reminder: {args.message}",
            details=payload,
        )
        return {"delivered": True, **payload}

    defs = [
        ToolDefinition(
            name="monitor.system_health",
            description="Deterministically check CPU, RAM, and disk thresholds.",
            category="scheduler",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=SystemHealthInput,
            output_model=GenericToolOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_system_health,
        ),
        ToolDefinition(
            name="monitor.website_uptime",
            description="Deterministically check HTTP availability and latency of a website.",
            category="scheduler",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=WebsiteUptimeInput,
            output_model=GenericToolOutput,
            timeout_seconds=20.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_website_uptime,
        ),
        ToolDefinition(
            name="monitor.project_status",
            description="Inspect registered project and failed-task status deterministically.",
            category="scheduler",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=ProjectStatusCheckInput,
            output_model=GenericToolOutput,
            timeout_seconds=15.0,
            side_effect=SideEffectClass.READ_ONLY,
            handler=handle_project_status,
        ),
        ToolDefinition(
            name="notify.reminder",
            description="Deliver a reminder notification event cleanly.",
            category="scheduler",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=ReminderInput,
            output_model=GenericToolOutput,
            timeout_seconds=10.0,
            side_effect=SideEffectClass.IDEMPOTENT_WRITE,
            handler=handle_reminder,
        ),
    ]
    for definition in defs:
        registry.register(definition)
