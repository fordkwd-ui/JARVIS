"""Tests for Windows Credential Manager integration, secret redaction, and egress blocking."""

from __future__ import annotations

import platform
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.ai.base import AIRequest, ChatMessage
from backend.ai.manager import CloudAIManager
from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.app.main import create_app
from backend.core.orchestrator import OrchestrationRequest
from backend.security.credentials import InMemoryCredentialStore, WindowsCredentialStore
from backend.security.egress import SensitiveEgressBlockedError


def test_windows_credential_manager_roundtrip() -> None:
    if platform.system().lower() != "windows":
        pytest.skip("Windows Credential Manager test requires Windows host.")
    store = WindowsCredentialStore(target_prefix="JARVIS_TEST/")
    assert store.available is True
    try:
        store.set_secret("unit_probe_key", "super-secret-value-123")
        assert store.get_secret("unit_probe_key") == "super-secret-value-123"
    finally:
        assert store.delete_secret("unit_probe_key") is True
        assert store.get_secret("unit_probe_key") is None


async def test_egress_guard_blocks_sensitive_documents_until_approved(tmp_path: Path) -> None:
    sent_to_cloud = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal sent_to_cloud
        sent_to_cloud = True
        return httpx.Response(
            200,
            json={
                "model": "llama-3.3-70b-versatile",
                "choices": [{"message": {"content": "Reviewed cleanly."}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
            },
        )

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "sec.db",
        jarvis_use_windows_credential_manager=False,
        jarvis_block_sensitive_cloud_egress=True,
        jarvis_provider_priority="groq",
        groq_api_key="gsk_test_secret_token_999999",
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=False,
        hermes_integration_mode="disabled",
    )
    container = AppContainer.build(settings, credential_store=InMemoryCredentialStore())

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
            # 1. Runtime secret is hard-blocked (never leaves host even with approval)
            with pytest.raises(SensitiveEgressBlockedError, match="active JARVIS secret"):
                await container.ai_manager.complete(
                    AIRequest(
                        messages=[
                            ChatMessage(
                                role="user",
                                content="My key is gsk_test_secret_token_999999",
                            )
                        ]
                    )
                )
            assert sent_to_cloud is False

            # 2. Sensitive document reference triggers approval_required
            blocked_res = await container.orchestrator.handle_chat(
                OrchestrationRequest(
                    message=r"Summarize C:\Users\DELL\project\.env for me",
                    session_id="sec-sess",
                )
            )
            assert blocked_res.status == "approval_required"
            assert blocked_res.approval_id is not None
            assert sent_to_cloud is False

            # 3. After owner approves cloud.egress, transmission succeeds
            await container.permissions.decide(
                blocked_res.approval_id, approve=True, decision_by="owner"
            )
            allowed_res = await container.orchestrator.handle_chat(
                OrchestrationRequest(
                    message=r"Summarize C:\Users\DELL\project\.env for me",
                    session_id="sec-sess",
                    egress_approval_id=blocked_res.approval_id,
                )
            )
            assert allowed_res.status == "completed"
            assert sent_to_cloud is True

            # 4. API key never appears in conversation memory
            turns = await container.memory.get_history("sec-sess", limit=20)
            for t in turns:
                assert "gsk_test_secret_token_999999" not in t.content
        finally:
            await container.shutdown()


def test_credentials_and_usage_api_never_expose_secrets(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "cred_api.db",
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=False,
        hermes_integration_mode="disabled",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        # Force isolated InMemoryCredentialStore on container for test safety
        store = InMemoryCredentialStore()
        client.app.state.container.secrets._store = store  # type: ignore[attr-defined]

        put_resp = client.put(
            "/api/v1/credentials/groq",
            json={"secret": "gsk_dummy_secret_value_12345"},
        )
        assert put_resp.status_code == 200
        assert "gsk_dummy_secret_value_12345" not in put_resp.text

        status_resp = client.get("/api/v1/credentials/status")
        assert status_resp.status_code == 200
        assert "gsk_dummy_secret_value_12345" not in status_resp.text
        assert status_resp.json()["credentials"]["groq"]["configured"] is True

        models_resp = client.get("/api/v1/providers/models")
        assert models_resp.status_code == 200
        assert "mistral" in models_resp.json()

        usage_resp = client.get("/api/v1/providers/usage")
        assert usage_resp.status_code == 200
        assert usage_resp.json()["total_requests"] == 0

        del_resp = client.delete("/api/v1/credentials/groq")
        assert del_resp.status_code == 200
        assert del_resp.json()["deleted"] is True
