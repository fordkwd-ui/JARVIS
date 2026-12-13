"""Typed models, 8-state voice lifecycle enum, and deterministic command helpers."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class VoiceState(StrEnum):
    STANDBY = "STANDBY"
    WAKE_DETECTED = "WAKE_DETECTED"
    LISTENING = "LISTENING"
    TRANSCRIBING = "TRANSCRIBING"
    THINKING = "THINKING"
    EXECUTING = "EXECUTING"
    SPEAKING = "SPEAKING"
    ERROR = "ERROR"


class VoiceUnavailableError(RuntimeError):
    """Raised when voice synthesis, capture, or recognition is unavailable."""


class WakeWordModelUnavailableError(VoiceUnavailableError):
    """Raised when no compatible pretrained ONNX wake-word model is available."""


class AudioDeviceInfo(BaseModel):
    index: int
    name: str
    hostapi: str
    max_input_channels: int
    max_output_channels: int
    default_samplerate: float
    is_default_input: bool = False
    is_default_output: bool = False


class AudioDevicesResponse(BaseModel):
    input_devices: list[AudioDeviceInfo] = Field(default_factory=list)
    output_devices: list[AudioDeviceInfo] = Field(default_factory=list)
    sapi_voices: list[str] = Field(default_factory=list)
    sapi_outputs: list[str] = Field(default_factory=list)
    selected_input_device: str = ""
    selected_output_device: str = ""


class VoiceLatencyMetrics(BaseModel):
    wake_latency_ms: float | None = None
    vad_speech_ms: float | None = None
    stt_latency_ms: float | None = None
    orchestration_latency_ms: float | None = None
    tts_latency_ms: float | None = None
    end_to_end_ms: float | None = None


class VoiceTurnResult(BaseModel):
    transcript: str
    detected_language: str | None = None
    language_probability: float | None = None
    action: str
    reply: str = ""
    barge_in_interrupted: bool = False
    audio_base64: str | None = None
    audio_mime: str | None = None
    metrics: VoiceLatencyMetrics = Field(default_factory=VoiceLatencyMetrics)


class VoiceStatus(BaseModel):
    enabled: bool
    listening_active: bool = False
    state: VoiceState = VoiceState.STANDBY
    wake_phrase: str = "hey_jarvis"
    wake_model_verified: bool = False
    wake_model_path: str | None = None
    vad_backend: str = "silero_onnx"
    vad_available: bool = False
    tts_backend: str
    tts_available: bool
    voices: list[str] = Field(default_factory=list)
    stt_backend: str
    stt_available: bool
    stt_model: str = "base"
    stt_compute_type: str = "int8"
    available_stt_engines: list[str] = Field(default_factory=list)
    language_mode: str = "auto"
    noise_floor_rms: float = 0.0
    mic_gain: float = 1.0
    wake_threshold: float = 0.5
    vad_threshold: float = 0.45
    followup_seconds: float = 8.0
    barge_in_enabled: bool = True
    selected_input_device: str = ""
    selected_output_device: str = ""
    retain_audio: bool = False
    cloud_stt_enabled: bool = False
    dropped_audio_frames: int = 0
    reconnect_count: int = 0
    last_error: str | None = None
    last_metrics: VoiceLatencyMetrics | None = None


class VoiceSensitivityUpdate(BaseModel):
    wake_threshold: float | None = Field(default=None, ge=0.05, le=0.99)
    vad_threshold: float | None = Field(default=None, ge=0.05, le=0.95)
    mic_gain: float | None = Field(default=None, ge=0.1, le=5.0)
    followup_seconds: float | None = Field(default=None, ge=0.0, le=30.0)
    barge_in_enabled: bool | None = None
    language: str | None = None


_STOP_CANCEL_PATTERNS = (
    re.compile(
        r"^(?:hey\s+jarvis[, ]+)?(?:stop|cancel|abort|never\s*mind|shut\s*up|quiet)\b", re.I
    ),
    re.compile(r"^(?:ruk\s*jao|ruko|band\s*karo|cancel\s*karo|chhod\s*do|bas\s*karo)\b", re.I),
    re.compile(r"^(?:रुक\s*जाओ|रुको|बंद\s*करो|कैंसिल\s*करो|छोड़\s*दो|बस\s*करो)\b"),
)


def is_stop_or_cancel_phrase(transcript: str) -> bool:
    """Detect explicit English, Hindi, or Hinglish stop/cancel commands."""
    cleaned = transcript.strip()
    if not cleaned:
        return False
    return any(pat.search(cleaned) for pat in _STOP_CANCEL_PATTERNS)


def strip_wake_phrase(transcript: str) -> str:
    """Remove leading 'Hey Jarvis' prefix if captured inside the command utterance."""
    return re.sub(
        r"^(?:hey|ok|okay)?\s*,?\s*jarvis\s*[:,.-]*\s*",
        "",
        transcript.strip(),
        flags=re.IGNORECASE,
    ).strip()


def compute_rms_int16(samples: Any) -> float:
    """Compute RMS amplitude on an int16 numpy array without raising on empty input."""
    import numpy as np

    arr = np.asarray(samples, dtype=np.float32)
    if arr.size == 0:
        return 0.0
    return float(np.sqrt(np.mean(arr * arr)))
