"""Subsystem 8 facade re-exporting VoiceEngine and voice status/error models."""

from __future__ import annotations

from backend.voice.engine import VoiceEngine as VoiceService
from backend.voice.models import (
    AudioDevicesResponse,
    VoiceSensitivityUpdate,
    VoiceState,
    VoiceStatus,
    VoiceTurnResult,
    VoiceUnavailableError,
    WakeWordModelUnavailableError,
)

__all__ = [
    "AudioDevicesResponse",
    "VoiceSensitivityUpdate",
    "VoiceService",
    "VoiceState",
    "VoiceStatus",
    "VoiceTurnResult",
    "VoiceUnavailableError",
    "WakeWordModelUnavailableError",
]
