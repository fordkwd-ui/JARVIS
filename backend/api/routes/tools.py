"""Structured tool registry and execution routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from backend.api.dependencies import get_container, verify_api_auth
from backend.app.container import AppContainer
from backend.core.permissions import ApprovalRequiredError, PolicyViolationError
from backend.core.tools import ToolContext, ToolSummary

router = APIRouter(prefix="/api/v1/tools", tags=["tools"], dependencies=[Depends(verify_api_auth)])


class ExecuteToolBody(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)
    actor: str = "api"
    session_id: str = "default"
    approval_id: str | None = None


@router.get("", response_model=list[ToolSummary])
async def list_tools(container: AppContainer = Depends(get_container)) -> list[ToolSummary]:
    return container.tools.list_tools()


@router.post("/{tool_name}/execute")
async def execute_tool(
    tool_name: str,
    body: ExecuteToolBody,
    container: AppContainer = Depends(get_container),
) -> Any:
    try:
        result = await container.tools.execute(
            tool_name,
            body.arguments,
            context=ToolContext(
                actor=body.actor,
                session_id=body.session_id,
                approval_id=body.approval_id,
            ),
        )
        return result.model_dump()
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.errors()
        ) from exc
    except ApprovalRequiredError as exc:
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "status": "approval_required",
                "message": str(exc),
                "approval": exc.approval.model_dump(mode="json"),
            },
        )
    except PolicyViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
