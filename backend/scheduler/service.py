"""Subsystem 11: APScheduler + SQLite proactive automation and monitoring engine."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import structlog
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from croniter import croniter
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import create_engine, text

from backend.app.config import Settings
from backend.app.events import EventBus
from backend.core.orchestrator import OrchestrationRequest, Orchestrator
from backend.core.permissions import RiskLevel
from backend.core.tools import SideEffectClass, ToolContext, ToolRegistry
from backend.scheduler.nl_parser import (
    ConditionRule,
    InterpretedSchedule,
    MisfirePolicy,
    NaturalLanguageScheduleParser,
    NotifyPolicy,
    ScheduleKind,
)
from backend.storage.audit import AuditMonitor
from backend.storage.database import DatabaseManager

logger = structlog.get_logger(__name__)

# Module-level dispatcher avoids pickling service instances inside APScheduler's SQLite store.
_ACTIVE_SCHEDULERS: dict[str, TaskSchedulerService] = {}


async def _apscheduler_dispatch(service_key: str, job_id: str) -> None:
    svc = _ACTIVE_SCHEDULERS.get(service_key)
    if svc is None:
        return
    await svc.trigger_from_apscheduler(job_id)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _parse_utc_iso(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


class CreateJobRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    prompt: str | None = None
    tool_name: str | None = None
    tool_args: dict[str, Any] = Field(default_factory=dict)
    cron_expr: str | None = None
    interval_seconds: int | None = Field(default=None, ge=5, le=86400 * 30)
    run_at: datetime | None = None
    enabled: bool = True
    timezone: str = "Asia/Kolkata"
    schedule_kind: ScheduleKind | None = None
    timeout_seconds: float = Field(default=60.0, ge=0.2, le=600.0)
    max_retries: int = Field(default=1, ge=0, le=5)
    misfire_policy: MisfirePolicy = "run_once_if_safe"
    condition: ConditionRule | None = None
    notification_policy: NotifyPolicy = "on_change"
    notify_cooldown_seconds: int = Field(default=0, ge=0, le=86400 * 7)
    natural_language_source: str | None = None
    requires_confirmation: bool = False

    @model_validator(mode="after")
    def _validate_target_and_schedule(self) -> CreateJobRequest:
        if not self.prompt and not self.tool_name:
            raise ValueError("Either 'prompt' or 'tool_name' must be provided.")
        schedules = sum(
            1 for item in (self.cron_expr, self.interval_seconds, self.run_at) if item is not None
        )
        if schedules != 1:
            raise ValueError("Specify exactly one of 'cron_expr', 'interval_seconds', or 'run_at'.")
        if self.cron_expr is not None and not croniter.is_valid(self.cron_expr):
            raise ValueError(f"Invalid cron expression: '{self.cron_expr}'.")
        try:
            ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Invalid timezone '{self.timezone}'.") from exc
        if self.schedule_kind is None:
            if self.run_at is not None:
                self.schedule_kind = "reminder"
            elif self.interval_seconds is not None:
                self.schedule_kind = "conditional" if self.condition else "interval"
            else:
                self.schedule_kind = "daily"
        return self


class ScheduledJobRecord(BaseModel):
    id: str
    name: str
    prompt: str | None = None
    tool_name: str | None = None
    tool_args: dict[str, Any] = Field(default_factory=dict)
    cron_expr: str | None = None
    interval_seconds: int | None = None
    run_at: str | None = None
    enabled: bool
    timezone: str = "Asia/Kolkata"
    schedule_kind: str = "cron"
    timeout_seconds: float = 60.0
    max_retries: int = 1
    misfire_policy: str = "run_once_if_safe"
    condition: ConditionRule | None = None
    notification_policy: str = "on_change"
    notify_cooldown_seconds: int = 0
    last_condition_hash: str | None = None
    last_notified_at: str | None = None
    in_flight: bool = False
    last_run_at: str | None = None
    next_run_at: str | None = None
    last_status: str | None = None
    last_error: str | None = None
    last_result: dict[str, Any] | None = None
    natural_language_source: str | None = None
    requires_confirmation: bool = False
    created_at: str
    updated_at: str


class JobExecutionRecord(BaseModel):
    id: str
    job_id: str
    status: str
    trigger_source: str
    attempt_count: int
    started_at: str
    finished_at: str
    duration_ms: float
    condition_met: bool | None = None
    condition_hash: str | None = None
    notified: bool = False
    missed_replay_skipped: bool = False
    output: dict[str, Any] | None = None
    error: str | None = None


class TaskSchedulerService:
    """APScheduler + SQLite scheduler with misfire safety, deduplication, retries, & alerts."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        tools: ToolRegistry,
        orchestrator: Orchestrator,
        audit: AuditMonitor,
        event_bus: EventBus,
    ) -> None:
        self._settings = settings
        self._db = db
        self._tools = tools
        self._orchestrator = orchestrator
        self._audit = audit
        self._event_bus = event_bus
        self._instance_id = f"sched_{uuid.uuid4().hex[:12]}"
        self._apscheduler: AsyncIOScheduler | None = None
        self._sa_engine: Any = None
        self._job_locks: dict[str, asyncio.Lock] = {}
        self._running_tasks: dict[str, asyncio.Task[Any]] = {}
        self._ai_semaphore = asyncio.Semaphore(settings.jarvis_scheduler_max_concurrent_ai)
        self._nl_parser = NaturalLanguageScheduleParser(
            default_timezone=settings.jarvis_timezone,
            ai_manager=getattr(orchestrator, "_ai", None),
        )

    @staticmethod
    def _compute_next_run(
        *,
        cron_expr: str | None,
        interval_seconds: int | None,
        run_at: str | None,
        timezone_name: str,
        after: datetime,
    ) -> str | None:
        tz = ZoneInfo(timezone_name or "Asia/Kolkata")
        if cron_expr:
            local_after = after.astimezone(tz)
            nxt_local = croniter(cron_expr, local_after).get_next(datetime)
            if nxt_local.tzinfo is None:
                nxt_local = nxt_local.replace(tzinfo=tz)
            return nxt_local.astimezone(UTC).isoformat()
        if interval_seconds:
            return (after.astimezone(UTC) + timedelta(seconds=interval_seconds)).isoformat()
        if run_at:
            target = _parse_utc_iso(run_at)
            return target.isoformat() if target > after.astimezone(UTC) else None
        return None

    @staticmethod
    def _row_to_record(row: dict[str, Any]) -> ScheduledJobRecord:
        cond_raw = row.get("condition_json")
        res_raw = row.get("last_result_json")
        return ScheduledJobRecord(
            id=row["id"],
            name=row["name"],
            prompt=row["prompt"],
            tool_name=row["tool_name"],
            tool_args=json.loads(row["tool_args_json"] or "{}"),
            cron_expr=row["cron_expr"],
            interval_seconds=row["interval_seconds"],
            run_at=row["run_at"],
            enabled=bool(row["enabled"]),
            timezone=row.get("timezone") or "Asia/Kolkata",
            schedule_kind=row.get("schedule_kind") or "cron",
            timeout_seconds=float(row.get("timeout_seconds") or 60.0),
            max_retries=int(row.get("max_retries") if row.get("max_retries") is not None else 1),
            misfire_policy=row.get("misfire_policy") or "run_once_if_safe",
            condition=ConditionRule.model_validate_json(cond_raw) if cond_raw else None,
            notification_policy=row.get("notification_policy") or "on_change",
            notify_cooldown_seconds=int(row.get("notify_cooldown_seconds") or 0),
            last_condition_hash=row.get("last_condition_hash"),
            last_notified_at=row.get("last_notified_at"),
            in_flight=bool(row.get("in_flight", 0)),
            last_run_at=row["last_run_at"],
            next_run_at=row["next_run_at"],
            last_status=row["last_status"],
            last_error=row["last_error"],
            last_result=json.loads(res_raw) if res_raw else None,
            natural_language_source=row.get("natural_language_source"),
            requires_confirmation=bool(row.get("requires_confirmation", 0)),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_execution(row: dict[str, Any]) -> JobExecutionRecord:
        cond_met = row.get("condition_met")
        out_raw = row.get("output_json")
        return JobExecutionRecord(
            id=row["id"],
            job_id=row["job_id"],
            status=row["status"],
            trigger_source=row["trigger_source"],
            attempt_count=int(row["attempt_count"]),
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            duration_ms=float(row["duration_ms"]),
            condition_met=bool(cond_met) if cond_met is not None else None,
            condition_hash=row.get("condition_hash"),
            notified=bool(row.get("notified", 0)),
            missed_replay_skipped=bool(row.get("missed_replay_skipped", 0)),
            output=json.loads(out_raw) if out_raw else None,
            error=row.get("error"),
        )

    def get_status(self) -> dict[str, Any]:
        aps = self._apscheduler
        return {
            "enabled": self._settings.jarvis_scheduler_enabled,
            "engine": "apscheduler_sqlite",
            "running": aps is not None and aps.running,
            "timezone": self._settings.jarvis_timezone,
            "max_concurrent_ai": self._settings.jarvis_scheduler_max_concurrent_ai,
            "apscheduler_jobs": len(aps.get_jobs()) if aps and aps.running else 0,
            "in_flight_jobs": len(self._running_tasks),
        }

    def _build_trigger(
        self, job: ScheduledJobRecord
    ) -> CronTrigger | IntervalTrigger | DateTrigger:
        tz = ZoneInfo(job.timezone)
        if job.cron_expr:
            parts = job.cron_expr.split()
            return CronTrigger(
                minute=parts[0],
                hour=parts[1],
                day=parts[2],
                month=parts[3],
                day_of_week=parts[4],
                timezone=tz,
            )
        if job.interval_seconds:
            return IntervalTrigger(seconds=job.interval_seconds, timezone=tz)
        if job.run_at:
            return DateTrigger(run_date=_parse_utc_iso(job.run_at).astimezone(tz), timezone=tz)
        raise ValueError(f"Job '{job.id}' has no trigger configuration.")

    def _sync_job_to_apscheduler(self, job: ScheduledJobRecord) -> None:
        aps = self._apscheduler
        if aps is None or not aps.running:
            return
        if not job.enabled or job.next_run_at is None:
            with suppress(Exception):
                aps.remove_job(job.id)
            return
        trigger = self._build_trigger(job)
        aps.add_job(
            _apscheduler_dispatch,
            trigger=trigger,
            id=job.id,
            name=job.name,
            args=[self._instance_id, job.id],
            replace_existing=True,
            coalesce=True,
            max_instances=1,
            misfire_grace_time=60,
        )

    def _is_external_or_destructive(self, job: ScheduledJobRecord) -> bool:
        if job.tool_name and self._tools.has_tool(job.tool_name):
            defn = self._tools.get(job.tool_name)
            if defn.side_effect == SideEffectClass.EXTERNAL_SIDE_EFFECT:
                return True
            if defn.risk_level in {RiskLevel.HIGH, RiskLevel.CRITICAL}:
                return True
        if job.prompt:
            lower = job.prompt.lower()
            if any(k in lower for k in ("delete", "send", "push", "deploy", "shutdown", "reset")):
                return True
        return False

    @property
    def jobstore_db_path(self) -> Path:
        return self._db.db_path.with_name(f"{self._db.db_path.stem}_apscheduler.db")

    async def start(self) -> None:
        if not self._settings.jarvis_scheduler_enabled:
            return
        _ACTIVE_SCHEDULERS[self._instance_id] = self
        if self._apscheduler is None or not self._apscheduler.running:
            js_path = self.jobstore_db_path.resolve()

            def _init_engine() -> Any:
                js_path.parent.mkdir(parents=True, exist_ok=True)
                eng = create_engine(
                    f"sqlite:///{js_path.as_posix()}",
                    connect_args={"timeout": 30},
                )
                with eng.begin() as conn:
                    conn.execute(text("PRAGMA journal_mode=WAL;"))
                    conn.execute(text("PRAGMA busy_timeout=5000;"))
                return eng

            self._sa_engine = await asyncio.to_thread(_init_engine)
            jobstore = SQLAlchemyJobStore(engine=self._sa_engine, tablename="apscheduler_jobs")
            self._apscheduler = AsyncIOScheduler(
                jobstores={"default": jobstore},
                timezone=ZoneInfo(self._settings.jarvis_timezone),
                job_defaults={"coalesce": True, "max_instances": 1, "misfire_grace_time": 60},
            )
            self._apscheduler.start(paused=True)
            await self.reconcile_missed_jobs(trigger_source="startup_recovery")
            for job in await self.list_jobs():
                self._sync_job_to_apscheduler(job)
            self._apscheduler.resume()
            logger.info(
                "scheduler.started",
                engine="apscheduler_sqlite",
                timezone=self._settings.jarvis_timezone,
            )

    async def stop(self) -> None:
        for task in list(self._running_tasks.values()):
            task.cancel()
        for task in list(self._running_tasks.values()):
            with suppress(asyncio.CancelledError):
                await task
        self._running_tasks.clear()

        if self._apscheduler is not None:
            if self._apscheduler.running:
                self._apscheduler.shutdown(wait=False)
            self._apscheduler = None
        if self._sa_engine is not None:
            await asyncio.to_thread(self._sa_engine.dispose)
            self._sa_engine = None
        _ACTIVE_SCHEDULERS.pop(self._instance_id, None)
        logger.info("scheduler.stopped")

    async def interpret_schedule(
        self,
        command: str,
        *,
        timezone_name: str | None = None,
        use_ai: bool = True,
    ) -> InterpretedSchedule:
        return await self._nl_parser.parse(
            command,
            timezone_name=timezone_name or self._settings.jarvis_timezone,
            use_ai=use_ai,
        )

    async def schedule_from_natural_language(
        self,
        command: str,
        *,
        confirm: bool = False,
        timezone_name: str | None = None,
        use_ai: bool = True,
    ) -> dict[str, Any]:
        """Parse NL schedule; require confirmation before enabling ambiguous/consequential jobs."""
        interpreted = await self.interpret_schedule(
            command, timezone_name=timezone_name, use_ai=use_ai
        )
        if interpreted.requires_confirmation and not confirm:
            return {
                "status": "confirmation_required",
                "interpreted": interpreted.model_dump(mode="json"),
                "job": None,
            }
        req = CreateJobRequest(
            name=interpreted.name,
            prompt=interpreted.prompt,
            tool_name=interpreted.tool_name,
            tool_args=interpreted.tool_args,
            cron_expr=interpreted.cron_expr,
            interval_seconds=interpreted.interval_seconds,
            run_at=interpreted.run_at,
            enabled=True,
            timezone=interpreted.timezone,
            schedule_kind=interpreted.schedule_kind,
            condition=interpreted.condition,
            notification_policy=interpreted.notification_policy,
            misfire_policy=interpreted.misfire_policy,
            natural_language_source=command,
            requires_confirmation=interpreted.requires_confirmation,
        )
        job = await self.create_job(req)
        return {
            "status": "scheduled",
            "interpreted": interpreted.model_dump(mode="json"),
            "job": job.model_dump(mode="json"),
        }

    async def create_job(self, req: CreateJobRequest) -> ScheduledJobRecord:
        now = _utc_now()
        run_at_iso = req.run_at.astimezone(UTC).isoformat() if req.run_at else None
        next_run = (
            self._compute_next_run(
                cron_expr=req.cron_expr,
                interval_seconds=req.interval_seconds,
                run_at=run_at_iso,
                timezone_name=req.timezone,
                after=now,
            )
            if req.enabled
            else None
        )
        job_id = f"job_{uuid.uuid4().hex[:16]}"
        now_iso = now.isoformat()
        await self._db.execute(
            """
            INSERT INTO scheduled_jobs (
                id, name, prompt, tool_name, tool_args_json, cron_expr,
                interval_seconds, run_at, enabled, timezone, schedule_kind,
                timeout_seconds, max_retries, misfire_policy, condition_json,
                notification_policy, notify_cooldown_seconds,
                natural_language_source, requires_confirmation,
                next_run_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                req.name,
                req.prompt,
                req.tool_name,
                json.dumps(req.tool_args),
                req.cron_expr,
                req.interval_seconds,
                run_at_iso,
                1 if req.enabled else 0,
                req.timezone,
                req.schedule_kind or "cron",
                req.timeout_seconds,
                req.max_retries,
                req.misfire_policy,
                req.condition.model_dump_json() if req.condition else None,
                req.notification_policy,
                req.notify_cooldown_seconds,
                req.natural_language_source,
                1 if req.requires_confirmation else 0,
                next_run,
                now_iso,
                now_iso,
            ),
        )
        job = await self.get_job(job_id)
        assert job is not None
        self._sync_job_to_apscheduler(job)
        await self._audit.record(
            event_type="scheduler.job_created",
            subsystem="scheduler",
            summary=f"Created job '{job.name}' ({job.id}) [{job.timezone}]",
            details={"schedule_kind": job.schedule_kind, "next_run_at": job.next_run_at},
        )
        return job

    async def get_job(self, job_id: str) -> ScheduledJobRecord | None:
        row = await self._db.fetch_one("SELECT * FROM scheduled_jobs WHERE id = ?", (job_id,))
        return self._row_to_record(row) if row else None

    async def list_jobs(self) -> list[ScheduledJobRecord]:
        rows = await self._db.fetch_all("SELECT * FROM scheduled_jobs ORDER BY created_at DESC")
        return [self._row_to_record(r) for r in rows]

    async def list_upcoming(self, *, limit: int = 20) -> list[dict[str, Any]]:
        rows = await self._db.fetch_all(
            """
            SELECT * FROM scheduled_jobs
            WHERE enabled = 1 AND next_run_at IS NOT NULL
            ORDER BY next_run_at ASC
            LIMIT ?
            """,
            (max(1, min(limit, 100)),),
        )
        upcoming: list[dict[str, Any]] = []
        for r in rows:
            rec = self._row_to_record(r)
            tz = ZoneInfo(rec.timezone)
            local_iso = (
                _parse_utc_iso(rec.next_run_at).astimezone(tz).isoformat()
                if rec.next_run_at
                else None
            )
            upcoming.append(
                {
                    "id": rec.id,
                    "name": rec.name,
                    "schedule_kind": rec.schedule_kind,
                    "timezone": rec.timezone,
                    "next_run_utc": rec.next_run_at,
                    "next_run_local": local_iso,
                    "tool_name": rec.tool_name,
                }
            )
        return upcoming

    async def list_executions(
        self, *, job_id: str | None = None, limit: int = 30
    ) -> list[JobExecutionRecord]:
        clamped = max(1, min(limit, 200))
        if job_id:
            rows = await self._db.fetch_all(
                """
                SELECT * FROM job_executions
                WHERE job_id = ?
                ORDER BY started_at DESC
                LIMIT ?
                """,
                (job_id, clamped),
            )
        else:
            rows = await self._db.fetch_all(
                "SELECT * FROM job_executions ORDER BY started_at DESC LIMIT ?",
                (clamped,),
            )
        return [self._row_to_execution(r) for r in rows]

    async def set_enabled(self, job_id: str, enabled: bool) -> ScheduledJobRecord:
        job = await self.get_job(job_id)
        if job is None:
            raise KeyError(f"Job '{job_id}' not found.")
        now = _utc_now()
        next_run = (
            self._compute_next_run(
                cron_expr=job.cron_expr,
                interval_seconds=job.interval_seconds,
                run_at=job.run_at,
                timezone_name=job.timezone,
                after=now,
            )
            if enabled
            else None
        )
        await self._db.execute(
            "UPDATE scheduled_jobs SET enabled = ?, next_run_at = ?, updated_at = ? WHERE id = ?",
            (1 if enabled else 0, next_run, now.isoformat(), job_id),
        )
        updated = await self.get_job(job_id)
        assert updated is not None
        self._sync_job_to_apscheduler(updated)
        return updated

    async def cancel_job_run(self, job_id: str, *, disable: bool = False) -> ScheduledJobRecord:
        """Cancel any active execution for job_id cleanly and optionally pause future runs."""
        job = await self.get_job(job_id)
        if job is None:
            raise KeyError(f"Job '{job_id}' not found.")
        task = self._running_tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await self._db.execute(
            "UPDATE scheduled_jobs SET in_flight = 0, last_status = 'cancelled', updated_at = ? "
            "WHERE id = ?",
            (_utc_now().isoformat(), job_id),
        )
        if disable:
            return await self.set_enabled(job_id, False)
        refreshed = await self.get_job(job_id)
        assert refreshed is not None
        return refreshed

    async def delete_job(self, job_id: str) -> bool:
        task = self._running_tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
        if self._apscheduler is not None and self._apscheduler.running:
            with suppress(Exception):
                self._apscheduler.remove_job(job_id)
        affected = await self._db.execute("DELETE FROM scheduled_jobs WHERE id = ?", (job_id,))
        return affected > 0

    async def run_job_now(self, job_id: str, *, actor: str = "scheduler") -> ScheduledJobRecord:
        job = await self.get_job(job_id)
        if job is None:
            raise KeyError(f"Job '{job_id}' not found.")
        return await self._execute_job(job, actor=actor, trigger_source="manual")

    async def trigger_from_apscheduler(self, job_id: str) -> None:
        job = await self.get_job(job_id)
        if job is None or not job.enabled:
            return
        await self._execute_job(job, actor="scheduler", trigger_source="apscheduler")

    async def reconcile_missed_jobs(self, *, trigger_source: str = "startup") -> dict[str, int]:
        """Handle jobs whose next_run_at passed while JARVIS was offline without unsafe replays."""
        await self._db.execute("UPDATE scheduled_jobs SET in_flight = 0 WHERE in_flight = 1")
        now = _utc_now()
        due_rows = await self._db.fetch_all(
            """
            SELECT * FROM scheduled_jobs
            WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at < ?
            ORDER BY next_run_at ASC
            """,
            (now.isoformat(),),
        )
        replayed = 0
        skipped = 0
        for row in due_rows:
            job = self._row_to_record(row)
            is_unsafe = self._is_external_or_destructive(job) or job.misfire_policy == "skip"
            if is_unsafe:
                skipped += 1
                await self._record_missed_skip(job, now=now, trigger_source=trigger_source)
            else:
                replayed += 1
                await self._execute_job(job, actor="scheduler", trigger_source="misfire_recovery")
        return {"replayed": replayed, "skipped": skipped}

    async def _record_missed_skip(
        self, job: ScheduledJobRecord, *, now: datetime, trigger_source: str
    ) -> None:
        exec_id = f"jex_{uuid.uuid4().hex[:14]}"
        next_run = (
            self._compute_next_run(
                cron_expr=job.cron_expr,
                interval_seconds=job.interval_seconds,
                run_at=job.run_at,
                timezone_name=job.timezone,
                after=now,
            )
            if job.run_at is None
            else None
        )
        new_enabled = 0 if job.run_at is not None else (1 if job.enabled else 0)
        msg = "Skipped missed execution because action is external/destructive or policy=skip."
        await self._db.execute(
            """
            INSERT INTO job_executions (
                id, job_id, status, trigger_source, attempt_count,
                started_at, finished_at, duration_ms, missed_replay_skipped, error
            ) VALUES (?, ?, 'missed_skipped', ?, 0, ?, ?, 0.0, 1, ?)
            """,
            (exec_id, job.id, trigger_source, now.isoformat(), now.isoformat(), msg),
        )
        await self._db.execute(
            """
            UPDATE scheduled_jobs
            SET next_run_at = ?, enabled = ?, last_status = 'missed_skipped',
                last_error = ?, updated_at = ?
            WHERE id = ?
            """,
            (next_run, new_enabled, msg, now.isoformat(), job.id),
        )
        await self._audit.record(
            event_type="scheduler.missed_skipped",
            subsystem="scheduler",
            severity="warning",
            summary=f"Skipped missed execution for job '{job.name}' ({job.id})",
            details={"job_id": job.id, "reason": msg},
        )
        await self._event_bus.publish(
            topic="scheduler.missed_skipped",
            source="scheduler",
            payload={"job_id": job.id, "name": job.name, "reason": msg},
        )

    @staticmethod
    def _evaluate_condition(
        rule: ConditionRule | None,
        output: dict[str, Any] | None,
        status: str,
    ) -> tuple[bool, str]:
        if rule is None:
            cond_met = status == "failed"
            digest = hashlib.sha256(f"{status}:{bool(output)}".encode()).hexdigest()[:16]
            return cond_met, digest

        val = (output or {}).get(rule.metric)
        met = False
        try:
            if rule.operator == "gt" and val is not None:
                met = float(val) > float(rule.threshold)
            elif rule.operator == "gte" and val is not None:
                met = float(val) >= float(rule.threshold)
            elif rule.operator == "lt" and val is not None:
                met = float(val) < float(rule.threshold)
            elif rule.operator == "lte" and val is not None:
                met = float(val) <= float(rule.threshold)
            elif rule.operator == "eq":
                met = val == rule.threshold
            elif rule.operator == "ne":
                met = val != rule.threshold
        except (TypeError, ValueError):
            met = False
        digest = hashlib.sha256(f"{rule.metric}:{met}:{status}".encode()).hexdigest()[:16]
        return met, digest

    def _should_notify(
        self,
        job: ScheduledJobRecord,
        *,
        status: str,
        condition_met: bool,
        condition_hash: str,
        now: datetime,
    ) -> bool:
        policy = job.notification_policy
        if policy == "silent":
            return False
        if policy == "always":
            return True
        if policy == "on_failure":
            return status in {"failed", "timed_out"} or condition_met

        # policy == "on_change": suppress identical alerts within unchanged condition state
        if job.condition is not None:
            if not condition_met and job.last_condition_hash is None:
                return False
            if condition_hash != job.last_condition_hash:
                return True
            if job.notify_cooldown_seconds > 0 and job.last_notified_at and condition_met:
                elapsed = (now - _parse_utc_iso(job.last_notified_at)).total_seconds()
                return elapsed >= job.notify_cooldown_seconds
            return False

        # Non-conditional monitoring jobs notify on state transition or failures
        if status == "failed" and condition_hash != job.last_condition_hash:
            return True
        return condition_hash != job.last_condition_hash

    async def _run_once(
        self, job: ScheduledJobRecord, *, actor: str
    ) -> tuple[str, dict[str, Any], str | None]:
        if job.tool_name:
            res = await self._tools.execute(
                job.tool_name,
                job.tool_args,
                context=ToolContext(actor=actor, session_id=f"job:{job.id}"),
                timeout_override=job.timeout_seconds,
            )
            status = "failed" if not res.success else "completed"
            return status, res.output, res.error

        # AI prompt jobs run deterministically capped by AI concurrency semaphore & quota check
        async with self._ai_semaphore:
            ai_mgr = getattr(self._orchestrator, "_ai", None)
            if ai_mgr is not None and not ai_mgr.any_configured():
                return "unconfigured", {}, "No cloud AI provider configured."
            orch_res = await self._orchestrator.handle_chat(
                OrchestrationRequest(
                    message=job.prompt or "",
                    session_id=f"job:{job.id}",
                    actor=actor,
                )
            )
            st = "failed" if orch_res.status in {"error", "unconfigured"} else "completed"
            err = orch_res.reply if st == "failed" else None
            return st, {"reply": orch_res.reply, "status": orch_res.status}, err

    async def _execute_job(
        self,
        job: ScheduledJobRecord,
        *,
        actor: str = "scheduler",
        trigger_source: str = "scheduler",
    ) -> ScheduledJobRecord:
        lock = self._job_locks.setdefault(job.id, asyncio.Lock())
        if lock.locked():
            # Prevent duplicate concurrent execution
            return job

        async with lock:
            # Refresh state in case job was paused/deleted before acquiring lock
            fresh = await self.get_job(job.id)
            if fresh is None:
                raise KeyError(f"Job '{job.id}' not found.")
            job = fresh
            await self._db.execute(
                "UPDATE scheduled_jobs SET in_flight = 1 WHERE id = ?", (job.id,)
            )

            started_at = _utc_now()
            started_mono = time.perf_counter()
            status = "completed"
            output: dict[str, Any] = {}
            error_msg: str | None = None
            attempts = 0
            can_retry = not self._is_external_or_destructive(job)
            max_attempts = 1 + (job.max_retries if can_retry else 0)

            async def _runner() -> None:
                nonlocal status, output, error_msg, attempts
                for attempt in range(1, max_attempts + 1):
                    attempts = attempt
                    try:
                        status, output, error_msg = await asyncio.wait_for(
                            self._run_once(job, actor=actor),
                            timeout=job.timeout_seconds,
                        )
                        if status == "completed":
                            return
                    except TimeoutError:
                        status = "timed_out"
                        error_msg = f"Job '{job.name}' timed out after {job.timeout_seconds}s."
                    except Exception as exc:
                        status = "failed"
                        error_msg = str(exc)
                    if attempt < max_attempts:
                        await asyncio.sleep(min(0.25 * attempt, 2.0))

            task = asyncio.create_task(_runner(), name=f"job-{job.id}")
            self._running_tasks[job.id] = task
            try:
                await task
            except asyncio.CancelledError:
                status = "cancelled"
                error_msg = "Job execution cancelled."
            finally:
                self._running_tasks.pop(job.id, None)

            finished_at = _utc_now()
            duration_ms = round((time.perf_counter() - started_mono) * 1000, 2)
            cond_met, cond_hash = self._evaluate_condition(job.condition, output, status)
            notified = self._should_notify(
                job,
                status=status,
                condition_met=cond_met,
                condition_hash=cond_hash,
                now=finished_at,
            )

            next_run = (
                self._compute_next_run(
                    cron_expr=job.cron_expr,
                    interval_seconds=job.interval_seconds,
                    run_at=job.run_at,
                    timezone_name=job.timezone,
                    after=finished_at,
                )
                if job.enabled and job.run_at is None and status != "cancelled"
                else None
            )
            new_enabled = 0 if (job.run_at is not None) else (1 if job.enabled else 0)
            last_notified_at = finished_at.isoformat() if notified else job.last_notified_at
            exec_id = f"jex_{uuid.uuid4().hex[:14]}"

            await self._db.execute(
                """
                INSERT INTO job_executions (
                    id, job_id, status, trigger_source, attempt_count,
                    started_at, finished_at, duration_ms, condition_met,
                    condition_hash, notified, missed_replay_skipped, output_json, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    exec_id,
                    job.id,
                    status,
                    trigger_source,
                    attempts or 1,
                    started_at.isoformat(),
                    finished_at.isoformat(),
                    duration_ms,
                    1 if cond_met else 0,
                    cond_hash,
                    1 if notified else 0,
                    json.dumps(output, default=str)[:4000],
                    error_msg,
                ),
            )
            await self._db.execute(
                """
                UPDATE scheduled_jobs
                SET last_run_at = ?, next_run_at = ?, last_status = ?, last_error = ?,
                    last_result_json = ?, last_condition_hash = ?, last_notified_at = ?,
                    in_flight = 0, enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    started_at.isoformat(),
                    next_run,
                    status,
                    error_msg,
                    json.dumps(output, default=str)[:4000],
                    cond_hash,
                    last_notified_at,
                    new_enabled,
                    finished_at.isoformat(),
                    job.id,
                ),
            )
            if job.run_at is not None:
                self._sync_job_to_apscheduler((await self.get_job(job.id)) or job)

            await self._event_bus.publish(
                topic="scheduler.job_executed",
                source="scheduler",
                payload={
                    "job_id": job.id,
                    "execution_id": exec_id,
                    "name": job.name,
                    "status": status,
                    "condition_met": cond_met,
                    "notified": notified,
                    "error": error_msg,
                },
            )
            if notified:
                await self._event_bus.publish(
                    topic="scheduler.notification",
                    source="scheduler",
                    payload={
                        "job_id": job.id,
                        "name": job.name,
                        "status": status,
                        "condition_met": cond_met,
                        "output": output,
                        "error": error_msg,
                    },
                )
            await self._audit.record(
                event_type="scheduler.job_executed",
                subsystem="scheduler",
                actor=actor,
                severity="warning" if cond_met else ("error" if status == "failed" else "info"),
                summary=f"Executed scheduled job '{job.name}' -> {status}",
                details={
                    "job_id": job.id,
                    "execution_id": exec_id,
                    "attempts": attempts,
                    "notified": notified,
                    "error": error_msg,
                },
            )
            updated = await self.get_job(job.id)
            assert updated is not None
            return updated
