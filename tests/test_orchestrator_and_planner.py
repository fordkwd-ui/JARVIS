"""Tests for Orchestrator and TaskPlanner workflows."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from backend.ai.base import AIRequest, AIResponse, AIStreamChunk, ModelCapabilities, TokenUsage
from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.core.orchestrator import OrchestrationRequest
from backend.core.permissions import RiskLevel
from backend.core.planner import PlannedStepInput, TaskStatus
from backend.core.tools import EmptyInput, ToolContext, ToolDefinition
from backend.security.credentials import InMemoryCredentialStore


async def test_orchestrator_reports_unconfigured_without_faking_ai(
    container: AppContainer,
) -> None:
    res = await container.orchestrator.handle_chat(
        OrchestrationRequest(message="What is my CPU load?", session_id="s-unconf")
    )
    assert res.status == "unconfigured"
    assert "GEMINI_API_KEY" in res.reply


async def test_orchestrator_recalls_fts5_memory_and_calls_cloud_provider(
    tmp_path: Path,
) -> None:
    class StubCloudProvider:
        name = "gemini"
        default_model = "gemini-2.5-flash"
        credential_source = "test"

        @property
        def is_configured(self) -> bool:
            return True

        def list_approved_models(self) -> list[str]:
            return ["gemini-2.5-flash"]

        def get_model_capabilities(self, model: str) -> ModelCapabilities:
            return ModelCapabilities()

        def validate_model_policy(self, model: str, allow_paid_models: bool) -> None:
            return None

        async def complete(
            self,
            request: AIRequest,
            *,
            allow_paid_models: bool,
            cancel_event: asyncio.Event | None = None,
        ) -> AIResponse:
            assert "Always reply in UTC" in (request.system_prompt or "")
            return AIResponse(
                request_id=request.request_id,
                provider="gemini",
                model="gemini-2.5-flash",
                content="Understood, reporting in UTC.",
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
                latency_ms=12.5,
            )

        async def stream(
            self,
            request: AIRequest,
            *,
            allow_paid_models: bool,
            cancel_event: asyncio.Event | None = None,
        ) -> AsyncIterator[AIStreamChunk]:
            yield AIStreamChunk(
                request_id=request.request_id,
                provider="gemini",
                model="gemini-2.5-flash",
                delta_text="Understood.",
                done=True,
                usage=TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )

        async def health_check(self) -> dict[str, Any]:
            return {"configured": True, "reachable": True}

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "orch.db",
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=False,
        hermes_integration_mode="disabled",
    )
    c = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    c.ai_manager.register_provider(StubCloudProvider())
    await c.startup()
    try:
        mem = await c.memory.store("Always reply in UTC timestamps.", tags=["timezone"])
        res = await c.orchestrator.handle_chat(
            OrchestrationRequest(message="Reply with UTC timestamps", session_id="s-ai")
        )
        assert res.status == "completed"
        assert res.provider == "gemini"
        assert mem.id in res.recalled_memory_ids
    finally:
        await c.shutdown()


async def test_planner_pauses_for_approval_then_resumes_to_completion(
    container: AppContainer,
) -> None:
    async def sensitive_handler(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        return {"performed": True}

    container.tools.register(
        ToolDefinition(
            name="test.sensitive_op",
            description="Sensitive test action requiring approval",
            category="test",
            risk_level=RiskLevel.HIGH,
            requires_approval=True,
            input_model=EmptyInput,
            handler=sensitive_handler,
        )
    )

    task = await container.planner.create_task(
        "Check time then perform sensitive op",
        steps=[
            PlannedStepInput(title="Read time", tool_name="time.now", tool_args={}),
            PlannedStepInput(title="Run sensitive op", tool_name="test.sensitive_op", tool_args={}),
        ],
    )
    assert task.status == TaskStatus.QUEUED

    paused = await container.planner.execute_task(task.id)
    assert paused.status == TaskStatus.AWAITING_APPROVAL
    approval_id = paused.steps[1].approval_id
    assert approval_id is not None

    await container.permissions.decide(approval_id, approve=True, decision_by="owner")
    completed = await container.planner.execute_task(task.id, approval_id=approval_id)
    assert completed.status == TaskStatus.COMPLETED
    assert completed.steps[1].output == {"performed": True}
