"""Subsystem 13: Monitoring, real system telemetry, and persistent audit logs."""

from __future__ import annotations

import json
import os
import platform
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import psutil
from pydantic import BaseModel, Field

from backend.app.events import EventBus
from backend.storage.database import DatabaseManager


class AuditRecord(BaseModel):
    id: str
    event_type: str
    actor: str
    subsystem: str
    severity: str
    summary: str
    details: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class SystemTelemetry(BaseModel):
    hostname: str
    platform: str
    python_version: str
    cpu_count_logical: int
    cpu_percent: float
    memory_total_mb: float
    memory_available_mb: float
    memory_percent: float
    disk_path: str
    disk_total_gb: float
    disk_free_gb: float
    disk_percent: float
    process_pid: int
    process_rss_mb: float
    process_uptime_seconds: float
    boot_time_utc: str
    collected_at_utc: str


class AuditMonitor:
    """Persists audit events to SQLite and collects real Windows/process telemetry."""

    def __init__(self, db: DatabaseManager, event_bus: EventBus, data_dir: str = ".") -> None:
        self._db = db
        self._event_bus = event_bus
        self._data_dir = data_dir
        self._started_monotonic = time.monotonic()

    async def record(
        self,
        *,
        event_type: str,
        subsystem: str,
        summary: str,
        actor: str = "system",
        severity: str = "info",
        details: dict[str, Any] | None = None,
    ) -> AuditRecord:
        created_at = datetime.now(UTC).isoformat()
        record_id = f"aud_{uuid.uuid4().hex[:16]}"
        payload_details = details or {}
        await self._db.execute(
            """
            INSERT INTO audit_logs (
                id, event_type, actor, subsystem, severity, summary, details_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                event_type,
                actor,
                subsystem,
                severity,
                summary,
                json.dumps(payload_details, default=str),
                created_at,
            ),
        )
        record = AuditRecord(
            id=record_id,
            event_type=event_type,
            actor=actor,
            subsystem=subsystem,
            severity=severity,
            summary=summary,
            details=payload_details,
            created_at=created_at,
        )
        await self._event_bus.publish(
            topic="audit.recorded",
            source=subsystem,
            payload=record.model_dump(),
        )
        return record

    async def query(
        self,
        *,
        limit: int = 50,
        subsystem: str | None = None,
        severity: str | None = None,
        event_type: str | None = None,
    ) -> list[AuditRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if subsystem:
            clauses.append("subsystem = ?")
            params.append(subsystem)
        if severity:
            clauses.append("severity = ?")
            params.append(severity)
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        rows = await self._db.fetch_all(
            f"SELECT * FROM audit_logs {where_sql} ORDER BY created_at DESC LIMIT ?",
            tuple(params),
        )
        return [
            AuditRecord(
                id=r["id"],
                event_type=r["event_type"],
                actor=r["actor"],
                subsystem=r["subsystem"],
                severity=r["severity"],
                summary=r["summary"],
                details=json.loads(r["details_json"] or "{}"),
                created_at=r["created_at"],
            )
            for r in rows
        ]

    def collect_system_telemetry(self) -> SystemTelemetry:
        """Return live OS and process metrics via psutil (never fabricated)."""
        vm = psutil.virtual_memory()
        disk_target = os.path.abspath(self._data_dir)
        disk = psutil.disk_usage(disk_target)
        proc = psutil.Process(os.getpid())
        mem_info = proc.memory_info()
        boot_dt = datetime.fromtimestamp(psutil.boot_time(), tz=UTC)
        now_dt = datetime.now(UTC)

        return SystemTelemetry(
            hostname=platform.node(),
            platform=platform.platform(),
            python_version=platform.python_version(),
            cpu_count_logical=psutil.cpu_count(logical=True) or 1,
            cpu_percent=float(psutil.cpu_percent(interval=None)),
            memory_total_mb=round(vm.total / (1024 * 1024), 2),
            memory_available_mb=round(vm.available / (1024 * 1024), 2),
            memory_percent=float(vm.percent),
            disk_path=disk_target,
            disk_total_gb=round(disk.total / (1024 * 1024 * 1024), 2),
            disk_free_gb=round(disk.free / (1024 * 1024 * 1024), 2),
            disk_percent=float(disk.percent),
            process_pid=proc.pid,
            process_rss_mb=round(mem_info.rss / (1024 * 1024), 2),
            process_uptime_seconds=round(time.monotonic() - self._started_monotonic, 2),
            boot_time_utc=boot_dt.isoformat(),
            collected_at_utc=now_dt.isoformat(),
        )
