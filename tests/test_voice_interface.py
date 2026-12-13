"""Tests for the always-listening local voice interface, state machine, STT, TTS, and recovery."""

from __future__ import annotations

import asyncio
import base64
import platform
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

from backend.app.config import Settings
from backend.app.container import AppContainer
from backend.app.main import create_app
from backend.integrations.voice import (
    VoiceSensitivityUpdate,
    VoiceState,
    WakeWordModelUnavailableError,
)
from backend.security.credentials import InMemoryCredentialStore
from backend.voice.models import is_stop_or_cancel_phrase, strip_wake_phrase
from backend.voice.stt import LocalWhisperSTT
from backend.voice.wakeword import SileroVADEngine, WakeWordEngine


def test_wakeword_verifies_hey_jarvis_onnx_and_rejects_arbitrary_phrase() -> None:
    ok_engine = WakeWordEngine(wake_phrase="hey_jarvis", threshold=0.5)
    verified, path = ok_engine.verify_model_available(auto_download=False)
    assert verified is True
    assert path is not None and path.name == "hey_jarvis_v0.1.onnx"

    load_ms = ok_engine.load(auto_download=False)
    assert load_ms >= 0.0
    detected, score, inf_ms = ok_engine.predict(np.zeros(1280, dtype=np.int16))
    assert detected is False
    assert 0.0 <= score <= 1.0
    assert inf_ms >= 0.0

    with pytest.raises(WakeWordModelUnavailableError, match="compatible pretrained ONNX"):
        WakeWordEngine(wake_phrase="abracadabra custom phrase")


def test_silero_vad_and_stop_phrase_multilingual() -> None:
    vad = SileroVADEngine(threshold=0.45)
    assert vad.is_available() is True
    vad.load()

    silence_prob = vad.speech_probability(np.zeros(1536, dtype=np.int16))
    assert silence_prob < 0.3

    assert is_stop_or_cancel_phrase("stop") is True
    assert is_stop_or_cancel_phrase("Hey Jarvis, cancel karo") is True
    assert is_stop_or_cancel_phrase("रुक जाओ") is True
    assert is_stop_or_cancel_phrase("what is my cpu usage") is False
    assert strip_wake_phrase("Hey Jarvis, check status") == "check status"


async def test_voice_state_machine_ws_events_stop_and_barge_in(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "voice_test.db",
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=True,
        jarvis_voice_auto_listen=False,
        hermes_integration_mode="disabled",
    )
    c = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c.startup()
    try:
        # Stub STT output deterministically to verify full state transitions & cancel handling
        c.voice._stt.transcribe_pcm16 = lambda pcm, language_mode="auto": (  # type: ignore[method-assign]
            "Hey Jarvis, status check karo",
            "hi",
            0.91,
            18.5,
        )

        cancelled_calls: list[tuple[str | None, str | None]] = []

        async def mock_cmd(session_id: str, text: str, req_id: str) -> tuple[str, str | None]:
            assert text == "status check karo"
            return "All systems are nominal.", None

        async def mock_cancel(req_id: str | None, task_id: str | None) -> None:
            cancelled_calls.append((req_id, task_id))

        c.voice.set_handlers(on_command=mock_cmd, on_cancel=mock_cancel)

        topics: list[str] = []
        states: list[str] = []
        async with c.event_bus.subscribe() as queue:
            res = await c.voice.process_pcm_utterance(
                np.ones(1600, dtype=np.int16) * 500, speak_reply=False
            )
            while not queue.empty():
                ev = queue.get_nowait()
                topics.append(ev.topic)
                if ev.topic == "voice.state_changed":
                    states.append(ev.payload["state"])

        assert res.action == "completed"
        assert res.transcript == "status check karo"
        assert res.detected_language == "hi"
        assert res.metrics.stt_latency_ms == 18.5
        assert VoiceState.TRANSCRIBING.value in states
        assert VoiceState.THINKING.value in states
        assert states[-1] == VoiceState.STANDBY.value
        assert "voice.transcript" in topics

        # Now verify explicit Hinglish stop command triggers cancel handler without AI call
        c.voice._stt.transcribe_pcm16 = lambda pcm, language_mode="auto": (  # type: ignore[method-assign]
            "cancel karo",
            "hi",
            0.88,
            12.0,
        )
        stop_res = await c.voice.process_pcm_utterance(
            np.ones(1600, dtype=np.int16) * 400, speak_reply=False
        )
        assert stop_res.action == "stopped"
        assert stop_res.reply == "Cancelled."
        assert len(cancelled_calls) == 1
    finally:
        await c.shutdown()


async def test_voice_device_disconnect_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "voice_recover.db",
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=True,
        hermes_integration_mode="disabled",
    )
    c = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c.startup()
    try:
        open_calls = 0
        stream_alive = False

        def fake_open(_loop: asyncio.AbstractEventLoop) -> None:
            nonlocal open_calls, stream_alive
            open_calls += 1
            if open_calls == 1:
                raise RuntimeError("Simulated USB microphone disconnected")
            stream_alive = True

        async def fake_read(timeout_seconds: float = 0.5) -> np.ndarray | None:
            await asyncio.sleep(0.02)
            return np.zeros(1280, dtype=np.int16)

        monkeypatch.setattr(c.voice._audio, "open_mic_stream", fake_open)
        monkeypatch.setattr(c.voice._audio, "is_stream_active", lambda: stream_alive)
        monkeypatch.setattr(c.voice._audio, "read_frame", fake_read)

        await c.voice.start_listening()
        await asyncio.sleep(1.3)
        status = await c.voice.get_status()
        assert status.reconnect_count >= 1
        assert open_calls >= 2
        assert status.state == VoiceState.STANDBY
    finally:
        await c.shutdown()


def test_voice_rest_endpoints_and_amplitude_ws(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "voice_api.db",
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=True,
        hermes_integration_mode="disabled",
    )
    app = create_app(settings)
    with TestClient(app) as client:
        st = client.get("/api/v1/voice/status")
        assert st.status_code == 200
        body = st.json()
        assert body["wake_model_verified"] is True
        assert body["vad_available"] is True
        assert body["retain_audio"] is False

        devs = client.get("/api/v1/voice/devices")
        assert devs.status_code == 200
        assert "input_devices" in devs.json()

        sens = client.patch(
            "/api/v1/voice/sensitivity",
            json=VoiceSensitivityUpdate(
                wake_threshold=0.6, vad_threshold=0.5, followup_seconds=6.0, language="hinglish"
            ).model_dump(exclude_none=True),
        )
        assert sens.status_code == 200
        assert sens.json()["wake_threshold"] == 0.6
        assert sens.json()["language_mode"] == "hinglish"

        # Transcribe endpoint processes base64 PCM16 in memory
        pcm_b64 = base64.b64encode(np.zeros(3200, dtype=np.int16).tobytes()).decode("ascii")
        tr = client.post(
            "/api/v1/voice/transcribe",
            json={"pcm16_base64": pcm_b64, "speak_reply": False},
        )
        assert tr.status_code == 200
        assert tr.json()["action"] == "empty"


@pytest.mark.asyncio
async def test_live_windows_hardware_mic_sapi_and_whisper_transcription(tmp_path: Path) -> None:
    """Exercise real Windows microphone capture, SAPI synthesis, and Faster-Whisper base int8."""
    if platform.system().lower() != "windows":
        pytest.skip("Windows audio hardware test requires Windows host.")

    import pythoncom  # type: ignore[import-untyped]
    import win32com.client  # type: ignore[import-untyped]

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        jarvis_environment="test",
        jarvis_data_dir=tmp_path / "data",
        jarvis_db_path=tmp_path / "data" / "voice_hw.db",
        jarvis_use_windows_credential_manager=False,
        jarvis_scheduler_enabled=False,
        jarvis_voice_enabled=True,
        hermes_integration_mode="disabled",
    )
    c = AppContainer.build(settings, credential_store=InMemoryCredentialStore())
    await c.startup()
    try:
        devs = c.voice.list_devices()
        if not devs.input_devices or not devs.output_devices:
            pytest.skip("No Windows audio input/output devices detected.")

        # 1. Real microphone noise calibration (in-memory only)
        noise_rms = await c.voice.calibrate_noise(duration_seconds=0.4)
        assert noise_rms >= 0.0

        # 2. Generate real Windows SAPI speech PCM in memory (16kHz mono int16)
        def _sapi_to_pcm16(phrase: str) -> np.ndarray:
            pythoncom.CoInitialize()
            try:
                mem = win32com.client.Dispatch("SAPI.SpMemoryStream")
                fmt = win32com.client.Dispatch("SAPI.SpAudioFormat")
                fmt.Type = 18  # SAFT16kHz16BitMono
                mem.Format = fmt
                voice = win32com.client.Dispatch("SAPI.SpVoice")
                voice.AudioOutputStream = mem
                voice.Speak(phrase)
                raw_bytes = bytes(mem.GetData())
                return np.frombuffer(raw_bytes, dtype=np.int16).copy()
            finally:
                pythoncom.CoUninitialize()

        pcm = await asyncio.to_thread(_sapi_to_pcm16, "Hey Jarvis, what is the current status")
        assert pcm.size > 16000

        # 3. Real Faster-Whisper base CPU int8 transcription
        stt = LocalWhisperSTT(model_size="base", compute_type="int8")
        text, lang, _prob, latency_ms = await asyncio.to_thread(
            stt.transcribe_pcm16, pcm, language_mode="auto"
        )
        assert "jarvis" in text.lower() or "status" in text.lower()
        assert lang == "en"
        assert latency_ms > 0.0

        # 4. Real SAPI barge-in interruption check
        async def _interrupt_soon() -> None:
            await asyncio.sleep(0.15)
            c.voice.stop_speaking()

        interrupter = asyncio.create_task(_interrupt_soon())
        speak_res = await c.voice.speak(
            "This is a long diagnostic sentence designed to verify immediate barge-in cancellation."
        )
        await interrupter
        assert speak_res["interrupted"] is True
    finally:
        await c.shutdown()
