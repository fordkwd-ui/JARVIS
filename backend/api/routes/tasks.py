"""Task planning, autonomous harness execution, and cancellation routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from backend.api.dependencies import get_container, verify_api_auth
from backend.app.container import AppContainer
from backend.core.harness import HarnessCommandRequest
from backend.core.planner import PlannedStepInput, TaskRecord
from backend.integrations.hermes import HermesUnavailableError

router = APIRouter(prefix="/api/v1/tasks", tags=["tasks"], dependencies=[Depends(verify_api_auth)])


class CreateTaskBody(BaseModel):
    goal: str = Field(min_length=1)
    session_id: str = "default"
    steps: list[PlannedStepInput] | None = None
    use_ai: bool = True
    actor: str = "api"


class ExecuteTaskBody(BaseModel):
    actor: str = "api"
    approval_id: str | None = None
    allow_external_retry: bool = False


class CancelTaskBody(BaseModel):
    actor: str = "api"


@router.post("", response_model=TaskRecord, status_code=status.HTTP_201_CREATED)
async def create_task(
    body: CreateTaskBody,
    container: AppContainer = Depends(get_container),
) -> TaskRecord:
    return await container.planner.create_task(
        body.goal,
        session_id=body.session_id,
        steps=body.steps,
        use_ai=body.use_ai,
        actor=body.actor,
    )


@router.post("/run", response_model=TaskRecord)
async def run_harness_command(
    body: HarnessCommandRequest,
    container: AppContainer = Depends(get_container),
) -> TaskRecord:
    try:
        return await container.harness.execute_command(body)
    except HermesUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.get("", response_model=list[TaskRecord])
async def list_tasks(
    limit: int = Query(default=30, ge=1, le=200),
    container: AppContainer = Depends(get_container),
) -> list[TaskRecord]:
    return await container.planner.list_tasks(limit=limit)


@router.get("/{task_id}", response_model=TaskRecord)
async def get_task(
    task_id: str,
    container: AppContainer = Depends(get_container),
) -> TaskRecord:
    task = await container.planner.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")
    return task


@router.post("/{task_id}/execute", response_model=TaskRecord)
async def execute_task(
    task_id: str,
    body: ExecuteTaskBody | None = None,
    container: AppContainer = Depends(get_container),
) -> TaskRecord:
    payload = body or ExecuteTaskBody()
    try:
        return await container.planner.execute_task(
            task_id,
            actor=payload.actor,
            approval_id=payload.approval_id,
            allow_external_retry=payload.allow_external_retry,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/{task_id}/cancel", response_model=TaskRecord)
async def cancel_task(
    task_id: str,
    body: CancelTaskBody | None = None,
    container: AppContainer = Depends(get_container),
) -> TaskRecord:
    payload = body or CancelTaskBody()
    try:
        return await container.harness.cancel_task(task_id, actor=payload.actor)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
