"""Unified Communication Gateway for local voice, NetBird web, mobile, and Telegram."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from backend.core.orchestrator import OrchestrationRequest, OrchestrationResponse, Orchestrator
from backend.storage.audit import AuditMonitor
from backend.storage.database import DatabaseManager


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _utc_now_iso() -> str:
    return _utc_now().isoformat()


class UnifiedGateway:
    """Routes multi-device channels through the single Orchestrator with dedup & session control."""

    def __init__(
        self,
        *,
        db: DatabaseManager,
        orchestrator: Orchestrator,
        audit: AuditMonitor,
    ) -> None:
        self._db = db
        self._orchestrator = orchestrator
        self._audit = audit
        self._revoked_sessions: set[str] = set()

    async def load_revoked_sessions(self) -> None:
        rows = await self._db.fetch_all(
            "SELECT session_id FROM device_sessions WHERE revoked = 1"
        )
        self._revoked_sessions = {str(r["session_id"]) for r in rows}

    def is_session_revoked(self, session_id: str) -> bool:
        return session_id in self._revoked_sessions

    async def register_device_session(
        self,
        *,
        session_id: str,
        device_name: str,
        device_type: str = "browser",
        channel: str = "netbird_web",
        client_ip: str | None = None,
        netbird_ip: str | None = None,
        user_agent: str | None = None,
        ttl_seconds: int = 43200,
    ) -> dict[str, Any]:
        now = _utc_now()
        now_iso = now.isoformat()
        exp_iso = (now + timedelta(seconds=max(60, ttl_seconds))).isoformat()
        self._revoked_sessions.discard(session_id)
        await self._db.execute(
            """
            INSERT INTO device_sessions (
                session_id, device_name, device_type, channel, client_ip,
                netbird_ip, user_agent, authenticated, revoked,
                last_seen_at, expires_at, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                device_name = excluded.device_name,
                device_type = excluded.device_type,
                channel = excluded.channel,
                client_ip = COALESCE(excluded.client_ip, device_sessions.client_ip),
                netbird_ip = COALESCE(excluded.netbird_ip, device_sessions.netbird_ip),
                user_agent = COALESCE(excluded.user_agent, device_sessions.user_agent),
                revoked = 0,
                last_seen_at = excluded.last_seen_at,
                expires_at = excluded.expires_at
            """,
            (
                session_id,
                device_name,
                device_type,
                channel,
                client_ip,
                netbird_ip,
                user_agent,
                now_iso,
                exp_iso,
                now_iso,
            ),
        )
        return await self.get_device_session(session_id) or {"session_id": session_id}

    async def touch_device_session(
        self, session_id: str, *, last_command: str | None = None
    ) -> None:
        now_iso = _utc_now_iso()
        if last_command:
            await self._db.execute(
                "UPDATE device_sessions SET last_seen_at = ?, last_command = ? "
                "WHERE session_id = ?",
                (now_iso, last_command[:240], session_id),
            )
        else:
            await self._db.execute(
                "UPDATE device_sessions SET last_seen_at = ? WHERE session_id = ?",
                (now_iso, session_id),
            )

    async def get_device_session(self, session_id: str) -> dict[str, Any] | None:
        row = await self._db.fetch_one(
            "SELECT * FROM device_sessions WHERE session_id = ?",
            (session_id,),
        )
        return dict(row) if row else None

    async def list_device_sessions(
        self, *, include_revoked: bool = True, limit: int = 50
    ) -> list[dict[str, Any]]:
        if include_revoked:
            rows = await self._db.fetch_all(
                "SELECT * FROM device_sessions ORDER BY last_seen_at DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            )
        else:
            rows = await self._db.fetch_all(
                "SELECT * FROM device_sessions WHERE revoked = 0 "
                "ORDER BY last_seen_at DESC LIMIT ?",
                (max(1, min(limit, 200)),),
            )
        return [dict(r) for r in rows]

    async def revoke_device_session(self, session_id: str, *, actor: str = "owner") -> bool:
        self._revoked_sessions.add(session_id)
        updated = await self._db.execute(
            "UPDATE device_sessions SET revoked = 1, last_seen_at = ? WHERE session_id = ?",
            (_utc_now_iso(), session_id),
        )
        await self._audit.record(
            event_type="security.session_revoked",
            subsystem="gateway",
            actor=actor,
            severity="warning",
            summary=f"Revoked remote session {session_id}",
            details={"session_id": session_id, "db_updated": updated > 0},
        )
        return updated > 0 or session_id in self._revoked_sessions

    async def dispatch_command(
        self,
        *,
        channel: str,
        session_id: str,
        actor: str,
        message: str,
        device_id: str | None = None,
        idempotency_key: str | None = None,
        shared_context_session: str = "owner_primary",
        enable_tools: bool = True,
        route: str = "auto",
    ) -> dict[str, Any]:
        """Dispatch a command safely through the central Orchestrator with idempotency dedup."""
        if idempotency_key:
            existing = await self._db.fetch_one(
                "SELECT * FROM remote_commands WHERE idempotency_key = ?",
                (idempotency_key,),
            )
            if existing is not None:
                return {
                    "deduplicated": True,
                    "command_id": existing["id"],
                    "status": existing["status"],
                    "reply": existing["response_summary"] or "",
                    "session_id": existing["session_id"],
                    "channel": existing["channel"],
                }

        t0 = time.perf_counter()
        # Keep individual device session identifiable while optionally anchoring shared context
        target_session = shared_context_session or session_id
        req = OrchestrationRequest(
            message=message,
            session_id=target_session,
            route=route,  # type: ignore[arg-type]
            enable_tools=enable_tools,
            actor=actor,
        )
        response: OrchestrationResponse = await self._orchestrator.handle_chat(req)
        latency_ms = round((time.perf_counter() - t0) * 1000, 2)

        cmd_id = f"rcm_{uuid.uuid4().hex[:14]}"
        now_iso = _utc_now_iso()
        await self._db.execute(
            """
            INSERT INTO remote_commands (
                id, idempotency_key, session_id, channel, device_id, actor,
                command_text, status, response_summary, latency_ms, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cmd_id,
                idempotency_key,
                session_id,
                channel,
                device_id or session_id,
                actor,
                message[:1000],
                response.status,
                response.reply[:1500],
                latency_ms,
                now_iso,
            ),
        )
        if device_id or session_id:
            await self.touch_device_session(device_id or session_id, last_command=message)

        return {
            "deduplicated": False,
            "command_id": cmd_id,
            "session_id": session_id,
            "context_session_id": target_session,
            "channel": channel,
            "status": response.status,
            "reply": response.reply,
            "provider": response.provider,
            "model": response.model,
            "approval_id": response.approval_id,
            "executed_tools": response.executed_tools,
            "latency_ms": latency_ms,
        }

    async def list_recent_commands(self, limit: int = 30) -> list[dict[str, Any]]:
        rows = await self._db.fetch_all(
            "SELECT * FROM remote_commands ORDER BY created_at DESC LIMIT ?",
            (max(1, min(limit, 200)),),
        )
        return [dict(r) for r in rows]
