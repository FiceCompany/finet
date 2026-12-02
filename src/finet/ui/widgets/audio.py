"""Audio playback for notifications, ringtones and the fixed ringback tone.

Lives in ``ui/widgets`` on purpose: sound playback belongs to the private-chat
UI, and keeping the player wrapper here means every other widget only names a
file instead of importing QtMultimedia itself.  Compressed formats go through
``QMediaPlayer`` (Qt's FFmpeg backend decodes Ogg/MP3); uncompressed WAV still
uses ``QSoundEffect``, which starts with much less latency.
"""
from __future__ import annotations

import logging
import math
import struct
import wave
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import QObject, QUrl

from finet.core.audio import RINGBACK_SOUND
from finet.core.config import RESOURCES_DIR, SOUNDS_DIR, TEMP_DIR

try:
    from PyQt6.QtMultimedia import QAudioOutput, QMediaPlayer, QSoundEffect
except Exception:  # noqa: BLE001 - a Qt build without multimedia stays silent
    QAudioOutput = None  # type: ignore
    QMediaPlayer = None  # type: ignore
    QSoundEffect = None  # type: ignore

logger = logging.getLogger(__name__)

#: One entry per playback channel, as ``(player, output)``.  Keeping the
#: objects referenced is mandatory: Python would otherwise collect a player
#: that is still playing.
_ACTIVE: dict[str, tuple] = {}

RINGBACK_VOLUME = 0.35
#: ``QSoundEffect.Loop.Infinite`` in PyQt6 is an enum member, but
#: ``setLoopCount`` is typed as a plain int and rejects it, so the numeric
#: value Qt defines for "loop forever" is passed instead.
INFINITE_LOOPS = -2


def _release(entry: Optional[tuple]) -> None:
    if not entry:
        return
    for obj in entry:
        try:
            obj.stop()
        except Exception:
            pass
        try:
            obj.deleteLater()
        except Exception:
            pass


def stop_channel(channel: str) -> None:
    """Stop whatever was last played on ``channel``."""
    _release(_ACTIVE.pop(channel, None))


def stop_all_audio() -> None:
    for channel in list(_ACTIVE):
        stop_channel(channel)


def play_audio_file(
    path: Path | str,
    volume: float = 0.5,
    parent: Optional[QObject] = None,
    channel: str = "notify",
) -> bool:
    """Play ``path`` once on ``channel``; replaces any previous sound there."""
    path = Path(path)
    stop_channel(channel)
    if not path.is_file():
        return False
    try:
        if path.suffix.lower() == ".wav" and QSoundEffect is not None:
            effect = QSoundEffect(parent)
            effect.setSource(QUrl.fromLocalFile(str(path)))
            effect.setVolume(max(0.0, min(1.0, float(volume))))
            effect.play()
            _ACTIVE[channel] = (effect,)
            return True
        if QMediaPlayer is None or QAudioOutput is None:
            return False
        player = QMediaPlayer(parent)
        output = QAudioOutput(parent)
        player.setAudioOutput(output)
        output.setVolume(max(0.0, min(1.0, float(volume))))
        player.setSource(QUrl.fromLocalFile(str(path)))
        player.play()
        _ACTIVE[channel] = (player, output)
        return True
    except Exception as exc:  # noqa: BLE001 - a missing codec must not crash a call
        logger.debug("Could not play %s: %s", path, exc)
        stop_channel(channel)
        return False


def ringback_path() -> Optional[Path]:
    """The shipped cellular ringback tone, copied or rebuilt when absent."""
    for folder in (SOUNDS_DIR, RESOURCES_DIR / "sounds"):
        candidate = folder / RINGBACK_SOUND
        if candidate.is_file():
            return candidate
    try:
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        target = TEMP_DIR / RINGBACK_SOUND
        _write_ringback(target)
        return target
    except OSError as exc:
        logger.debug("Could not prepare the ringback tone: %s", exc)
        return None


def _write_ringback(path: Path) -> None:
    """5 s WAV: a 425 Hz second, then four seconds of silence.

    Looping this file gives the familiar cellular cadence (1 s on / 4 s off)
    without shipping a long recording.
    """
    rate = 48000
    frames = bytearray()
    for index in range(rate * 5):
        t = index / rate
        value = 0.0
        if t < 1.0:
            envelope = min(1.0, t / 0.02) * min(1.0, (1.0 - t) / 0.05)
            value = 0.12 * math.sin(2 * math.pi * 425 * t) * envelope
        frames += struct.pack("<h", int(max(-1.0, min(1.0, value)) * 32767))
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(bytes(frames))


class RingbackTone:
    """The non-configurable outgoing-call tone, looped until the call answers."""

    def __init__(self, parent: Optional[QObject] = None):
        self._parent = parent
        self._effect = None

    @property
    def is_active(self) -> bool:
        return self._effect is not None

    def start(self) -> None:
        self.stop()
        if QSoundEffect is None:
            return
        path = ringback_path()
        if path is None:
            return
        try:
            effect = QSoundEffect(self._parent)
            effect.setSource(QUrl.fromLocalFile(str(path)))
            effect.setLoopCount(INFINITE_LOOPS)
            effect.setVolume(RINGBACK_VOLUME)
            effect.play()
            self._effect = effect
        except Exception as exc:  # noqa: BLE001 - silence beats a failed call
            logger.debug("Could not start the ringback tone: %s", exc)
            self._effect = None

    def stop(self) -> None:
        if self._effect is None:
            return
        effect, self._effect = self._effect, None
        try:
            effect.stop()
        except Exception:
            pass
        try:
            effect.deleteLater()
        except Exception:
            pass
