"""Mocked & live-gated tests for the Cloud AI Intelligence Engine."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from backend.ai.base import (
    AIRequest,
    AIToolDefinition,
    AllProvidersFailedError,
    ChatMessage,
    RequestCancelledError,
)
from backend.ai.manager import CloudAIManager
from backend.ai.usage import AIUsageTracker
from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.app.events import EventBus
from backend.core.orchestrator import OrchestrationRequest
from backend.core.permissions import RiskLevel
from backend.core.tools import EmptyInput, ToolContext, ToolDefinition
from backend.security.credentials import InMemoryCredentialStore
from backend.storage.database import DatabaseManager


def _base_settings(tmp_path: Path, **overrides: Any) -> Settings:
    defaults: dict[str, Any] = {
        "_env_file": None,
        "jarvis_environment": "test",
        "jarvis_data_dir": tmp_path / "data",
        "jarvis_db_path": tmp_path / "data" / "ai_engine.db",
        "jarvis_use_windows_credential_manager": False,
        "jarvis_scheduler_enabled": False,
        "jarvis_voice_enabled": False,
        "hermes_integration_mode": "disabled",
        "jarvis_ai_max_retries": 2,
        "jarvis_ai_retry_base_seconds": 0.01,
        "jarvis_ai_retry_max_seconds": 0.05,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_custom_endpoint_rejects_local_or_http_urls() -> None:
    with pytest.raises(ValidationError, match="HTTPS"):
        Settings(_env_file=None, custom_ai_base_url="http://api.example.com/v1")  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="prohibited"):
        Settings(_env_file=None, custom_ai_base_url="https://localhost:11434/v1")  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="prohibited"):
        Settings(_env_file=None, mistral_base_url="https://127.0.0.1:8080/v1")  # type: ignore[call-arg]


async def test_mocked_invalid_key_timeout_recovery_and_mistral_fallback(tmp_path: Path) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if "generativelanguage.googleapis.com" in request.url.host:
            # Invalid API key (401) -> non-retryable, fail over immediately
            return httpx.Response(401, json={"error": {"message": "API key not valid"}})
        if "api.groq.com" in request.url.host:
            # Timeout simulation -> retries up to max_retries then falls back
            raise httpx.ReadTimeout("Simulated socket timeout", request=request)
        if "api.mistral.ai" in request.url.host:
            return httpx.Response(
                200,
                json={
                    "model": "mistral-small-latest",
                    "choices": [
                        {
                            "message": {"content": '{"status": "ok", "source": "mistral"}'},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 15, "completion_tokens": 10, "total_tokens": 25},
                },
            )
        return httpx.Response(500, text="unexpected")

    db = DatabaseManager(tmp_path / "data" / "usage.db")
    await db.initialize()
    try:
        tracker = AIUsageTracker(db)
        settings = _base_settings(
            tmp_path,
            jarvis_provider_priority="gemini,groq,mistral",
            gemini_api_key="bad-gem-key",
            groq_api_key="groq-key",
            mistral_api_key="mistral-key",
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            manager = CloudAIManager(
                settings, EventBus(), http_client=client, usage_tracker=tracker
            )
            resp = await manager.complete(
                AIRequest(
                    messages=[ChatMessage(role="user", content="Return JSON status")],
                    json_mode=True,
                    response_schema={
                        "type": "object",
                        "required": ["status", "source"],
                    },
                )
            )
        assert resp.provider == "mistral"
        assert resp.parsed_json == {"status": "ok", "source": "mistral"}
        # Gemini 401 called once (not retried), Groq retried (1+2=3), Mistral succeeded (1)
        assert calls.count("generativelanguage.googleapis.com") == 1
        assert calls.count("api.groq.com") == 3
        assert calls.count("api.mistral.ai") == 1

        summary = await tracker.get_summary()
        assert summary.total_requests == 3  # 1 failed gemini + 1 failed groq + 1 completed mistral
        assert summary.total_tokens == 25
    finally:
        await db.close()


async def test_mocked_structured_output_validation_rejects_malformed_json(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "llama-3.3-70b-versatile",
                "choices": [{"message": {"content": "not valid json"}, "finish_reason": "stop"}],
            },
        )

    settings = _base_settings(tmp_path, jarvis_provider_priority="groq", groq_api_key="groq-key")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = CloudAIManager(settings, EventBus(), http_client=client)
        with pytest.raises(AllProvidersFailedError, match="not valid JSON"):
            await manager.complete(
                AIRequest(
                    messages=[ChatMessage(role="user", content="JSON please")],
                    json_mode=True,
                )
            )


async def test_capability_verification_skips_non_tool_models(tmp_path: Path) -> None:
    called_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called_hosts.append(request.url.host)
        return httpx.Response(
            200,
            json={
                "model": "llama-3.3-70b-versatile",
                "choices": [{"message": {"content": "Tool ready"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            },
        )

    # gemma-3-27b-it does not support native tools -> capability check skips Gemini
    settings = _base_settings(
        tmp_path,
        jarvis_provider_priority="gemini,groq",
        gemini_api_key="gem-key",
        gemini_default_model="gemma-3-27b-it",
        groq_api_key="groq-key",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = CloudAIManager(settings, EventBus(), http_client=client)
        resp = await manager.complete(
            AIRequest(
                messages=[ChatMessage(role="user", content="Use a tool")],
                tools=[AIToolDefinition(name="time.now", description="Get time")],
                require_tools=True,
            )
        )
    assert resp.provider == "groq"
    assert called_hosts == ["api.groq.com"]


async def test_mocked_streaming_gemini_and_openai_compat(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "generativelanguage.googleapis.com" in request.url.host:
            sse = (
                'data: {"candidates":[{"content":{"parts":[{"text":"Hello "}]}}]}\n\n'
                'data: {"candidates":[{"content":{"parts":[{"text":"Jarvis"}]},'
                '"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":4,'
                '"candidatesTokenCount":2,"totalTokenCount":6}}\n\n'
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        if "custom.cloud.example" in request.url.host:
            sse = (
                'data: {"model":"custom-free","choices":[{"delta":{"content":"Stream "}}]}\n\n'
                'data: {"model":"custom-free","choices":[{"delta":{"content":"OK"},'
                '"finish_reason":"stop"}],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}\n\n'
                "data: [DONE]\n\n"
            )
            return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
        return httpx.Response(404)

    settings = _base_settings(
        tmp_path,
        jarvis_provider_priority="gemini,custom",
        gemini_api_key="gem-key",
        custom_ai_enabled=True,
        custom_ai_api_key="cust-key",
        custom_ai_base_url="https://custom.cloud.example/v1",
        custom_ai_default_model="custom-free",
        custom_ai_approved_free_models="custom-free",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        manager = CloudAIManager(settings, EventBus(), http_client=client)

        gem_chunks = [
            c
            async for c in manager.stream(
                AIRequest(messages=[ChatMessage(role="user", content="Hi")])
            )
        ]
        assert "".join(c.delta_text for c in gem_chunks) == "Hello Jarvis"
        assert gem_chunks[-1].done is True
        assert gem_chunks[-1].usage and gem_chunks[-1].usage.total_tokens == 6

        cust_chunks = [
            c
            async for c in manager.stream(
                AIRequest(
                    messages=[ChatMessage(role="user", content="Hi")],
                    preferred_provider="custom",
                )
            )
        ]
        assert "".join(c.delta_text for c in cust_chunks) == "Stream OK"


async def test_request_cancellation_aborts_cleanly(tmp_path: Path) -> None:
    started = asyncio.Event()

    async def slow_handler(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(0.25)
        return httpx.Response(
            200,
            json={
                "model": "llama-3.3-70b-versatile",
                "choices": [{"message": {"content": "Too late"}}],
            },
        )

    settings = _base_settings(tmp_path, jarvis_provider_priority="groq", groq_api_key="groq-key")
    async with httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)) as client:
        manager = CloudAIManager(settings, EventBus(), http_client=client)
        req = AIRequest(
            request_id="req_cancel_test",
            messages=[ChatMessage(role="user", content="Wait")],
        )
        task = asyncio.create_task(manager.complete(req))
        await started.wait()
        assert manager.cancel_request("req_cancel_test") is True
        with pytest.raises(RequestCancelledError):
            await task


async def test_side_effect_tool_not_retried_when_followup_ai_fails(tmp_path: Path) -> None:
    tool_executions = 0
    ai_round = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal ai_round
        ai_round += 1
        if ai_round == 1:
            return httpx.Response(
                200,
                json={
                    "model": "llama-3.3-70b-versatile",
                    "choices": [
                        {
                            "message": {
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "side_effect.ping",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                },
            )
        return httpx.Response(503, json={"error": "upstream outage"})

    settings = _base_settings(
        tmp_path,
        jarvis_provider_priority="groq",
        groq_api_key="groq-key",
        jarvis_ai_max_retries=1,
    )
    container = AppContainer.build(settings, credential_store=InMemoryCredentialStore())

    async def side_effect_handler(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
        nonlocal tool_executions
        tool_executions += 1
        return {"executed_count": tool_executions}

    container.tools.register(
        ToolDefinition(
            name="side_effect.ping",
            description="Deterministic side-effect counter for test.",
            category="test",
            risk_level=RiskLevel.LOW,
            requires_approval=False,
            input_model=EmptyInput,
            handler=side_effect_handler,
        )
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        container.ai_manager = CloudAIManager(
            settings,
            container.event_bus,
            http_client=client,
            secrets=container.secrets,
            egress_guard=container.egress_guard,
            usage_tracker=container.usage_tracker,
        )
        container.orchestrator._ai = container.ai_manager
        await container.startup()
        try:
            res = await container.orchestrator.handle_chat(
                OrchestrationRequest(
                    message="Run ping tool once",
                    session_id="s-side-effect",
                    enable_tools=True,
                )
            )
        finally:
            await container.shutdown()

    assert res.status == "error"
    assert res.executed_tools == ["side_effect.ping"]
    assert tool_executions == 1


async def test_mocked_rest_chat_stream_and_conversation(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from backend.app.main import create_app

    def handler(_request: httpx.Request) -> httpx.Response:
        sse = (
            'data: {"model":"llama-3.3-70b-versatile",'
            '"choices":[{"delta":{"content":"JARVIS "}}]}\n\n'
            'data: {"model":"llama-3.3-70b-versatile","choices":[{"delta":{"content":"online."},'
            '"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":4,'
            '"total_tokens":12}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})

    settings = _base_settings(
        tmp_path,
        jarvis_provider_priority="groq",
        groq_api_key="gsk_mock_stream_key_1234",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        c = client.app.state.container
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as mock_http:
            c.ai_manager = CloudAIManager(
                settings,
                c.event_bus,
                http_client=mock_http,
                secrets=c.secrets,
                egress_guard=c.egress_guard,
                usage_tracker=c.usage_tracker,
            )
            c.orchestrator._ai = c.ai_manager

            with client.stream(
                "POST",
                "/api/v1/chat/stream",
                json={"message": "Status report", "session_id": "demo-chat"},
            ) as resp:
                assert resp.status_code == 200
                body = "".join(resp.iter_text())
                assert "event: chat.delta" in body
                assert "event: chat.completed" in body
                assert "JARVIS online." in body

            usage_resp = client.get("/api/v1/providers/usage")
            assert usage_resp.status_code == 200
            assert usage_resp.json()["total_tokens"] == 12


@pytest.mark.live_api
async def test_live_cloud_provider_conversation(tmp_path: Path) -> None:
    if os.environ.get("JARVIS_RUN_LIVE_API_TESTS") != "1":
        pytest.skip(
            "Set JARVIS_RUN_LIVE_API_TESTS=1 with real cloud API credentials to run live tests."
        )

    settings = Settings(_env_file=".env", jarvis_db_path=tmp_path / "live.db")  # type: ignore[call-arg]
    container = AppContainer.build(settings)
    await container.startup()
    try:
        if not container.ai_manager.any_configured():
            pytest.skip("No live cloud AI API keys configured.")
        res = await container.orchestrator.handle_chat(
            OrchestrationRequest(
                message="Reply with exactly: JARVIS LIVE OK",
                session_id="live-smoke",
            )
        )
        assert res.status == "completed"
        assert "JARVIS" in res.reply.upper()
    finally:
        await container.shutdown()
