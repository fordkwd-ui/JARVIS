"""Office & Productivity Agent orchestrating documents, plans, todos, meetings, and mail."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel

from backend.ai.base import AIRequest, ChatMessage
from backend.ai.manager import CloudAIManager
from backend.app.config import Settings
from backend.app.events import EventBus
from backend.office.documents import (
    DocumentFormat,
    DocumentGenerationResult,
    DocxSectionSpec,
    ExcelSheetSpec,
    OfficeDocumentEngine,
    PptxSlideSpec,
)
from backend.office.google_workspace import GoogleWorkspaceClient
from backend.office.privacy import ConfidentialRecordGuard
from backend.security.sanitization import (
    UNTRUSTED_DATA_SYSTEM_RULE,
    sanitize_and_frame_untrusted_content,
)
from backend.storage.audit import AuditMonitor
from backend.storage.database import DatabaseManager
from backend.storage.memory import MemoryStore


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class PersonalTodo(BaseModel):
    id: str
    title: str
    priority: Literal["low", "medium", "high"] = "medium"
    due_date: str | None = None
    project_id: str | None = None
    status: Literal["open", "completed"] = "open"
    created_at: str


class OfficeProductivityAgent:
    """High-level office & productivity agent integrated with memory, approvals, and events."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        memory: MemoryStore,
        ai_manager: CloudAIManager,
        documents: OfficeDocumentEngine,
        privacy_guard: ConfidentialRecordGuard,
        google: GoogleWorkspaceClient,
        audit: AuditMonitor,
        event_bus: EventBus,
    ) -> None:
        self._settings = settings
        self._db = db
        self._memory = memory
        self._ai = ai_manager
        self._docs = documents
        self._privacy = privacy_guard
        self._google = google
        self._audit = audit
        self._event_bus = event_bus

    # --- Document Generation & Summarisation ---

    async def generate_document(
        self,
        *,
        fmt: DocumentFormat,
        filename: str,
        title: str,
        subtitle: str = "",
        sections: list[DocxSectionSpec] | None = None,
        sheets: list[ExcelSheetSpec] | None = None,
        slides: list[PptxSlideSpec] | None = None,
        csv_headers: list[str] | None = None,
        csv_rows: list[list[Any]] | None = None,
        template_path: str | None = None,
        placeholders: dict[str, str] | None = None,
        required_terms: list[str] | None = None,
        actor: str = "office_agent",
    ) -> DocumentGenerationResult:
        if fmt == "docx":
            res = await self._docs.create_docx(
                filename=filename,
                title=title,
                subtitle=subtitle,
                sections=sections,
                template_path=template_path,
                placeholders=placeholders,
                required_terms=required_terms,
            )
        elif fmt == "xlsx":
            res = await self._docs.create_xlsx(
                filename=filename,
                title=title,
                sheets=sheets or [ExcelSheetSpec(name="Summary", headers=["Item"], rows=[[title]])],
                template_path=template_path,
            )
        elif fmt == "pptx":
            res = await self._docs.create_pptx(
                filename=filename,
                title=title,
                subtitle=subtitle,
                slides=slides or [PptxSlideSpec(title="Overview", bullets=[title])],
                template_path=template_path,
            )
        elif fmt == "pdf":
            res = await self._docs.create_pdf(
                filename=filename,
                title=title,
                subtitle=subtitle,
                sections=sections,
                required_terms=required_terms,
            )
        elif fmt == "csv":
            res = await self._docs.create_csv(
                filename=filename,
                title=title,
                headers=csv_headers or [],
                rows=csv_rows or [],
            )
        else:
            raise ValueError(f"Unsupported document format: {fmt}")

        await self._audit.record(
            event_type="office.document_created",
            subsystem="office",
            actor=actor,
            severity="info" if res.verified else "warning",
            summary=f"Generated verified {fmt.upper()} document '{title}' -> {res.path}",
            details=res.model_dump(),
        )
        await self._event_bus.publish(
            topic="office.document_created",
            source="office_agent",
            payload=res.model_dump(),
        )
        return res

    async def summarize_document(
        self,
        *,
        file_path: str,
        use_ai: bool = True,
        approval_id: str | None = None,
        actor: str = "office_agent",
    ) -> dict[str, Any]:
        inspected = await self._docs.inspect_document(file_path)
        findings = self._privacy.inspect(inspected.text, source_name=inspected.path)

        summary_text = ""
        method = "deterministic_local"
        if use_ai:
            if findings:
                await self._privacy.authorize_cloud_processing(
                    text=inspected.text,
                    source_name=inspected.path,
                    operation="summarize_document",
                    approval_id=approval_id,
                    actor=actor,
                )
            if self._ai.any_configured():
                framed_doc = sanitize_and_frame_untrusted_content(
                    inspected.text,
                    source=f"document:{inspected.format}",
                    max_chars=6000,
                )
                if framed_doc.injection_warnings:
                    await self._audit.record(
                        event_type="security.prompt_injection_detected",
                        subsystem="office",
                        actor=actor,
                        severity="warning",
                        summary="Neutralized prompt-injection patterns in external document",
                        details={
                            "path": inspected.path,
                            "warnings": framed_doc.injection_warnings,
                        },
                    )
                resp = await self._ai.complete(
                    AIRequest(
                        system_prompt=(
                            "Summarize the document accurately with key points and action items. "
                            f"{UNTRUSTED_DATA_SYSTEM_RULE}"
                        ),
                        messages=[
                            ChatMessage(
                                role="user",
                                content=(
                                    f"Document ({inspected.format}):\n{framed_doc.framed_text}"
                                ),
                            )
                        ],
                        temperature=0.2,
                    )
                )
                summary_text = resp.content.strip()
                method = f"cloud_ai:{resp.provider}"

        if not summary_text:
            lines = [line.strip() for line in inspected.text.splitlines() if line.strip()]
            summary_text = "\n".join(f"- {ln[:160]}" for ln in lines[:8]) or "Empty document."

        if not findings:
            await self._memory.store(
                f"Document summary ({inspected.path}): {summary_text[:400]}",
                key=f"office.doc_summary.{uuid.uuid4().hex[:8]}",
                namespace="office",
                tags=["document", inspected.format],
                source_type="task_result",
                source_ref=inspected.path,
            )
        await self._event_bus.publish(
            topic="office.document_summarized",
            source="office_agent",
            payload={
                "path": inspected.path,
                "format": inspected.format,
                "method": method,
                "confidential_findings": findings,
            },
        )
        return {
            "path": inspected.path,
            "format": inspected.format,
            "metadata": inspected.metadata,
            "summary": summary_text,
            "method": method,
            "confidential_findings": findings,
        }

    # --- Personal Tasks ---

    async def add_todo(
        self,
        *,
        title: str,
        priority: Literal["low", "medium", "high"] = "medium",
        due_date: str | None = None,
        project_id: str | None = None,
    ) -> PersonalTodo:
        todo_id = f"todo_{uuid.uuid4().hex[:12]}"
        now = _utc_now_iso()
        todo = PersonalTodo(
            id=todo_id,
            title=title.strip(),
            priority=priority,
            due_date=due_date,
            project_id=project_id,
            status="open",
            created_at=now,
        )
        await self._memory.store(
            f"[TODO|{priority}] {todo.title}" + (f" (due {due_date})" if due_date else ""),
            key=f"todo.{todo_id}",
            namespace="office_tasks",
            tags=["todo", priority, "open"],
            metadata=todo.model_dump(),
            importance=0.9 if priority == "high" else (0.7 if priority == "medium" else 0.5),
            source_type="user_confirmed",
            source_ref="owner",
            user_confirmed=True,
            project_id=project_id,
        )
        await self._event_bus.publish(
            topic="office.todo_added",
            source="office_agent",
            payload=todo.model_dump(),
        )
        return todo

    async def list_todos(self, *, include_completed: bool = False) -> list[PersonalTodo]:
        records = await self._memory.list_recent(namespace="office_tasks", limit=100)
        todos: list[PersonalTodo] = []
        for rec in records:
            meta = rec.metadata or {}
            if not meta.get("id"):
                continue
            status = str(meta.get("status") or "open")
            if not include_completed and status == "completed":
                continue
            todos.append(PersonalTodo.model_validate(meta))
        return todos

    async def complete_todo(self, todo_id: str) -> PersonalTodo | None:
        records = await self._memory.list_recent(namespace="office_tasks", limit=100)
        for rec in records:
            if rec.key == f"todo.{todo_id}" or (rec.metadata or {}).get("id") == todo_id:
                todo = PersonalTodo.model_validate(rec.metadata)
                updated = todo.model_copy(update={"status": "completed"})
                await self._memory.store(
                    f"[TODO|completed] {updated.title}",
                    key=rec.key,
                    namespace="office_tasks",
                    tags=["todo", updated.priority, "completed"],
                    metadata=updated.model_dump(),
                    importance=0.4,
                    source_type="owner_edit",
                    source_ref="owner",
                    user_confirmed=True,
                    project_id=updated.project_id,
                )
                await self._event_bus.publish(
                    topic="office.todo_completed",
                    source="office_agent",
                    payload=updated.model_dump(),
                )
                return updated
        return None

    # --- Daily Planning, Meeting Prep & Project Status ---

    async def create_daily_plan(
        self,
        *,
        date_str: str | None = None,
        project_id: str | None = None,
        export_format: Literal["docx", "pdf"] | None = None,
    ) -> dict[str, Any]:
        target_date = date_str or datetime.now(UTC).date().isoformat()
        todos = await self.list_todos(include_completed=False)
        events = await self._google.list_calendar_events(
            time_min_iso=f"{target_date}T00:00:00Z",
            time_max_iso=f"{target_date}T23:59:59Z",
        )
        jobs = await self._db.fetch_all(
            "SELECT id, name, next_run_at FROM scheduled_jobs WHERE enabled = 1 LIMIT 10"
        )
        recalled = await self._memory.retrieve_context(
            f"daily plan priorities {target_date}",
            project_id=project_id,
            for_cloud=False,
            limit=5,
        )

        ordered_todos = sorted(
            todos,
            key=lambda t: {"high": 0, "medium": 1, "low": 2}.get(t.priority, 1),
        )
        schedule_blocks: list[dict[str, str]] = [
            {
                "slot": "Morning Focus",
                "items": ", ".join(t.title for t in ordered_todos[:3]) or "Review inbox & projects",
            },
            {
                "slot": "Calendar Meetings",
                "items": ", ".join(f"{e['summary']} ({e.get('start')})" for e in events)
                or "No external calendar meetings",
            },
            {
                "slot": "Scheduled Automations",
                "items": ", ".join(j["name"] for j in jobs) or "None scheduled",
            },
        ]
        plan_doc: DocumentGenerationResult | None = None
        if export_format in {"docx", "pdf"}:
            sections = [
                DocxSectionSpec(
                    heading="Prioritized Tasks",
                    bullets=[f"[{t.priority.upper()}] {t.title}" for t in ordered_todos]
                    or ["No open tasks."],
                ),
                DocxSectionSpec(
                    heading="Schedule & Meetings",
                    table_headers=["Block", "Details"],
                    table_rows=[[b["slot"], b["items"]] for b in schedule_blocks],
                ),
            ]
            plan_doc = await self.generate_document(
                fmt=export_format,
                filename=f"daily_plan_{target_date}.{export_format}",
                title=f"Daily Plan - {target_date}",
                subtitle="Generated by JARVIS Office Agent",
                sections=sections,
            )

        await self._event_bus.publish(
            topic="office.daily_plan_generated",
            source="office_agent",
            payload={"date": target_date, "todo_count": len(ordered_todos), "events": len(events)},
        )
        return {
            "date": target_date,
            "open_todos": [t.model_dump() for t in ordered_todos],
            "calendar_events": events,
            "scheduled_jobs": jobs,
            "recalled_context": recalled.compressed_prompt,
            "schedule_blocks": schedule_blocks,
            "exported_document": plan_doc.model_dump() if plan_doc else None,
        }

    async def prepare_meeting(
        self,
        *,
        title: str,
        attendees: list[str] | None = None,
        agenda: list[str] | None = None,
        project_id: str | None = None,
        export_format: Literal["docx", "pdf"] | None = None,
    ) -> dict[str, Any]:
        recalled = await self._memory.retrieve_context(
            f"meeting {title}",
            project_id=project_id,
            for_cloud=False,
            limit=6,
        )
        project_info = None
        if project_id:
            project_info = await self._db.fetch_one(
                "SELECT id, name, root_path, stack_json FROM dev_projects WHERE id = ?",
                (project_id,),
            )

        agenda_items = list(agenda or ["Context & recent progress", "Open risks", "Action items"])
        brief_sections = [
            DocxSectionSpec(
                heading="Meeting Overview",
                paragraphs=[
                    f"Attendees: {', '.join(attendees) if attendees else 'Owner'}",
                    f"Project: {project_info['name'] if project_info else 'General'}",
                ],
                bullets=agenda_items,
            ),
            DocxSectionSpec(
                heading="Relevant Background",
                paragraphs=[recalled.compressed_prompt or "No prior recorded notes."],
            ),
        ]
        doc_res: DocumentGenerationResult | None = None
        if export_format in {"docx", "pdf"}:
            doc_res = await self.generate_document(
                fmt=export_format,
                filename=f"meeting_brief_{uuid.uuid4().hex[:8]}.{export_format}",
                title=f"Meeting Prep: {title}",
                sections=brief_sections,
            )

        await self._event_bus.publish(
            topic="office.meeting_prepared",
            source="office_agent",
            payload={"title": title, "project_id": project_id},
        )
        return {
            "title": title,
            "attendees": attendees or [],
            "agenda": agenda_items,
            "background": recalled.compressed_prompt,
            "project": project_info,
            "exported_document": doc_res.model_dump() if doc_res else None,
        }

    async def generate_project_status_report(
        self,
        *,
        project_id: str | None = None,
        fmt: Literal["pdf", "docx", "pptx", "xlsx"] = "pdf",
        filename: str = "",
    ) -> DocumentGenerationResult:
        if project_id:
            projects = await self._db.fetch_all(
                "SELECT * FROM dev_projects WHERE id = ?", (project_id,)
            )
        else:
            projects = await self._db.fetch_all(
                "SELECT * FROM dev_projects ORDER BY updated_at DESC LIMIT 10"
            )
        recent_tasks = await self._db.fetch_all(
            "SELECT id, objective, status, updated_at FROM tasks ORDER BY updated_at DESC LIMIT 10"
        )
        dev_history = await self._memory.list_recent(
            namespace="dev_history", project_id=project_id, limit=8
        )

        out_name = filename or f"project_status_{datetime.now(UTC).strftime('%Y%m%d_%H%M%S')}.{fmt}"
        title = "JARVIS Project Status Summary"

        if fmt in {"pdf", "docx"}:
            proj_rows = [
                [p["name"], p["id"], ", ".join(json.loads(p["stack_json"] or "[]"))]
                for p in projects
            ] or [["No registered projects", "-", "-"]]
            task_rows = [
                [t["id"], str(t["objective"])[:45], t["status"]] for t in recent_tasks
            ] or [["-", "No recorded tasks", "-"]]
            sections = [
                DocxSectionSpec(
                    heading="Registered Projects",
                    table_headers=["Project", "ID", "Detected Stack"],
                    table_rows=proj_rows,
                ),
                DocxSectionSpec(
                    heading="Recent Tasks",
                    table_headers=["Task ID", "Objective", "Status"],
                    table_rows=task_rows,
                ),
                DocxSectionSpec(
                    heading="Verification History",
                    bullets=[m.content for m in dev_history] or ["No verification runs yet."],
                ),
            ]
            return await self.generate_document(
                fmt=fmt,
                filename=out_name,
                title=title,
                subtitle=f"Generated {_utc_now_iso()}",
                sections=sections,
            )

        if fmt == "xlsx":
            sheets = [
                ExcelSheetSpec(
                    name="Projects",
                    headers=["Name", "ID", "Stack", "Updated"],
                    rows=[[p["name"], p["id"], p["stack_json"], p["updated_at"]] for p in projects],
                ),
                ExcelSheetSpec(
                    name="Tasks",
                    headers=["Task ID", "Objective", "Status", "Updated"],
                    rows=[
                        [t["id"], t["objective"], t["status"], t["updated_at"]]
                        for t in recent_tasks
                    ],
                ),
            ]
            return await self.generate_document(
                fmt="xlsx", filename=out_name, title=title, sheets=sheets
            )

        slides = [
            PptxSlideSpec(
                title="Registered Projects",
                bullets=[f"{p['name']} ({p['id']})" for p in projects]
                or ["No registered projects."],
            ),
            PptxSlideSpec(
                title="Recent Task & Verification Status",
                bullets=[f"{t['status'].upper()}: {t['objective']}" for t in recent_tasks[:5]]
                or ["No tasks recorded."],
            ),
        ]
        return await self.generate_document(
            fmt="pptx", filename=out_name, title=title, slides=slides
        )

    # --- Email Drafting & Sending ---

    async def draft_email(
        self,
        *,
        to: str,
        subject: str,
        instructions: str,
        push_to_gmail_draft: bool = False,
        use_ai: bool = True,
        approval_id: str | None = None,
        actor: str = "office_agent",
    ) -> dict[str, Any]:
        findings = self._privacy.inspect(instructions, source_name=subject)
        body_text = ""
        method = "deterministic_template"
        if use_ai:
            if findings:
                await self._privacy.authorize_cloud_processing(
                    text=instructions,
                    source_name=subject,
                    operation="draft_email",
                    approval_id=approval_id,
                    actor=actor,
                )
            if self._ai.any_configured():
                framed_inst = sanitize_and_frame_untrusted_content(
                    instructions, source="email_instructions", max_chars=4000
                )
                resp = await self._ai.complete(
                    AIRequest(
                        system_prompt=(
                            "Write a clear, professional email body matching the owner's request. "
                            f"{UNTRUSTED_DATA_SYSTEM_RULE}"
                        ),
                        messages=[
                            ChatMessage(
                                role="user",
                                content=(
                                    f"Recipient: {to}\nSubject: {subject}\n"
                                    f"Goal:\n{framed_inst.framed_text}"
                                ),
                            )
                        ],
                        temperature=0.3,
                    )
                )
                body_text = resp.content.strip()
                method = f"cloud_ai:{resp.provider}"

        if not body_text:
            body_text = f"Hello,\n\n{instructions.strip()}\n\nBest regards,\nJARVIS"

        gmail_draft: dict[str, Any] | None = None
        if push_to_gmail_draft:
            gmail_draft = await self._google.create_gmail_draft(
                to=to, subject=subject, body=body_text
            )

        return {
            "to": to,
            "subject": subject,
            "body": body_text,
            "method": method,
            "gmail_draft": gmail_draft,
            "confidential_findings": findings,
        }
