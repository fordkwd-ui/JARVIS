"""Comprehensive tests for Telegram Bot API, reliability, approvals, cancellation, and Tailscale."""

from __future__ import annotations

import asyncio
import io
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from telegram.error import NetworkError, RetryAfter

from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.app.main import create_app
from backend.core.permissions import ApprovalStatus, PolicyViolationError, RiskLevel
from backend.core.planner import PlannedStepInput, TaskStatus
from backend.core.tools import EmptyInput, ToolContext, ToolDefinition
from backend.integrations.tailscale import TailscaleRemoteManager
from backend.integrations.telegram import TelegramRemoteAdapter, decode_audio_bytes_to_pcm16
from backend.security.credentials import InMemoryCredentialStore

OWNER_ID = 111222333
OTHER_ID = 999888777


def _make_wav_bytes(duration_sec: float = 0.2, rate: int = 16000) -> bytes:
    samples = (np.sin(np.linspace(0, 20 * np.pi, int(rate * duration_sec))) * 3000).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def _make_fake_bot() -> MagicMock:
    from telegram import Bot

    bot = MagicMock(spec=Bot)
    bot.id = 777000
    bot.username = "jarvis_test_bot"
    bot.first_name = "JARVIS"
    bot.defaults = None
    bot.local_mode = False
    bot.sent_messages: list[dict[str, Any]] = []
    bot.sent_documents: list[dict[str, Any]] = []
    bot.answered_callbacks: list[dict[str, Any]] = []
    bot.edited_markups: list[dict[str, Any]] = []
    bot.files: dict[str, bytes] = {}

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
        msg.message_id = rec["message_id"]
        msg.to_dict.return_value = rec
        return msg

    async def _answer_callback(callback_query_id: str, text: str | None = None, **kw: Any) -> bool:
        bot.answered_callbacks.append({"id": callback_query_id, "text": text, **kw})
        return True

    async def _edit_reply_markup(
        chat_id: int | None = None,
        message_id: int | None = None,
        reply_markup: Any = None,
        **kw: Any,
    ) -> bool:
        bot.edited_markups.append(
            {"chat_id": chat_id, "message_id": message_id, "reply_markup": reply_markup, **kw}
        )
        return True

    async def _get_file(file_id: str) -> MagicMock:
        payload = bot.files[file_id]
        tg_file = MagicMock()
        tg_file.download_as_bytearray = AsyncMock(return_value=bytearray(payload))
        return tg_file

    bot.send_message = AsyncMock(side_effect=_send_message)
    bot.send_document = AsyncMock(side_effect=_send_document)
    bot.answer_callback_query = AsyncMock(side_effect=_answer_callback)
    bot.edit_message_reply_markup = AsyncMock(side_effect=_edit_reply_markup)
    bot.get_file = AsyncMock(side_effect=_get_file)
    bot.initialize = AsyncMock(return_value=None)
    bot.shutdown = AsyncMock(return_value=None)
    return bot


def _make_update_dict(
    update_id: int,
    *,
    user_id: int = OWNER_ID,
    chat_id: int | None = None,
    chat_type: str = "private",
    text: str | None = None,
    is_bot: bool = False,
    voice: dict[str, Any] | None = None,
    document: dict[str, Any] | None = None,
    caption: str | None = None,
    callback_data: str | None = None,
) -> dict[str, Any]:
    resolved_chat = (
        chat_id if chat_id is not None else (user_id if chat_type == "private" else -100555)
    )
    user_obj = {"id": user_id, "is_bot": is_bot, "first_name": "Tester"}
    chat_obj = {"id": resolved_chat, "type": chat_type}

    if callback_data is not None:
        return {
            "update_id": update_id,
            "callback_query": {
                "id": f"cbq_{update_id}",
                "from": user_obj,
                "chat_instance": "inst_1",
                "data": callback_data,
                "message": {
                    "message_id": 500,
                    "date": 1700000000,
                    "chat": chat_obj,
                    "text": "Approval prompt",
                },
            },
        }

    msg: dict[str, Any] = {
        "message_id": update_id + 10,
        "date": 1700000000,
        "chat": chat_obj,
        "from": user_obj,
    }
    if text is not None:
        msg["text"] = text
        if text.startswith("/"):
            cmd_len = len(text.split(" ", 1)[0])
            msg["entities"] = [{"offset": 0, "length": cmd_len, "type": "bot_command"}]
    if voice is not None:
        msg["voice"] = voice
    if document is not None:
        msg["document"] = document
    if caption is not None:
        msg["caption"] = caption
    return {"update_id": update_id, "message": msg}


def _make_remote_settings(
    tmp_path: Path,
    *,
    allowed_ids: str = str(OWNER_ID),
    api_token: str = "super-secure-jarvis-token",
    tailscale_enabled: bool = False,
    voice_enabled: bool = True,
) -> Settings:
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "remote_test.db",
        jarvis_workspace_root=ws,
        jarvis_allowed_read_roots=str(ws),
        jarvis_allowed_write_roots=str(ws),
        jarvis_api_token=api_token,
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=voice_enabled,
        jarvis_voice_auto_listen=False,
        hermes_integration_mode="disabled",
        telegram_enabled=True,
        telegram_bot_token="123456:TEST_BOT_TOKEN",
        telegram_allowed_user_ids=allowed_ids,
        telegram_outbound_min_interval_seconds=0.0,
        telegram_uploads_dir=tmp_path / "data" / "telegram_uploads",
        tailscale_enabled=tailscale_enabled,
    )


async def _build_adapter_container(tmp_path: Path, **kwargs: Any) -> tuple[AppContainer, MagicMock]:
    settings = _make_remote_settings(tmp_path, **kwargs)
    container = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    fake_bot = _make_fake_bot()
    # Replace telegram adapter with same dependencies + fake bot (without live network polling)
    container.telegram = TelegramRemoteAdapter(
        container.settings,
        container.event_bus,
        container.audit,
        db=container.db,
        permissions=container.permissions,
        planner=container.planner,
        harness=container.harness,
        voice=container.voice,
        ai_manager=container.ai_manager,
        scheduler=container.scheduler,
        secrets=container.secrets,
        tailscale=container.tailscale,
        bot_override=fake_bot,
    )

    async def _echo_or_orch(session_id: str, text: str) -> str:
        return f"JARVIS_REPLY({session_id}): {text}"

    container.telegram.set_message_handler(_echo_or_orch)
    await container.db.initialize()
    await container.telegram.initialize_application()
    return container, fake_bot


# ----------------------------------------------------------------------
# 1. Unauthorized Access & Group Rejection
# ----------------------------------------------------------------------


async def test_telegram_rejects_unauthorized_users_bots_and_groups(tmp_path: Path) -> None:
    container, fake_bot = await _build_adapter_container(tmp_path)
    try:
        # 1. Unauthorized numeric user in private chat
        await container.telegram.process_update_dict(
            _make_update_dict(1001, user_id=OTHER_ID, text="/health")
        )
        # 2. Group command even from allowlisted owner ID
        await container.telegram.process_update_dict(
            _make_update_dict(
                1002, user_id=OWNER_ID, chat_id=-100999888, chat_type="group", text="/status"
            )
        )
        # 3. Supergroup text even from allowlisted owner ID
        await container.telegram.process_update_dict(
            _make_update_dict(
                1003, user_id=OWNER_ID, chat_id=-100777666, chat_type="supergroup", text="hello"
            )
        )
        # 4. Bot sender spoofing owner ID
        await container.telegram.process_update_dict(
            _make_update_dict(1004, user_id=OWNER_ID, is_bot=True, text="/health")
        )

        assert fake_bot.sent_messages == []
        status = container.telegram.get_status()
        assert status["unauthorized_attempts_rejected"] == 4
        assert status["group_commands_rejected"] == 2

        audits = await container.audit.query(subsystem="telegram", limit=20)
        event_types = {a.event_type for a in audits}
        assert "remote.unauthorized_attempt" in event_types
        assert "remote.group_command_rejected" in event_types
    finally:
        await container.telegram.stop()
        await container.db.close()


async def test_telegram_empty_allowlist_fails_closed(tmp_path: Path) -> None:
    container, fake_bot = await _build_adapter_container(tmp_path, allowed_ids="")
    try:
        assert container.telegram.is_configured is False
        await container.telegram.process_update_dict(
            _make_update_dict(2001, user_id=OWNER_ID, text="/health")
        )
        assert fake_bot.sent_messages == []
        assert container.telegram.get_status()["unauthorized_attempts_rejected"] == 1
    finally:
        await container.telegram.stop()
        await container.db.close()


# ----------------------------------------------------------------------
# 2. Remote Commands, Health Reports, Voice Transcription & Documents
# ----------------------------------------------------------------------


async def test_telegram_remote_commands_health_and_voice_transcription(tmp_path: Path) -> None:
    container, fake_bot = await _build_adapter_container(tmp_path)
    try:
        # /help
        await container.telegram.process_update_dict(
            _make_update_dict(3001, user_id=OWNER_ID, text="/help")
        )
        assert "JARVIS Remote Control" in fake_bot.sent_messages[-1]["text"]

        # /health
        await container.telegram.process_update_dict(
            _make_update_dict(3002, user_id=OWNER_ID, text="/health")
        )
        health_txt = fake_bot.sent_messages[-1]["text"]
        assert "JARVIS System Health Report" in health_txt
        assert "CPU:" in health_txt
        assert "Tailscale:" in health_txt

        # Text command
        await container.telegram.process_update_dict(
            _make_update_dict(3003, user_id=OWNER_ID, text="Summarize today's plan")
        )
        assert (
            fake_bot.sent_messages[-1]["text"]
            == f"JARVIS_REPLY(telegram:{OWNER_ID}): Summarize today's plan"
        )

        # Voice message routed through existing VoiceEngine STT
        wav_bytes = _make_wav_bytes()
        fake_bot.files["voice_file_1"] = wav_bytes
        decoded = decode_audio_bytes_to_pcm16(wav_bytes, ext=".wav")
        assert decoded.dtype == np.int16 and decoded.size > 0

        container.voice._stt.transcribe_pcm16 = lambda pcm, language_mode="auto": (  # type: ignore[method-assign]
            "Hey Jarvis, check my tasks",
            "en",
            0.97,
            15.2,
        )
        await container.telegram.process_update_dict(
            _make_update_dict(
                3004,
                user_id=OWNER_ID,
                voice={
                    "file_id": "voice_file_1",
                    "file_unique_id": "uv1",
                    "duration": 1,
                    "mime_type": "audio/wav",
                    "file_size": len(wav_bytes),
                },
            )
        )
        voice_reply = fake_bot.sent_messages[-1]["text"]
        assert "Transcript (en): check my tasks" in voice_reply
        assert f"JARVIS_REPLY(telegram:{OWNER_ID}): check my tasks" in voice_reply
    finally:
        await container.telegram.stop()
        await container.db.close()


async def test_telegram_file_size_and_type_verification(tmp_path: Path) -> None:
    container, fake_bot = await _build_adapter_container(tmp_path)
    try:
        ws = container.settings.jarvis_workspace_root
        valid_report = ws / "report.txt"
        valid_report.write_text("Quarterly summary ok.", encoding="utf-8")

        # Outgoing valid document succeeds
        await container.telegram.process_update_dict(
            _make_update_dict(4001, user_id=OWNER_ID, text="/sendfile report.txt")
        )
        assert len(fake_bot.sent_documents) == 1
        assert fake_bot.sent_documents[0]["filename"] == "report.txt"

        # Outgoing protected .env or disallowed .exe is blocked
        secret_env = ws / ".env"
        secret_env.write_text("SECRET=1234", encoding="utf-8")
        await container.telegram.process_update_dict(
            _make_update_dict(4002, user_id=OWNER_ID, text="/sendfile .env")
        )
        assert "blocked/failed" in fake_bot.sent_messages[-1]["text"].lower()
        assert len(fake_bot.sent_documents) == 1

        # Incoming document: disallowed extension rejected
        fake_bot.files["bad_exe"] = b"MZ\x90\x00"
        await container.telegram.process_update_dict(
            _make_update_dict(
                4003,
                user_id=OWNER_ID,
                document={
                    "file_id": "bad_exe",
                    "file_unique_id": "ue1",
                    "file_name": "payload.exe",
                    "mime_type": "application/x-msdownload",
                    "file_size": 4,
                },
            )
        )
        assert "rejected" in fake_bot.sent_messages[-1]["text"].lower()

        # Incoming document: magic byte mismatch (.pdf containing plain text) rejected
        fake_bot.files["fake_pdf"] = b"not a real pdf"
        await container.telegram.process_update_dict(
            _make_update_dict(
                4004,
                user_id=OWNER_ID,
                document={
                    "file_id": "fake_pdf",
                    "file_unique_id": "uf1",
                    "file_name": "spoof.pdf",
                    "mime_type": "application/pdf",
                    "file_size": 14,
                },
            )
        )
        assert "do not match" in fake_bot.sent_messages[-1]["text"].lower()

        # Incoming document: oversized file rejected BEFORE downloading
        fake_bot.get_file.reset_mock()
        await container.telegram.process_update_dict(
            _make_update_dict(
                4005,
                user_id=OWNER_ID,
                document={
                    "file_id": "huge_doc",
                    "file_unique_id": "uh1",
                    "file_name": "big.pdf",
                    "mime_type": "application/pdf",
                    "file_size": 99 * 1024 * 1024,
                },
            )
        )
        assert "exceeds" in fake_bot.sent_messages[-1]["text"].lower()
        fake_bot.get_file.assert_not_awaited()

        # Incoming valid JSON document accepted and verified
        valid_json = b'{"status": "ok"}'
        fake_bot.files["good_json"] = valid_json
        await container.telegram.process_update_dict(
            _make_update_dict(
                4006,
                user_id=OWNER_ID,
                document={
                    "file_id": "good_json",
                    "file_unique_id": "ug1",
                    "file_name": "notes.json",
                    "mime_type": "application/json",
                    "file_size": len(valid_json),
                },
            )
        )
        assert "verified and saved document" in fake_bot.sent_messages[-1]["text"].lower()
    finally:
        await container.telegram.stop()
        await container.db.close()


# ----------------------------------------------------------------------
# 3. Approval Binding, Expiry, Replay Prevention & Task Resumption
# ----------------------------------------------------------------------


async def test_approval_binding_expiry_and_replay_prevention(tmp_path: Path) -> None:
    container, fake_bot = await _build_adapter_container(tmp_path)
    try:
        executed_count = 0

        async def _sens_handler(_args: EmptyInput, _ctx: ToolContext) -> dict[str, Any]:
            nonlocal executed_count
            executed_count += 1
            return {"ran": executed_count}

        container.tools.register(
            ToolDefinition(
                name="test.remote_sens",
                description="Remote sensitive test tool",
                category="test",
                risk_level=RiskLevel.HIGH,
                requires_approval=True,
                input_model=EmptyInput,
                handler=_sens_handler,
            )
        )

        task = await container.planner.create_task(
            "Execute sensitive remote action",
            session_id=f"telegram:{OWNER_ID}",
            actor=f"telegram:{OWNER_ID}",
            steps=[
                PlannedStepInput(title="Sensitive step", tool_name="test.remote_sens", tool_args={})
            ],
        )
        paused = await container.planner.execute_task(task.id, actor=f"telegram:{OWNER_ID}")
        assert paused.status == TaskStatus.AWAITING_APPROVAL
        apr_id = paused.steps[0].approval_id
        assert apr_id is not None

        record = await container.permissions.get_approval(apr_id)
        assert record is not None
        assert record.task_id == task.id
        assert record.owner_id == f"telegram:{OWNER_ID}"
        assert len(record.action_hash) == 64
        assert record.nonce

        # Binding checks: wrong task_id, wrong owner_id, wrong tool must fail closed
        with pytest.raises(PolicyViolationError):
            await container.permissions.decide(
                apr_id,
                approve=True,
                decision_by=f"telegram:{OTHER_ID}",
                expected_owner_id=f"telegram:{OTHER_ID}",
            )
        with pytest.raises(PolicyViolationError):
            await container.permissions.decide(
                apr_id,
                approve=True,
                decision_by=f"telegram:{OWNER_ID}",
                expected_task_id="tsk_wrong_task",
            )
        with pytest.raises(PolicyViolationError):
            await container.permissions.decide(
                apr_id,
                approve=True,
                decision_by=f"telegram:{OWNER_ID}",
                expected_nonce="badnonce",
            )

        # Forged callback nonce over Telegram is rejected
        await container.telegram.process_update_dict(
            _make_update_dict(
                5001,
                user_id=OWNER_ID,
                callback_data=f"apr:1:{apr_id}:forgednonce",
            )
        )
        assert "rejected" in fake_bot.sent_messages[-1]["text"].lower()
        still_pending = await container.permissions.get_approval(apr_id)
        assert still_pending is not None and still_pending.status == ApprovalStatus.PENDING

        # Valid owner clicks inline Approve callback -> approves & resumes task!
        await container.telegram.process_update_dict(
            _make_update_dict(
                5002,
                user_id=OWNER_ID,
                callback_data=f"apr:1:{apr_id}:{record.nonce}",
            )
        )
        assert "resuming task" in fake_bot.sent_messages[-1]["text"].lower()
        # Allow background resumed task to finish
        for _ in range(30):
            refreshed = await container.planner.get_task(task.id)
            if refreshed and refreshed.status == TaskStatus.COMPLETED:
                break
            await asyncio.sleep(0.05)
        refreshed = await container.planner.get_task(task.id)
        assert refreshed is not None and refreshed.status == TaskStatus.COMPLETED
        assert executed_count == 1

        # Replay attempt via /approve or second callback must be blocked!
        await container.telegram.process_update_dict(
            _make_update_dict(5003, user_id=OWNER_ID, text=f"/approve {apr_id}")
        )
        assert "replay blocked" in fake_bot.sent_messages[-1]["text"].lower()

        # Replaying the consumed approval_id directly against ToolRegistry must also fail!
        with pytest.raises(PolicyViolationError, match="consumed|replay"):
            await container.tools.execute(
                "test.remote_sens",
                {},
                context=ToolContext(
                    actor=f"telegram:{OWNER_ID}",
                    task_id=task.id,
                    owner_id=f"telegram:{OWNER_ID}",
                    approval_id=apr_id,
                ),
            )
        assert executed_count == 1

        # Expiry enforcement test
        expired_apr = await container.permissions.request_approval(
            action="Expired test action",
            tool_name="test.remote_sens",
            risk_level=RiskLevel.HIGH,
            arguments={},
            reason="Test expiry",
            requested_by=f"telegram:{OWNER_ID}",
            task_id=task.id,
        )
        past_iso = (datetime.now(UTC) - timedelta(seconds=10)).isoformat()
        await container.db.execute(
            "UPDATE approvals SET expires_at = ? WHERE id = ?", (past_iso, expired_apr.id)
        )
        await container.telegram.process_update_dict(
            _make_update_dict(5004, user_id=OWNER_ID, text=f"/approve {expired_apr.id}")
        )
        assert "expired" in fake_bot.sent_messages[-1]["text"].lower()
    finally:
        await container.telegram.stop()
        await container.db.close()


# ----------------------------------------------------------------------
# 4. Task Progress, Completion Notifications & Cancellation
# ----------------------------------------------------------------------


async def test_telegram_task_cancellation_progress_and_completion(tmp_path: Path) -> None:
    container, fake_bot = await _build_adapter_container(tmp_path)
    try:
        # Start background event subscriber + queue worker (without live Telegram polling)
        container.telegram._stop_event.clear()
        container.telegram._known_owner_chats.add(OWNER_ID)
        events_task = asyncio.create_task(container.telegram._event_subscriber_loop())
        queue_task = asyncio.create_task(container.telegram._notification_worker_loop())

        # Create a 2-step task that completes deterministically
        task_done = await container.planner.create_task(
            "Check current time",
            session_id=f"telegram:{OWNER_ID}",
            actor=f"telegram:{OWNER_ID}",
            steps=[PlannedStepInput(title="Get UTC time", tool_name="time.now", tool_args={})],
        )
        await container.planner.execute_task(task_done.id, actor=f"telegram:{OWNER_ID}")
        await asyncio.sleep(0.25)
        await container.telegram.flush_notification_queue_once()

        texts = [m["text"] for m in fake_bot.sent_messages]
        assert any(f"Task Completed ({task_done.id})" in t for t in texts)

        # Now test /cancel <task_id> on a queued/paused task
        task_cancel = await container.planner.create_task(
            "Cancellable remote task",
            session_id=f"telegram:{OWNER_ID}",
            actor=f"telegram:{OWNER_ID}",
            steps=[PlannedStepInput(title="Step 1", tool_name="time.now", tool_args={})],
        )
        await container.telegram.process_update_dict(
            _make_update_dict(6001, user_id=OWNER_ID, text=f"/cancel {task_cancel.id}")
        )
        cancelled = await container.planner.get_task(task_cancel.id)
        assert cancelled is not None and cancelled.status == TaskStatus.CANCELLED
        assert any("Cancellation requested" in m["text"] for m in fake_bot.sent_messages)

        events_task.cancel()
        queue_task.cancel()
        await asyncio.gather(events_task, queue_task, return_exceptions=True)
    finally:
        await container.telegram.stop()
        await container.db.close()


# ----------------------------------------------------------------------
# 5. Deduplication, Rate Limiting, Notification Queue & Reconnection
# ----------------------------------------------------------------------


async def test_telegram_dedup_rate_limit_and_notification_queue_retry(tmp_path: Path) -> None:
    container, fake_bot = await _build_adapter_container(tmp_path)
    try:
        # Duplicate update_id skipped cleanly
        upd = _make_update_dict(7001, user_id=OWNER_ID, text="ping once")
        await container.telegram.process_update_dict(upd)
        await container.telegram.process_update_dict(upd)
        assert len(fake_bot.sent_messages) == 1
        assert container.telegram.get_status()["duplicate_updates_skipped"] == 1

        # Transient RetryAfter / NetworkError queues notification & retries on recovery
        fail_modes: list[Exception | None] = [RetryAfter(0), NetworkError("tmp down"), None]
        orig_send = fake_bot.send_message.side_effect

        async def _flaky_send(chat_id: int, text: str, reply_markup: Any = None, **kw: Any) -> Any:
            err = fail_modes.pop(0) if fail_modes else None
            if err is not None:
                raise err
            return await orig_send(chat_id=chat_id, text=text, reply_markup=reply_markup, **kw)

        fake_bot.send_message.side_effect = _flaky_send

        res1 = await container.telegram.send_message(OWNER_ID, "Queued reliable notice")
        assert res1.get("queued") is True

        # Make next_attempt_at immediate to simulate retry window elapsing
        await container.db.execute(
            "UPDATE telegram_notification_queue SET next_attempt_at = ?",
            ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),),
        )
        await container.telegram.flush_notification_queue_once()  # hits NetworkError -> retry
        await container.db.execute(
            "UPDATE telegram_notification_queue SET next_attempt_at = ?",
            ((datetime.now(UTC) - timedelta(seconds=1)).isoformat(),),
        )
        await container.telegram.flush_notification_queue_once()  # succeeds!

        assert any("Queued reliable notice" in m["text"] for m in fake_bot.sent_messages)
        assert container.telegram.get_status()["retried_notifications"] >= 1

        # Rate limiting test: enforce max requests
        container.telegram._settings = container.settings.model_copy(
            update={"telegram_rate_limit_max_requests": 2}
        )
        container.telegram._rate_windows.clear()
        fake_bot.send_message.side_effect = orig_send
        for idx in range(3):
            await container.telegram.process_update_dict(
                _make_update_dict(7100 + idx, user_id=OWNER_ID, text=f"cmd {idx}")
            )
        assert container.telegram.get_status()["rate_limited_requests"] == 1
        assert "Rate limit exceeded" in fake_bot.sent_messages[-1]["text"]

        # Reconnection supervisor test: recovers from NetworkError and increments reconnect_count
        call_count = 0

        async def _flaky_init() -> Any:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise NetworkError("Simulated outage")
            container.telegram._stop_event.set()
            return container.telegram._application

        container.telegram._settings = container.settings.model_copy(
            update={"telegram_reconnect_base_seconds": 0.2, "telegram_reconnect_max_seconds": 0.5}
        )
        container.telegram._stop_event.clear()
        orig_init = container.telegram.initialize_application
        container.telegram.initialize_application = _flaky_init  # type: ignore[method-assign]
        try:
            await container.telegram._supervisor_loop()
        finally:
            container.telegram.initialize_application = orig_init  # type: ignore[method-assign]
        assert container.telegram.get_status()["reconnect_count"] >= 1
    finally:
        await container.telegram.stop()
        await container.db.close()


# ----------------------------------------------------------------------
# 6. Tailscale Security, Funnel Prohibition & App Auth Guard
# ----------------------------------------------------------------------


def test_tailscale_policy_rejects_funnel_and_non_localhost_binding() -> None:
    with pytest.raises(ValidationError, match="Funnel is prohibited"):
        Settings(_env_file=None, tailscale_allow_funnel=True)  # type: ignore[call-arg]

    with pytest.raises(ValidationError, match="localhost"):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            tailscale_enabled=True,
            jarvis_host="0.0.0.0",
        )


async def test_tailscale_manager_detects_funnel_and_validates_private_serve(tmp_path: Path) -> None:
    settings = _make_remote_settings(tmp_path, tailscale_enabled=True)
    mgr = TailscaleRemoteManager(settings)
    mgr.find_tailscale_binary = lambda: "/usr/bin/tailscale"  # type: ignore[method-assign]

    # Case A: Clean private Tailscale Serve (no Funnel)
    async def _clean_cli(_bin: str, *args: str) -> dict[str, Any] | None:
        if args[0] == "status":
            return {
                "BackendState": "Running",
                "Self": {
                    "DNSName": "jarvis-win.tail1234.ts.net.",
                    "TailscaleIPs": ["100.64.0.10"],
                },
            }
        if args[0] == "serve":
            return {
                "TCP": {"443": {"HTTPS": True}},
                "Web": {
                    "jarvis-win.tail1234.ts.net:443": {
                        "Handlers": {"/": {"Proxy": "http://127.0.0.1:8000"}}
                    }
                },
                "AllowFunnel": {"jarvis-win.tail1234.ts.net:443": False},
            }
        return None

    mgr._run_cli_json = _clean_cli  # type: ignore[method-assign]
    clean_status = await mgr.get_status()
    assert clean_status["funnel_detected"] is False
    assert clean_status["serve_configured"] is True
    assert clean_status["localhost_bound"] is True
    assert clean_status["security_compliant"] is True
    assert clean_status["dashboard_url"] == "https://jarvis-win.tail1234.ts.net/dashboard"

    # Case B: Funnel enabled -> security_compliant MUST be False!
    async def _funnel_cli(_bin: str, *args: str) -> dict[str, Any] | None:
        if args[0] == "serve":
            return {"AllowFunnel": {"jarvis-win.tail1234.ts.net:443": True}}
        return await _clean_cli(_bin, *args)

    mgr._run_cli_json = _funnel_cli  # type: ignore[method-assign]
    bad_status = await mgr.get_status()
    assert bad_status["funnel_detected"] is True
    assert bad_status["security_compliant"] is False


def test_tailscale_requires_app_auth_and_blocks_computer_control_remotely(tmp_path: Path) -> None:
    # 1. Fail-closed when tailscale_enabled=True and jarvis_api_token is empty
    no_tok_settings = _make_remote_settings(tmp_path, api_token="", tailscale_enabled=True)
    app_no_tok = create_app(no_tok_settings)
    with TestClient(app_no_tok) as client:
        assert client.get("/api/v1/tasks").status_code == 401
        assert client.get("/health/detailed").status_code == 401

    # 2. With token configured, Tailscale headers alone NEVER bypass auth;
    #    computer-control endpoints are blocked over proxy; dashboard cookie auth works!
    settings = _make_remote_settings(
        tmp_path, api_token="tailscale-app-secret", tailscale_enabled=True
    )
    settings = settings.model_copy(
        update={
            "jarvis_db_path": tmp_path / "data" / "ts_auth.db",
            "tailscale_allowed_users": "owner@github",
            "jarvis_auth_max_failed_attempts": 2,
        }
    )
    app = create_app(settings)
    with TestClient(app) as client:
        ts_headers = {
            "Tailscale-User-Login": "owner@github",
            "X-Forwarded-For": "100.64.0.25",
            "Host": "jarvis-win.tail1234.ts.net",
        }
        # Dashboard shell loads, but API/WS require app auth even with Tailscale-User-Login
        assert client.get("/dashboard").status_code == 200
        assert client.get("/api/v1/tasks", headers=ts_headers).status_code == 401
        assert client.get("/health/detailed", headers=ts_headers).status_code == 401

        # Computer-control endpoints are blocked with 403 when accessed via remote proxy
        auth_headers = {**ts_headers, "Authorization": "Bearer tailscale-app-secret"}
        assert client.get("/api/v1/windows/status", headers=auth_headers).status_code == 403
        assert client.get("/api/v1/browser/status", headers=auth_headers).status_code == 403
        assert (
            client.post(
                "/api/v1/tools/windows.launch_app/execute",
                headers=auth_headers,
                json={"arguments": {"executable": "notepad.exe"}},
            ).status_code
            == 403
        )
        # Safe read-only tool & dashboard remote status succeed with valid app auth
        assert client.get("/api/v1/remote/status", headers=auth_headers).status_code == 200
        assert (
            client.post(
                "/api/v1/tools/time.now/execute",
                headers=auth_headers,
                json={"arguments": {}},
            ).status_code
            == 200
        )

        # Funnel header is always rejected with 403
        assert (
            client.get(
                "/api/v1/remote/status",
                headers={**auth_headers, "Tailscale-Funnel-Request": "1"},
            ).status_code
            == 403
        )

        # Non-allowlisted Tailscale user rejected even with valid Bearer token
        assert (
            client.get(
                "/api/v1/remote/status",
                headers={
                    "Tailscale-User-Login": "stranger@github",
                    "X-Forwarded-For": "100.64.0.99",
                    "Authorization": "Bearer tailscale-app-secret",
                },
            ).status_code
            == 403
        )

        # Session cookie login flow + brute-force lockout
        bad1 = client.post("/api/v1/auth/login", json={"token": "wrong"}, headers=ts_headers)
        assert bad1.status_code == 401
        bad2 = client.post("/api/v1/auth/login", json={"token": "wrong"}, headers=ts_headers)
        assert bad2.status_code == 401
        locked = client.post(
            "/api/v1/auth/login", json={"token": "tailscale-app-secret"}, headers=ts_headers
        )
        assert locked.status_code == 429

        # Login from clean client IP succeeds and issues HttpOnly cookie usable for REST & WS
        login_ok = client.post(
            "/api/v1/auth/login",
            json={"token": "tailscale-app-secret"},
            headers={"Tailscale-User-Login": "owner@github", "X-Forwarded-For": "100.64.0.50"},
        )
        assert login_ok.status_code == 200
        assert login_ok.json()["authenticated"] is True
        assert client.get("/api/v1/tasks").status_code == 200

        with client.websocket_connect("/ws/events") as ws:
            welcome = ws.receive_json()
            assert welcome["topic"] == "gateway.connected"
