"""Persistent SQLite FTS5 personal memory, preferences, backup, and retention routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from backend.api.dependencies import get_container, verify_api_auth
from backend.app.container import AppContainer
from backend.storage.memory import (
    CompressedContextResult,
    ConversationSummaryRecord,
    MemoryRecord,
    MemorySearchResult,
    SensitiveMemoryRejectedError,
    SourceType,
    UserPreference,
)

router = APIRouter(
    prefix="/api/v1/memory", tags=["memory"], dependencies=[Depends(verify_api_auth)]
)


class StoreMemoryBody(BaseModel):
    content: str = Field(min_length=1)
    key: str = ""
    namespace: str = "default"
    tags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    importance: float = Field(default=0.5, ge=0.0, le=1.0)
    source_type: SourceType | None = None
    source_ref: str = ""
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    user_confirmed: bool = False
    project_id: str | None = None
    restricted: bool = False


class CorrectMemoryBody(BaseModel):
    content: str | None = None
    key: str | None = None
    tags: list[str] | None = None
    importance: float | None = Field(default=None, ge=0.0, le=1.0)
    restricted: bool | None = None
    confirm: bool = True
    note: str = ""


class SetPreferenceBody(BaseModel):
    value: Any
    category: str = "general"
    confirmed: bool = True
    restricted: bool = False
    source_ref: str = "owner"


class BackupRequestBody(BaseModel):
    label: str = "manual"


class RestoreRequestBody(BaseModel):
    filename: str = Field(min_length=1)


@router.post("", response_model=MemoryRecord, status_code=status.HTTP_201_CREATED)
async def store_memory(
    body: StoreMemoryBody,
    container: AppContainer = Depends(get_container),
) -> MemoryRecord:
    try:
        return await container.memory.store(
            body.content,
            key=body.key,
            namespace=body.namespace,
            tags=body.tags,
            metadata=body.metadata,
            importance=body.importance,
            source_type=body.source_type,
            source_ref=body.source_ref,
            confidence=body.confidence,
            user_confirmed=body.user_confirmed,
            project_id=body.project_id,
            restricted=body.restricted,
        )
    except SensitiveMemoryRejectedError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/search", response_model=list[MemorySearchResult])
async def search_memory(
    q: str = Query(default=""),
    namespace: str | None = None,
    project_id: str | None = None,
    for_cloud: bool = False,
    limit: int = Query(default=10, ge=1, le=100),
    container: AppContainer = Depends(get_container),
) -> list[MemorySearchResult]:
    return await container.memory.search(
        q,
        namespace=namespace,
        project_id=project_id,
        for_cloud=for_cloud,
        limit=limit,
    )


@router.get("/recent", response_model=list[MemoryRecord])
async def recent_memory(
    namespace: str | None = None,
    project_id: str | None = None,
    for_cloud: bool = False,
    limit: int = Query(default=20, ge=1, le=100),
    container: AppContainer = Depends(get_container),
) -> list[MemoryRecord]:
    return await container.memory.list_recent(
        namespace=namespace,
        project_id=project_id,
        for_cloud=for_cloud,
        limit=limit,
    )


@router.get("/context", response_model=CompressedContextResult)
async def retrieve_compressed_context(
    q: str = Query(default=""),
    session_id: str | None = None,
    project_id: str | None = None,
    for_cloud: bool = True,
    limit: int = Query(default=8, ge=1, le=50),
    max_tokens: int | None = Query(default=None, ge=100, le=8000),
    container: AppContainer = Depends(get_container),
) -> CompressedContextResult:
    budget = max_tokens or container.settings.jarvis_memory_context_max_tokens
    return await container.memory.retrieve_context(
        q,
        session_id=session_id,
        project_id=project_id,
        for_cloud=for_cloud,
        limit=limit,
        max_tokens=budget,
    )


@router.get("/export")
async def export_memory(
    include_restricted: bool = True,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.memory.export_all(include_restricted=include_restricted)


@router.get("/preferences", response_model=list[UserPreference])
async def list_preferences(
    category: str | None = None,
    for_cloud: bool = False,
    container: AppContainer = Depends(get_container),
) -> list[UserPreference]:
    return await container.memory.list_preferences(category=category, for_cloud=for_cloud)


@router.put("/preferences/{key}", response_model=UserPreference)
async def set_preference(
    key: str,
    body: SetPreferenceBody,
    container: AppContainer = Depends(get_container),
) -> UserPreference:
    try:
        return await container.memory.set_preference(
            key,
            body.value,
            category=body.category,
            confirmed=body.confirmed,
            restricted=body.restricted,
            source_ref=body.source_ref,
        )
    except SensitiveMemoryRejectedError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.delete("/preferences/{key}")
async def delete_preference(
    key: str,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    deleted = await container.memory.delete_preference(key)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Preference not found.")
    return {"deleted": True, "key": key}


@router.post("/sessions/{session_id}/summarize", response_model=ConversationSummaryRecord)
async def summarize_session(
    session_id: str,
    container: AppContainer = Depends(get_container),
) -> ConversationSummaryRecord:
    summary = await container.memory.summarize_session(session_id)
    if summary is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session has no turns.")
    return summary


@router.post("/backup")
async def create_backup(
    body: BackupRequestBody | None = None,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    label = body.label if body is not None else "manual"
    return await container.db.create_backup(label=label)


@router.get("/backups")
async def list_backups(
    container: AppContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return await container.db.list_backups()


@router.post("/restore")
async def restore_backup(
    body: RestoreRequestBody,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await container.db.restore_backup(body.filename)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/retention/run")
async def run_retention(
    container: AppContainer = Depends(get_container),
) -> dict[str, int]:
    return await container.memory.apply_retention(
        memory_days=container.settings.jarvis_memory_retention_days,
        turn_days=container.settings.jarvis_turn_retention_days,
        audit_days=container.settings.jarvis_audit_retention_days,
    )


@router.get("/migrations")
async def list_migrations(
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return {
        "schema_version": await container.db.get_schema_version(),
        "applied": await container.db.list_migrations(),
    }


@router.get("/{memory_id}", response_model=MemoryRecord)
async def inspect_memory(
    memory_id: str,
    container: AppContainer = Depends(get_container),
) -> MemoryRecord:
    rec = await container.memory.get(memory_id)
    if rec is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found.")
    return rec


@router.patch("/{memory_id}", response_model=MemoryRecord)
async def correct_memory(
    memory_id: str,
    body: CorrectMemoryBody,
    container: AppContainer = Depends(get_container),
) -> MemoryRecord:
    try:
        rec = await container.memory.correct(
            memory_id,
            content=body.content,
            key=body.key,
            tags=body.tags,
            importance=body.importance,
            restricted=body.restricted,
            confirm=body.confirm,
            note=body.note,
        )
    except SensitiveMemoryRejectedError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if rec is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found.")
    return rec


@router.delete("/{memory_id}")
async def delete_memory(
    memory_id: str,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    deleted = await container.memory.delete(memory_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found.")
    return {"deleted": True, "id": memory_id}
