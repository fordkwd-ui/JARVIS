"""Optional Gmail, Google Calendar, and Google Drive integrations with minimal OAuth scopes."""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import Callable
from email.message import EmailMessage
from pathlib import Path
from typing import Any

from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build as google_discovery_build
from googleapiclient.http import MediaFileUpload
from pydantic import BaseModel, Field

from backend.app.config import Settings
from backend.core.permissions import (
    ApprovalRequiredError,
    PermissionEngine,
    PolicyViolationError,
    RiskLevel,
)
from backend.office.privacy import ConfidentialRecordGuard
from backend.security.credentials import SecretRegistry

GOOGLE_TOKEN_SECRET_NAME = "google_oauth_token_json"

# Least-privilege scopes per capability (never full account access)
MINIMAL_SCOPES: dict[str, str] = {
    "gmail_readonly": "https://www.googleapis.com/auth/gmail.readonly",
    "gmail_compose": "https://www.googleapis.com/auth/gmail.compose",
    "calendar_readonly": "https://www.googleapis.com/auth/calendar.events.readonly",
    "calendar_events": "https://www.googleapis.com/auth/calendar.events",
    "drive_file": "https://www.googleapis.com/auth/drive.file",
}

FORBIDDEN_BROAD_SCOPES = frozenset(
    {
        "https://mail.google.com/",
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/drive.readonly",
        "https://www.googleapis.com/auth/calendar",
        "https://www.googleapis.com/auth/admin.directory.user",
    }
)


class GoogleUnavailableError(RuntimeError):
    """Raised when Google integration is disabled or OAuth credentials are missing."""


class GoogleIntegrationStatus(BaseModel):
    gmail_enabled: bool
    calendar_enabled: bool
    drive_enabled: bool
    oauth_configured: bool
    token_present: bool
    granted_scopes: list[str] = Field(default_factory=list)
    minimal_scopes_enforced: bool = True


ServiceFactory = Callable[[str, str, Credentials], Any]


class GoogleWorkspaceClient:
    """Official Google API client with least-privilege OAuth scopes and explicit approvals."""

    def __init__(
        self,
        *,
        settings: Settings,
        secrets: SecretRegistry,
        permissions: PermissionEngine,
        privacy_guard: ConfidentialRecordGuard,
        service_factory: ServiceFactory | None = None,
    ) -> None:
        self._settings = settings
        self._secrets = secrets
        self._permissions = permissions
        self._privacy = privacy_guard
        self._service_factory = service_factory or self._default_service_factory

    @staticmethod
    def _default_service_factory(service_name: str, version: str, creds: Credentials) -> Any:
        return google_discovery_build(
            service_name, version, credentials=creds, cache_discovery=False
        )

    def resolve_requested_scopes(
        self,
        *,
        include_gmail_write: bool = False,
        include_calendar_write: bool = False,
        include_drive_file: bool = False,
    ) -> list[str]:
        """Compute exact minimal OAuth scopes needed for enabled Google features."""
        scopes: list[str] = []
        if self._settings.google_gmail_enabled:
            scopes.append(
                MINIMAL_SCOPES["gmail_compose"]
                if include_gmail_write
                else MINIMAL_SCOPES["gmail_readonly"]
            )
        if self._settings.google_calendar_enabled:
            scopes.append(
                MINIMAL_SCOPES["calendar_events"]
                if include_calendar_write
                else MINIMAL_SCOPES["calendar_readonly"]
            )
        if self._settings.google_drive_enabled or include_drive_file:
            if self._settings.google_drive_enabled:
                scopes.append(MINIMAL_SCOPES["drive_file"])
        return list(dict.fromkeys(scopes))

    def validate_scopes(self, scopes: list[str]) -> list[str]:
        if self._settings.google_minimal_scopes_only:
            broad = FORBIDDEN_BROAD_SCOPES.intersection(scopes)
            if broad:
                raise PolicyViolationError(
                    "Overbroad Google OAuth scopes rejected by least-privilege policy: "
                    f"{', '.join(sorted(broad))}"
                )
        return scopes

    def load_credentials(self, *, required_scopes: list[str] | None = None) -> Credentials | None:
        raw, _ = self._secrets.resolve(GOOGLE_TOKEN_SECRET_NAME, "")
        if not raw:
            return None
        info = json.loads(raw)
        granted = list(info.get("scopes") or [])
        if granted:
            self.validate_scopes(granted)
        if required_scopes:
            missing = set(required_scopes) - set(granted)
            if missing and granted:
                missing_str = ", ".join(sorted(missing))
                raise PolicyViolationError(
                    f"Stored OAuth token lacks required narrow scope(s): {missing_str}"
                )
        return Credentials.from_authorized_user_info(info, scopes=granted or required_scopes)

    def save_credentials_json(self, token_json: str) -> None:
        info = json.loads(token_json)
        self.validate_scopes(list(info.get("scopes") or []))
        serialized = json.dumps(info)
        self._secrets.store.set_secret(GOOGLE_TOKEN_SECRET_NAME, serialized)
        self._secrets.register_secret(serialized)
        if info.get("token"):
            self._secrets.register_secret(str(info["token"]))
        if info.get("refresh_token"):
            self._secrets.register_secret(str(info["refresh_token"]))

    def get_authorization_url(
        self,
        *,
        include_gmail_write: bool = False,
        include_calendar_write: bool = False,
        include_drive_file: bool = False,
        redirect_uri: str = "http://127.0.0.1:8000/api/v1/office/google/callback",
    ) -> dict[str, Any]:
        secrets_file = self._settings.google_oauth_client_secrets_file.strip()
        if not secrets_file or not Path(secrets_file).is_file():
            raise GoogleUnavailableError(
                "Configure GOOGLE_OAUTH_CLIENT_SECRETS_FILE with an OAuth client JSON first."
            )
        scopes = self.resolve_requested_scopes(
            include_gmail_write=include_gmail_write,
            include_calendar_write=include_calendar_write,
            include_drive_file=include_drive_file,
        )
        if not scopes:
            raise GoogleUnavailableError("No Google Workspace features are currently enabled.")
        self.validate_scopes(scopes)
        flow = InstalledAppFlow.from_client_secrets_file(
            secrets_file, scopes=scopes, redirect_uri=redirect_uri
        )
        auth_url, state = flow.authorization_url(
            access_type="offline", include_granted_scopes="false", prompt="consent"
        )
        return {"authorization_url": auth_url, "state": state, "scopes": scopes}

    def get_status(self) -> GoogleIntegrationStatus:
        secrets_file = self._settings.google_oauth_client_secrets_file.strip()
        token_raw, _ = self._secrets.resolve(GOOGLE_TOKEN_SECRET_NAME, "")
        granted: list[str] = []
        if token_raw:
            try:
                granted = list(json.loads(token_raw).get("scopes") or [])
            except json.JSONDecodeError:
                granted = []
        return GoogleIntegrationStatus(
            gmail_enabled=self._settings.google_gmail_enabled,
            calendar_enabled=self._settings.google_calendar_enabled,
            drive_enabled=self._settings.google_drive_enabled,
            oauth_configured=bool(secrets_file),
            token_present=bool(token_raw),
            granted_scopes=granted,
            minimal_scopes_enforced=self._settings.google_minimal_scopes_only,
        )

    def _require_service(
        self,
        *,
        enabled: bool,
        feature_name: str,
        api_name: str,
        version: str,
        required_scopes: list[str],
    ) -> Any:
        if not enabled:
            raise GoogleUnavailableError(f"Google {feature_name} integration is disabled.")
        creds = self.load_credentials(required_scopes=required_scopes)
        if creds is None:
            raise GoogleUnavailableError(
                f"Google {feature_name} OAuth token not connected. Complete OAuth flow first."
            )
        return self._service_factory(api_name, version, creds)

    # --- Gmail ---

    async def create_gmail_draft(self, *, to: str, subject: str, body: str) -> dict[str, Any]:
        service = self._require_service(
            enabled=self._settings.google_gmail_enabled,
            feature_name="Gmail",
            api_name="gmail",
            version="v1",
            required_scopes=[MINIMAL_SCOPES["gmail_compose"]],
        )
        msg = EmailMessage()
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        encoded = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")

        def _call() -> dict[str, Any]:
            res = (
                service.users()
                .drafts()
                .create(userId="me", body={"message": {"raw": encoded}})
                .execute()
            )
            return {"draft_id": res.get("id"), "to": to, "subject": subject}

        return await asyncio.to_thread(_call)

    async def send_email(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        approval_id: str | None = None,
        actor: str = "office_agent",
    ) -> dict[str, Any]:
        if approval_id:
            await self._permissions.verify_approved(approval_id, "office.send_email")
        else:
            apr = await self._permissions.request_approval(
                action=f"Send email to '{to}' with subject '{subject}'",
                tool_name="office.send_email",
                risk_level=RiskLevel.HIGH,
                arguments={"to": to, "subject": subject, "body_preview": body[:160]},
                reason="Sending email externally requires explicit owner approval.",
                requested_by=actor,
            )
            raise ApprovalRequiredError(apr)

        service = self._require_service(
            enabled=self._settings.google_gmail_enabled,
            feature_name="Gmail",
            api_name="gmail",
            version="v1",
            required_scopes=[MINIMAL_SCOPES["gmail_compose"]],
        )
        msg = EmailMessage()
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(body)
        encoded = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")

        def _call() -> dict[str, Any]:
            res = service.users().messages().send(userId="me", body={"raw": encoded}).execute()
            return {"sent": True, "message_id": res.get("id"), "to": to, "subject": subject}

        return await asyncio.to_thread(_call)

    # --- Google Calendar ---

    async def list_calendar_events(
        self,
        *,
        time_min_iso: str,
        time_max_iso: str | None = None,
        max_results: int = 20,
    ) -> list[dict[str, Any]]:
        if not self._settings.google_calendar_enabled:
            return []
        creds = self.load_credentials()
        if creds is None:
            return []
        allowed_cal_scopes = {
            MINIMAL_SCOPES["calendar_readonly"],
            MINIMAL_SCOPES["calendar_events"],
        }
        granted = set(creds.scopes or [])
        if granted and not allowed_cal_scopes.intersection(granted):
            raise PolicyViolationError("OAuth token lacks calendar events read scope.")
        service = self._service_factory("calendar", "v3", creds)

        def _call() -> list[dict[str, Any]]:
            kwargs: dict[str, Any] = {
                "calendarId": "primary",
                "timeMin": time_min_iso,
                "maxResults": max_results,
                "singleEvents": True,
                "orderBy": "startTime",
            }
            if time_max_iso:
                kwargs["timeMax"] = time_max_iso
            resp = service.events().list(**kwargs).execute()
            return [
                {
                    "id": ev.get("id"),
                    "summary": ev.get("summary", "(No title)"),
                    "start": (ev.get("start") or {}).get("dateTime")
                    or (ev.get("start") or {}).get("date"),
                    "end": (ev.get("end") or {}).get("dateTime")
                    or (ev.get("end") or {}).get("date"),
                    "attendees": [a.get("email") for a in (ev.get("attendees") or [])],
                }
                for ev in (resp.get("items") or [])
            ]

        return await asyncio.to_thread(_call)

    async def upsert_calendar_event(
        self,
        *,
        summary: str,
        start_iso: str,
        end_iso: str,
        description: str = "",
        attendees: list[str] | None = None,
        event_id: str | None = None,
        approval_id: str | None = None,
        actor: str = "office_agent",
    ) -> dict[str, Any]:
        if approval_id:
            await self._permissions.verify_approved(approval_id, "office.calendar_write")
        else:
            apr = await self._permissions.request_approval(
                action=f"{'Update' if event_id else 'Create'} calendar event '{summary}'",
                tool_name="office.calendar_write",
                risk_level=RiskLevel.HIGH,
                arguments={"summary": summary, "start": start_iso, "end": end_iso},
                reason="Modifying Google Calendar events requires explicit owner approval.",
                requested_by=actor,
            )
            raise ApprovalRequiredError(apr)

        service = self._require_service(
            enabled=self._settings.google_calendar_enabled,
            feature_name="Calendar",
            api_name="calendar",
            version="v3",
            required_scopes=[MINIMAL_SCOPES["calendar_events"]],
        )
        body: dict[str, Any] = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": start_iso},
            "end": {"dateTime": end_iso},
        }
        if attendees:
            body["attendees"] = [{"email": em} for em in attendees]

        def _call() -> dict[str, Any]:
            if event_id:
                res = (
                    service.events()
                    .patch(calendarId="primary", eventId=event_id, body=body)
                    .execute()
                )
            else:
                res = service.events().insert(calendarId="primary", body=body).execute()
            return {
                "event_id": res.get("id"),
                "summary": res.get("summary"),
                "html_link": res.get("htmlLink"),
            }

        return await asyncio.to_thread(_call)

    # --- Google Drive ---

    async def list_drive_files(self, *, page_size: int = 20) -> list[dict[str, Any]]:
        service = self._require_service(
            enabled=self._settings.google_drive_enabled,
            feature_name="Drive",
            api_name="drive",
            version="v3",
            required_scopes=[MINIMAL_SCOPES["drive_file"]],
        )

        def _call() -> list[dict[str, Any]]:
            resp = (
                service.files()
                .list(
                    pageSize=page_size,
                    fields="files(id, name, mimeType, modifiedTime)",
                )
                .execute()
            )
            return list(resp.get("files") or [])

        return await asyncio.to_thread(_call)

    async def upload_file_to_drive(
        self,
        *,
        file_path: str,
        mime_type: str = "application/octet-stream",
        approval_id: str | None = None,
        actor: str = "office_agent",
    ) -> dict[str, Any]:
        resolved = self._permissions.validate_read_path(file_path)
        self._permissions._assert_not_protected_path(resolved)
        if not resolved.is_file():
            raise FileNotFoundError(f"File '{resolved}' not found.")

        findings = self._privacy.inspect("", source_name=resolved.name)
        if approval_id:
            await self._permissions.verify_approved(approval_id, "office.drive_upload")
        else:
            apr = await self._permissions.request_approval(
                action=f"Upload file '{resolved.name}' to Google Drive",
                tool_name="office.drive_upload",
                risk_level=RiskLevel.HIGH,
                arguments={"file": str(resolved), "privacy_findings": findings},
                reason="Uploading local files to Google Drive requires explicit owner approval.",
                requested_by=actor,
            )
            raise ApprovalRequiredError(apr)

        service = self._require_service(
            enabled=self._settings.google_drive_enabled,
            feature_name="Drive",
            api_name="drive",
            version="v3",
            required_scopes=[MINIMAL_SCOPES["drive_file"]],
        )

        def _call() -> dict[str, Any]:
            media = MediaFileUpload(str(resolved), mimetype=mime_type, resumable=False)
            res = (
                service.files()
                .create(body={"name": resolved.name}, media_body=media, fields="id, name")
                .execute()
            )
            return {"uploaded": True, "file_id": res.get("id"), "name": res.get("name")}

        return await asyncio.to_thread(_call)

    async def share_drive_file(
        self,
        *,
        file_id: str,
        email: str,
        role: str = "reader",
        approval_id: str | None = None,
        actor: str = "office_agent",
    ) -> dict[str, Any]:
        if approval_id:
            await self._permissions.verify_approved(approval_id, "office.drive_share")
        else:
            apr = await self._permissions.request_approval(
                action=f"Share Google Drive file '{file_id}' with '{email}' ({role})",
                tool_name="office.drive_share",
                risk_level=RiskLevel.CRITICAL,
                arguments={"file_id": file_id, "email": email, "role": role},
                reason="Sharing Drive documents externally requires explicit owner approval.",
                requested_by=actor,
            )
            raise ApprovalRequiredError(apr)

        service = self._require_service(
            enabled=self._settings.google_drive_enabled,
            feature_name="Drive",
            api_name="drive",
            version="v3",
            required_scopes=[MINIMAL_SCOPES["drive_file"]],
        )

        def _call() -> dict[str, Any]:
            res = (
                service.permissions()
                .create(
                    fileId=file_id,
                    body={"type": "user", "role": role, "emailAddress": email},
                    fields="id",
                )
                .execute()
            )
            return {
                "shared": True,
                "file_id": file_id,
                "email": email,
                "permission_id": res.get("id"),
            }

        return await asyncio.to_thread(_call)
