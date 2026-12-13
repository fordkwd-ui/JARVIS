"""REST endpoints for JARVIS Office & Productivity Agent and optional Google Workspace."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from backend.api.dependencies import get_container, verify_api_auth
from backend.app.container import AppContainer
from backend.core.permissions import ApprovalRequiredError, PolicyViolationError
from backend.office.documents import (
    DocumentFormat,
    DocxSectionSpec,
    ExcelSheetSpec,
    PptxSlideSpec,
)
from backend.office.google_workspace import GoogleUnavailableError

router = APIRouter(
    prefix="/api/v1/office", tags=["office"], dependencies=[Depends(verify_api_auth)]
)


class GenerateDocumentBody(BaseModel):
    format: DocumentFormat
    filename: str
    title: str
    subtitle: str = ""
    sections: list[DocxSectionSpec] = Field(default_factory=list)
    sheets: list[ExcelSheetSpec] = Field(default_factory=list)
    slides: list[PptxSlideSpec] = Field(default_factory=list)
    csv_headers: list[str] = Field(default_factory=list)
    csv_rows: list[list[Any]] = Field(default_factory=list)
    template_path: str | None = None
    placeholders: dict[str, str] = Field(default_factory=dict)
    required_terms: list[str] = Field(default_factory=list)


class SummarizeBody(BaseModel):
    file_path: str
    use_ai: bool = True
    approval_id: str | None = None


class DailyPlanBody(BaseModel):
    date_str: str | None = None
    project_id: str | None = None
    export_format: Literal["docx", "pdf"] | None = None


class AddTodoBody(BaseModel):
    title: str = Field(min_length=1)
    priority: Literal["low", "medium", "high"] = "medium"
    due_date: str | None = None
    project_id: str | None = None


class MeetingPrepBody(BaseModel):
    title: str
    attendees: list[str] = Field(default_factory=list)
    agenda: list[str] = Field(default_factory=list)
    project_id: str | None = None
    export_format: Literal["docx", "pdf"] | None = None


class ProjectStatusBody(BaseModel):
    project_id: str | None = None
    format: Literal["pdf", "docx", "pptx", "xlsx"] = "pdf"
    filename: str = ""


class DraftEmailBody(BaseModel):
    to: str
    subject: str
    instructions: str
    push_to_gmail_draft: bool = False
    use_ai: bool = True
    approval_id: str | None = None


class SendEmailBody(BaseModel):
    to: str
    subject: str
    body: str
    approval_id: str | None = None


class CalendarEventBody(BaseModel):
    summary: str
    start_iso: str
    end_iso: str
    description: str = ""
    attendees: list[str] = Field(default_factory=list)
    event_id: str | None = None
    approval_id: str | None = None


class DriveUploadBody(BaseModel):
    file_path: str
    mime_type: str = "application/octet-stream"
    approval_id: str | None = None


class DriveShareBody(BaseModel):
    file_id: str
    email: str
    role: str = "reader"
    approval_id: str | None = None


def _approval_202(exc: ApprovalRequiredError) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={"status": "approval_required", "approval": exc.approval.model_dump(mode="json")},
    )


@router.get("/status")
async def office_status(container: AppContainer = Depends(get_container)) -> dict[str, Any]:
    return {
        "office_output_dir": str(container.settings.office_output_dir),
        "google": container.google_workspace.get_status().model_dump(),
        "open_todos": len(await container.office.list_todos(include_completed=False)),
    }


@router.post("/documents/generate")
async def generate_document(
    body: GenerateDocumentBody,
    container: AppContainer = Depends(get_container),
) -> Any:
    try:
        return await container.office.generate_document(
            fmt=body.format,
            filename=body.filename,
            title=body.title,
            subtitle=body.subtitle,
            sections=body.sections,
            sheets=body.sheets,
            slides=body.slides,
            csv_headers=body.csv_headers,
            csv_rows=body.csv_rows,
            template_path=body.template_path,
            placeholders=body.placeholders,
            required_terms=body.required_terms,
        )
    except PolicyViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc


@router.get("/documents/inspect")
async def inspect_document(
    file_path: str = Query(..., min_length=1),
    container: AppContainer = Depends(get_container),
) -> Any:
    try:
        return await container.office_docs.inspect_document(file_path)
    except PolicyViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/documents/summarize")
async def summarize_document(
    body: SummarizeBody,
    container: AppContainer = Depends(get_container),
) -> Any:
    try:
        return await container.office.summarize_document(
            file_path=body.file_path,
            use_ai=body.use_ai,
            approval_id=body.approval_id,
        )
    except ApprovalRequiredError as exc:
        return _approval_202(exc)
    except PolicyViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc


@router.post("/plan/daily")
async def daily_plan(
    body: DailyPlanBody,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.office.create_daily_plan(
        date_str=body.date_str,
        project_id=body.project_id,
        export_format=body.export_format,
    )


@router.get("/todos")
async def list_todos(
    include_completed: bool = False,
    container: AppContainer = Depends(get_container),
) -> list[Any]:
    return await container.office.list_todos(include_completed=include_completed)


@router.post("/todos", status_code=status.HTTP_201_CREATED)
async def add_todo(
    body: AddTodoBody,
    container: AppContainer = Depends(get_container),
) -> Any:
    return await container.office.add_todo(
        title=body.title,
        priority=body.priority,
        due_date=body.due_date,
        project_id=body.project_id,
    )


@router.post("/todos/{todo_id}/complete")
async def complete_todo(
    todo_id: str,
    container: AppContainer = Depends(get_container),
) -> Any:
    res = await container.office.complete_todo(todo_id)
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Todo not found.")
    return res


@router.post("/meetings/prepare")
async def prepare_meeting(
    body: MeetingPrepBody,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    return await container.office.prepare_meeting(
        title=body.title,
        attendees=body.attendees,
        agenda=body.agenda,
        project_id=body.project_id,
        export_format=body.export_format,
    )


@router.post("/reports/project-status")
async def project_status_report(
    body: ProjectStatusBody,
    container: AppContainer = Depends(get_container),
) -> Any:
    return await container.office.generate_project_status_report(
        project_id=body.project_id,
        fmt=body.format,
        filename=body.filename,
    )


@router.post("/email/draft")
async def draft_email(
    body: DraftEmailBody,
    container: AppContainer = Depends(get_container),
) -> Any:
    try:
        return await container.office.draft_email(
            to=body.to,
            subject=body.subject,
            instructions=body.instructions,
            push_to_gmail_draft=body.push_to_gmail_draft,
            use_ai=body.use_ai,
            approval_id=body.approval_id,
        )
    except ApprovalRequiredError as exc:
        return _approval_202(exc)
    except GoogleUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.post("/email/send")
async def send_email(
    body: SendEmailBody,
    container: AppContainer = Depends(get_container),
) -> Any:
    try:
        return await container.google_workspace.send_email(
            to=body.to,
            subject=body.subject,
            body=body.body,
            approval_id=body.approval_id,
        )
    except ApprovalRequiredError as exc:
        return _approval_202(exc)
    except GoogleUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.get("/calendar/events")
async def list_calendar_events(
    time_min_iso: str,
    time_max_iso: str | None = None,
    max_results: int = Query(default=20, ge=1, le=100),
    container: AppContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    return await container.google_workspace.list_calendar_events(
        time_min_iso=time_min_iso,
        time_max_iso=time_max_iso,
        max_results=max_results,
    )


@router.post("/calendar/events")
async def upsert_calendar_event(
    body: CalendarEventBody,
    container: AppContainer = Depends(get_container),
) -> Any:
    try:
        return await container.google_workspace.upsert_calendar_event(
            summary=body.summary,
            start_iso=body.start_iso,
            end_iso=body.end_iso,
            description=body.description,
            attendees=body.attendees,
            event_id=body.event_id,
            approval_id=body.approval_id,
        )
    except ApprovalRequiredError as exc:
        return _approval_202(exc)
    except GoogleUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.get("/drive/files")
async def list_drive_files(
    page_size: int = Query(default=20, ge=1, le=100),
    container: AppContainer = Depends(get_container),
) -> list[dict[str, Any]]:
    try:
        return await container.google_workspace.list_drive_files(page_size=page_size)
    except GoogleUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.post("/drive/upload")
async def upload_drive_file(
    body: DriveUploadBody,
    container: AppContainer = Depends(get_container),
) -> Any:
    try:
        return await container.google_workspace.upload_file_to_drive(
            file_path=body.file_path,
            mime_type=body.mime_type,
            approval_id=body.approval_id,
        )
    except ApprovalRequiredError as exc:
        return _approval_202(exc)
    except PolicyViolationError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except GoogleUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.post("/drive/share")
async def share_drive_file(
    body: DriveShareBody,
    container: AppContainer = Depends(get_container),
) -> Any:
    try:
        return await container.google_workspace.share_drive_file(
            file_id=body.file_id,
            email=body.email,
            role=body.role,
            approval_id=body.approval_id,
        )
    except ApprovalRequiredError as exc:
        return _approval_202(exc)
    except GoogleUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc


@router.get("/google/oauth-url")
async def google_oauth_url(
    include_gmail_write: bool = False,
    include_calendar_write: bool = False,
    include_drive_file: bool = False,
    container: AppContainer = Depends(get_container),
) -> dict[str, Any]:
    try:
        return container.google_workspace.get_authorization_url(
            include_gmail_write=include_gmail_write,
            include_calendar_write=include_calendar_write,
            include_drive_file=include_drive_file,
        )
    except GoogleUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
