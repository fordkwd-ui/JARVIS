"""Tests for CloudAIManager priority routing and rate-limit failover."""

from __future__ import annotations

import httpx
import pytest

from backend.ai.base import AIRequest, AllProvidersFailedError, ChatMessage
from backend.ai.manager import CloudAIManager
from backend.app.config import Settings
from backend.app.events import EventBus


async def test_cloud_ai_failover_from_gemini_429_to_groq() -> None:
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if "generativelanguage.googleapis.com" in request.url.host:
            return httpx.Response(429, json={"error": {"message": "rate limited"}})
        if "api.groq.com" in request.url.host:
            return httpx.Response(
                200,
                json={
                    "model": "llama-3.3-70b-versatile",
                    "choices": [
                        {"message": {"content": "Groq failover response"}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
                },
            )
        return httpx.Response(500, text="unexpected host")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            gemini_api_key="gem-key",
            groq_api_key="groq-key",
            openrouter_api_key="or-key",
            jarvis_ai_max_retries=0,
        )
        manager = CloudAIManager(settings, EventBus(), http_client=client)
        resp = await manager.complete(
            AIRequest(messages=[ChatMessage(role="user", content="Ping")])
        )

    assert resp.provider == "groq"
    assert resp.content == "Groq failover response"
    assert resp.usage.total_tokens == 18
    assert seen_hosts == ["generativelanguage.googleapis.com", "api.groq.com"]


async def test_unconfigured_providers_raise_clear_error() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    manager = CloudAIManager(settings, EventBus())
    try:
        with pytest.raises(AllProvidersFailedError, match="not configured"):
            await manager.complete(AIRequest(messages=[ChatMessage(role="user", content="Hello")]))
    finally:
        await manager.close()
