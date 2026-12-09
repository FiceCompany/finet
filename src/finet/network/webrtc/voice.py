"""Voice activity detection helpers."""
from __future__ import annotations

from typing import Optional

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore

try:
    import webrtcvad

    VAD_AVAILABLE = True
except ImportError:
    VAD_AVAILABLE = False
    webrtcvad = None  # type: ignore


class VoiceActivityDetector:
    """VAD for voice-activated mic (no push-to-talk)."""

    def __init__(self, sample_rate: int = 16000, mode: int = 2, energy_threshold: float = 150.0):
        self.sample_rate = sample_rate
        self.energy_threshold = energy_threshold
        self._vad = None
        if VAD_AVAILABLE:
            try:
                self._vad = webrtcvad.Vad(mode)
            except Exception:
                self._vad = None

    def is_speech(self, pcm16: bytes, sample_rate: Optional[int] = None) -> bool:
        sr = sample_rate or self.sample_rate
        valid_lengths = {int(sr * duration / 1000) * 2 for duration in (10, 20, 30)}
        if self._vad and sr in (8000, 16000, 32000, 48000) and len(pcm16) in valid_lengths:
            try:
                return self._vad.is_speech(pcm16, sr)
            except Exception:
                pass
        if np is None:
            return False
        arr = np.frombuffer(pcm16, dtype=np.int16)
        if arr.size == 0:
            return False
        energy = float(np.sqrt(np.mean(arr.astype(np.float64) ** 2)))
        return energy >= self.energy_threshold
