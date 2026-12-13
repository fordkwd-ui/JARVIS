"""Tests for the APScheduler + SQLite proactive automation and monitoring engine."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.app.main import create_app
from backend.core.permissions import RiskLevel
from backend.core.tools import EmptyInput, SideEffectClass, ToolContext, ToolDefinition
from backend.scheduler.nl_parser import ConditionRule
from backend.scheduler.service import CreateJobRequest
from backend.security.credentials import InMemoryCredentialStore


def _make_settings(
    tmp_path: Path,
    *,
    scheduler_enabled: bool = True,
    api_token: str = "",
) -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "scheduler_test.db",
        jarvis_backup_dir=tmp_path / "data" / "backups",
        jarvis_workspace_root=tmp_path,
        jarvis_allowed_read_roots=str(tmp_path),
        jarvis_allowed_write_roots=str(tmp_path),
        jarvis_api_token=api_token,
        jarvis_timezone="Asia/Kolkata",
        jarvis_scheduler_enabled=scheduler_enabled,
        jarvis_scheduler_max_concurrent_ai=2,
        jarvis_use_windows_credential_manager=False,
        jarvis_voice_enabled=False,
        telegram_enabled=False,
        hermes_integration_mode="disabled",
    )


@pytest.mark.asyncio
async def test_apscheduler_persistence_across_restarts_and_interval_execution(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path, scheduler_enabled=True)
    c1 = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c1.startup()
    try:
        st = c1.scheduler.get_status()
        assert st["engine"] == "apscheduler_sqlite"
        assert st["running"] is True
        assert st["timezone"] == "Asia/Kolkata"

        daily = await c1.scheduler.create_job(
            CreateJobRequest(
                name="morning-health",
                tool_name="monitor.system_health",
                cron_expr="30 8 * * *",
                schedule_kind="daily",
                timezone="Asia/Kolkata",
            )
        )
        assert daily.timezone == "Asia/Kolkata"
        assert c1.scheduler.get_status()["apscheduler_jobs"] >= 1
    finally:
        await c1.shutdown()

    # Verify apscheduler_jobs table persisted in SQLite across restart
    def _count_apscheduler_rows() -> int:
        conn = sqlite3.connect(str(c1.scheduler.jobstore_db_path))
        try:
            return int(conn.execute("SELECT COUNT(*) FROM apscheduler_jobs;").fetchone()[0])
        finally:
            conn.close()

    assert await asyncio.to_thread(_count_apscheduler_rows) >= 1

    c2 = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c2.startup()
    try:
        loaded = await c2.scheduler.get_job(daily.id)
        assert loaded is not None
        assert loaded.name == "morning-health"
        assert c2.scheduler.get_status()["apscheduler_jobs"] >= 1

        upcoming = await c2.scheduler.list_upcoming()
        assert upcoming and "+05:30" in upcoming[0]["next_run_local"]
    finally:
        await c2.shutdown()


@pytest.mark.asyncio
async def test_natural_language_parsing_and_confirmation_gate(tmp_path: Path) -> None:
    c = AppContainer.build(
        _make_settings(tmp_path, scheduler_enabled=False),
        credential_store=InMemoryCredentialStore(),
    )
    await c.startup()
    try:
        # Unambiguous daily deterministic schedule
        clear = await c.scheduler.schedule_from_natural_language(
            "Every day at 8:30 am check my daily plan", confirm=False, use_ai=False
        )
        assert clear["status"] == "scheduled"
        assert clear["interpreted"]["timezone"] == "Asia/Kolkata"
        assert clear["interpreted"]["cron_expr"] == "30 8 * * *"
        assert clear["job"]["tool_name"] == "office.daily_plan"

        # Ambiguous weekly command (missing time) must display preview and wait for confirmation
        amb = await c.scheduler.schedule_from_natural_language(
            "Every Monday check project status report", confirm=False, use_ai=False
        )
        assert amb["status"] == "confirmation_required"
        assert amb["job"] is None
        assert amb["interpreted"]["ambiguous"] is True
        assert amb["interpreted"]["cron_expr"] == "0 9 * * 1"
        assert len(amb["interpreted"]["preview_next_runs"]) == 3

        # Confirming creates the weekly job
        confirmed = await c.scheduler.schedule_from_natural_language(
            "Every Monday check project status report", confirm=True, use_ai=False
        )
        assert confirmed["status"] == "scheduled"
        assert confirmed["job"]["schedule_kind"] == "weekly"

        # Conditional system alert & reminder parsing
        cpu_prev = await c.scheduler.interpret_schedule(
            "Alert me if cpu exceeds 85% every 5 minutes", use_ai=False
        )
        assert cpu_prev.schedule_kind == "conditional"
        assert cpu_prev.tool_name == "monitor.system_health"
        assert cpu_prev.condition is not None and cpu_prev.condition.metric == "cpu_percent"

        rem_prev = await c.scheduler.interpret_schedule(
            "Remind me in 15 minutes to join standup", use_ai=False
        )
        assert rem_prev.schedule_kind == "reminder"
        assert rem_prev.tool_name == "notify.reminder"
    finally:
        await c.shutdown()


@pytest.mark.asyncio
async def test_missed_schedules_safe_vs_external_no_replay(tmp_path: Path) -> None:
    c = AppContainer.build(
        _make_settings(tmp_path, scheduler_enabled=False),
        credential_store=InMemoryCredentialStore(),
    )
    ext_runs = 0
    safe_runs = 0

    async def _ext_handler(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        nonlocal ext_runs
        ext_runs += 1
        return {"ok": True}

    async def _safe_handler(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        nonlocal safe_runs
        safe_runs += 1
        return {"ok": True}

    c.tools.register(
        ToolDefinition(
            name="test.external_action",
            description="External test action",
            category="test",
            risk_level=RiskLevel.HIGH,
            requires_approval=False,
            input_model=EmptyInput,
            side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
            handler=_ext_handler,
        )
    )
    c.tools.register(
        ToolDefinition(
            name="test.safe_check",
            description="Safe read-only check",
            category="test",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=EmptyInput,
            side_effect=SideEffectClass.READ_ONLY,
            handler=_safe_handler,
        )
    )
    await c.startup()
    try:
        ext_job = await c.scheduler.create_job(
            CreateJobRequest(
                name="missed-external",
                tool_name="test.external_action",
                interval_seconds=60,
            )
        )
        safe_job = await c.scheduler.create_job(
            CreateJobRequest(
                name="missed-safe",
                tool_name="test.safe_check",
                interval_seconds=60,
            )
        )
        past = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        await c.db.execute("UPDATE scheduled_jobs SET next_run_at = ?", (past,))

        rec = await c.scheduler.reconcile_missed_jobs(trigger_source="test_boot")
        assert rec["skipped"] == 1
        assert rec["replayed"] == 1
        assert ext_runs == 0
        assert safe_runs == 1

        ext_execs = await c.scheduler.list_executions(job_id=ext_job.id)
        assert ext_execs[0].status == "missed_skipped"
        assert ext_execs[0].missed_replay_skipped is True
        safe_execs = await c.scheduler.list_executions(job_id=safe_job.id)
        assert safe_execs[0].status == "completed"
    finally:
        await c.shutdown()


@pytest.mark.asyncio
async def test_duplicate_prevention_retries_timeouts_and_cancellation(tmp_path: Path) -> None:
    c = AppContainer.build(
        _make_settings(tmp_path, scheduler_enabled=False),
        credential_store=InMemoryCredentialStore(),
    )
    slow_started = asyncio.Event()
    slow_executions = 0
    flaky_attempts = 0

    async def _slow_tool(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        nonlocal slow_executions
        slow_executions += 1
        slow_started.set()
        await asyncio.sleep(0.5)
        return {"done": True}

    async def _flaky_tool(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        nonlocal flaky_attempts
        flaky_attempts += 1
        if flaky_attempts == 1:
            raise RuntimeError("Transient network blip")
        return {"recovered": True}

    c.tools.register(
        ToolDefinition(
            name="test.slow",
            description="Slow tool",
            category="test",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=EmptyInput,
            side_effect=SideEffectClass.READ_ONLY,
            handler=_slow_tool,
        )
    )
    c.tools.register(
        ToolDefinition(
            name="test.flaky",
            description="Flaky tool",
            category="test",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=EmptyInput,
            side_effect=SideEffectClass.READ_ONLY,
            handler=_flaky_tool,
        )
    )
    await c.startup()
    try:
        # 1. Prevent duplicate execution while slow job is running, then cancel it
        slow_job = await c.scheduler.create_job(
            CreateJobRequest(name="slow-job", tool_name="test.slow", interval_seconds=60)
        )
        t1 = asyncio.create_task(c.scheduler.run_job_now(slow_job.id))
        await slow_started.wait()
        await c.scheduler.run_job_now(slow_job.id)  # skipped duplicate
        assert slow_executions == 1

        cancelled = await c.scheduler.cancel_job_run(slow_job.id, disable=True)
        await t1
        assert cancelled.enabled is False
        assert cancelled.last_status in {"cancelled", "completed"}

        # 2. Timeout enforcement on slow job
        to_job = await c.scheduler.create_job(
            CreateJobRequest(
                name="timeout-job",
                tool_name="test.slow",
                interval_seconds=60,
                timeout_seconds=0.2,
                max_retries=0,
            )
        )
        to_res = await c.scheduler.run_job_now(to_job.id)
        assert to_res.last_status == "timed_out"

        # 3. Bounded retry succeeds on second attempt for safe read-only job
        retry_job = await c.scheduler.create_job(
            CreateJobRequest(
                name="retry-job",
                tool_name="test.flaky",
                interval_seconds=60,
                max_retries=2,
            )
        )
        ret_res = await c.scheduler.run_job_now(retry_job.id)
        assert ret_res.last_status == "completed"
        exec_list = await c.scheduler.list_executions(job_id=retry_job.id)
        assert exec_list[0].attempt_count == 2
    finally:
        await c.shutdown()


@pytest.mark.asyncio
async def test_conditional_alert_deduplication_and_deterministic_monitors(tmp_path: Path) -> None:
    c = AppContainer.build(
        _make_settings(tmp_path, scheduler_enabled=False),
        credential_store=InMemoryCredentialStore(),
    )
    await c.startup()
    state = {"code": 500}

    class _StatusHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(state["code"])
            self.end_headers()
            self.wfile.write(b"status")

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = HTTPServer(("127.0.0.1", 0), _StatusHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    notif_events: list[dict[str, Any]] = []
    try:
        async with c.event_bus.subscribe(topics={"scheduler.notification"}) as sub:
            uptime_job = await c.scheduler.create_job(
                CreateJobRequest(
                    name="site-uptime",
                    tool_name="monitor.website_uptime",
                    tool_args={"url": f"http://127.0.0.1:{port}/health"},
                    interval_seconds=30,
                    condition=ConditionRule(metric="available", operator="eq", threshold=False),
                    notification_policy="on_change",
                )
            )
            # Run 1 (500 down) -> notifies
            await c.scheduler.run_job_now(uptime_job.id)
            # Run 2 (still 500 down, unchanged!) -> must NOT notify again
            await c.scheduler.run_job_now(uptime_job.id)
            # Run 3 (recovers to 200) -> state changed -> notifies recovery
            state["code"] = 200
            await c.scheduler.run_job_now(uptime_job.id)

            while not sub.empty():
                notif_events.append(sub.get_nowait().payload)

        assert len(notif_events) == 2
        execs = await c.scheduler.list_executions(job_id=uptime_job.id)
        assert [e.notified for e in reversed(execs)] == [True, False, True]

        # Deterministic system_health & project_status execute cleanly with zero AI
        sys_job = await c.scheduler.create_job(
            CreateJobRequest(
                name="sys-health", tool_name="monitor.system_health", interval_seconds=60
            )
        )
        sys_res = await c.scheduler.run_job_now(sys_job.id)
        assert sys_res.last_status == "completed"
        assert sys_res.last_result and "cpu_percent" in sys_res.last_result
    finally:
        server.shutdown()
        server.server_close()
        await c.shutdown()


def test_scheduler_rest_api_endpoints(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path, scheduler_enabled=False, api_token="sched-tok"))
    headers = {"Authorization": "Bearer sched-tok"}
    with TestClient(app) as client:
        prev = client.post(
            "/api/v1/jobs/preview",
            headers=headers,
            json={"command": "Every day at 9 am generate daily plan", "use_ai": False},
        )
        assert prev.status_code == 200
        assert prev.json()["timezone"] == "Asia/Kolkata"

        interp = client.post(
            "/api/v1/jobs/interpret",
            headers=headers,
            json={
                "command": "Every day at 9 am generate daily plan",
                "confirm": True,
                "use_ai": False,
            },
        )
        assert interp.status_code == 200
        job_id = interp.json()["job"]["id"]

        assert len(client.get("/api/v1/jobs/upcoming", headers=headers).json()) == 1
        assert client.post(f"/api/v1/jobs/{job_id}/run", headers=headers).status_code == 200
        execs = client.get(f"/api/v1/jobs/{job_id}/executions", headers=headers)
        assert execs.status_code == 200 and len(execs.json()) == 1
        assert (
            client.post(f"/api/v1/jobs/{job_id}/cancel?disable=true", headers=headers).status_code
            == 200
        )
        assert client.get("/api/v1/jobs/status/engine", headers=headers).status_code == 200
