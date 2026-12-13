"""REST routes for the JARVIS Software Development Agent."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend.api.dependencies import get_container, verify_api_auth
from backend.app.container import AppContainer
from backend.core.permissions import ApprovalRequiredError, PolicyViolationError
from backend.core.planner import TaskRecord
from backend.dev.agent import ProjectRecord, UnknownProjectError
from backend.dev.analyzer import DevSummaryReport, RepoAnalysis

router = APIRouter(prefix="/api/v1/dev", tags=["dev"], dependencies=[Depends(verify_api_auth)])


class RegisterProjectBody(BaseModel):
    name: str = Field(min_length=1)
    root_path: str = Field(min_length=1)
    allowed_commands: dict[str, list[str]] | None = None
    deploy_url: str | None = None


class BranchBody(BaseModel):
    branch_name: str = Field(min_length=1)


class PlanBody(BaseModel):
    goal: str = Field(min_length=1)


class ModifyFileBody(BaseModel):
    rel_path: str = Field(min_length=1)
    new_content: str
    approval_id: str | None = None


class VerifyBody(BaseModel):
    modified_files: list[str] = Field(default_factory=list)


@router.get("/projects", response_model=list[ProjectRecord])
async def list_projects(container: AppContainer = Depends(get_container)) -> list[ProjectRecord]:
    return await container.dev_agent.list_projects()


@router.post("/projects", response_model=ProjectRecord, status_code=status.HTTP_201_CREATED)
async def register_project(
    body: RegisterProjectBody,
    container: AppContainer = Depends(get_container),
) -> ProjectRecord:
    try:
        return await container.dev_agent.register_project(
            name=body.name,
            root_path=body.root_path,
            allowed_commands=body.allowed_commands,
            deploy_url=body.deploy_url,
            actor="api",
        )
    except (FileNotFoundError, PolicyViolationError) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/projects/{project_id}/analyze", response_model=RepoAnalysis)
async def analyze_project(
    project_id: str,
    container: AppContainer = Depends(get_container),
) -> RepoAnalysis:
    try:
        return await container.dev_agent.analyze_project(project_id)
    except UnknownProjectError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/projects/{project_id}/source")
async def read_source(
    project_id: str,
    rel_path: str = Query(min_length=1),
    start_line: int = Query(default=1, ge=1),
    end_line: int = Query(default=250, ge=1, le=2000),
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await container.dev_agent.read_source_file(
            project_id, rel_path, start_line=start_line, end_line=end_line
        )
    except UnknownProjectError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PolicyViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/projects/{project_id}/diff")
async def git_diff(
    project_id: str,
    staged: bool = False,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await container.dev_agent.get_git_diff(project_id, staged=staged)
    except UnknownProjectError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/projects/{project_id}/branch")
async def create_branch(
    project_id: str,
    body: BranchBody,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await container.dev_agent.create_isolated_branch(
            project_id, body.branch_name, actor="api"
        )
    except UnknownProjectError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/projects/{project_id}/plan", response_model=TaskRecord)
async def create_dev_plan(
    project_id: str,
    body: PlanBody,
    container: AppContainer = Depends(get_container),
) -> TaskRecord:
    try:
        return await container.dev_agent.generate_implementation_plan(
            project_id, body.goal, actor="api"
        )
    except UnknownProjectError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/projects/{project_id}/modify")
async def modify_source(
    project_id: str,
    body: ModifyFileBody,
    container: AppContainer = Depends(get_container),
) -> Any:
    try:
        return await container.dev_agent.modify_source_file(
            project_id=project_id,
            rel_path=body.rel_path,
            new_content=body.new_content,
            approval_id=body.approval_id,
            actor="api",
        )
    except UnknownProjectError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PolicyViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ApprovalRequiredError as exc:
        return JSONResponse(
            status_code=status.HTTP_202_ACCEPTED,
            content={
                "status": "approval_required",
                "message": str(exc),
                "approval": exc.approval.model_dump(mode="json"),
            },
        )


@router.post("/projects/{project_id}/verify", response_model=DevSummaryReport)
async def verify_project(
    project_id: str,
    body: VerifyBody | None = None,
    container: AppContainer = Depends(get_container),
) -> DevSummaryReport:
    payload = body or VerifyBody()
    try:
        return await container.dev_agent.run_verification_suite(
            project_id, modified_files=payload.modified_files, actor="api"
        )
    except UnknownProjectError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/projects/{project_id}/docs")
async def project_docs(
    project_id: str,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await container.dev_agent.generate_docs(project_id)
    except UnknownProjectError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.get("/projects/{project_id}/monitor")
async def monitor_deploy(
    project_id: str,
    url: str | None = None,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return await container.dev_agent.monitor_deployed_app(project_id, url=url)
    except UnknownProjectError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
