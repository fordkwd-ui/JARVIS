"""Local ONNX wake-word detection ('Hey Jarvis') and stateful Silero VAD."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import numpy as np

from backend.voice.models import WakeWordModelUnavailableError

SUPPORTED_WAKE_PHRASES: dict[str, str] = {
    "hey_jarvis": "hey_jarvis_v0.1",
    "hey jarvis": "hey_jarvis_v0.1",
}


class WakeWordEngine:
    """ONNX openWakeWord detector restricted to verified pretrained models."""

    def __init__(self, wake_phrase: str = "hey_jarvis", threshold: float = 0.5) -> None:
        self._wake_phrase = wake_phrase.strip().lower()
        self._threshold = threshold
        self._model_key = self._resolve_model_key(self._wake_phrase)
        self._model: Any = None
        self._onnx_path: Path | None = None

    @staticmethod
    def _resolve_model_key(wake_phrase: str) -> str:
        normalized = wake_phrase.strip().lower().replace("-", " ")
        if normalized in SUPPORTED_WAKE_PHRASES:
            return SUPPORTED_WAKE_PHRASES[normalized]
        raise WakeWordModelUnavailableError(
            f"Unsupported wake phrase '{wake_phrase}'. "
            "Only compatible pretrained ONNX models (e.g., 'Hey Jarvis') are supported."
        )

    def verify_model_available(self, *, auto_download: bool = False) -> tuple[bool, Path | None]:
        """Verify that the pretrained ONNX wake-word and feature models exist on disk."""
        try:
            import openwakeword  # type: ignore[import-untyped]
            import openwakeword.utils as ow_utils  # type: ignore[import-untyped]
        except ImportError:
            return False, None

        models_dir = Path(openwakeword.__file__).resolve().parent / "resources" / "models"
        onnx_file = models_dir / f"{self._model_key}.onnx"
        melspec_file = models_dir / "melspectrogram.onnx"
        embed_file = models_dir / "embedding_model.onnx"

        if not (onnx_file.exists() and melspec_file.exists() and embed_file.exists()):
            if auto_download:
                ow_utils.download_models([self._model_key])
            else:
                return False, None

        if onnx_file.exists() and melspec_file.exists() and embed_file.exists():
            self._onnx_path = onnx_file
            return True, onnx_file
        return False, None

    def load(self, *, auto_download: bool = True) -> float:
        """Load the openWakeWord ONNX inference model and return load latency (ms)."""
        ok, path = self.verify_model_available(auto_download=auto_download)
        if not ok or path is None:
            raise WakeWordModelUnavailableError(
                f"Pretrained ONNX wake-word model '{self._model_key}.onnx' is missing."
            )
        from openwakeword.model import Model  # type: ignore[import-untyped]

        t0 = time.perf_counter()
        self._model = Model(wakeword_models=[str(path)], inference_framework="onnx")
        return round((time.perf_counter() - t0) * 1000, 2)

    def predict(
        self, pcm_int16_1280: np.ndarray, *, threshold: float | None = None
    ) -> tuple[bool, float, float]:
        """Score one 80ms (1280-sample @ 16kHz) int16 frame.

        Returns (detected, score, inference_latency_ms).
        """
        if self._model is None:
            self.load(auto_download=True)
        t0 = time.perf_counter()
        scores: dict[str, float] = self._model.predict(pcm_int16_1280)
        latency_ms = round((time.perf_counter() - t0) * 1000, 3)
        score = float(max(scores.values())) if scores else 0.0
        cutoff = threshold if threshold is not None else self._threshold
        return score >= cutoff, score, latency_ms

    def reset(self) -> None:
        if self._model is not None:
            self._model.reset()


class SileroVADEngine:
    """Lightweight CPU ONNX Silero VAD preserving recurrent state across 32ms chunks."""

    def __init__(self, threshold: float = 0.45) -> None:
        self._threshold = threshold
        self._session: Any = None
        self._h = np.zeros((1, 1, 128), dtype="float32")
        self._c = np.zeros((1, 1, 128), dtype="float32")
        self._context = np.zeros((1, 64), dtype="float32")

    @staticmethod
    def is_available() -> bool:
        try:
            import faster_whisper.vad as fw_vad  # type: ignore[import-untyped]

            return fw_vad.get_vad_model() is not None
        except Exception:
            return False

    def load(self) -> None:
        if self._session is not None:
            return
        import faster_whisper.vad as fw_vad  # type: ignore[import-untyped]

        vad_wrapper = fw_vad.get_vad_model()
        self._session = vad_wrapper.session
        self.reset()

    def reset(self) -> None:
        self._h = np.zeros((1, 1, 128), dtype="float32")
        self._c = np.zeros((1, 1, 128), dtype="float32")
        self._context = np.zeros((1, 64), dtype="float32")

    def speech_probability(self, pcm_int16: np.ndarray) -> float:
        """Compute max speech probability across 512-sample (32ms @ 16kHz) sub-chunks."""
        if self._session is None:
            self.load()
        audio_f32 = pcm_int16.astype(np.float32) / 32768.0
        if audio_f32.size < 512:
            audio_f32 = np.pad(audio_f32, (0, 512 - audio_f32.size))

        max_prob = 0.0
        usable = (audio_f32.size // 512) * 512
        for start in range(0, usable, 512):
            chunk = audio_f32[start : start + 512].reshape(1, 512)
            model_in = np.concatenate([self._context, chunk], axis=1)
            out, self._h, self._c = self._session.run(
                None,
                {"input": model_in, "h": self._h, "c": self._c},
            )
            self._context = chunk[:, -64:]
            prob = float(np.asarray(out).reshape(-1)[0])
            if prob > max_prob:
                max_prob = prob
        return max_prob

    def is_speech(
        self, pcm_int16: np.ndarray, *, threshold: float | None = None
    ) -> tuple[bool, float]:
        prob = self.speech_probability(pcm_int16)
        cutoff = threshold if threshold is not None else self._threshold
        return prob >= cutoff, prob
