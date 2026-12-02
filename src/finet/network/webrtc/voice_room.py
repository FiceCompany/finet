"""Voice-room capability marker.

Server media must use WebRTC/RTP.  This module deliberately does not provide
the former PCM-over-JSON relay: it was neither WebRTC nor safe at scale.
"""
from __future__ import annotations

import logging
import threading
from typing import Callable, Optional, Set

logger = logging.getLogger("finet.voice_room")

try:
    import numpy as np
    import sounddevice as sd

    AUDIO_AVAILABLE = True
except ImportError:
    AUDIO_AVAILABLE = False
    np = None  # type: ignore
    sd = None  # type: ignore

from finet.network.webrtc.voice import VoiceActivityDetector

# A multi-party WebRTC room needs an SFU or a managed peer mesh.  Until that
# transport exists, callers must disable room join instead of pretending that
# signaling or raw PCM is an active voice session.
try:
    from finet.network.webrtc.session import AIORTC_AVAILABLE, AUDIO_IO_AVAILABLE
    VOICE_ROOM_WEBRTC_AVAILABLE = AIORTC_AVAILABLE and AUDIO_IO_AVAILABLE
except Exception:
    VOICE_ROOM_WEBRTC_AVAILABLE = False


class VoiceRoom:
    """Compatibility shell for the removed PCM relay.

    ``start`` always refuses to create a session.  Existing callers can keep
    their cleanup calls, while new callers must use a real WebRTC room stack.
    """

    def __init__(
        self,
        room_id: str,
        on_speaking: Callable[[bool], None],
        on_audio: Optional[Callable[[bytes], None]] = None,
        sample_rate: int = 16000,
        block_size: int = 480,
    ):
        self.room_id = room_id
        self.on_speaking = on_speaking
        self.on_audio = on_audio
        self.sample_rate = sample_rate
        self.block_size = block_size
        self.vad = VoiceActivityDetector(sample_rate=sample_rate)
        self.muted = False
        self.deafened = False
        self._running = False
        self._stream = None
        self._output_stream = None
        self._speaking = False
        self._admin_muted: Set[str] = set()
        self._play_lock = threading.Lock()
        self._play_queue = []

    def start(self) -> bool:
        logger.warning("Voice room rejected: no WebRTC room media transport is configured")
        return False

    def _legacy_start(self) -> bool:
        """Retained only for API compatibility; never called by the UI."""
        if not AUDIO_AVAILABLE:
            return False
        self._running = True

        def callback(indata, frames, time_info, status):
            if status:
                logger.debug("audio status: %s", status)
            if self.muted:
                if self._speaking:
                    self._speaking = False
                    self.on_speaking(False)
                return
            assert np is not None
            pcm = (indata[:, 0] * 32767).clip(-32768, 32767).astype(np.int16).tobytes()
            speech = self.vad.is_speech(pcm, self.sample_rate)
            if speech != self._speaking:
                self._speaking = speech
                self.on_speaking(speech)
            # Audio frames are intentionally not emitted over JSON.

        try:
            assert sd is not None
            self._stream = sd.InputStream(
                samplerate=self.sample_rate,
                channels=1,
                blocksize=self.block_size,
                callback=callback,
            )
            self._stream.start()
            return True
        except Exception as e:
            logger.warning("Voice room mic failed: %s", e)
            self._running = False
            return False

    def _ensure_output(self) -> None:
        if self._output_stream or not AUDIO_AVAILABLE:
            return
        assert sd is not None
        assert np is not None

        def out_callback(outdata, frames, time_info, status):
            if status:
                logger.debug("voice output status: %s", status)
            if self.deafened:
                outdata.fill(0)
                return
            mixed = np.zeros((frames, 1), dtype=np.int16)
            pos = 0
            with self._play_lock:
                while pos < frames and self._play_queue:
                    chunk = self._play_queue[0]
                    take = min(frames - pos, len(chunk))
                    mixed[pos : pos + take, 0] = chunk[:take]
                    pos += take
                    if take == len(chunk):
                        self._play_queue.pop(0)
                    else:
                        self._play_queue[0] = chunk[take:]
            outdata[:] = mixed

        self._output_stream = sd.OutputStream(
            samplerate=self.sample_rate,
            channels=1,
            blocksize=self.block_size,
            dtype="int16",
            callback=out_callback,
        )
        self._output_stream.start()

    def play_audio(self, pcm16: bytes) -> None:
        if self.deafened or not pcm16 or not AUDIO_AVAILABLE:
            return
        try:
            assert np is not None
            self._ensure_output()
            arr = np.frombuffer(pcm16, dtype=np.int16).copy()
            if arr.size == 0:
                return
            with self._play_lock:
                self._play_queue.append(arr)
                # Avoid unbounded latency/memory when network stalls.
                if len(self._play_queue) > 24:
                    del self._play_queue[: len(self._play_queue) - 24]
        except Exception as e:
            logger.debug("voice playback failed: %s", e)

    def stop(self) -> None:
        self._running = False
        if self._stream:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        if self._output_stream:
            try:
                self._output_stream.stop()
                self._output_stream.close()
            except Exception:
                pass
            self._output_stream = None
        with self._play_lock:
            self._play_queue.clear()
        if self._speaking:
            self._speaking = False
            self.on_speaking(False)

    def set_muted(self, muted: bool) -> None:
        self.muted = muted

    def set_deafened(self, deafened: bool) -> None:
        self.deafened = deafened
        if deafened:
            with self._play_lock:
                self._play_queue.clear()

    def admin_mute(self, nid: str) -> None:
        self._admin_muted.add(nid)
