"""Permission and approval workflow routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel

from backend.api.dependencies import get_container, verify_api_auth
from backend.app.container import AppContainer
from backend.core.permissions import ApprovalRequestRecord, ApprovalStatus, PolicyViolationError

router = APIRouter(
    prefix="/api/v1/approvals", tags=["approvals"], dependencies=[Depends(verify_api_auth)]
)


class ApprovalDecisionBody(BaseModel):
    approve: bool
    decision_by: str = "owner"
    note: str = ""


@router.get("", response_model=list[ApprovalRequestRecord])
async def list_approvals(
    status_filter: ApprovalStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    container: AppContainer = Depends(get_container),
) -> list[ApprovalRequestRecord]:
    return await container.permissions.list_approvals(status=status_filter, limit=limit)


@router.get("/{approval_id}", response_model=ApprovalRequestRecord)
async def get_approval(
    approval_id: str,
    container: AppContainer = Depends(get_container),
) -> ApprovalRequestRecord:
    record = await container.permissions.get_approval(approval_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Approval not found.")
    return record


@router.post("/{approval_id}/decision", response_model=ApprovalRequestRecord)
async def decide_approval(
    approval_id: str,
    body: ApprovalDecisionBody,
    container: AppContainer = Depends(get_container),
) -> ApprovalRequestRecord:
    try:
        return await container.permissions.decide(
            approval_id,
            approve=body.approve,
            decision_by=body.decision_by,
            note=body.note,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PolicyViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
