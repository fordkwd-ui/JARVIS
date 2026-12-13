"""Comprehensive tests for the Central Autonomous Agent Harness & 9-state task lifecycle."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.core.harness import HarnessCommandRequest
from backend.core.permissions import RiskLevel
from backend.core.planner import PlannedStepInput, StepStatus, TaskStatus
from backend.core.tools import (
    EmptyInput,
    SideEffectClass,
    ToolContext,
    ToolDefinition,
    VerificationOutcome,
)
from backend.integrations.hermes import HermesAdapter
from backend.security.credentials import InMemoryCredentialStore


async def test_complete_multistep_lifecycle_verification_history_and_ws_events(
    container: AppContainer,
) -> None:
    await container.memory.store(
        "Workspace uses pyproject.toml for Python 3.12 packaging.",
        namespace="project",
        tags=["python", "config"],
    )

    seen_topics: list[str] = []
    async with container.event_bus.subscribe() as queue:
        result = await container.harness.execute_command(
            HarnessCommandRequest(
                command="Inspect workspace files and verify pytest configuration",
                session_id="harness-e2e",
                harness="jarvis",
                steps=[
                    PlannedStepInput(
                        title="List workspace root",
                        tool_name="fs.list_dir",
                        tool_args={"path": "."},
                    ),
                    PlannedStepInput(
                        title="Read pyproject.toml",
                        tool_name="fs.read_text",
                        tool_args={"path": "pyproject.toml", "max_chars": 1000},
                    ),
                    PlannedStepInput(
                        title="Run config unit tests",
                        tool_name="dev.run_pytest",
                        tool_args={"target": "tests/test_config_and_free_tier.py"},
                    ),
                ],
            )
        )
        while not queue.empty():
            seen_topics.append(queue.get_nowait().topic)

    assert result.status == TaskStatus.COMPLETED
    assert len(result.recalled_memory_ids) >= 1
    assert result.verification is not None
    assert result.verification.verified is True
    assert result.verification.checks_passed == 3
    assert result.verification.checks_total == 3
    assert "task.state_changed" in seen_topics
    assert "task.step_started" in seen_topics
    assert "task.step_completed" in seen_topics

    history = await container.memory.search("pyproject.toml", namespace="task_history")
    assert len(history) >= 1


async def test_rejects_unregistered_arbitrary_tool_calls(container: AppContainer) -> None:
    task = await container.planner.create_task(
        "Attempt arbitrary shell execution",
        steps=[
            PlannedStepInput(
                title="Evil arbitrary command",
                tool_name="shell.arbitrary_exec",
                tool_args={"cmd": "whoami"},
            )
        ],
    )
    assert task.status == TaskStatus.FAILED
    assert "invalid/unregistered tool call" in (task.error or "")

    with pytest.raises(KeyError):
        await container.tools.execute("shell.arbitrary_exec", {"cmd": "whoami"})


async def test_bounded_retry_on_readonly_and_adaptation_on_missing_file(
    container: AppContainer,
) -> None:
    attempts = 0

    class FlakyOut(BaseModel):
        ok: bool

    async def flaky_readonly(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await asyncio.sleep(0.2)  # exceeds 0.05s timeout on attempt 1
        return {"ok": True}

    container.tools.register(
        ToolDefinition(
            name="test.flaky_readonly",
            description="Read-only tool that times out once then succeeds.",
            category="test",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=EmptyInput,
            output_model=FlakyOut,
            timeout_seconds=0.05,
            side_effect=SideEffectClass.READ_ONLY,
            handler=flaky_readonly,
        )
    )

    task = await container.harness.execute_command(
        HarnessCommandRequest(
            command="Run flaky inspection then missing optional file",
            harness="jarvis",
            steps=[
                PlannedStepInput(
                    title="Flaky read-only check",
                    tool_name="test.flaky_readonly",
                    timeout_seconds=0.05,
                    max_retries=1,
                ),
                PlannedStepInput(
                    title="Read missing optional note",
                    tool_name="fs.read_text",
                    tool_args={"path": "does_not_exist_12345.txt"},
                    max_retries=0,
                ),
            ],
        )
    )
    assert attempts == 2
    assert task.status == TaskStatus.COMPLETED
    assert task.steps[0].status == StepStatus.COMPLETED
    # Step 1 adapted to SKIPPED + inserted fallback memory search step
    assert task.steps[1].status == StepStatus.SKIPPED
    assert len(task.steps) == 3
    assert task.steps[2].tool_name == "memory.search"
    assert task.steps[2].status == StepStatus.COMPLETED


async def test_interrupted_external_side_effect_not_retried_automatically(
    tmp_path: Path,
) -> None:
    external_calls = 0

    class ExtOut(BaseModel):
        sent: bool

    async def external_op(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        nonlocal external_calls
        external_calls += 1
        return {"sent": True}

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "recover.db",
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=False,
        hermes_integration_mode="disabled",
    )
    c = AppContainer.build(settings, credential_store=InMemoryCredentialStore())

    def register_ext(target_c: AppContainer) -> None:
        target_c.tools.register(
            ToolDefinition(
                name="test.external_op",
                description="External side-effect action",
                category="test",
                risk_level=RiskLevel.LOW,
                requires_approval=False,
                input_model=EmptyInput,
                output_model=ExtOut,
                side_effect=SideEffectClass.EXTERNAL_SIDE_EFFECT,
                handler=external_op,
            )
        )

    await c.startup()
    register_ext(c)
    try:
        task = await c.planner.create_task(
            "External side effect",
            steps=[PlannedStepInput(title="Send external ping", tool_name="test.external_op")],
        )
        # Simulate crash while EXECUTING
        await c.db.execute(
            "UPDATE tasks SET status = ? WHERE id = ?", (TaskStatus.EXECUTING.value, task.id)
        )
        await c.db.execute(
            "UPDATE task_steps SET status = ? WHERE task_id = ?",
            (StepStatus.EXECUTING.value, task.id),
        )
    finally:
        await c.shutdown()

    # Restart container -> recovers interrupted task without blindly re-executing external op
    c2 = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    register_ext(c2)
    await c2.startup()
    try:
        recovered = await c2.planner.get_task(task.id)
        assert recovered is not None
        assert recovered.status == TaskStatus.INTERRUPTED
        assert recovered.steps[0].status == StepStatus.INTERRUPTED

        resumed = await c2.planner.execute_task(task.id)
        assert resumed.status == TaskStatus.INTERRUPTED
        assert external_calls == 0
    finally:
        await c2.shutdown()


async def test_task_cancellation_and_verification_failure_gate(container: AppContainer) -> None:
    queued = await container.planner.create_task(
        "Queued cancellable task",
        steps=[PlannedStepInput(title="Check time", tool_name="time.now")],
    )
    cancelled = await container.harness.cancel_task(queued.id, actor="owner")
    assert cancelled.status == TaskStatus.CANCELLED
    assert cancelled.steps[0].status == StepStatus.CANCELLED

    # Verification gate rejects step when independent verifier returns verified=False
    class UnverifiedOut(BaseModel):
        claimed: str

    async def false_claim_handler(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        return {"claimed": "I succeeded!"}

    async def strict_verifier(
        _args: EmptyInput, _out: dict[str, Any], _ctx: ToolContext
    ) -> VerificationOutcome:
        return VerificationOutcome(
            verified=False,
            method="independent_disk_check",
            evidence="Expected artifact file missing on disk.",
        )

    container.tools.register(
        ToolDefinition(
            name="test.false_claim",
            description="Claims success but fails independent verification.",
            category="test",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=EmptyInput,
            output_model=UnverifiedOut,
            verifier=strict_verifier,
            handler=false_claim_handler,
        )
    )
    failed = await container.harness.execute_command(
        HarnessCommandRequest(
            command="Run unverified claim",
            harness="jarvis",
            steps=[PlannedStepInput(title="False claim step", tool_name="test.false_claim")],
        )
    )
    assert failed.status == TaskStatus.FAILED
    assert "Verification failed" in (failed.error or "")


async def test_hermes_delegation_with_independent_verification(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={"features": {"run_events_sse": True}})
        if request.url.path == "/v1/runs" and request.method == "POST":
            body = json.loads(request.content)
            assert "Idempotency-Key" in request.headers
            if body.get("input") == "Inspect pyproject.toml":
                assert "Relevant JARVIS memories" in (body.get("instructions") or "")
            return httpx.Response(200, json={"run_id": "run_hermes_42", "status": "started"})
        if request.url.path == "/v1/runs/run_hermes_42/events":
            sse = (
                "event: tool.started\n"
                'data: {"tool": "read_file"}\n\n'
                "event: run.completed\n"
                'data: {"status": "completed", "output": "Inspected pyproject.toml"}\n\n'
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(404)

    repo_root = await asyncio.to_thread(
        lambda: Path(r"c:\JARVIS")
        if Path(r"c:\JARVIS").exists()
        else Path(__file__).resolve().parents[1]
    )
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "hermes_harness.db",
        jarvis_workspace_root=repo_root,
        jarvis_allowed_read_roots=str(repo_root),
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=False,
        hermes_integration_mode="api_server",
        hermes_api_key="hermes-test-key",
    )
    c = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        c.hermes = HermesAdapter(settings, c.event_bus, http_client=client)
        c.harness._hermes = c.hermes
        await c.startup()
        try:
            await c.memory.store("Project root contains pyproject.toml", tags=["project"])

            # 1. Passes independent verification when real file exists
            ok_task = await c.harness.execute_command(
                HarnessCommandRequest(
                    command="Inspect pyproject.toml",
                    harness="hermes",
                    verify_file_path="pyproject.toml",
                )
            )
            assert ok_task.status == TaskStatus.COMPLETED
            assert ok_task.harness == "hermes_api"
            assert ok_task.hermes_run_id == "run_hermes_42"
            assert ok_task.verification is not None and ok_task.verification.verified is True

            # 2. Fails independent verification if claimed file does not exist
            bad_task = await c.harness.execute_command(
                HarnessCommandRequest(
                    command="Create nonexistent_output.txt",
                    harness="hermes",
                    verify_file_path="nonexistent_output.txt",
                )
            )
            assert bad_task.status == TaskStatus.FAILED
            assert bad_task.verification is not None and bad_task.verification.verified is False

            # 3. Local jarvis planner path ALSO fails honestly if verify_file_path does not exist
            bad_local = await c.harness.execute_command(
                HarnessCommandRequest(
                    command="Verify missing local artifact",
                    harness="jarvis",
                    steps=[PlannedStepInput(title="Time", tool_name="time.now")],
                    verify_file_path="does_not_exist_local_xyz.txt",
                )
            )
            assert bad_local.status == TaskStatus.FAILED
            assert bad_local.verification is not None and bad_local.verification.verified is False
        finally:
            await c.shutdown()
