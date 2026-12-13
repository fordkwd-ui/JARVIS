"""Integration tests for FastAPI REST endpoints, bearer auth, and WebSocket gateway."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.main import create_app


def _make_client(tmp_path: Path, *, api_token: str = "") -> TestClient:
    repo_root = Path(r"c:\JARVIS")
    if not repo_root.exists():
        repo_root = Path(__file__).resolve().parents[1]
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "api_test.db",
        jarvis_workspace_root=repo_root,
        jarvis_allowed_read_roots=str(repo_root),
        jarvis_api_token=api_token,
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=False,
        telegram_enabled=False,
        hermes_integration_mode="disabled",
    )
    app = create_app(settings)
    return TestClient(app)


def test_health_and_subsystems_endpoints(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        r_live = client.get("/health")
        assert r_live.status_code == 200
        assert r_live.json()["status"] == "ok"

        r_ready = client.get("/health/ready")
        assert r_ready.status_code == 200
        assert r_ready.json()["database"]["healthy"] is True

        r_det = client.get("/health/detailed")
        assert r_det.status_code == 200
        body = r_det.json()
        assert body["policy"]["cloud_only_reasoning"] is True
        assert body["policy"]["ollama_allowed"] is False
        assert body["checks"]["tools_registered"] >= 10

        r_sub = client.get("/api/v1/subsystems")
        assert r_sub.status_code == 200
        assert len(r_sub.json()["subsystems"]) == 14


def test_memory_tools_approvals_and_auth(tmp_path: Path) -> None:
    with _make_client(tmp_path, api_token="secret-jarvis-token") as client:
        # Unauthenticated protected route fails with 401
        assert client.get("/api/v1/tools").status_code == 401

        headers = {"Authorization": "Bearer secret-jarvis-token"}
        tools_resp = client.get("/api/v1/tools", headers=headers)
        assert tools_resp.status_code == 200
        assert any(t["name"] == "time.now" for t in tools_resp.json())

        # Store and search memory over REST
        mem_create = client.post(
            "/api/v1/memory",
            headers=headers,
            json={"content": "FastAPI WebSocket gateway verified.", "tags": ["api"]},
        )
        assert mem_create.status_code == 201

        mem_search = client.get(
            "/api/v1/memory/search",
            headers=headers,
            params={"q": "WebSocket gateway"},
        )
        assert mem_search.status_code == 200
        assert len(mem_search.json()) == 1

        # High-risk tool triggers HTTP 202 approval requirement
        launch_resp = client.post(
            "/api/v1/tools/windows.launch_app/execute",
            headers=headers,
            json={"arguments": {"executable": "notepad.exe"}},
        )
        assert launch_resp.status_code == 202
        approval_id = launch_resp.json()["approval"]["id"]

        deny_resp = client.post(
            f"/api/v1/approvals/{approval_id}/decision",
            headers=headers,
            json={"approve": False, "note": "Test denial"},
        )
        assert deny_resp.status_code == 200
        assert deny_resp.json()["status"] == "denied"


def test_websocket_gateway_receives_live_events(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        with client.websocket_connect("/ws/events") as ws:
            welcome = ws.receive_json()
            assert welcome["topic"] == "gateway.connected"

            ws.send_text("ping")
            pong = ws.receive_json()
            assert pong["topic"] == "gateway.pong"

            # Trigger a tool execution over REST and observe real-time WebSocket events
            exec_resp = client.post("/api/v1/tools/time.now/execute", json={"arguments": {}})
            assert exec_resp.status_code == 200

            seen_topics = [ws.receive_json()["topic"] for _ in range(3)]
            assert "tool.started" in seen_topics
            assert "tool.completed" in seen_topics
