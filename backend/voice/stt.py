"""Local multilingual Faster-Whisper (base, CPU int8) speech-to-text adapter."""

from __future__ import annotations

import importlib.util
import time

import numpy as np

from backend.voice.models import VoiceUnavailableError

_HINGLISH_PROMPT = (
    "Hey Jarvis, English, Hindi, and Hinglish commands like status check karo, "
    "time batao, reminder set karo, cancel karo, ruk jao, open browser."
)


class LocalWhisperSTT:
    """In-memory multilingual Faster-Whisper STT (CPU int8, zero cloud ambient audio)."""

    def __init__(self, model_size: str = "base", compute_type: str = "int8") -> None:
        self._model_size = model_size
        self._compute_type = compute_type
        self._model: object | None = None

    @staticmethod
    def is_installed() -> bool:
        return importlib.util.find_spec("faster_whisper") is not None

    def load(self) -> float:
        if self._model is not None:
            return 0.0
        if not self.is_installed():
            raise VoiceUnavailableError("faster-whisper is not installed.")
        from faster_whisper import WhisperModel  # type: ignore[import-untyped]

        t0 = time.perf_counter()
        self._model = WhisperModel(
            self._model_size,
            device="cpu",
            compute_type=self._compute_type,
            cpu_threads=4,
        )
        return round((time.perf_counter() - t0) * 1000, 2)

    def transcribe_pcm16(
        self,
        pcm_int16: np.ndarray,
        *,
        language_mode: str = "auto",
    ) -> tuple[str, str, float, float]:
        """Transcribe 16 kHz mono int16 audio in memory (never written to disk).

        Returns (text, detected_language, language_probability, latency_ms).
        """
        if pcm_int16.size == 0:
            return "", "unknown", 0.0, 0.0
        if self._model is None:
            self.load()

        audio_f32 = np.clip(pcm_int16.astype(np.float32) / 32768.0, -1.0, 1.0)
        mode = language_mode.strip().lower()
        whisper_lang: str | None = None
        initial_prompt: str | None = None
        if mode == "en":
            whisper_lang = "en"
        elif mode == "hi":
            whisper_lang = "hi"
        else:
            # 'auto' or 'hinglish': multilingual detection with Hinglish vocabulary prompt
            initial_prompt = _HINGLISH_PROMPT

        t0 = time.perf_counter()
        segments, info = self._model.transcribe(  # type: ignore[attr-defined]
            audio_f32,
            language=whisper_lang,
            task="transcribe",
            beam_size=2,
            best_of=1,
            vad_filter=False,
            condition_on_previous_text=False,
            initial_prompt=initial_prompt,
        )
        text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        detected_lang = str(getattr(info, "language", None) or whisper_lang or "unknown")
        lang_prob = float(getattr(info, "language_probability", 0.0) or 0.0)
        return text, detected_lang, round(lang_prob, 4), latency_ms
