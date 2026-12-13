"""System telemetry, subsystem inventory, and persistent audit log routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from backend.api.dependencies import get_container, verify_api_auth
from backend.app.container import AppContainer
from backend.core.permissions import is_privileged_process
from backend.storage.audit import AuditRecord, SystemTelemetry

router = APIRouter(prefix="/api/v1", tags=["system"], dependencies=[Depends(verify_api_auth)])


@router.get("/system/telemetry", response_model=SystemTelemetry)
async def get_telemetry(container: AppContainer = Depends(get_container)) -> SystemTelemetry:
    return container.audit.collect_system_telemetry()


@router.get("/audit", response_model=list[AuditRecord])
async def list_audit_logs(
    limit: int = Query(default=50, ge=1, le=500),
    subsystem: str | None = None,
    severity: str | None = None,
    event_type: str | None = None,
    container: AppContainer = Depends(get_container),
) -> list[AuditRecord]:
    return await container.audit.query(
        limit=limit,
        subsystem=subsystem,
        severity=severity,
        event_type=event_type,
    )


@router.get("/subsystems")
async def list_subsystems(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    hermes_status = await container.hermes.get_status()
    voice_status = await container.voice.get_status()
    tailscale_status = await container.tailscale.get_status()
    db_health = await container.db.health_check()
    return {
        "subsystems": {
            "1_orchestrator": {"status": "ready"},
            "2_cloud_ai_manager": {
                "providers": [p.model_dump() for p in container.ai_manager.get_statuses()],
                "allow_paid_models": container.settings.jarvis_allow_paid_models,
            },
            "3_hermes_adapter": hermes_status.model_dump(),
            "4_tool_registry": {"count": len(container.tools.list_tools())},
            "5_task_planner": {"status": "ready"},
            "6_permission_engine": {
                "approval_ttl_seconds": container.settings.jarvis_approval_ttl_seconds
            },
            "7_persistent_memory": db_health,
            "8_voice_processing": voice_status.model_dump(),
            "9_windows_automation": container.windows.get_status(),
            "10_browser_automation": container.browser.get_status(),
            "11_task_scheduler": container.scheduler.get_status(),
            "12_remote_communication": {
                "telegram": container.telegram.get_status(),
                "tailscale": tailscale_status,
            },
            "13_monitoring_audit": {"status": "ready"},
            "14_rest_websocket_gateway": {
                "websocket_subscribers": container.event_bus.subscriber_count
            },
        }
    }


@router.post("/system/emergency-stop")
async def emergency_stop(
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.emergency_stop(actor="api_owner")


@router.get("/security/posture")
async def security_posture(
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    privileged = is_privileged_process()
    ts = await container.tailscale.get_status()
    tg = container.telegram.get_status()
    return {
        "standard_user_execution": not privileged,
        "privileged_process": privileged,
        "localhost_bound": container.tailscale.is_localhost_bound(),
        "api_token_configured": bool(container.settings.jarvis_api_token.strip()),
        "sensitive_egress_blocked": container.settings.jarvis_block_sensitive_cloud_egress,
        "paid_models_allowed": container.settings.jarvis_allow_paid_models,
        "api_rate_limit": {
            "max_requests": container.settings.jarvis_api_rate_limit_max_requests,
            "window_seconds": container.settings.jarvis_api_rate_limit_window_seconds,
        },
        "tailscale": ts,
        "telegram": tg,
    }
