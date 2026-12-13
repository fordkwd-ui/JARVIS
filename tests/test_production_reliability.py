"""Production reliability, resource bounds, dist serving, and reboot-recovery tests."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import structlog
from pydantic import BaseModel

from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.app.logging import configure_logging
from backend.app.main import create_app
from backend.app.runtime import DuplicateInstanceError, SingleInstanceLock
from backend.app.supervisor import supervise_backend
from backend.automation.browser import BrowserAutomation
from backend.core.planner import (
    PlannedStepInput,
    StepStatus,
    TaskStatus,
)
from backend.core.tools import (
    GenericToolOutput,
    RiskLevel,
    SideEffectClass,
    ToolContext,
    ToolDefinition,
    ToolRegistry,
)
from backend.security.credentials import InMemoryCredentialStore


class _EmptyInput(BaseModel):
    pass


def _prod_settings(tmp_path: Path, **overrides: Any) -> Settings:
    data_dir = tmp_path / "data"
    defaults: dict[str, Any] = {
        "_env_file": None,
        "jarvis_environment": "test",
        "jarvis_data_dir": data_dir,
        "jarvis_db_path": data_dir / "jarvis.db",
        "jarvis_backup_dir": data_dir / "backups",
        "jarvis_log_dir": tmp_path / "logs",
        "jarvis_workspace_root": tmp_path,
        "jarvis_allowed_read_roots": str(tmp_path),
        "jarvis_use_windows_credential_manager": False,
        "jarvis_scheduler_enabled": False,
        "jarvis_voice_enabled": False,
        "jarvis_enable_browser_automation": False,
        "telegram_enabled": False,
        "hermes_integration_mode": "disabled",
        "jarvis_api_token": "test-prod-token-1234567890",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_rotating_logs_redact_secrets_and_rotate(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    configure_logging(
        level="INFO",
        json_logs=True,
        log_dir=log_dir,
        log_filename="jarvis.log",
        max_bytes=1024,
        backup_count=3,
    )
    try:
        log = structlog.get_logger("test.rotation")
        for idx in range(40):
            log.info(
                "production.event",
                iteration=idx,
                api_key="sk-ant-supersecretkey1234567890abcdef",
                padding="x" * 60,
            )
        root_logger = logging.getLogger()
        for handler in root_logger.handlers:
            handler.flush()

        main_log = log_dir / "jarvis.log"
        rotated = log_dir / "jarvis.log.1"
        assert main_log.exists()
        assert rotated.exists()
        combined = main_log.read_text(encoding="utf-8") + rotated.read_text(encoding="utf-8")
        assert "sk-ant-supersecretkey1234567890abcdef" not in combined
        assert "[REDACTED]" in combined
    finally:
        # Reset handlers without file lock so tmp_path cleans up cleanly.
        configure_logging(level="INFO", json_logs=False)


def test_single_instance_lock_prevents_duplicates_and_recovers(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    first = SingleInstanceLock(data_dir, name="jarvis_background_service")
    second = SingleInstanceLock(data_dir, name="jarvis_background_service")

    first.acquire()
    try:
        assert first.pid_path.exists()
        with pytest.raises(DuplicateInstanceError):
            second.acquire()
    finally:
        first.release()

    # Simulating process restart / post-crash OS handle release: lock can be re-acquired.
    second.acquire()
    try:
        assert second.read_pid() is not None
    finally:
        second.release()


async def test_fastapi_serves_compiled_react_dist_and_fallback(tmp_path: Path) -> None:
    dist_dir = tmp_path / "frontend_dist"
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True)
    (dist_dir / "index.html").write_text(
        "<!doctype html><html><body><div id='root'>COMPILED_REACT_SPA</div></body></html>",
        encoding="utf-8",
    )
    (assets_dir / "app.js").write_text("console.log('jarvis-spa');", encoding="utf-8")

    settings = _prod_settings(tmp_path, jarvis_frontend_dist_dir=dist_dir)
    c1 = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c1.startup()
    try:
        app = create_app(settings)
        app.state.container = c1
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8000"
        ) as client:
            resp_html = await client.get("/dashboard")
            assert resp_html.status_code == 200
            assert "COMPILED_REACT_SPA" in resp_html.text

            resp_spa = await client.get("/dashboard/tasks")
            assert resp_spa.status_code == 200
            assert "COMPILED_REACT_SPA" in resp_spa.text

            resp_js = await client.get("/assets/app.js")
            assert resp_js.status_code == 200
            assert "jarvis-spa" in resp_js.text
    finally:
        await c1.shutdown()

    # Also verify real compiled frontend/dist bundle when present in workspace.
    real_dist = await asyncio.to_thread(
        lambda: Path(__file__).parents[1].resolve() / "frontend" / "dist"
    )
    if await asyncio.to_thread(lambda: (real_dist / "index.html").is_file()):
        real_settings = _prod_settings(
            tmp_path / "real_dist", jarvis_frontend_dist_dir=real_dist
        )
        c_real = AppContainer.build(real_settings, credential_store=InMemoryCredentialStore())
        await c_real.startup()
        try:
            real_app = create_app(real_settings)
            real_app.state.container = c_real
            real_transport = httpx.ASGITransport(app=real_app)
            async with httpx.AsyncClient(
                transport=real_transport, base_url="http://127.0.0.1:8000"
            ) as client:
                r = await client.get("/dashboard")
                assert r.status_code == 200
                assert "JARVIS // Intelligence Command Centre" in r.text
        finally:
            await c_real.shutdown()

    # When dist directory is absent, FastAPI falls back to frontend/dashboard.html.
    fallback_settings = _prod_settings(
        tmp_path / "no_dist", jarvis_frontend_dist_dir=tmp_path / "missing_dist"
    )
    c2 = AppContainer.build(fallback_settings, credential_store=InMemoryCredentialStore())
    await c2.startup()
    try:
        fallback_app = create_app(fallback_settings)
        fallback_app.state.container = c2
        fallback_transport = httpx.ASGITransport(app=fallback_app)
        async with httpx.AsyncClient(
            transport=fallback_transport, base_url="http://127.0.0.1:8000"
        ) as client:
            resp_fallback = await client.get("/dashboard")
            assert resp_fallback.status_code == 200
            assert "JARVIS" in resp_fallback.text
    finally:
        await c2.shutdown()


async def test_browser_lru_eviction_and_idle_unloading(tmp_path: Path) -> None:
    settings = _prod_settings(
        tmp_path,
        jarvis_enable_browser_automation=True,
        jarvis_browser_max_sessions=2,
        jarvis_browser_idle_ttl_seconds=30.0,
    )
    closed_contexts: list[str] = []

    class FakePage:
        def __init__(self) -> None:
            self.url = "https://example.com"

        def is_closed(self) -> bool:
            return False

        def set_default_timeout(self, _timeout_ms: int) -> None:
            return None

        def on(self, _event: str, _handler: Any) -> None:
            return None

    class FakeContext:
        def __init__(self, sid: str) -> None:
            self.sid = sid
            self.pages = [FakePage()]

        async def close(self) -> None:
            closed_contexts.append(self.sid)

    class FakeChromium:
        async def launch_persistent_context(
            self, user_data_dir: str, **_kwargs: Any
        ) -> FakeContext:
            return FakeContext(Path(user_data_dir).name)

    class FakePlaywright:
        chromium = FakeChromium()

    browser = BrowserAutomation(settings)
    browser._pw = FakePlaywright()

    s1 = await browser.get_or_open_session("sess1")
    s1.last_used_monotonic = time.monotonic() - 120.0
    await browser.get_or_open_session("sess2")
    # Opening a 3rd session exceeds jarvis_browser_max_sessions=2 and evicts LRU ("sess1").
    await browser.get_or_open_session("sess3")
    assert "sess1" in closed_contexts
    assert len(browser._sessions) == 2

    # Make sess2 idle beyond TTL and verify unload_idle_sessions closes it while retaining sess3.
    browser._sessions["sess2"].last_used_monotonic = time.monotonic() - 120.0
    unloaded = await browser.unload_idle_sessions(max_idle_seconds=30.0)
    assert unloaded == 1
    assert "sess2" in closed_contexts
    assert list(browser._sessions.keys()) == ["sess3"]


async def test_single_primary_task_executor_serializes_execution(tmp_path: Path) -> None:
    settings = _prod_settings(tmp_path, jarvis_max_concurrent_tasks=1)
    container = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await container.startup()
    try:
        active_executions = 0
        peak_concurrent = 0

        async def slow_tool(_payload: _EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
            nonlocal active_executions, peak_concurrent
            active_executions += 1
            peak_concurrent = max(peak_concurrent, active_executions)
            await asyncio.sleep(0.08)
            active_executions -= 1
            return {"ok": True}

        container.tools.register(
            ToolDefinition(
                name="test.slow_readonly",
                description="Slow deterministic tool for concurrency verification.",
                category="system",
                risk_level=RiskLevel.LOW,
                requires_approval=False,
                input_model=_EmptyInput,
                output_model=GenericToolOutput,
                timeout_seconds=5.0,
                side_effect=SideEffectClass.READ_ONLY,
                handler=slow_tool,
            )
        )

        t1 = await container.planner.create_task(
            "Task 1",
            steps=[PlannedStepInput(title="Step 1", tool_name="test.slow_readonly")],
            use_ai=False,
        )
        t2 = await container.planner.create_task(
            "Task 2",
            steps=[PlannedStepInput(title="Step 2", tool_name="test.slow_readonly")],
            use_ai=False,
        )

        r1, r2 = await asyncio.gather(
            container.planner.execute_task(t1.id),
            container.planner.execute_task(t2.id),
        )
        assert peak_concurrent == 1
        assert r1.status == TaskStatus.COMPLETED
        assert r2.status == TaskStatus.COMPLETED
    finally:
        await container.shutdown()


async def test_reboot_recovery_prevents_external_replay_and_recovers_corrupt_db(
    tmp_path: Path,
) -> None:
    settings = _prod_settings(tmp_path)
    external_calls = 0

    def _register_external_tool(registry: ToolRegistry) -> None:
        async def send_external(_payload: _EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
            nonlocal external_calls
            external_calls += 1
            return {"sent": True}

        registry.register(
            ToolDefinition(
                name="test.external_send",
                description="Simulated side-effecting external send.",
                category="communication",
                risk_level=RiskLevel.MEDIUM,
                requires_approval=False,
                input_model=_EmptyInput,
                output_model=GenericToolOutput,
                timeout_seconds=5.0,
                side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
                handler=send_external,
            )
        )

    # Boot 1: Create backup of clean schema and leave a mid-flight external task as if power failed.
    c1 = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c1.startup()
    _register_external_tool(c1.tools)
    task = await c1.planner.create_task(
        "Send external notice",
        steps=[PlannedStepInput(title="Dispatch", tool_name="test.external_send")],
        use_ai=False,
    )
    now = datetime.now(UTC).isoformat()
    await c1.db.execute(
        "UPDATE tasks SET status = ?, updated_at = ? WHERE id = ?",
        (TaskStatus.EXECUTING.value, now, task.id),
    )
    await c1.db.execute(
        "UPDATE task_steps SET status = ?, started_at = ? WHERE task_id = ?",
        (StepStatus.EXECUTING.value, now, task.id),
    )
    # Simulate abrupt power loss by closing DB directly without graceful task recovery.
    if c1._maintenance_task is not None:
        c1._maintenance_task.cancel()
        try:
            await c1._maintenance_task
        except asyncio.CancelledError:
            pass
    await c1.db.close()

    # Boot 2 (post-reboot): startup marks interrupted tasks/steps & blocks external replay.
    c2 = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c2.startup()
    _register_external_tool(c2.tools)
    try:
        recovered = await c2.planner.get_task(task.id)
        assert recovered is not None
        assert recovered.status == TaskStatus.INTERRUPTED
        assert recovered.steps[0].status == StepStatus.INTERRUPTED

        reexecuted = await c2.planner.execute_task(task.id)
        assert reexecuted.status == TaskStatus.INTERRUPTED
        assert "cannot be automatically retried" in (reexecuted.error or "")
        assert external_calls == 0

        # Take a verified backup cleanly before testing DB corruption reboot recovery.
        backup_info = await c2.db.create_backup(label="pre_corrupt")
        assert backup_info["verified"] is True
        assert backup_info["size_bytes"] > 0
        assert await asyncio.to_thread(lambda: Path(backup_info["path"]).exists())
        backups = await c2.db.list_backups()
        assert any(b["filename"] == backup_info["filename"] for b in backups)
    finally:
        await c2.shutdown()

    # Corrupt live SQLite database and verify next reboot quarantines & restores from backup.
    settings.jarvis_db_path.write_bytes(b"NOT_A_VALID_SQLITE_HEADER_CORRUPTED_BY_POWER_LOSS")
    c3 = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c3.startup()
    try:
        health = await c3.db.health_check()
        assert health["healthy"] is True
        quarantined = list(settings.jarvis_db_path.parent.glob("*.corrupt*"))
        assert len(quarantined) >= 1
    finally:
        await c3.shutdown()


async def test_scheduler_skips_missed_external_jobs_on_reboot(tmp_path: Path) -> None:
    settings = _prod_settings(tmp_path, jarvis_scheduler_enabled=True)
    c1 = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c1.startup()
    try:
        past_due = (datetime.now(UTC) - timedelta(minutes=15)).isoformat()
        await c1.db.execute(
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
                "job_missed_ext",
                "External Digest Send",
                "Send external telegram digest",
                None,
                "{}",
                None,
                None,
                past_due,
                1,
                "Asia/Kolkata",
                "once",
                60.0,
                1,
                "skip",
                None,
                "on_change",
                0,
                None,
                0,
                past_due,
                past_due,
                past_due,
            ),
        )
        summary = await c1.scheduler.reconcile_missed_jobs()
        assert summary == {"replayed": 0, "skipped": 1}
        row = await c1.db.fetch_one(
            "SELECT last_status, enabled FROM scheduled_jobs WHERE id = ?", ("job_missed_ext",)
        )
        assert row is not None
        assert row["last_status"] == "missed_skipped"
    finally:
        await c1.shutdown()


async def test_supervisor_restarts_crashed_and_unhealthy_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _prod_settings(tmp_path, jarvis_port=8123)
    stop_event = asyncio.Event()

    class FakeProc:
        def __init__(self, pid: int, *, crash_immediately: bool = False) -> None:
            self.pid = pid
            self.returncode: int | None = 1 if crash_immediately else None
            self.terminated = False
            self._done = asyncio.Event()
            if crash_immediately:
                self._done.set()

        async def wait(self) -> int:
            await self._done.wait()
            assert self.returncode is not None
            return self.returncode

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = 0
            self._done.set()

        def kill(self) -> None:
            self.terminated = True
            self.returncode = -9
            self._done.set()

    spawned: list[FakeProc] = []

    async def fake_spawn(*_cmd: Any, **_kwargs: Any) -> FakeProc:
        idx = len(spawned)
        # Spawn 0 crashes immediately with code 1; Spawn 1 runs until healthcheck kills it;
        # Spawn 2 becomes healthy then stops cleanly when stop_event fires.
        proc = FakeProc(pid=1000 + idx, crash_immediately=(idx == 0))
        spawned.append(proc)
        return proc

    probe_calls = 0

    async def fake_probe(_client: Any, _url: str) -> bool:
        nonlocal probe_calls
        probe_calls += 1
        if len(spawned) == 2:
            return False  # Trigger unhealthy restart after 2 failures
        if len(spawned) >= 3:
            stop_event.set()
            return True
        return True

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_spawn)
    monkeypatch.setattr("backend.app.supervisor._probe_health", fake_probe)
    monkeypatch.setattr("backend.app.supervisor.random.random", lambda: 0.0)

    exit_code = await supervise_backend(
        settings,
        health_interval_seconds=0.02,
        startup_grace_seconds=0.0,
        max_consecutive_health_failures=2,
        stop_event=stop_event,
    )
    assert exit_code == 0
    assert len(spawned) == 3
    assert spawned[1].terminated is True


async def test_background_service_role_skips_voice_subsystem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _prod_settings(
        tmp_path,
        jarvis_runtime_role="background_service",
        jarvis_voice_enabled=True,
    )
    container = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    voice_start_mock = AsyncMock()
    monkeypatch.setattr(container.voice, "start", voice_start_mock)

    await container.startup()
    try:
        voice_start_mock.assert_not_awaited()
    finally:
        await container.shutdown()
