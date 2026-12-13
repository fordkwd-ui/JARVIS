"""Tests for the JARVIS Office & Productivity Agent and Google Workspace integrations."""

from __future__ import annotations

import asyncio
import csv
import json
from pathlib import Path
from typing import Any

import docx
import openpyxl
import pytest
from fastapi.testclient import TestClient
from pptx import Presentation
from pypdf import PdfReader

from backend.ai.base import AIResponse, TokenUsage
from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.app.main import create_app
from backend.core.permissions import ApprovalRequiredError, PolicyViolationError
from backend.office.documents import DocxSectionSpec, ExcelSheetSpec, PptxSlideSpec
from backend.office.google_workspace import (
    GOOGLE_TOKEN_SECRET_NAME,
    MINIMAL_SCOPES,
    GoogleWorkspaceClient,
)
from backend.office.privacy import ConfidentialRecordGuard
from backend.scheduler.service import CreateJobRequest
from backend.security.credentials import InMemoryCredentialStore


def _make_settings(
    tmp_path: Path,
    *,
    api_token: str = "",
    enable_google: bool = False,
) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "office_test.db",
        jarvis_backup_dir=tmp_path / "data" / "backups",
        jarvis_workspace_root=tmp_path,
        jarvis_allowed_read_roots=str(tmp_path),
        jarvis_allowed_write_roots=str(tmp_path),
        jarvis_api_token=api_token,
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=False,
        telegram_enabled=False,
        hermes_integration_mode="disabled",
        google_gmail_enabled=enable_google,
        google_calendar_enabled=enable_google,
        google_drive_enabled=enable_google,
        google_minimal_scopes_only=True,
    )


@pytest.mark.asyncio
async def test_generate_and_verify_all_document_formats_and_templates(tmp_path: Path) -> None:
    c = AppContainer.build(_make_settings(tmp_path), credential_store=InMemoryCredentialStore())
    await c.startup()
    try:
        # 1. Word (.docx) from user template with placeholders + section table
        tpl_docx_path = tmp_path / "client_template.docx"
        tpl_doc = docx.Document()
        tpl_doc.add_paragraph("Prepared for {{client_name}} in {{quarter}}.")
        tpl_doc.save(str(tpl_docx_path))

        docx_res = await c.office.generate_document(
            fmt="docx",
            filename="q4_brief.docx",
            title="Quarterly Executive Summary",
            subtitle="Prepared cleanly by JARVIS",
            template_path=str(tpl_docx_path),
            placeholders={"client_name": "Acme Corp", "quarter": "Q4 2026"},
            sections=[
                DocxSectionSpec(
                    heading="Milestones",
                    paragraphs=["All backend subsystems passed tests."],
                    bullets=["Word generation verified", "PDF export verified"],
                    table_headers=["Metric", "Value"],
                    table_rows=[["Uptime", "99.95%"]],
                )
            ],
            required_terms=["Acme Corp", "Q4 2026", "99.95%"],
        )
        assert docx_res.verified is True
        reopened_docx = docx.Document(docx_res.path)
        joined_docx = "\n".join(p.text for p in reopened_docx.paragraphs)
        assert "Prepared for Acme Corp in Q4 2026." in joined_docx

        # 2. Excel (.xlsx) with multiple sheets and formula + existing template support
        xlsx_res = await c.office.generate_document(
            fmt="xlsx",
            filename="budget.xlsx",
            title="Q4 Budget",
            sheets=[
                ExcelSheetSpec(
                    name="Expenses",
                    headers=["Category", "Amount"],
                    rows=[["Cloud API", 0], ["Storage", 15], ["Total", "=SUM(B2:B3)"]],
                ),
                ExcelSheetSpec(name="Notes", headers=["Note"], rows=[["Zero paid AI budget"]]),
            ],
        )
        assert xlsx_res.verified is True
        wb = openpyxl.load_workbook(xlsx_res.path, data_only=False)
        assert wb.sheetnames == ["Expenses", "Notes"]
        assert wb["Expenses"]["B4"].value == "=SUM(B2:B3)"
        wb.close()

        # 3. PowerPoint (.pptx) deck with slides, bullets, table & speaker notes
        pptx_res = await c.office.generate_document(
            fmt="pptx",
            filename="roadmap.pptx",
            title="JARVIS Roadmap",
            subtitle="2026 Overview",
            slides=[
                PptxSlideSpec(
                    title="Architecture Highlights",
                    bullets=["SQLite FTS5", "Zero paid LLM budget"],
                    notes="Emphasize privacy and verification.",
                    table_headers=["Module", "Status"],
                    table_rows=[["Office Agent", "Ready"]],
                )
            ],
        )
        assert pptx_res.verified is True
        prs = Presentation(pptx_res.path)
        assert len(prs.slides) == 2
        assert prs.slides[1].shapes.title.text == "Architecture Highlights"

        # 4. PDF report via ReportLab verified with pypdf
        pdf_res = await c.office.generate_document(
            fmt="pdf",
            filename="audit_report.pdf",
            title="JARVIS System Report",
            subtitle="Confidentiality & Uptime Check",
            sections=[
                DocxSectionSpec(
                    heading="Verification Summary",
                    bullets=["All 5 formats verified via independent re-read."],
                    table_headers=["Check", "Outcome"],
                    table_rows=[["Workspace Isolation", "PASS"]],
                )
            ],
            required_terms=["JARVIS System Report", "Workspace Isolation"],
        )
        assert pdf_res.verified is True
        reader = PdfReader(pdf_res.path)
        assert len(reader.pages) >= 1
        assert "Workspace Isolation" in (reader.pages[0].extract_text() or "")

        # 5. CSV export verified via csv.reader
        csv_res = await c.office.generate_document(
            fmt="csv",
            filename="tasks_export.csv",
            title="Tasks Export",
            csv_headers=["ID", "Status"],
            csv_rows=[["tsk_1", "completed"], ["tsk_2", "open"]],
        )
        assert csv_res.verified is True

        def _read_csv() -> list[list[str]]:
            with Path(csv_res.path).open("r", encoding="utf-8") as fh:
                return list(csv.reader(fh))

        rows = await asyncio.to_thread(_read_csv)
        assert rows == [["ID", "Status"], ["tsk_1", "completed"], ["tsk_2", "open"]]

        # Writing outside approved workspace directories must fail
        outside_path = Path("C:/Windows/Temp/jarvis_escape.pdf")
        with pytest.raises(PolicyViolationError):
            await c.office.generate_document(
                fmt="pdf",
                filename=str(outside_path),
                title="Blocked",
            )
    finally:
        await c.shutdown()


@pytest.mark.asyncio
async def test_confidential_record_protection_and_approval_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = AppContainer.build(_make_settings(tmp_path), credential_store=InMemoryCredentialStore())
    await c.startup()
    try:
        # Generate a confidential tax/government PDF
        conf_pdf = await c.office.generate_document(
            fmt="pdf",
            filename="tax_filing.pdf",
            title="Personal Tax Return Record",
            sections=[
                DocxSectionSpec(
                    heading="Filing Info",
                    paragraphs=[
                        "Taxpayer ID: SSN 123-45-6789",
                        "Form W-2 Wage Summary and Bank Account Number 987654321",
                    ],
                )
            ],
        )

        cloud_calls = 0

        async def _fake_complete(*args: Any, **kwargs: Any) -> AIResponse:
            nonlocal cloud_calls
            cloud_calls += 1
            return AIResponse(
                provider="gemini",
                model="gemini-2.5-flash",
                content="Approved cloud summary completed.",
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                latency_ms=10.0,
            )

        monkeypatch.setattr(c.ai_manager, "any_configured", lambda: True)
        monkeypatch.setattr(c.ai_manager, "complete", _fake_complete)

        # Sending confidential record to free Cloud AI MUST block until explicitly approved
        with pytest.raises(ApprovalRequiredError) as exc_info:
            await c.office.summarize_document(file_path=conf_pdf.path, use_ai=True)
        assert cloud_calls == 0
        assert exc_info.value.approval.tool_name == "office.cloud_ai_confidential"

        # Deterministic local fallback works safely without Cloud AI
        local_sum = await c.office.summarize_document(file_path=conf_pdf.path, use_ai=False)
        assert local_sum["method"] == "deterministic_local"
        assert cloud_calls == 0

        # Explicit owner approval allows Cloud AI summarization
        apr_id = exc_info.value.approval.id
        await c.permissions.decide(apr_id, approve=True, decision_by="owner")
        cloud_sum = await c.office.summarize_document(
            file_path=conf_pdf.path, use_ai=True, approval_id=apr_id
        )
        assert cloud_calls == 1
        assert "Approved cloud summary" in cloud_sum["summary"]
    finally:
        await c.shutdown()


@pytest.mark.asyncio
async def test_productivity_workflows_scheduler_memory_and_events(tmp_path: Path) -> None:
    c = AppContainer.build(_make_settings(tmp_path), credential_store=InMemoryCredentialStore())
    await c.startup()
    topics: list[str] = []
    try:
        async with c.event_bus.subscribe() as sub:
            proj_dir = tmp_path / "ui_proj"
            await asyncio.to_thread(proj_dir.mkdir, parents=True, exist_ok=True)
            proj = await c.dev_agent.register_project(name="jarvis-ui", root_path=str(proj_dir))
            todo = await c.office.add_todo(
                title="Prepare quarterly architecture deck",
                priority="high",
                due_date="2026-12-14",
                project_id=proj.id,
            )
            assert len(await c.office.list_todos()) == 1

            # Schedule a recurring morning plan via TaskSchedulerService
            job = await c.scheduler.create_job(
                CreateJobRequest(
                    name="morning-briefing",
                    tool_name="office.daily_plan",
                    tool_args={"export_format": "pdf"},
                    cron_expr="0 8 * * *",
                )
            )
            ran_job = await c.scheduler.run_job_now(job.id, actor="owner")
            assert ran_job.last_status == "completed"

            # Prepare meeting brief + project status report
            meeting = await c.office.prepare_meeting(
                title="Architecture Review",
                attendees=["owner@example.com"],
                project_id=proj.id,
                export_format="docx",
            )
            assert meeting["exported_document"]["verified"] is True

            status_pdf = await c.office.generate_project_status_report(
                project_id=proj.id, fmt="pdf"
            )
            assert status_pdf.verified is True
            assert "jarvis-ui" in (PdfReader(status_pdf.path).pages[0].extract_text() or "")

            done = await c.office.complete_todo(todo.id)
            assert done is not None and done.status == "completed"
            assert await c.office.list_todos(include_completed=False) == []

            while not sub.empty():
                topics.append(sub.get_nowait().topic)
        assert "office.todo_added" in topics
        assert "office.daily_plan_generated" in topics
        assert "office.meeting_prepared" in topics
        assert "office.document_created" in topics
        assert "office.todo_completed" in topics
    finally:
        await c.shutdown()


@pytest.mark.asyncio
async def test_google_workspace_minimal_scopes_and_approvals(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path, enable_google=True)
    c = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c.startup()
    try:
        # 1. Least-privilege scope validation rejects broad account scopes
        scopes = c.google_workspace.resolve_requested_scopes(
            include_gmail_write=True,
            include_calendar_write=True,
            include_drive_file=True,
        )
        assert set(scopes) == {
            MINIMAL_SCOPES["gmail_compose"],
            MINIMAL_SCOPES["calendar_events"],
            MINIMAL_SCOPES["drive_file"],
        }
        with pytest.raises(PolicyViolationError):
            c.google_workspace.validate_scopes(["https://mail.google.com/"])
        with pytest.raises(PolicyViolationError):
            c.google_workspace.validate_scopes(["https://www.googleapis.com/auth/drive"])

        # 2. Wire mocked official Google API resources using minimal OAuth token
        calls: list[str] = []

        class _Exec:
            def __init__(self, label: str, result: Any) -> None:
                self._label = label
                self._result = result

            def execute(self) -> Any:
                calls.append(self._label)
                return self._result

        class _FakeGoogleService:
            def __init__(self, api_name: str) -> None:
                self._api = api_name

            def users(self) -> Any:
                return self

            def drafts(self) -> Any:
                return self

            def messages(self) -> Any:
                return self

            def events(self) -> Any:
                return self

            def files(self) -> Any:
                return self

            def permissions(self) -> Any:
                return self

            def create(self, **kwargs: Any) -> _Exec:
                if self._api == "gmail":
                    return _Exec("gmail.draft.create", {"id": "dr_1"})
                if "media_body" in kwargs:
                    return _Exec("drive.file.upload", {"id": "drv_1", "name": "note.txt"})
                return _Exec("drive.permission.create", {"id": "perm_1"})

            def send(self, **kwargs: Any) -> _Exec:
                return _Exec("gmail.message.send", {"id": "msg_1"})

            def list(self, **kwargs: Any) -> _Exec:
                if self._api == "calendar":
                    return _Exec(
                        "calendar.events.list",
                        {
                            "items": [
                                {
                                    "id": "ev_1",
                                    "summary": "Standup",
                                    "start": {"dateTime": "2026-12-13T09:00:00Z"},
                                }
                            ]
                        },
                    )
                return _Exec("drive.files.list", {"files": [{"id": "drv_1", "name": "note.txt"}]})

            def insert(self, **kwargs: Any) -> _Exec:
                return _Exec(
                    "calendar.events.insert",
                    {"id": "ev_2", "summary": "Sync", "htmlLink": "https://cal/2"},
                )

        privacy = ConfidentialRecordGuard(permissions=c.permissions, egress_guard=c.egress_guard)
        gclient = GoogleWorkspaceClient(
            settings=settings,
            secrets=c.secrets,
            permissions=c.permissions,
            privacy_guard=privacy,
            service_factory=lambda name, _ver, _creds: _FakeGoogleService(name),
        )
        gclient.save_credentials_json(
            json.dumps(
                {
                    "token": "ya29.fake-access",
                    "refresh_token": "1//fake-refresh",
                    "client_id": "cid",
                    "client_secret": "csec",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "scopes": scopes,
                }
            )
        )
        # Ensure token stays in SecretRegistry, not memory
        assert c.secrets.resolve(GOOGLE_TOKEN_SECRET_NAME, "")[0].startswith("{")

        # Safe reads/drafts succeed without approval
        draft_res = await gclient.create_gmail_draft(
            to="team@example.com", subject="Draft", body="Hello"
        )
        assert draft_res["draft_id"] == "dr_1"
        events = await gclient.list_calendar_events(time_min_iso="2026-12-13T00:00:00Z")
        assert len(events) == 1

        # External mutations require approval first
        sample_file = tmp_path / "note.txt"
        sample_file.write_text("Public meeting summary", encoding="utf-8")

        for coro in (
            gclient.send_email(to="team@example.com", subject="Hi", body="Body"),
            gclient.upsert_calendar_event(
                summary="Sync", start_iso="2026-12-13T10:00:00Z", end_iso="2026-12-13T10:30:00Z"
            ),
            gclient.upload_file_to_drive(file_path=str(sample_file)),
            gclient.share_drive_file(file_id="drv_1", email="colleague@example.com"),
        ):
            with pytest.raises(ApprovalRequiredError) as exc:
                await coro
            await c.permissions.decide(exc.value.approval.id, approve=True, decision_by="owner")

        # Re-running with approved IDs succeeds cleanly via latest approvals
        approvals = await c.permissions.list_approvals()
        by_tool = {a.tool_name: a.id for a in approvals}
        assert (
            await gclient.send_email(
                to="team@example.com",
                subject="Hi",
                body="Body",
                approval_id=by_tool["office.send_email"],
            )
        )["sent"] is True
        assert (
            await gclient.upsert_calendar_event(
                summary="Sync",
                start_iso="2026-12-13T10:00:00Z",
                end_iso="2026-12-13T10:30:00Z",
                approval_id=by_tool["office.calendar_write"],
            )
        )["event_id"] == "ev_2"
        assert (
            await gclient.upload_file_to_drive(
                file_path=str(sample_file), approval_id=by_tool["office.drive_upload"]
            )
        )["uploaded"] is True
        assert (
            await gclient.share_drive_file(
                file_id="drv_1",
                email="colleague@example.com",
                approval_id=by_tool["office.drive_share"],
            )
        )["shared"] is True
    finally:
        await c.shutdown()


def test_office_rest_api_routes(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path, api_token="office-tok"))
    headers = {"Authorization": "Bearer office-tok"}
    with TestClient(app) as client:
        st = client.get("/api/v1/office/status", headers=headers)
        assert st.status_code == 200

        doc = client.post(
            "/api/v1/office/documents/generate",
            headers=headers,
            json={
                "format": "pdf",
                "filename": "api_brief.pdf",
                "title": "API Generated Report",
                "sections": [{"heading": "Overview", "bullets": ["Verified via REST"]}],
            },
        )
        assert doc.status_code == 200
        assert doc.json()["verified"] is True

        todo = client.post(
            "/api/v1/office/todos",
            headers=headers,
            json={"title": "Review Q4 numbers", "priority": "high"},
        )
        assert todo.status_code == 201

        plan = client.post("/api/v1/office/plan/daily", headers=headers, json={})
        assert plan.status_code == 200
        assert len(plan.json()["open_todos"]) == 1

        # External send_email returns HTTP 202 approval prompt
        send_pending = client.post(
            "/api/v1/office/email/send",
            headers=headers,
            json={"to": "user@example.com", "subject": "Update", "body": "Ready"},
        )
        assert send_pending.status_code == 202
