"""Subsystem 8: Always-listening 8-state VoiceEngine with wake word, VAD, STT, TTS, and barge-in."""

from __future__ import annotations

import asyncio
import random
import time
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

import numpy as np
import structlog

from backend.app.config import Settings
from backend.app.events import EventBus
from backend.storage.audit import AuditMonitor
from backend.voice.audio import AudioIOManager
from backend.voice.models import (
    AudioDevicesResponse,
    VoiceLatencyMetrics,
    VoiceSensitivityUpdate,
    VoiceState,
    VoiceStatus,
    VoiceTurnResult,
    VoiceUnavailableError,
    compute_rms_int16,
    is_stop_or_cancel_phrase,
    strip_wake_phrase,
)
from backend.voice.stt import LocalWhisperSTT
from backend.voice.wakeword import SileroVADEngine, WakeWordEngine

logger = structlog.get_logger(__name__)

# (session_id, text, request_id) -> (reply, used_task_id)
VoiceCommandHandler = Callable[[str, str, str], Awaitable[tuple[str, str | None]]]
VoiceCancelHandler = Callable[[str | None, str | None], Awaitable[None]]


class VoiceEngine:
    """Professional always-listening local voice interface for Windows."""

    def __init__(
        self,
        settings: Settings,
        event_bus: EventBus | None = None,
        audit: AuditMonitor | None = None,
    ) -> None:
        self._settings = settings
        self._event_bus = event_bus
        self._audit = audit
        self._audio = AudioIOManager(settings)
        self._wakeword = WakeWordEngine(
            wake_phrase=settings.jarvis_voice_wake_phrase,
            threshold=settings.jarvis_voice_wake_threshold,
        )
        self._vad = SileroVADEngine(threshold=settings.jarvis_voice_vad_threshold)
        self._stt = LocalWhisperSTT(
            model_size=settings.jarvis_voice_whisper_model,
            compute_type=settings.jarvis_voice_whisper_compute_type,
        )

        self._state = VoiceState.STANDBY
        self._noise_floor_rms: float = 120.0
        self._wake_threshold: float = settings.jarvis_voice_wake_threshold
        self._vad_threshold: float = settings.jarvis_voice_vad_threshold
        self._followup_seconds: float = settings.jarvis_voice_followup_seconds
        self._barge_in_enabled: bool = settings.jarvis_voice_barge_in_enabled
        self._language_mode: str = settings.jarvis_voice_language

        self._loop_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._ptt_event = asyncio.Event()
        self._barge_in_event = asyncio.Event()
        self._active_speak_task: asyncio.Task[Any] | None = None
        self._active_request_id: str | None = None
        self._active_task_id: str | None = None
        self._reconnect_count: int = 0
        self._last_error: str | None = None
        self._last_metrics: VoiceLatencyMetrics | None = None
        self._last_amp_emit_mono: float = 0.0

        self._command_handler: VoiceCommandHandler | None = None
        self._cancel_handler: VoiceCancelHandler | None = None

    @property
    def state(self) -> VoiceState:
        return self._state

    def set_handlers(
        self,
        *,
        on_command: VoiceCommandHandler,
        on_cancel: VoiceCancelHandler | None = None,
    ) -> None:
        self._command_handler = on_command
        self._cancel_handler = on_cancel

    async def _publish(self, topic: str, payload: dict[str, Any]) -> None:
        if self._event_bus is not None:
            await self._event_bus.publish(topic=topic, source="voice", payload=payload)

    async def _record_audit(
        self,
        event_type: str,
        summary: str,
        *,
        severity: str = "info",
        details: dict[str, Any] | None = None,
    ) -> None:
        if self._audit is not None:
            await self._audit.record(
                event_type=event_type,
                subsystem="voice",
                severity=severity,
                summary=summary,
                details=details,
            )

    async def _set_state(self, new_state: VoiceState, *, detail: str = "") -> None:
        prev = self._state
        self._state = new_state
        if prev != new_state:
            await self._publish(
                "voice.state_changed",
                {"previous": prev.value, "state": new_state.value, "detail": detail},
            )

    def update_sensitivity(self, update: VoiceSensitivityUpdate) -> VoiceStatus:
        if update.wake_threshold is not None:
            self._wake_threshold = update.wake_threshold
        if update.vad_threshold is not None:
            self._vad_threshold = update.vad_threshold
        if update.mic_gain is not None:
            self._settings = self._settings.model_copy(
                update={"jarvis_voice_mic_gain": update.mic_gain}
            )
        if update.followup_seconds is not None:
            self._followup_seconds = update.followup_seconds
        if update.barge_in_enabled is not None:
            self._barge_in_enabled = update.barge_in_enabled
        if update.language is not None:
            self._language_mode = update.language
        return self.get_status_sync()

    def list_devices(self) -> AudioDevicesResponse:
        return self._audio.list_devices()

    def select_devices(
        self, *, input_device: str | None = None, output_device: str | None = None
    ) -> AudioDevicesResponse:
        self._audio.select_devices(input_device=input_device, output_device=output_device)
        return self._audio.list_devices()

    async def calibrate_noise(self, duration_seconds: float = 1.2) -> float:
        rms = await self._audio.calibrate_noise_floor(duration_seconds=duration_seconds)
        self._noise_floor_rms = max(25.0, rms)
        await self._publish(
            "voice.noise_calibrated",
            {"noise_floor_rms": self._noise_floor_rms, "duration_seconds": duration_seconds},
        )
        return self._noise_floor_rms

    def get_status_sync(self) -> VoiceStatus:
        sapi_ok, voices, _ = self._audio.probe_sapi()
        piper_ok = self._audio.is_piper_available()
        wake_ok, wake_path = self._wakeword.verify_model_available(auto_download=False)
        vad_ok = self._vad.is_available()
        stt_ok = self._stt.is_installed()
        engines = ["faster_whisper"] if stt_ok else []
        tts_backend = self._settings.jarvis_voice_tts_backend
        tts_available = self._settings.jarvis_voice_enabled and (
            piper_ok if tts_backend == "piper" else sapi_ok
        )
        return VoiceStatus(
            enabled=self._settings.jarvis_voice_enabled,
            listening_active=self._loop_task is not None and not self._loop_task.done(),
            state=self._state,
            wake_phrase=self._settings.jarvis_voice_wake_phrase,
            wake_model_verified=wake_ok,
            wake_model_path=str(wake_path) if wake_path else None,
            vad_backend="silero_onnx",
            vad_available=vad_ok,
            tts_backend=tts_backend,
            tts_available=tts_available,
            voices=voices,
            stt_backend=self._settings.jarvis_voice_stt_backend,
            stt_available=self._settings.jarvis_voice_enabled and stt_ok,
            stt_model=self._settings.jarvis_voice_whisper_model,
            stt_compute_type=self._settings.jarvis_voice_whisper_compute_type,
            available_stt_engines=engines,
            language_mode=self._language_mode,
            noise_floor_rms=self._noise_floor_rms,
            mic_gain=self._settings.jarvis_voice_mic_gain,
            wake_threshold=self._wake_threshold,
            vad_threshold=self._vad_threshold,
            followup_seconds=self._followup_seconds,
            barge_in_enabled=self._barge_in_enabled,
            selected_input_device=self._audio.selected_input_device,
            selected_output_device=self._audio.selected_output_device,
            retain_audio=self._settings.jarvis_voice_retain_audio,
            cloud_stt_enabled=self._settings.jarvis_voice_cloud_stt_enabled,
            dropped_audio_frames=self._audio.dropped_frames,
            reconnect_count=self._reconnect_count,
            last_error=self._last_error,
            last_metrics=self._last_metrics,
        )

    async def get_status(self) -> VoiceStatus:
        return await asyncio.to_thread(self.get_status_sync)

    async def start(self) -> None:
        if self._settings.jarvis_voice_enabled and self._settings.jarvis_voice_auto_listen:
            await self.start_listening()

    async def stop(self) -> None:
        await self.stop_listening()

    async def start_listening(self) -> VoiceStatus:
        if not self._settings.jarvis_voice_enabled:
            raise VoiceUnavailableError("Voice subsystem is disabled by configuration.")
        if self._loop_task is not None and not self._loop_task.done():
            return await self.get_status()

        # Verify compatible ONNX wake-word model and Silero VAD before opening stream
        await asyncio.to_thread(self._wakeword.load, auto_download=True)
        await asyncio.to_thread(self._vad.load)

        self._stop_event.clear()
        self._ptt_event.clear()
        self._last_error = None
        await self._set_state(VoiceState.STANDBY)
        self._loop_task = asyncio.create_task(self._listening_loop(), name="jarvis-voice-loop")
        await self._record_audit("voice.started", "Always-listening voice engine started")
        return await self.get_status()

    async def stop_listening(self) -> VoiceStatus:
        self._stop_event.set()
        self._audio.stop_speaking()
        if self._active_speak_task is not None:
            self._active_speak_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._active_speak_task
            self._active_speak_task = None

        if self._loop_task is not None:
            self._loop_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._loop_task
            self._loop_task = None

        self._audio.close_mic_stream()
        await self._set_state(VoiceState.STANDBY, detail="stopped")
        return await self.get_status()

    async def push_to_talk(self) -> dict[str, Any]:
        """Trigger immediate LISTENING (when loop active) or one-shot mic turn."""
        if not self._settings.jarvis_voice_enabled:
            raise VoiceUnavailableError("Voice subsystem is disabled.")
        if self._loop_task is not None and not self._loop_task.done():
            self._audio.stop_speaking()
            self._ptt_event.set()
            return {"triggered": True, "mode": "always_listening_ptt"}
        return {"triggered": True, "mode": "one_shot_ready"}

    async def speak(self, text: str) -> dict[str, Any]:
        """Speak text aloud while protecting against wake-word self-triggering."""
        await self._set_state(VoiceState.SPEAKING)
        try:
            result = await self._audio.speak(text)
            return result
        finally:
            self._wakeword.reset()
            if self._state == VoiceState.SPEAKING:
                await self._set_state(VoiceState.STANDBY)

    def stop_speaking(self) -> None:
        self._barge_in_event.set()
        self._audio.stop_speaking()

    async def _speak_with_barge_in_monitor(self, text: str) -> bool:
        """Speak text while listening for user barge-in when mic stream is active."""
        await self._set_state(VoiceState.SPEAKING)
        self._barge_in_event.clear()
        speak_task = asyncio.create_task(self._audio.speak(text))
        self._active_speak_task = speak_task
        barge_in_detected = False

        try:
            while not speak_task.done():
                if self._stop_event.is_set() or self._barge_in_event.is_set():
                    self._audio.stop_speaking()
                    barge_in_detected = True
                    break

                frame = await self._audio.read_frame(timeout_seconds=0.08)
                if frame is not None:
                    await self._maybe_emit_amplitude(frame)
                    if self._barge_in_enabled and self._audio.is_speaking:
                        rms = compute_rms_int16(frame)
                        gate = max(
                            self._noise_floor_rms * self._settings.jarvis_voice_barge_in_multiplier,
                            900.0,
                        )
                        if rms >= gate:
                            is_speech, prob = self._vad.is_speech(
                                frame, threshold=max(self._vad_threshold, 0.55)
                            )
                            if is_speech:
                                barge_in_detected = True
                                self._audio.stop_speaking()
                                await self._publish(
                                    "voice.barge_in",
                                    {"rms": round(rms, 2), "vad_prob": round(prob, 3)},
                                )
                                break
                else:
                    await asyncio.sleep(0.02)

            with suppress(asyncio.CancelledError):
                res = await speak_task
                barge_in_detected = barge_in_detected or bool(res.get("interrupted"))
        finally:
            self._active_speak_task = None
            self._wakeword.reset()
            self._vad.reset()
        return barge_in_detected

    async def _maybe_emit_amplitude(self, frame: np.ndarray) -> None:
        if self._event_bus is None or self._event_bus.subscriber_count == 0:
            return
        now = time.monotonic()
        if (now - self._last_amp_emit_mono) < 0.12:
            return
        self._last_amp_emit_mono = now
        rms = compute_rms_int16(frame)
        level = min(1.0, round(rms / 6000.0, 4))
        await self._publish(
            "voice.amplitude",
            {"rms": round(rms, 2), "level": level, "state": self._state.value},
        )

    def _pick_ack_phrase(self) -> str:
        options = [
            p.strip() for p in self._settings.jarvis_voice_ack_phrases.split(",") if p.strip()
        ]
        return random.choice(options) if options else "Listening."

    async def _listening_loop(self) -> None:
        loop = asyncio.get_running_loop()
        reconnect_delay = 1.0

        while not self._stop_event.is_set():
            try:
                if not self._audio.is_stream_active():
                    self._audio.open_mic_stream(loop)
                    if self._state == VoiceState.ERROR:
                        await self._set_state(VoiceState.STANDBY, detail="audio_device_restored")
                        self._last_error = None
                    reconnect_delay = 1.0

                frame = await self._audio.read_frame(timeout_seconds=0.5)
                if frame is None:
                    if not self._audio.is_stream_active():
                        raise VoiceUnavailableError("Microphone stream became inactive.")
                    continue

                await self._maybe_emit_amplitude(frame)

                # Prevent self-triggering from speaker output or post-TTS echo tail
                if self._audio.is_speaking or self._audio.in_post_speak_cooldown():
                    self._wakeword.reset()
                    continue

                wake_triggered = False
                wake_latency_ms = 0.0
                if self._ptt_event.is_set():
                    self._ptt_event.clear()
                    wake_triggered = True
                else:
                    detected, score, wake_latency_ms = self._wakeword.predict(
                        frame, threshold=self._wake_threshold
                    )
                    if detected:
                        wake_triggered = True
                        await self._publish(
                            "voice.wake_detected",
                            {
                                "phrase": self._settings.jarvis_voice_wake_phrase,
                                "score": round(score, 4),
                                "inference_ms": wake_latency_ms,
                            },
                        )

                if not wake_triggered:
                    continue

                # Enter WAKE_DETECTED -> acknowledge -> LISTENING (with follow-up conversation loop)
                await self._set_state(VoiceState.WAKE_DETECTED)
                self._wakeword.reset()
                ack = self._pick_ack_phrase()
                await self._speak_with_barge_in_monitor(ack)

                in_followup = False
                while not self._stop_event.is_set():
                    wait_for_speech_s = self._followup_seconds if in_followup else 5.0
                    if wait_for_speech_s <= 0:
                        break
                    pcm, vad_ms = await self._capture_utterance(
                        initial_timeout_seconds=wait_for_speech_s
                    )
                    if pcm is None:
                        break
                    turn = await self.process_pcm_utterance(
                        pcm,
                        wake_latency_ms=None if in_followup else wake_latency_ms,
                        vad_speech_ms=vad_ms,
                        speak_reply=True,
                    )
                    if turn.action in {"stopped", "empty"}:
                        break
                    in_followup = self._followup_seconds > 0

                if self._state != VoiceState.ERROR:
                    await self._set_state(VoiceState.STANDBY)
                    self._wakeword.reset()

            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._reconnect_count += 1
                self._last_error = str(exc)
                self._audio.close_mic_stream()
                await self._set_state(VoiceState.ERROR, detail=str(exc))
                logger.warning(
                    "voice.device_recovering",
                    error=str(exc),
                    retry_in_seconds=reconnect_delay,
                    reconnect_count=self._reconnect_count,
                )
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(5.0, reconnect_delay * 2.0)

    async def _capture_utterance(
        self, *, initial_timeout_seconds: float = 5.0
    ) -> tuple[np.ndarray | None, float]:
        """Capture spoken command via Silero VAD until trailing silence or max duration."""
        await self._set_state(VoiceState.LISTENING)
        self._vad.reset()

        pre_roll: deque[np.ndarray] = deque(maxlen=4)
        chunks: list[np.ndarray] = []
        speech_started = False
        speech_start_mono = 0.0
        last_speech_mono = time.monotonic()
        listen_start_mono = time.monotonic()

        silence_limit_s = self._settings.jarvis_voice_silence_ms / 1000.0
        max_utt_s = self._settings.jarvis_voice_max_utterance_seconds

        while not self._stop_event.is_set():
            frame = await self._audio.read_frame(timeout_seconds=0.25)
            now = time.monotonic()
            if frame is None:
                if not speech_started and (now - listen_start_mono) >= initial_timeout_seconds:
                    return None, 0.0
                if speech_started and (now - last_speech_mono) >= silence_limit_s:
                    break
                continue

            await self._maybe_emit_amplitude(frame)
            rms = compute_rms_int16(frame)
            is_speech, _ = self._vad.is_speech(frame, threshold=self._vad_threshold)
            energy_ok = rms >= max(self._noise_floor_rms * 1.25, 40.0)

            if not speech_started:
                pre_roll.append(frame)
                if is_speech and energy_ok:
                    speech_started = True
                    speech_start_mono = now
                    last_speech_mono = now
                    chunks.extend(pre_roll)
                    pre_roll.clear()
                elif (now - listen_start_mono) >= initial_timeout_seconds:
                    return None, 0.0
            else:
                chunks.append(frame)
                if is_speech and energy_ok:
                    last_speech_mono = now
                elif (now - last_speech_mono) >= silence_limit_s:
                    break
                if (now - speech_start_mono) >= max_utt_s:
                    break

        if not chunks:
            return None, 0.0
        pcm = np.concatenate(chunks)
        vad_ms = round((time.monotonic() - speech_start_mono) * 1000, 2)
        return pcm, vad_ms

    async def transcribe_pcm16(
        self,
        pcm_int16: np.ndarray,
        *,
        source: str = "voice",
    ) -> tuple[str, str, float, float]:
        """Transcribe in-memory 16 kHz mono int16 PCM via the local Whisper STT engine."""
        if not self._settings.jarvis_voice_enabled:
            raise VoiceUnavailableError("Voice subsystem is disabled by configuration.")
        text, lang, prob, stt_ms = await asyncio.to_thread(
            self._stt.transcribe_pcm16,
            pcm_int16,
            language_mode=self._language_mode,
        )
        if not self._settings.jarvis_voice_retain_audio:
            del pcm_int16

        cleaned = strip_wake_phrase(text)
        await self._publish(
            "voice.transcript",
            {
                "text": cleaned,
                "language": lang,
                "probability": prob,
                "stt_latency_ms": stt_ms,
                "source": source,
            },
        )
        return cleaned, lang, prob, stt_ms

    async def synthesize_reply_audio(self, text: str) -> tuple[str, str] | tuple[None, None]:
        """Synthesize WAV audio as base64 for remote playback without using host speakers."""
        import base64

        res = await self._audio.synthesize_audio_bytes(text)
        if not res:
            return None, None
        raw_bytes, mime = res
        return base64.b64encode(raw_bytes).decode("ascii"), mime

    async def process_pcm_utterance(
        self,
        pcm_int16: np.ndarray,
        *,
        session_id: str = "voice-main",
        wake_latency_ms: float | None = None,
        vad_speech_ms: float | None = None,
        speak_reply: bool = False,
        return_audio: bool = False,
    ) -> VoiceTurnResult:
        """Transcribe an in-memory PCM utterance, handle stop/cancel or route command."""
        turn_start = time.perf_counter()
        await self._set_state(VoiceState.TRANSCRIBING)

        text, lang, prob, stt_ms = await asyncio.to_thread(
            self._stt.transcribe_pcm16,
            pcm_int16,
            language_mode=self._language_mode,
        )
        # Drop raw audio buffer immediately when retain_audio is disabled (default)
        if not self._settings.jarvis_voice_retain_audio:
            del pcm_int16

        cleaned = strip_wake_phrase(text)
        await self._publish(
            "voice.transcript",
            {
                "text": cleaned,
                "language": lang,
                "probability": prob,
                "stt_latency_ms": stt_ms,
            },
        )

        if not cleaned:
            await self._set_state(VoiceState.STANDBY)
            return VoiceTurnResult(
                transcript="",
                detected_language=lang,
                language_probability=prob,
                action="empty",
                metrics=VoiceLatencyMetrics(
                    wake_latency_ms=wake_latency_ms,
                    vad_speech_ms=vad_speech_ms,
                    stt_latency_ms=stt_ms,
                    end_to_end_ms=round((time.perf_counter() - turn_start) * 1000, 2),
                ),
            )

        if is_stop_or_cancel_phrase(cleaned):
            self._audio.stop_speaking()
            if self._cancel_handler is not None:
                await self._cancel_handler(self._active_request_id, self._active_task_id)
            self._active_request_id = None
            self._active_task_id = None
            reply = "Cancelled."
            tts_ms = 0.0
            if speak_reply:
                tts_res = await self.speak(reply)
                tts_ms = float(tts_res.get("tts_latency_ms") or 0.0)
            await self._set_state(VoiceState.STANDBY)
            return VoiceTurnResult(
                transcript=cleaned,
                detected_language=lang,
                language_probability=prob,
                action="stopped",
                reply=reply,
                metrics=VoiceLatencyMetrics(
                    wake_latency_ms=wake_latency_ms,
                    vad_speech_ms=vad_speech_ms,
                    stt_latency_ms=stt_ms,
                    tts_latency_ms=tts_ms,
                    end_to_end_ms=round((time.perf_counter() - turn_start) * 1000, 2),
                ),
            )

        await self._set_state(VoiceState.THINKING)
        orch_start = time.perf_counter()
        request_id = f"vreq_{int(time.time() * 1000)}"
        self._active_request_id = request_id
        reply = ""

        async def _long_running_ack() -> None:
            await asyncio.sleep(2.5)
            if (
                self._state in {VoiceState.THINKING, VoiceState.EXECUTING}
                and not self._audio.is_speaking
            ):
                await self._set_state(VoiceState.EXECUTING, detail="long_running_task")
                await self._publish(
                    "voice.progress_update",
                    {"request_id": request_id, "message": "Working on that now."},
                )

        progress_task = asyncio.create_task(_long_running_ack())
        try:
            if self._command_handler is not None:
                reply, task_id = await self._command_handler(session_id, cleaned, request_id)
                self._active_task_id = task_id
            else:
                reply = "Voice command handler is not connected."
        finally:
            progress_task.cancel()
            with suppress(asyncio.CancelledError):
                await progress_task
            self._active_request_id = None

        orch_ms = round((time.perf_counter() - orch_start) * 1000, 2)
        tts_ms = 0.0
        barge_in = False

        if speak_reply and reply:
            tts_start = time.perf_counter()
            if self._audio.is_stream_active():
                barge_in = await self._speak_with_barge_in_monitor(reply)
            else:
                await self.speak(reply)
            tts_ms = round((time.perf_counter() - tts_start) * 1000, 2)

        audio_b64: str | None = None
        audio_mime: str | None = None
        if return_audio and reply:
            audio_b64, audio_mime = await self.synthesize_reply_audio(reply)

        metrics = VoiceLatencyMetrics(
            wake_latency_ms=wake_latency_ms,
            vad_speech_ms=vad_speech_ms,
            stt_latency_ms=stt_ms,
            orchestration_latency_ms=orch_ms,
            tts_latency_ms=tts_ms,
            end_to_end_ms=round((time.perf_counter() - turn_start) * 1000, 2),
        )
        self._last_metrics = metrics
        await self._record_audit(
            "voice.turn_completed",
            f"Voice turn ({lang}): '{cleaned[:80]}'",
            details=metrics.model_dump(),
        )
        if not barge_in:
            await self._set_state(VoiceState.STANDBY)

        return VoiceTurnResult(
            transcript=cleaned,
            detected_language=lang,
            language_probability=prob,
            action="completed",
            reply=reply,
            barge_in_interrupted=barge_in,
            audio_base64=audio_b64,
            audio_mime=audio_mime,
            metrics=metrics,
        )
