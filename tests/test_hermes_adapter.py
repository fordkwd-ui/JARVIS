"""Tests for HermesAgent HTTP + SSE adapter grounded in official API Server endpoints."""

from __future__ import annotations

import json

import httpx
import pytest

from backend.app.config import Settings
from backend.app.events import EventBus
from backend.integrations.hermes import HermesAdapter, HermesRunRequest, HermesUnavailableError


async def test_hermes_api_server_status_runs_and_sse() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/capabilities":
            assert request.headers.get("Authorization") == "Bearer test-hermes-key"
            return httpx.Response(
                200,
                json={
                    "object": "hermes.api_server.capabilities",
                    "features": {"run_events_sse": True},
                },
            )
        if request.url.path == "/v1/runs" and request.method == "POST":
            body = json.loads(request.content)
            assert body["input"] == "Check workspace"
            return httpx.Response(200, json={"run_id": "run_123", "status": "started"})
        if request.url.path == "/v1/runs/run_123/events":
            sse_payload = (
                ": keepalive\n\n"
                "event: tool.started\n"
                'data: {"tool": "terminal"}\n\n'
                "event: run.completed\n"
                'data: {"status": "completed", "output": "Done"}\n\n'
            )
            return httpx.Response(
                200, text=sse_payload, headers={"content-type": "text/event-stream"}
            )
        return httpx.Response(404, json={"error": "not found"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        settings = Settings(
            _env_file=None,  # type: ignore[call-arg]
            hermes_integration_mode="api_server",
            hermes_api_base_url="http://127.0.0.1:8642",
            hermes_api_key="test-hermes-key",
        )
        adapter = HermesAdapter(settings, EventBus(), http_client=client)
        status = await adapter.get_status()
        assert status.api_reachable is True
        assert status.api_authenticated is True
        assert status.active_transport == "api_server"

        run = await adapter.submit_run(HermesRunRequest(input="Check workspace"))
        assert run["run_id"] == "run_123"

        events = [ev async for ev in adapter.stream_run_events("run_123")]
        assert len(events) == 2
        assert events[0] == {"event": "tool.started", "data": {"tool": "terminal"}}
        assert events[1]["event"] == "run.completed"


async def test_hermes_disabled_raises_unavailable() -> None:
    settings = Settings(_env_file=None, hermes_integration_mode="disabled")  # type: ignore[call-arg]
    adapter = HermesAdapter(settings, EventBus())
    try:
        status = await adapter.get_status()
        assert status.active_transport == "disabled"
        with pytest.raises(HermesUnavailableError):
            await adapter.submit_run(HermesRunRequest(input="hello"))
    finally:
        await adapter.close()
