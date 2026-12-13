"""Scheduled background job CRUD, natural-language scheduling, executions, and triggers."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from backend.api.dependencies import get_container, verify_api_auth
from backend.app.container import AppContainer
from backend.scheduler.nl_parser import InterpretedSchedule
from backend.scheduler.service import (
    CreateJobRequest,
    JobExecutionRecord,
    ScheduledJobRecord,
)

router = APIRouter(
    prefix="/api/v1/jobs", tags=["scheduler"], dependencies=[Depends(verify_api_auth)]
)


class NaturalLanguageScheduleBody(BaseModel):
    command: str = Field(min_length=3)
    timezone: str | None = None
    confirm: bool = False
    use_ai: bool = True


@router.get("", response_model=list[ScheduledJobRecord])
async def list_jobs(container: AppContainer = Depends(get_container)) -> list[ScheduledJobRecord]:
    return await container.scheduler.list_jobs()


@router.get("/upcoming")
async def list_upcoming_jobs(
    limit: int = Query(default=20, ge=1, le=100),
    container: AppContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return await container.scheduler.list_upcoming(limit=limit)


@router.get("/executions/recent", response_model=list[JobExecutionRecord])
async def list_recent_executions(
    limit: int = Query(default=30, ge=1, le=200),
    container: AppContainer = Depends(get_container),
) -> list[JobExecutionRecord]:
    return await container.scheduler.list_executions(limit=limit)


@router.get("/status/engine")
async def scheduler_engine_status(
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return container.scheduler.get_status()


@router.post("/interpret")
async def interpret_natural_language(
    body: NaturalLanguageScheduleBody,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await container.scheduler.schedule_from_natural_language(
            body.command,
            confirm=body.confirm,
            timezone_name=body.timezone,
            use_ai=body.use_ai,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("/preview", response_model=InterpretedSchedule)
async def preview_natural_language(
    body: NaturalLanguageScheduleBody,
    container: AppContainer = Depends(get_container),
) -> InterpretedSchedule:
    try:
        return await container.scheduler.interpret_schedule(
            body.command,
            timezone_name=body.timezone,
            use_ai=body.use_ai,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.post("", response_model=ScheduledJobRecord, status_code=status.HTTP_201_CREATED)
async def create_job(
    req: CreateJobRequest,
    container: AppContainer = Depends(get_container),
) -> ScheduledJobRecord:
    return await container.scheduler.create_job(req)


@router.get("/{job_id}", response_model=ScheduledJobRecord)
async def get_job(
    job_id: str,
    container: AppContainer = Depends(get_container),
) -> ScheduledJobRecord:
    job = await container.scheduler.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found.")
    return job


@router.get("/{job_id}/executions", response_model=list[JobExecutionRecord])
async def list_job_executions(
    job_id: str,
    limit: int = Query(default=30, ge=1, le=200),
    container: AppContainer = Depends(get_container),
) -> list[JobExecutionRecord]:
    job = await container.scheduler.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found.")
    return await container.scheduler.list_executions(job_id=job_id, limit=limit)


@router.post("/{job_id}/pause", response_model=ScheduledJobRecord)
async def pause_job(
    job_id: str,
    container: AppContainer = Depends(get_container),
) -> ScheduledJobRecord:
    try:
        return await container.scheduler.set_enabled(job_id, False)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{job_id}/resume", response_model=ScheduledJobRecord)
async def resume_job(
    job_id: str,
    container: AppContainer = Depends(get_container),
) -> ScheduledJobRecord:
    try:
        return await container.scheduler.set_enabled(job_id, True)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{job_id}/run", response_model=ScheduledJobRecord)
async def run_job_now(
    job_id: str,
    container: AppContainer = Depends(get_container),
) -> ScheduledJobRecord:
    try:
        return await container.scheduler.run_job_now(job_id, actor="api")
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{job_id}/cancel", response_model=ScheduledJobRecord)
async def cancel_job(
    job_id: str,
    disable: bool = False,
    container: AppContainer = Depends(get_container),
) -> ScheduledJobRecord:
    try:
        return await container.scheduler.cancel_job_run(job_id, disable=disable)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.delete("/{job_id}")
async def delete_job(
    job_id: str,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    deleted = await container.scheduler.delete_job(job_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job not found.")
    return {"deleted": True, "id": job_id}
