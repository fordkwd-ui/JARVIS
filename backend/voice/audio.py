"""Windows audio capture (sounddevice), noise calibration, and interruptible TTS playback."""

from __future__ import annotations

import asyncio
import io
import platform
import shutil
import subprocess
import threading
import time
import wave
from collections import deque
from typing import Any

import numpy as np
import structlog

from backend.app.config import Settings
from backend.voice.models import (
    AudioDeviceInfo,
    AudioDevicesResponse,
    VoiceUnavailableError,
    compute_rms_int16,
)

logger = structlog.get_logger(__name__)

SAMPLE_RATE_HZ = 16000
FRAME_SAMPLES = 1280  # 80ms @ 16kHz (native openWakeWord frame size)


class AudioIOManager:
    """Manages sounddevice microphone capture, speaker selection, and barge-in-safe TTS."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._is_windows = platform.system().lower() == "windows"
        self._selected_input = settings.jarvis_voice_input_device.strip()
        self._selected_output = settings.jarvis_voice_output_device.strip()

        # Bounded audio ring/queue for 24/7 operation on 16GB RAM
        self._frame_queue: deque[np.ndarray] = deque(
            maxlen=settings.jarvis_voice_audio_queue_max_frames
        )
        self._queue_lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._frame_event: asyncio.Event | None = None
        self._stream: Any = None
        self._stream_error: str | None = None
        self._dropped_frames: int = 0

        # TTS / self-trigger suppression state
        self._speaking_lock = threading.Lock()
        self._is_speaking = False
        self._stop_tts_requested = False
        self._last_speak_ended_mono = 0.0
        self._active_sapi_speaker: Any = None

    @property
    def is_speaking(self) -> bool:
        return self._is_speaking

    @property
    def last_speak_ended_monotonic(self) -> float:
        return self._last_speak_ended_mono

    @property
    def dropped_frames(self) -> int:
        return self._dropped_frames

    @property
    def selected_input_device(self) -> str:
        return self._selected_input

    @property
    def selected_output_device(self) -> str:
        return self._selected_output

    def in_post_speak_cooldown(self) -> bool:
        cooldown_s = self._settings.jarvis_voice_post_speak_cooldown_ms / 1000.0
        return (time.monotonic() - self._last_speak_ended_mono) < cooldown_s

    def list_devices(self) -> AudioDevicesResponse:
        inputs: list[AudioDeviceInfo] = []
        outputs: list[AudioDeviceInfo] = []
        try:
            import sounddevice as sd  # type: ignore[import-untyped]

            hostapis = sd.query_hostapis()
            default_in, default_out = sd.default.device
            for idx, dev in enumerate(sd.query_devices()):
                api_idx = int(dev.get("hostapi", 0))
                api_name = (
                    str(hostapis[api_idx]["name"]) if 0 <= api_idx < len(hostapis) else "unknown"
                )
                info = AudioDeviceInfo(
                    index=idx,
                    name=str(dev["name"]),
                    hostapi=api_name,
                    max_input_channels=int(dev["max_input_channels"]),
                    max_output_channels=int(dev["max_output_channels"]),
                    default_samplerate=float(dev["default_samplerate"]),
                    is_default_input=(idx == default_in),
                    is_default_output=(idx == default_out),
                )
                if info.max_input_channels > 0:
                    inputs.append(info)
                if info.max_output_channels > 0:
                    outputs.append(info)
        except Exception as exc:
            logger.debug("voice.query_devices_failed", error=str(exc))

        _, sapi_voices, sapi_outputs = self.probe_sapi()
        return AudioDevicesResponse(
            input_devices=inputs,
            output_devices=outputs,
            sapi_voices=sapi_voices,
            sapi_outputs=sapi_outputs,
            selected_input_device=self._selected_input,
            selected_output_device=self._selected_output,
        )

    def select_devices(
        self, *, input_device: str | None = None, output_device: str | None = None
    ) -> None:
        if input_device is not None:
            self._selected_input = input_device.strip()
        if output_device is not None:
            self._selected_output = output_device.strip()

    @staticmethod
    def _resolve_sd_device(selector: str, kind: str) -> int | None:
        if not selector:
            return None
        import sounddevice as sd  # type: ignore[import-untyped]

        if selector.isdigit():
            return int(selector)
        lowered = selector.lower()
        chan_key = "max_input_channels" if kind == "input" else "max_output_channels"
        for idx, dev in enumerate(sd.query_devices()):
            if int(dev.get(chan_key, 0)) > 0 and lowered in str(dev["name"]).lower():
                return idx
        raise VoiceUnavailableError(f"Audio {kind} device matching '{selector}' not found.")

    def probe_sapi(self) -> tuple[bool, list[str], list[str]]:
        if not self._is_windows:
            return False, [], []
        try:
            import pythoncom  # type: ignore[import-untyped]
            import win32com.client  # type: ignore[import-untyped]

            pythoncom.CoInitialize()
            try:
                speaker = win32com.client.Dispatch("SAPI.SpVoice")
                v_tokens = speaker.GetVoices()
                voices = [v_tokens.Item(i).GetDescription() for i in range(v_tokens.Count)]
                o_tokens = speaker.GetAudioOutputs()
                outputs = [o_tokens.Item(i).GetDescription() for i in range(o_tokens.Count)]
                return True, voices, outputs
            finally:
                pythoncom.CoUninitialize()
        except Exception:
            return False, [], []

    def is_piper_available(self) -> bool:
        exe = self._settings.jarvis_voice_piper_path.strip() or shutil.which("piper")
        model = self._settings.jarvis_voice_piper_model_path.strip()
        return bool(exe and model)

    def open_mic_stream(self, loop: asyncio.AbstractEventLoop) -> None:
        import sounddevice as sd  # type: ignore[import-untyped]

        self.close_mic_stream()
        self._loop = loop
        self._frame_event = asyncio.Event()
        self._stream_error = None
        dev_idx = self._resolve_sd_device(self._selected_input, "input")

        def _callback(indata: np.ndarray, _frames: int, _time_info: Any, status: Any) -> None:
            if status:
                if getattr(status, "input_overflow", False):
                    self._dropped_frames += 1
            mono = indata[:, 0].copy()
            gain = self._settings.jarvis_voice_mic_gain
            if gain != 1.0:
                scaled = np.clip(mono.astype(np.float32) * gain, -32768.0, 32767.0)
                mono = scaled.astype(np.int16)

            with self._queue_lock:
                if len(self._frame_queue) == self._frame_queue.maxlen:
                    self._dropped_frames += 1
                self._frame_queue.append(mono)

            if self._loop is not None and self._frame_event is not None:
                self._loop.call_soon_threadsafe(self._frame_event.set)

        try:
            self._stream = sd.InputStream(
                samplerate=SAMPLE_RATE_HZ,
                channels=1,
                dtype="int16",
                blocksize=FRAME_SAMPLES,
                device=dev_idx,
                callback=_callback,
            )
            self._stream.start()
        except Exception as exc:
            self._stream = None
            raise VoiceUnavailableError(f"Failed to open microphone stream: {exc}") from exc

    def close_mic_stream(self) -> None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        with self._queue_lock:
            self._frame_queue.clear()

    def is_stream_active(self) -> bool:
        if self._stream is None:
            return False
        try:
            return bool(self._stream.active)
        except Exception:
            return False

    async def read_frame(self, timeout_seconds: float = 1.0) -> np.ndarray | None:
        """Read next 80ms int16 frame without blocking the event loop."""
        with self._queue_lock:
            if self._frame_queue:
                return self._frame_queue.popleft()
            if self._frame_event is not None:
                self._frame_event.clear()

        if self._frame_event is None:
            return None
        try:
            await asyncio.wait_for(self._frame_event.wait(), timeout=timeout_seconds)
        except TimeoutError:
            return None

        with self._queue_lock:
            if self._frame_queue:
                return self._frame_queue.popleft()
        return None

    async def calibrate_noise_floor(self, duration_seconds: float = 1.2) -> float:
        """Measure live ambient RMS from the active microphone (or short one-shot capture)."""
        import sounddevice as sd  # type: ignore[import-untyped]

        if self.is_stream_active():
            frames: list[np.ndarray] = []
            deadline = time.monotonic() + duration_seconds
            while time.monotonic() < deadline:
                frame = await self.read_frame(timeout_seconds=0.25)
                if frame is not None:
                    frames.append(frame)
            if not frames:
                raise VoiceUnavailableError("No audio frames captured during noise calibration.")
            return round(compute_rms_int16(np.concatenate(frames)), 2)

        dev_idx = self._resolve_sd_device(self._selected_input, "input")
        sample_count = max(FRAME_SAMPLES, int(duration_seconds * SAMPLE_RATE_HZ))

        def _record_sync() -> np.ndarray:
            rec = sd.rec(
                sample_count,
                samplerate=SAMPLE_RATE_HZ,
                channels=1,
                dtype="int16",
                device=dev_idx,
            )
            sd.wait()
            return rec[:, 0]

        pcm = await asyncio.to_thread(_record_sync)
        return round(compute_rms_int16(pcm), 2)

    def stop_speaking(self) -> None:
        """Immediately halt active TTS playback for barge-in or stop commands."""
        self._stop_tts_requested = True
        if self._active_sapi_speaker is not None:
            try:
                # SVSFlagsAsync=1 | SVSFPurgeBeforeSpeak=2
                self._active_sapi_speaker.Speak("", 3)
            except Exception:
                pass
        try:
            import sounddevice as sd  # type: ignore[import-untyped]

            sd.stop()
        except Exception:
            pass

    async def speak(self, text: str) -> dict[str, Any]:
        """Speak text aloud using Windows SAPI (async/interruptible) or Piper."""
        if not self._settings.jarvis_voice_enabled:
            raise VoiceUnavailableError("Voice subsystem is disabled by configuration.")
        cleaned = text.strip()
        if not cleaned:
            raise ValueError("Speech text cannot be empty.")

        backend = self._settings.jarvis_voice_tts_backend
        if backend == "piper" and self.is_piper_available():
            return await self._speak_piper(cleaned)
        return await self._speak_sapi(cleaned)

    async def _speak_sapi(self, text: str) -> dict[str, Any]:
        if not self._is_windows:
            raise VoiceUnavailableError("Windows SAPI TTS is only supported on Windows.")

        t0 = time.perf_counter()

        def _speak_sync() -> bool:
            import pythoncom  # type: ignore[import-untyped]
            import win32com.client  # type: ignore[import-untyped]

            pythoncom.CoInitialize()
            interrupted = False
            try:
                speaker = win32com.client.Dispatch("SAPI.SpVoice")
                if self._selected_output:
                    outputs = speaker.GetAudioOutputs()
                    for i in range(outputs.Count):
                        if (
                            self._selected_output.lower()
                            in outputs.Item(i).GetDescription().lower()
                        ):
                            speaker.AudioOutput = outputs.Item(i)
                            break
                self._active_sapi_speaker = speaker
                self._stop_tts_requested = False
                self._is_speaking = True
                # SVSFlagsAsync = 1 | SVSFPurgeBeforeSpeak = 2
                speaker.Speak(text, 3)
                while not speaker.WaitUntilDone(40):
                    if self._stop_tts_requested:
                        speaker.Speak("", 3)
                        interrupted = True
                        break
            finally:
                self._active_sapi_speaker = None
                self._is_speaking = False
                self._last_speak_ended_mono = time.monotonic()
                pythoncom.CoUninitialize()
            return interrupted

        try:
            interrupted = await asyncio.to_thread(_speak_sync)
        except Exception as exc:
            raise VoiceUnavailableError(f"Windows SAPI speech failed: {exc}") from exc

        return {
            "spoken": not interrupted,
            "interrupted": interrupted,
            "chars": len(text),
            "backend": "windows_sapi",
            "tts_latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    async def _speak_piper(self, text: str) -> dict[str, Any]:
        import sounddevice as sd  # type: ignore[import-untyped]

        exe = self._settings.jarvis_voice_piper_path.strip() or shutil.which("piper")
        model = self._settings.jarvis_voice_piper_model_path.strip()
        if not exe or not model:
            raise VoiceUnavailableError("Piper executable or ONNX voice model path not configured.")

        t0 = time.perf_counter()
        proc = await asyncio.create_subprocess_exec(
            exe,
            "--model",
            model,
            "--output-raw",
            stdin=subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate(input=text.encode("utf-8"))
        if proc.returncode != 0:
            raise VoiceUnavailableError(
                f"Piper TTS failed: {stderr.decode('utf-8', errors='replace')}"
            )

        pcm = np.frombuffer(stdout, dtype=np.int16)
        dev_idx = self._resolve_sd_device(self._selected_output, "output")

        def _play_sync() -> bool:
            self._stop_tts_requested = False
            self._is_speaking = True
            interrupted = False
            try:
                sd.play(pcm, samplerate=22050, device=dev_idx)
                while sd.get_stream().active:
                    if self._stop_tts_requested:
                        sd.stop()
                        interrupted = True
                        break
                    time.sleep(0.04)
            finally:
                self._is_speaking = False
                self._last_speak_ended_mono = time.monotonic()
            return interrupted

        interrupted = await asyncio.to_thread(_play_sync)
        return {
            "spoken": not interrupted,
            "interrupted": interrupted,
            "chars": len(text),
            "backend": "piper",
            "tts_latency_ms": round((time.perf_counter() - t0) * 1000, 2),
        }

    @staticmethod
    def encode_wav_bytes_in_memory(
        pcm_int16: np.ndarray, samplerate: int = SAMPLE_RATE_HZ
    ) -> bytes:
        """Encode PCM to WAV bytes strictly in memory (used only if optional cloud STT enabled)."""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(samplerate)
            wf.writeframes(pcm_int16.tobytes())
        return buf.getvalue()

    async def synthesize_audio_bytes(self, text: str) -> tuple[bytes, str] | None:
        """Synthesize spoken response as in-memory WAV bytes without touching host speakers."""
        cleaned = text.strip()[:1200]
        if not cleaned:
            return None

        # 1. Piper offline ONNX synthesis -> raw PCM -> WAV bytes
        exe = self._settings.jarvis_voice_piper_path.strip() or shutil.which("piper")
        model = self._settings.jarvis_voice_piper_model_path.strip()
        if exe and model:
            try:
                proc = await asyncio.create_subprocess_exec(
                    exe,
                    "--model",
                    model,
                    "--output-raw",
                    stdin=subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, _ = await proc.communicate(input=cleaned.encode("utf-8"))
                if proc.returncode == 0 and stdout:
                    pcm = np.frombuffer(stdout, dtype=np.int16)
                    return self.encode_wav_bytes_in_memory(pcm, samplerate=22050), "audio/wav"
            except Exception:
                pass

        # 2. Windows SAPI SpFileStream -> temp WAV -> read bytes -> unlink immediately
        if self._is_windows:
            import tempfile
            from pathlib import Path

            def _win_tts_sync() -> bytes | None:
                try:
                    import pythoncom  # type: ignore[import-untyped]
                    import win32com.client  # type: ignore[import-untyped]
                except ImportError:
                    return None
                pythoncom.CoInitialize()
                tmp_path = None
                try:
                    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                        tmp_path = Path(tf.name)
                    speaker = win32com.client.Dispatch("SAPI.SpVoice")
                    stream = win32com.client.Dispatch("SAPI.SpFileStream")
                    stream.Open(str(tmp_path), 3)
                    speaker.AudioOutputStream = stream
                    speaker.Speak(cleaned)
                    stream.Close()
                    return tmp_path.read_bytes()
                except Exception:
                    return None
                finally:
                    if tmp_path is not None:
                        tmp_path.unlink(missing_ok=True)
                    pythoncom.CoUninitialize()

            data = await asyncio.to_thread(_win_tts_sync)
            if data:
                return data, "audio/wav"

        # 3. macOS `say` -> LEI16@16000 WAV when available on MacBook test host
        if platform.system().lower() == "darwin" and shutil.which("say"):
            import tempfile
            from pathlib import Path

            tmp_wav: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                    tmp_wav = Path(tf.name)
                proc = await asyncio.create_subprocess_exec(
                    "say",
                    "-o",
                    str(tmp_wav),
                    "--data-format=LEI16@16000",
                    cleaned,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.communicate(), timeout=12.0)
                if proc.returncode == 0 and tmp_wav.exists() and tmp_wav.stat().st_size > 44:
                    return tmp_wav.read_bytes(), "audio/wav"
            except Exception:
                pass
            finally:
                if tmp_wav is not None:
                    tmp_wav.unlink(missing_ok=True)

        return None


def decode_audio_bytes_to_pcm16(audio_bytes: bytes, *, ext: str = ".ogg") -> np.ndarray:
    """Decode OGG/Opus/WebM/MP3/M4A/WAV audio strictly in-memory to 16 kHz mono int16 PCM."""
    if not audio_bytes:
        raise ValueError("Audio payload is empty.")

    if ext.lower() == ".wav" or (len(audio_bytes) >= 12 and audio_bytes[:4] == b"RIFF"):
        try:
            with wave.open(io.BytesIO(audio_bytes), "rb") as wf:
                channels = wf.getnchannels()
                sample_width = wf.getsampwidth()
                sample_rate = wf.getframerate()
                frames = wf.readframes(wf.getnframes())
            if sample_width == 2 and sample_rate == 16000 and channels == 1:
                return np.frombuffer(frames, dtype=np.int16).copy()
        except Exception:
            pass

    import av  # type: ignore[import-untyped]

    resampler = av.audio.resampler.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE_HZ)
    chunks: list[np.ndarray] = []
    with av.open(io.BytesIO(audio_bytes)) as container:
        audio_streams = [s for s in container.streams if s.type == "audio"]
        if not audio_streams:
            raise ValueError("No audio stream found in voice message.")
        stream = audio_streams[0]
        for frame in container.decode(stream):
            resampled = resampler.resample(frame)
            if resampled is None:
                continue
            frames_out = resampled if isinstance(resampled, list) else [resampled]
            for rf in frames_out:
                arr = rf.to_ndarray()
                chunks.append(arr.reshape(-1).astype(np.int16, copy=False))
        flushed = resampler.resample(None)
        if flushed is not None:
            frames_out = flushed if isinstance(flushed, list) else [flushed]
            for rf in frames_out:
                arr = rf.to_ndarray()
                chunks.append(arr.reshape(-1).astype(np.int16, copy=False))

    if not chunks:
        raise ValueError("Decoded voice message contained zero PCM samples.")
    return np.concatenate(chunks)
