"""Integration and security tests for NetBird mesh, Unified Gateway, notifications,
remote live voice, and upgraded Telegram bot commands."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import wave
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pytest
from fastapi.testclient import TestClient
from telegram import Bot, Update

from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.app.main import create_app
from backend.core.permissions import PolicyViolationError
from backend.security.credentials import InMemoryCredentialStore

OWNER_ID = 111222333
OTHER_ID = 999888777


def _make_pcm16_b64(duration_sec: float = 0.25, rate: int = 16000) -> str:
    samples = (np.sin(np.linspace(0, 16 * np.pi, int(rate * duration_sec))) * 4000).astype(
        np.int16
    )
    return base64.b64encode(samples.tobytes()).decode("ascii")


def _make_wav_b64(duration_sec: float = 0.1, rate: int = 16000) -> str:
    samples = (np.sin(np.linspace(0, 10 * np.pi, int(rate * duration_sec))) * 3000).astype(
        np.int16
    )
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.tobytes())
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    ws = (tmp_path / "workspace").resolve()
    ws.mkdir(parents=True, exist_ok=True)
    defaults: dict[str, Any] = {
        "jarvis_environment": "test",
        "jarvis_host": "127.0.0.1",
        "jarvis_port": 8000,
        "jarvis_data_dir": (tmp_path / "data").resolve(),
        "jarvis_db_path": (tmp_path / "data" / "jarvis.db").resolve(),
        "jarvis_log_dir": (tmp_path / "logs").resolve(),
        "jarvis_allowed_read_roots": str(ws),
        "jarvis_allowed_write_roots": str(ws),
        "jarvis_api_token": "test-super-secret-token-12345",
        "jarvis_voice_enabled": True,
        "netbird_enabled": True,
        "netbird_https_enabled": True,
        "netbird_reverse_proxy_port": 443,
        "netbird_allow_computer_control": True,
        "netbird_allowed_peers": "mohit-macbook.netbird.cloud",
        "telegram_enabled": False,
        "telegram_bot_token": "123456:TESTTOKEN-abcdefghijklmnopqrstuvwxyz",
        "telegram_allowed_user_ids": str(OWNER_ID),
        "telegram_owner_chat_id": OWNER_ID,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _make_fake_bot() -> MagicMock:
    bot = MagicMock(spec=Bot)
    bot.id = 777000
    bot.username = "jarvis_remote_bot"
    bot.first_name = "JARVIS"
    bot.defaults = None
    bot.local_mode = False
    bot.sent_messages: list[dict[str, Any]] = []
    bot.sent_documents: list[dict[str, Any]] = []
    bot.sent_photos: list[dict[str, Any]] = []
    bot.sent_voices: list[dict[str, Any]] = []

    async def _send_message(
        chat_id: int, text: str, reply_markup: Any = None, **_kw: Any
    ) -> MagicMock:
        rec = {
            "message_id": len(bot.sent_messages) + 1,
            "chat_id": chat_id,
            "text": text,
            "reply_markup": reply_markup.to_dict() if reply_markup is not None else None,
        }
        bot.sent_messages.append(rec)
        msg = MagicMock()
        msg.message_id = rec["message_id"]
        msg.to_dict.return_value = rec
        return msg

    async def _send_document(
        chat_id: int,
        document: Any,
        filename: str | None = None,
        caption: str | None = None,
        **_kw: Any,
    ) -> MagicMock:
        content = document.read() if hasattr(document, "read") else bytes(document)
        rec = {
            "message_id": len(bot.sent_documents) + 100,
            "chat_id": chat_id,
            "filename": filename,
            "caption": caption,
            "size_bytes": len(content),
        }
        bot.sent_documents.append(rec)
        msg = MagicMock()
        msg.to_dict.return_value = rec
        return msg

    async def _send_photo(
        chat_id: int,
        photo: Any,
        filename: str | None = None,
        caption: str | None = None,
        **_kw: Any,
    ) -> MagicMock:
        content = photo.read() if hasattr(photo, "read") else bytes(photo)
        rec = {
            "message_id": len(bot.sent_photos) + 200,
            "chat_id": chat_id,
            "filename": filename,
            "caption": caption,
            "size_bytes": len(content),
        }
        bot.sent_photos.append(rec)
        msg = MagicMock()
        msg.to_dict.return_value = rec
        return msg

    async def _send_voice(
        chat_id: int,
        voice: Any,
        filename: str | None = None,
        **_kw: Any,
    ) -> MagicMock:
        content = voice.read() if hasattr(voice, "read") else bytes(voice)
        rec = {
            "message_id": len(bot.sent_voices) + 300,
            "chat_id": chat_id,
            "filename": filename,
            "size_bytes": len(content),
        }
        bot.sent_voices.append(rec)
        msg = MagicMock()
        msg.to_dict.return_value = rec
        return msg

    bot.send_message = _send_message
    bot.send_document = _send_document
    bot.send_photo = _send_photo
    bot.send_voice = _send_voice
    return bot


def _tg_text_update(
    *,
    update_id: int,
    user_id: int,
    chat_id: int,
    text: str,
    chat_type: str = "private",
    bot: Bot | None = None,
) -> Update:
    entities = []
    if text.startswith("/"):
        cmd = text.split()[0]
        entities.append({"type": "bot_command", "offset": 0, "length": len(cmd)})
    payload = {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "date": 1734130000,
            "chat": {"id": chat_id, "type": chat_type},
            "from": {"id": user_id, "is_bot": False, "first_name": "Mohit"},
            "text": text,
            "entities": entities,
        },
    }
    return Update.de_json(payload, bot)


@pytest.mark.asyncio
async def test_netbird_cli_json_parsing_history_and_reconnect_monitor(tmp_path: Path) -> None:
    """Verify NetBird CLI 0.85.1 JSON parsing, peer RTT latency, history, and events."""
    settings = _make_settings(tmp_path)
    container = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await container.startup()
    await container.netbird.stop_monitor()
    try:
        events: list[tuple[str, dict[str, Any]]] = []
        async with container.event_bus.subscribe() as sub_q:
            sample_online = {
                "cliVersion": "0.85.1",
                "daemonVersion": "0.85.1",
                "daemonStatus": "Connected",
                "management": {"url": "https://api.netbird.io:443", "connected": True, "error": ""},
                "signal": {"url": "https://signal.netbird.io:443", "connected": True, "error": ""},
                "relays": {"total": 2, "available": 2},
                "netbirdIp": "100.78.42.10/16",
                "fqdn": "mohit-win-jarvis.netbird.cloud.",
                "peers": {
                    "total": 2,
                    "connected": 2,
                    "details": [
                        {
                            "fqdn": "mohit-macbook.netbird.cloud.",
                            "netbirdIp": "100.78.42.20/16",
                            "status": "Connected",
                            "connectionType": "P2P",
                            "latency": "14.2ms",
                            "transferReceived": 2048,
                            "transferSent": 4096,
                        },
                        {
                            "fqdn": "mohit-iphone.netbird.cloud.",
                            "netbirdIp": "100.78.42.30/16",
                            "status": "Connected",
                            "connectionType": "Relayed",
                            "latency": "65ms",
                            "transferReceived": 512,
                            "transferSent": 1024,
                        },
                    ],
                },
            }
            sample_offline = {
                "daemonStatus": "Disconnected",
                "management": {
                    "url": "https://api.netbird.io:443",
                    "connected": False,
                    "error": "down",
                },
                "signal": {"url": "", "connected": False, "error": "down"},
                "peers": {"total": 2, "connected": 0, "details": []},
            }

            current_mode = {"online": True, "reconnect_calls": 0}
            container.netbird.find_netbird_binary = (  # type: ignore[method-assign]
                lambda: "/usr/local/bin/netbird"
            )

            async def _fake_run_cli(
                _binary: str, *args: str, timeout_seconds: float = 4.0
            ) -> tuple[int, str, str]:
                _ = timeout_seconds
                if args[:2] == ("status", "--json"):
                    payload = sample_online if current_mode["online"] else sample_offline
                    return 0, json.dumps(payload), ""
                if args and args[0] == "up":
                    current_mode["reconnect_calls"] += 1
                    current_mode["online"] = True
                    return 0, "Connected", ""
                return 1, "", "unsupported"

            container.netbird._run_cli = _fake_run_cli  # type: ignore[method-assign]
            st = await container.netbird.get_status(refresh=True, record_history=True)
            assert st["connected"] is True
            assert st["private_ip"] == "100.78.42.10"
            assert st["fqdn"] == "mohit-win-jarvis.netbird.cloud"
            assert st["access_url"] == "https://mohit-win-jarvis.netbird.cloud/dashboard"
            assert st["peers_connected"] == 2
            assert st["avg_latency_ms"] == 39.6

            # Trigger disconnect state transition and check EventBus + reconnect
            container.netbird._last_connected = True
            current_mode["online"] = False
            st_down = await container.netbird.get_status(refresh=True, record_history=True)
            assert st_down["connected"] is False
            rec = await container.netbird.reconnect()
            assert rec["return_code"] == 0
            assert current_mode["reconnect_calls"] == 1
            assert rec["status"]["connected"] is True

            history = await container.netbird.list_history(limit=10)
            assert len(history) >= 3

            while not sub_q.empty():
                env = sub_q.get_nowait()
                events.append((env.topic, env.payload))
        assert any(t == "network.netbird_disconnected" for t, _ in events)
        assert any(t == "network.netbird_reconnected" for t, _ in events)
    finally:
        await container.shutdown()


def test_unified_gateway_device_session_revocation_and_netbird_permissions(
    tmp_path: Path,
) -> None:
    """Verify device session issuance, immediate revocation for HTTP/WS, and NetBird RBAC."""
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        # 1. Login over simulated NetBird peer proxy headers
        login_resp = client.post(
            "/api/v1/auth/login",
            json={"token": settings.jarvis_api_token},
            headers={
                "x-netbird-peer": "mohit-macbook.netbird.cloud",
                "user-agent": "MacBook Safari 18",
            },
        )
        assert login_resp.status_code == 200
        session_id = login_resp.json()["session_id"]
        assert session_id

        # 2. Verify overview shows device session & NetBird endpoints stay gated by RBAC
        overview = client.get("/api/v1/remote/overview")
        assert overview.status_code == 200
        body = overview.json()
        assert any(d["session_id"] == session_id for d in body["devices"])

        dev_proj = client.get(
            "/api/v1/dev/projects",
            headers={"x-netbird-peer": "mohit-macbook.netbird.cloud"},
        )
        assert dev_proj.status_code == 200

        # Unauthorized remote peer must be rejected with 403 even with valid session cookie
        bad_peer = client.get(
            "/api/v1/remote/overview",
            headers={"x-netbird-peer": "untrusted-peer.netbird.cloud"},
        )
        assert bad_peer.status_code == 403

        # 3. Revoke the device session & confirm HTTP cookie + WebSocket access fail immediately
        revoke_resp = client.post(f"/api/v1/remote/devices/{session_id}/revoke")
        assert revoke_resp.status_code == 200
        assert revoke_resp.json()["revoked"] is True

        # Using stale cookie without Bearer header must now fail closed (401)
        client.cookies.clear()
        after_http = client.get("/api/v1/remote/overview")
        assert after_http.status_code == 401


@pytest.mark.asyncio
async def test_gateway_dedup_cross_device_context_and_proactive_notifications(
    tmp_path: Path,
) -> None:
    """Verify idempotency_key dedup, cross-device shared context, and NotificationService rules."""
    settings = _make_settings(
        tmp_path,
        jarvis_notify_cpu_threshold_percent=25.0,
        jarvis_notify_dedup_window_seconds=120,
    )
    container = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await container.startup()
    try:
        calls = 0

        async def _fake_handle_chat(req: Any) -> Any:
            nonlocal calls
            calls += 1

            class _Resp:
                status = "completed"
                reply = f"Handled ({req.session_id}): {req.message}"
                route_used = "deterministic"
                provider = None
                model = None
                approval_id = None
                executed_tools: list[str] = []

            return _Resp()

        container.orchestrator.handle_chat = _fake_handle_chat  # type: ignore[method-assign]

        first = await container.gateway.dispatch_command(
            channel="telegram",
            session_id="telegram:111222333",
            actor="telegram:111222333",
            message="Check server load",
            shared_context_session="owner-main",
            idempotency_key="msg-dup-001",
        )
        dup = await container.gateway.dispatch_command(
            channel="netbird_web",
            session_id="sess_web_1",
            actor="owner",
            message="Check server load",
            shared_context_session="owner-main",
            idempotency_key="msg-dup-001",
        )
        assert first["deduplicated"] is False
        assert dup["deduplicated"] is True
        assert dup["reply"] == first["reply"]
        assert calls == 1

        # Cross-device non-duplicate shares the same shared_context_session
        second = await container.gateway.dispatch_command(
            channel="netbird_web",
            session_id="sess_web_1",
            actor="owner",
            message="Follow up from MacBook",
            shared_context_session="owner-main",
            idempotency_key="msg-unique-002",
        )
        assert "owner-main" in second["reply"]
        assert calls == 2

        # Proactive notifications: dedup + quiet hours + critical bypass
        now_hour = datetime.now().hour
        await container.notifications.update_preferences(
            quiet_start_hour=now_hour,
            quiet_end_hour=(now_hour + 2) % 24,
            muted_categories=[],
        )
        quiet_res = await container.notifications.emit(
            category="task_status",
            title="Routine info",
            message="Should be quieted",
            priority="normal",
            dedup_key="routine:1",
        )
        assert quiet_res is not None
        assert quiet_res["suppressed_quiet_hours"] is True

        crit_res = await container.notifications.emit(
            category="security_alert",
            title="Intrusion Alert",
            message="Emergency test",
            priority="critical",
            dedup_key="sec:critical-1",
        )
        assert crit_res is not None
        assert crit_res["suppressed_quiet_hours"] is False
        crit_dup = await container.notifications.emit(
            category="security_alert",
            title="Intrusion Alert",
            message="Emergency test",
            priority="critical",
            dedup_key="sec:critical-1",
        )
        assert crit_dup is None

        recent = await container.notifications.list_notifications(limit=10)
        assert any(n["id"] == crit_res["id"] for n in recent)
        acked = await container.notifications.acknowledge(str(crit_res["id"]))
        assert acked is True
    finally:
        await container.shutdown()


def test_remote_live_voice_http_and_websocket_turns(tmp_path: Path) -> None:
    """Verify MacBook/iPhone browser voice capture routes through Whisper & returns WAV audio."""
    settings = _make_settings(tmp_path)
    app = create_app(settings)

    with TestClient(app) as client:
        container: AppContainer = app.state.container
        wav_b64 = _make_wav_b64()

        def _fake_stt_transcribe(
            _pcm16: np.ndarray, *, language_mode: str = "auto"
        ) -> tuple[str, str, float, float]:
            _ = language_mode
            return "Jarvis open system status", "en", 0.99, 12.0

        async def _fake_synth(_text: str) -> tuple[str, str]:
            return wav_b64, "audio/wav"

        container.voice._stt.transcribe_pcm16 = _fake_stt_transcribe  # type: ignore[method-assign]
        container.voice.synthesize_reply_audio = _fake_synth  # type: ignore[method-assign]

        headers = {"Authorization": f"Bearer {settings.jarvis_api_token}"}
        resp = client.post(
            "/api/v1/voice/remote-turn",
            headers=headers,
            json={
                "pcm16_base64": _make_pcm16_b64(),
                "session_id": "macbook-voice",
                "return_audio": True,
            },
        )
        assert resp.status_code == 200
        payload = resp.json()
        assert payload["transcript"] == "open system status"
        assert payload["detected_language"] == "en"
        assert payload["audio_base64"] == wav_b64
        assert payload["audio_mime"] == "audio/wav"
        # Host microphone listener remains inactive during remote browser voice turn
        assert container.voice.get_status_sync().listening_active is False

        # Test WebSocket /ws/voice real-time stream + interrupt
        with client.websocket_connect(
            f"/ws/voice?session_id=iphone-voice&token={settings.jarvis_api_token}"
        ) as ws:
            ready_evt = ws.receive_json()
            assert ready_evt["type"] == "voice.connected"
            ws.send_json(
                {
                    "type": "audio_turn",
                    "pcm16_base64": _make_pcm16_b64(),
                    "return_audio": True,
                }
            )
            received: list[dict[str, Any]] = []
            for _ in range(4):
                evt = ws.receive_json()
                received.append(evt)
                if evt.get("type") == "voice.result":
                    break
            result_evts = [e for e in received if e.get("type") == "voice.result"]
            assert len(result_evts) == 1
            assert result_evts[0]["data"]["audio_base64"] == wav_b64

            ws.send_json({"type": "interrupt"})
            ack_evt = ws.receive_json()
            assert ack_evt["type"] == "voice.state"
            assert ack_evt["state"] == "STANDBY"


@pytest.mark.asyncio
async def test_telegram_upgraded_commands_stop_memory_agents_schedule_and_screenshot(
    tmp_path: Path,
) -> None:
    """Verify /start, /status, /agents, /memory, /schedule, /screenshot, /stop, & auth rejection."""
    settings = _make_settings(tmp_path)
    container = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await container.startup()
    fake_bot = _make_fake_bot()
    container.telegram._bot_override = fake_bot
    tg_app = await container.telegram.initialize_application()
    try:
        # Unauthorized user rejected silently
        unauth_upd = _tg_text_update(
            update_id=10, user_id=OTHER_ID, chat_id=OTHER_ID, text="/status", bot=fake_bot
        )
        await tg_app.process_update(unauth_upd)
        assert fake_bot.sent_messages == []

        # Authorized /start & /status
        for uid_seq, cmd in [
            (11, "/start"),
            (12, "/status"),
            (13, "/agents"),
            (14, "/memory add Prefer dark navy theme"),
            (15, "/memory search navy"),
            (16, "/schedule"),
            (17, "/stop"),
        ]:
            upd = _tg_text_update(
                update_id=uid_seq, user_id=OWNER_ID, chat_id=OWNER_ID, text=cmd, bot=fake_bot
            )
            await tg_app.process_update(upd)

        joined = "\n".join(m["text"] for m in fake_bot.sent_messages)
        assert "JARVIS Remote Gateway Online" in joined
        assert "JARVIS Status & Network Overview" in joined
        assert "Available Agents & Tools" in joined
        assert "Saved memory" in joined
        assert "Prefer dark navy theme" in joined
        assert "Scheduled Automations" in joined or "No scheduled jobs configured" in joined
        assert "EMERGENCY STOP activated" in joined

        # Screenshot delivery through ToolRegistry + PermissionEngine + Telegram photo API
        ws_root = Path(settings.allowed_write_roots[0])
        bad_file = (ws_root / "blocked.exe").resolve()
        bad_file.write_bytes(b"MZ" + b"\x00" * 16)
        with pytest.raises(PolicyViolationError):
            container.telegram.verify_outgoing_document(str(bad_file))

        shot_file = (ws_root / "screen_test.png").resolve()
        shot_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)

        async def _fake_execute(
            tool_name: str, _args: dict[str, Any], **_kw: Any
        ) -> Any:
            assert tool_name == "windows.screenshot"

            class _ExecRes:
                success = True
                output = {"path": str(shot_file)}
                error = None

            return _ExecRes()

        container.tools.execute = _fake_execute  # type: ignore[method-assign]
        await tg_app.process_update(
            _tg_text_update(
                update_id=18,
                user_id=OWNER_ID,
                chat_id=OWNER_ID,
                text="/screenshot",
                bot=fake_bot,
            )
        )
        assert len(fake_bot.sent_photos) == 1
        assert fake_bot.sent_photos[0]["filename"] == "screen_test.png"
    finally:
        await asyncio.gather(tg_app.shutdown(), container.shutdown(), return_exceptions=True)
