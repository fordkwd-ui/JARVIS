"""Health, readiness, and detailed diagnostic endpoints."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status

from backend import __version__
from backend.api.dependencies import get_container, verify_api_auth
from backend.app.container import AppContainer
from backend.core.permissions import is_privileged_process

router = APIRouter(tags=["health"])


@router.get("/health")
async def liveness(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return {
        "status": "ok",
        "app": container.settings.jarvis_app_name,
        "version": __version__,
        "environment": container.settings.jarvis_environment,
        "timestamp_utc": datetime.now(UTC).isoformat(),
    }


@router.get("/health/ready")
async def readiness(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    db_health = await container.db.health_check()
    if not db_health.get("healthy"):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"status": "not_ready", "database": db_health},
        )
    return {
        "status": "ready",
        "database": db_health,
        "timestamp_utc": datetime.now(UTC).isoformat(),
    }


@router.get("/health/detailed", dependencies=[Depends(verify_api_auth)])
async def detailed_health(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    db_health = await container.db.health_check()
    hermes_status = await container.hermes.get_status()
    voice_status = await container.voice.get_status()
    tailscale_status = await container.tailscale.get_status()
    ai_usage = await container.usage_tracker.get_summary()
    telemetry = container.audit.collect_system_telemetry()

    return {
        "status": "ok" if db_health.get("healthy") else "degraded",
        "app": container.settings.jarvis_app_name,
        "version": __version__,
        "policy": {
            "cloud_only_reasoning": True,
            "local_llms_allowed": False,
            "ollama_allowed": False,
            "allow_paid_models": container.settings.jarvis_allow_paid_models,
            "credential_store_backend": container.secrets.store.backend_name,
            "sensitive_egress_blocked": container.settings.jarvis_block_sensitive_cloud_egress,
            "standard_user_execution": not is_privileged_process(),
            "permission_levels_enforced": [1, 2, 3, 4],
        },
        "checks": {
            "database": db_health,
            "cloud_ai_providers": [s.model_dump() for s in container.ai_manager.get_statuses()],
            "cloud_ai_usage": ai_usage.model_dump(),
            "hermes": hermes_status.model_dump(),
            "tools_registered": len(container.tools.list_tools()),
            "scheduler": container.scheduler.get_status(),
            "voice": voice_status.model_dump(),
            "windows_automation": container.windows.get_status(),
            "browser_automation": container.browser.get_status(),
            "telegram": container.telegram.get_status(),
            "netbird": await container.netbird.get_status(),
            "tailscale": tailscale_status,
            "notifications": container.notifications.get_preferences(),
            "websocket_subscribers": container.event_bus.subscriber_count,
        },
        "telemetry": telemetry.model_dump(),
        "timestamp_utc": datetime.now(UTC).isoformat(),
    }
