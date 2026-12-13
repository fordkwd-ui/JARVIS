"""Cloud AI provider status, model catalog, usage metrics, credentials, and Hermes routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from backend.ai.base import ProviderStatus
from backend.ai.usage import AIUsageSummary
from backend.api.dependencies import get_container, verify_api_auth
from backend.app.container import AppContainer
from backend.integrations.hermes import HermesRunRequest, HermesStatus, HermesUnavailableError
from backend.security.credentials import KNOWN_CREDENTIAL_KEYS

router = APIRouter(prefix="/api/v1", tags=["providers"], dependencies=[Depends(verify_api_auth)])


class StoreCredentialBody(BaseModel):
    secret: str = Field(min_length=4, max_length=2048)


@router.get("/providers", response_model=list[ProviderStatus])
async def list_providers(container: AppContainer = Depends(get_container)) -> list[ProviderStatus]:
    return container.ai_manager.get_statuses()


@router.get("/providers/models")
async def list_provider_models(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return container.ai_manager.get_model_catalog()


@router.get("/providers/usage", response_model=AIUsageSummary)
async def provider_usage(
    provider: str | None = Query(default=None),
    container: AppContainer = Depends(get_container),
) -> AIUsageSummary:
    return await container.usage_tracker.get_summary(provider=provider)


@router.post("/providers/probe")
async def probe_providers(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return await container.ai_manager.probe_all()


@router.get("/credentials/status")
async def credentials_status(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    entries: dict[str, Any] = {}
    for target, key_name in KNOWN_CREDENTIAL_KEYS.items():
        env_val = str(getattr(container.settings, key_name, "") or "")
        val, source = container.secrets.resolve(key_name, env_val)
        entries[target] = {"configured": bool(val), "source": source}
    return {
        "backend": container.secrets.store.backend_name,
        "available": container.secrets.store.available,
        "credentials": entries,
    }


@router.put("/credentials/{target}")
async def store_credential(
    target: str,
    body: StoreCredentialBody,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    key_name = KNOWN_CREDENTIAL_KEYS.get(target.lower())
    if key_name is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown credential target '{target}'.",
        )
    try:
        container.secrets.store.set_secret(key_name, body.secret)
        container.secrets.register_secret(body.secret)
        container.ai_manager.reload_credentials()
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to store credential: {exc}",
        ) from exc

    await container.audit.record(
        event_type="security.credential_stored",
        subsystem="credentials",
        summary=f"Stored credential for '{target}' in {container.secrets.store.backend_name}",
    )
    return {
        "target": target.lower(),
        "stored": True,
        "backend": container.secrets.store.backend_name,
    }


@router.delete("/credentials/{target}")
async def delete_credential(
    target: str,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    key_name = KNOWN_CREDENTIAL_KEYS.get(target.lower())
    if key_name is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Unknown credential target '{target}'.",
        )
    deleted = container.secrets.store.delete_secret(key_name)
    container.ai_manager.reload_credentials()
    await container.audit.record(
        event_type="security.credential_deleted",
        subsystem="credentials",
        summary=f"Deleted credential for '{target}' (existed={deleted})",
    )
    return {"target": target.lower(), "deleted": deleted}


@router.get("/hermes/status", response_model=HermesStatus)
async def hermes_status(container: AppContainer = Depends(get_container)) -> HermesStatus:
    return await container.hermes.get_status()


@router.post("/hermes/runs")
async def submit_hermes_run(
    req: HermesRunRequest,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await container.hermes.submit_run(req)
    except HermesUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.get("/hermes/runs/{run_id}")
async def get_hermes_run(
    run_id: str,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await container.hermes.get_run(run_id)
    except HermesUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.post("/hermes/runs/{run_id}/stop")
async def stop_hermes_run(
    run_id: str,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await container.hermes.stop_run(run_id)
    except HermesUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
