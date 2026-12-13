"""Tests for TaskSchedulerService and AuditMonitor."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from backend.app.container import AppContainer
from backend.scheduler.service import CreateJobRequest


async def test_scheduler_job_lifecycle_and_manual_run(container: AppContainer) -> None:
    with pytest.raises(ValidationError):
        CreateJobRequest(name="invalid-job", prompt="hi")  # missing schedule

    with pytest.raises(ValidationError):
        CreateJobRequest(name="bad-cron", tool_name="time.now", cron_expr="not a cron")

    job = await container.scheduler.create_job(
        CreateJobRequest(
            name="hourly-time-check",
            tool_name="time.now",
            cron_expr="0 * * * *",
        )
    )
    assert job.enabled is True
    assert job.next_run_at is not None

    ran = await container.scheduler.run_job_now(job.id, actor="tester")
    assert ran.last_status == "completed"
    assert ran.last_run_at is not None

    paused = await container.scheduler.set_enabled(job.id, False)
    assert paused.enabled is False
    assert paused.next_run_at is None

    resumed = await container.scheduler.set_enabled(job.id, True)
    assert resumed.enabled is True
    assert resumed.next_run_at is not None

    assert await container.scheduler.delete_job(job.id) is True


async def test_audit_records_and_real_telemetry(container: AppContainer) -> None:
    await container.audit.record(
        event_type="test.event",
        subsystem="tests",
        summary="Recorded deterministic test audit",
        severity="info",
    )
    logs = await container.audit.query(subsystem="tests", limit=10)
    assert len(logs) == 1
    assert logs[0].event_type == "test.event"

    tel = container.audit.collect_system_telemetry()
    assert tel.process_pid > 0
    assert tel.memory_total_mb > 0
    assert tel.disk_total_gb > 0
