"""Typed ToolRegistry definitions for JARVIS Office & Productivity capabilities."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from backend.core.permissions import RiskLevel
from backend.core.tools import (
    EmptyInput,
    GenericToolOutput,
    SideEffectClass,
    ToolContext,
    ToolDefinition,
    ToolRegistry,
    VerificationOutcome,
)
from backend.office.agent import OfficeProductivityAgent
from backend.office.documents import DocxSectionSpec, ExcelSheetSpec, PptxSlideSpec
from backend.office.google_workspace import GoogleWorkspaceClient


class CreateDocxInput(BaseModel):
    filename: str
    title: str
    subtitle: str = ""
    sections: list[DocxSectionSpec] = Field(default_factory=list)
    template_path: str | None = None
    placeholders: dict[str, str] = Field(default_factory=dict)


class CreateXlsxInput(BaseModel):
    filename: str
    title: str
    sheets: list[ExcelSheetSpec]
    template_path: str | None = None


class CreatePptxInput(BaseModel):
    filename: str
    title: str
    subtitle: str = ""
    slides: list[PptxSlideSpec]
    template_path: str | None = None


class CreatePdfInput(BaseModel):
    filename: str
    title: str
    subtitle: str = ""
    sections: list[DocxSectionSpec] = Field(default_factory=list)


class CreateCsvInput(BaseModel):
    filename: str
    title: str = "CSV Export"
    headers: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)


class SummarizeDocInput(BaseModel):
    file_path: str
    use_ai: bool = True


class DailyPlanInput(BaseModel):
    date_str: str | None = None
    project_id: str | None = None
    export_format: Literal["docx", "pdf"] | None = None


class AddTodoInput(BaseModel):
    title: str = Field(min_length=1)
    priority: Literal["low", "medium", "high"] = "medium"
    due_date: str | None = None
    project_id: str | None = None


class CompleteTodoInput(BaseModel):
    todo_id: str


class PrepareMeetingInput(BaseModel):
    title: str
    attendees: list[str] = Field(default_factory=list)
    agenda: list[str] = Field(default_factory=list)
    project_id: str | None = None
    export_format: Literal["docx", "pdf"] | None = None


class ProjectStatusReportInput(BaseModel):
    project_id: str | None = None
    fmt: Literal["pdf", "docx", "pptx", "xlsx"] = "pdf"
    filename: str = ""


class DraftEmailInput(BaseModel):
    to: str
    subject: str
    instructions: str
    push_to_gmail_draft: bool = False
    use_ai: bool = True


class SendEmailInput(BaseModel):
    to: str
    subject: str
    body: str


class CalendarListInput(BaseModel):
    time_min_iso: str
    time_max_iso: str | None = None
    max_results: int = Field(default=20, ge=1, le=100)


class CalendarUpsertInput(BaseModel):
    summary: str
    start_iso: str
    end_iso: str
    description: str = ""
    attendees: list[str] = Field(default_factory=list)
    event_id: str | None = None


class DriveUploadInput(BaseModel):
    file_path: str
    mime_type: str = "application/octet-stream"


class DriveShareInput(BaseModel):
    file_id: str
    email: str
    role: str = "reader"


def register_office_tools(
    registry: ToolRegistry,
    office: OfficeProductivityAgent,
    google: GoogleWorkspaceClient,
) -> None:
    """Register all verified office document, productivity, and Google Workspace tools."""

    async def verify_generated_doc(
        _args: BaseModel, output: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        path_str = str(output.get("path") or "")
        exists = bool(path_str) and await asyncio.to_thread(Path(path_str).is_file)
        verified = bool(output.get("verified")) and exists
        return VerificationOutcome(
            verified=verified,
            method="reopen_generated_document",
            evidence=f"format={output.get('format')}, path={path_str}, verified={verified}",
        )

    async def handle_docx(args: CreateDocxInput, ctx: ToolContext) -> dict[str, Any]:
        return (
            await office.generate_document(
                fmt="docx",
                filename=args.filename,
                title=args.title,
                subtitle=args.subtitle,
                sections=args.sections,
                template_path=args.template_path,
                placeholders=args.placeholders,
                actor=ctx.actor,
            )
        ).model_dump()

    async def handle_xlsx(args: CreateXlsxInput, ctx: ToolContext) -> dict[str, Any]:
        return (
            await office.generate_document(
                fmt="xlsx",
                filename=args.filename,
                title=args.title,
                sheets=args.sheets,
                template_path=args.template_path,
                actor=ctx.actor,
            )
        ).model_dump()

    async def handle_pptx(args: CreatePptxInput, ctx: ToolContext) -> dict[str, Any]:
        return (
            await office.generate_document(
                fmt="pptx",
                filename=args.filename,
                title=args.title,
                subtitle=args.subtitle,
                slides=args.slides,
                template_path=args.template_path,
                actor=ctx.actor,
            )
        ).model_dump()

    async def handle_pdf(args: CreatePdfInput, ctx: ToolContext) -> dict[str, Any]:
        return (
            await office.generate_document(
                fmt="pdf",
                filename=args.filename,
                title=args.title,
                subtitle=args.subtitle,
                sections=args.sections,
                actor=ctx.actor,
            )
        ).model_dump()

    async def handle_csv(args: CreateCsvInput, ctx: ToolContext) -> dict[str, Any]:
        return (
            await office.generate_document(
                fmt="csv",
                filename=args.filename,
                title=args.title,
                csv_headers=args.headers,
                csv_rows=args.rows,
                actor=ctx.actor,
            )
        ).model_dump()

    async def handle_summarize(args: SummarizeDocInput, ctx: ToolContext) -> dict[str, Any]:
        return await office.summarize_document(
            file_path=args.file_path,
            use_ai=args.use_ai,
            approval_id=ctx.approval_id,
            actor=ctx.actor,
        )

    async def handle_daily_plan(args: DailyPlanInput, _ctx: ToolContext) -> dict[str, Any]:
        return await office.create_daily_plan(
            date_str=args.date_str,
            project_id=args.project_id,
            export_format=args.export_format,
        )

    async def handle_add_todo(args: AddTodoInput, _ctx: ToolContext) -> dict[str, Any]:
        todo = await office.add_todo(
            title=args.title,
            priority=args.priority,
            due_date=args.due_date,
            project_id=args.project_id,
        )
        return todo.model_dump()

    async def handle_list_todos(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        todos = await office.list_todos()
        return {"todos": [t.model_dump() for t in todos]}

    async def handle_complete_todo(args: CompleteTodoInput, _ctx: ToolContext) -> dict[str, Any]:
        res = await office.complete_todo(args.todo_id)
        if res is None:
            raise KeyError(f"Todo '{args.todo_id}' not found.")
        return res.model_dump()

    async def handle_prepare_meeting(
        args: PrepareMeetingInput, _ctx: ToolContext
    ) -> dict[str, Any]:
        return await office.prepare_meeting(
            title=args.title,
            attendees=args.attendees,
            agenda=args.agenda,
            project_id=args.project_id,
            export_format=args.export_format,
        )

    async def handle_status_report(
        args: ProjectStatusReportInput, _ctx: ToolContext
    ) -> dict[str, Any]:
        return (
            await office.generate_project_status_report(
                project_id=args.project_id,
                fmt=args.fmt,
                filename=args.filename,
            )
        ).model_dump()

    async def handle_draft_email(args: DraftEmailInput, ctx: ToolContext) -> dict[str, Any]:
        return await office.draft_email(
            to=args.to,
            subject=args.subject,
            instructions=args.instructions,
            push_to_gmail_draft=args.push_to_gmail_draft,
            use_ai=args.use_ai,
            approval_id=ctx.approval_id,
            actor=ctx.actor,
        )

    async def handle_send_email(args: SendEmailInput, ctx: ToolContext) -> dict[str, Any]:
        return await google.send_email(
            to=args.to,
            subject=args.subject,
            body=args.body,
            approval_id=ctx.approval_id,
            actor=ctx.actor,
        )

    async def handle_calendar_list(args: CalendarListInput, _ctx: ToolContext) -> dict[str, Any]:
        events = await google.list_calendar_events(
            time_min_iso=args.time_min_iso,
            time_max_iso=args.time_max_iso,
            max_results=args.max_results,
        )
        return {"events": events}

    async def handle_calendar_upsert(args: CalendarUpsertInput, ctx: ToolContext) -> dict[str, Any]:
        return await google.upsert_calendar_event(
            summary=args.summary,
            start_iso=args.start_iso,
            end_iso=args.end_iso,
            description=args.description,
            attendees=args.attendees,
            event_id=args.event_id,
            approval_id=ctx.approval_id,
            actor=ctx.actor,
        )

    async def handle_drive_upload(args: DriveUploadInput, ctx: ToolContext) -> dict[str, Any]:
        return await google.upload_file_to_drive(
            file_path=args.file_path,
            mime_type=args.mime_type,
            approval_id=ctx.approval_id,
            actor=ctx.actor,
        )

    async def handle_drive_share(args: DriveShareInput, ctx: ToolContext) -> dict[str, Any]:
        return await google.share_drive_file(
            file_id=args.file_id,
            email=args.email,
            role=args.role,
            approval_id=ctx.approval_id,
            actor=ctx.actor,
        )

    doc_tools = [
        (
            "office.create_docx",
            "Create and verify a Word (.docx) document.",
            CreateDocxInput,
            handle_docx,
        ),
        (
            "office.create_xlsx",
            "Create and verify an Excel (.xlsx) workbook.",
            CreateXlsxInput,
            handle_xlsx,
        ),
        (
            "office.create_pptx",
            "Create and verify a PowerPoint (.pptx) deck.",
            CreatePptxInput,
            handle_pptx,
        ),
        (
            "office.create_pdf",
            "Create and verify a PDF report via ReportLab.",
            CreatePdfInput,
            handle_pdf,
        ),
        ("office.create_csv", "Create and verify a CSV export.", CreateCsvInput, handle_csv),
        (
            "office.project_status_report",
            "Generate a verified project status report (pdf/docx/pptx/xlsx).",
            ProjectStatusReportInput,
            handle_status_report,
        ),
    ]
    for name, desc, schema, handler in doc_tools:
        registry.register(
            ToolDefinition(
                name=name,
                description=desc,
                category="office",
                risk_level=RiskLevel.MEDIUM,
                requires_approval=False,
                input_model=schema,
                output_model=GenericToolOutput,
                timeout_seconds=30.0,
                side_effect=SideEffectClass.IDEMPOTENT_WRITE,
                verification_method="reopen_generated_document",
                verifier=verify_generated_doc,
                handler=handler,
            )
        )

    simple_tools: list[tuple[str, str, type[BaseModel], RiskLevel, bool, SideEffectClass, Any]] = [
        (
            "office.summarize_document",
            "Inspect and summarize a document (blocks confidential cloud AI without approval).",
            SummarizeDocInput,
            RiskLevel.LOW,
            False,
            SideEffectClass.READ_ONLY,
            handle_summarize,
        ),
        (
            "office.daily_plan",
            "Generate a prioritized daily plan from tasks, calendar, and scheduled jobs.",
            DailyPlanInput,
            RiskLevel.LOW,
            False,
            SideEffectClass.READ_ONLY,
            handle_daily_plan,
        ),
        (
            "office.add_todo",
            "Add a personal task/to-do item into persistent memory.",
            AddTodoInput,
            RiskLevel.LOW,
            False,
            SideEffectClass.IDEMPOTENT_WRITE,
            handle_add_todo,
        ),
        (
            "office.list_todos",
            "List open personal to-do items.",
            EmptyInput,
            RiskLevel.LOW,
            False,
            SideEffectClass.READ_ONLY,
            handle_list_todos,
        ),
        (
            "office.complete_todo",
            "Mark a personal to-do item completed.",
            CompleteTodoInput,
            RiskLevel.LOW,
            False,
            SideEffectClass.IDEMPOTENT_WRITE,
            handle_complete_todo,
        ),
        (
            "office.prepare_meeting",
            "Generate a structured meeting preparation brief from memory and project context.",
            PrepareMeetingInput,
            RiskLevel.LOW,
            False,
            SideEffectClass.READ_ONLY,
            handle_prepare_meeting,
        ),
        (
            "office.draft_email",
            "Draft a professional email (privacy-checked; optional Gmail draft).",
            DraftEmailInput,
            RiskLevel.LOW,
            False,
            SideEffectClass.READ_ONLY,
            handle_draft_email,
        ),
        (
            "office.send_email",
            "Send an email via Gmail API (requires explicit owner approval).",
            SendEmailInput,
            RiskLevel.HIGH,
            True,
            SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handle_send_email,
        ),
        (
            "office.calendar_list",
            "List upcoming Google Calendar events using minimal read scope.",
            CalendarListInput,
            RiskLevel.LOW,
            False,
            SideEffectClass.READ_ONLY,
            handle_calendar_list,
        ),
        (
            "office.calendar_upsert",
            "Create or update a Google Calendar event (requires explicit owner approval).",
            CalendarUpsertInput,
            RiskLevel.HIGH,
            True,
            SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handle_calendar_upsert,
        ),
        (
            "office.drive_upload",
            "Upload an approved local file to Google Drive (requires explicit approval).",
            DriveUploadInput,
            RiskLevel.HIGH,
            True,
            SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handle_drive_upload,
        ),
        (
            "office.drive_share",
            "Share a Google Drive file externally (requires explicit CRITICAL approval).",
            DriveShareInput,
            RiskLevel.CRITICAL,
            True,
            SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handle_drive_share,
        ),
    ]
    for name, desc, schema, risk, needs_apr, side_effect, handler in simple_tools:
        registry.register(
            ToolDefinition(
                name=name,
                description=desc,
                category="office",
                risk_level=risk,
                requires_approval=needs_apr,
                input_model=schema,
                output_model=GenericToolOutput,
                timeout_seconds=30.0,
                side_effect=side_effect,
                handler=handler,
            )
        )
