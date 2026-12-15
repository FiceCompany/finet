"""WebRTC session wrapper using aiortc and sounddevice audio I/O."""
from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
import wave
from collections import deque
from fractions import Fraction
from pathlib import Path
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger("finet.webrtc")

try:
    from aiortc import RTCPeerConnection, RTCSessionDescription, RTCConfiguration, RTCIceServer, MediaStreamTrack
    from aiortc.mediastreams import MediaStreamError, VideoStreamTrack
    from aiortc.sdp import candidate_from_sdp, candidate_to_sdp
    from aiortc.contrib.media import MediaRelay

    AIORTC_AVAILABLE = True
except ImportError:
    AIORTC_AVAILABLE = False
    RTCPeerConnection = None  # type: ignore
    RTCSessionDescription = None  # type: ignore
    RTCConfiguration = None  # type: ignore
    RTCIceServer = None  # type: ignore
    MediaStreamTrack = object  # type: ignore
    VideoStreamTrack = object  # type: ignore
    MediaStreamError = Exception  # type: ignore
    candidate_from_sdp = None  # type: ignore
    candidate_to_sdp = None  # type: ignore
    MediaRelay = None  # type: ignore

try:
    import numpy as np
    from av import AudioFrame, VideoFrame

    VIDEO_IO_AVAILABLE = True
except ImportError:
    VIDEO_IO_AVAILABLE = False
    np = None  # type: ignore
    AudioFrame = None  # type: ignore
    VideoFrame = None  # type: ignore

try:
    import sounddevice as sd
except (ImportError, OSError):
    sd = None  # type: ignore

AUDIO_IO_AVAILABLE = VIDEO_IO_AVAILABLE and sd is not None

from finet.core.config import webrtc_ice_servers
from finet.network.webrtc.voice import VoiceActivityDetector
from finet.network.webrtc.voicefx import DEFAULT_PITCH, VoiceModifier


def apply_noise_gate(samples, gate_percent: int, hold_frames: int = 0):
    """Silence int16 PCM frames whose RMS falls below ``gate_percent`` (0..100).

    Uses a short hold counter so word tails are not clipped abruptly.
    Returns ``(processed_samples, next_hold_frames, opened)``.
    """
    gate = max(0, min(100, int(gate_percent or 0)))
    if gate <= 0 or np is None:
        return samples, 0, True
    arr = np.asarray(samples, dtype=np.int16)
    rms = float(np.sqrt(np.mean(arr.astype(np.float64) ** 2))) if arr.size else 0.0
    threshold = (gate / 100.0) * 3500.0
    if rms >= threshold:
        return arr, 8, True
    if hold_frames > 0:
        return arr, hold_frames - 1, True
    return np.zeros_like(arr), 0, False


class CallRecorder:
    """Thread-safe WAV call recorder mixing local mic and remote playback PCM."""

    def __init__(self, path: Path | str, sample_rate: int = 48000) -> None:
        self.path = Path(path)
        self.sample_rate = max(8000, int(sample_rate or 48000))
        self._lock = threading.Lock()
        self._closed = False
        self._local_q: deque[Any] = deque()
        self._remote_q: deque[Any] = deque()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._wf = wave.open(str(self.path), "wb")
        self._wf.setnchannels(1)
        self._wf.setsampwidth(2)
        self._wf.setframerate(self.sample_rate)

    def _normalize_mono(self, arr, sample_rate: int, channels: int = 1):
        if np is None:
            return None
        pcm = np.asarray(arr, dtype=np.int16)
        if pcm.ndim == 2 and pcm.shape[1] > 1:
            pcm = np.mean(pcm.astype(np.float32), axis=1).astype(np.int16)
        else:
            pcm = pcm.reshape(-1)
        sr = max(8000, int(sample_rate or self.sample_rate))
        if sr != self.sample_rate and pcm.size > 1:
            out_len = max(1, int(round(pcm.size * (self.sample_rate / float(sr)))))
            xp = np.linspace(0.0, 1.0, pcm.size, endpoint=True)
            x = np.linspace(0.0, 1.0, out_len, endpoint=True)
            pcm = np.interp(x, xp, pcm.astype(np.float32)).astype(np.int16)
        return pcm

    def _flush_locked(self, force: bool = False) -> None:
        if self._closed or self._wf is None or np is None:
            return
        while self._local_q and self._remote_q:
            a = self._local_q.popleft()
            b = self._remote_q.popleft()
            n = min(len(a), len(b))
            if len(a) > n:
                self._local_q.appendleft(a[n:])
            if len(b) > n:
                self._remote_q.appendleft(b[n:])
            mixed = np.clip(a[:n].astype(np.int32) + b[:n].astype(np.int32), -32768, 32767).astype(np.int16)
            self._wf.writeframes(mixed.tobytes())
        # Prevent unbounded lag if one stream stalls or in one-way tests.
        max_lag = 0 if force else 6
        while len(self._local_q) > max_lag:
            self._wf.writeframes(self._local_q.popleft().tobytes())
        while len(self._remote_q) > max_lag:
            self._wf.writeframes(self._remote_q.popleft().tobytes())

    def write_local(self, arr, sample_rate: int, channels: int = 1) -> None:
        with self._lock:
            if self._closed:
                return
            mono = self._normalize_mono(arr, sample_rate, channels)
            if mono is not None and mono.size:
                self._local_q.append(mono)
                self._flush_locked(force=False)

    def write_remote(self, arr, sample_rate: int, channels: int = 1) -> None:
        with self._lock:
            if self._closed:
                return
            mono = self._normalize_mono(arr, sample_rate, channels)
            if mono is not None and mono.size:
                self._remote_q.append(mono)
                self._flush_locked(force=False)

    def stop(self) -> Path:
        with self._lock:
            if not self._closed:
                self._flush_locked(force=True)
                self._closed = True
                try:
                    self._wf.close()
                except Exception:
                    pass
                self._wf = None
        return self.path


class MicrophoneAudioTrack(MediaStreamTrack):  # type: ignore[misc]
    """aiortc audio track backed by sounddevice.InputStream."""

    kind = "audio"

    def __init__(
        self, sample_rate: int = 48000, channels: int = 1, frame_samples: int = 960,
        on_activity=None, on_level=None, device=None, loop=None,
    ):
        super().__init__()
        if not AUDIO_IO_AVAILABLE:
            raise RuntimeError("sounddevice/numpy/av are required for microphone audio")
        assert np is not None
        assert sd is not None
        self.sample_rate = sample_rate
        self.channels = channels
        self.frame_samples = frame_samples
        if loop is not None:
            self._loop = loop
        else:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                try:
                    self._loop = asyncio.get_event_loop_policy().get_event_loop()
                except RuntimeError:
                    self._loop = asyncio.new_event_loop()
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=8)
        self._pts = 0
        self.muted = False
        self.noise_gate = 0
        self._gate_hold = 0
        self._recorder: Optional[CallRecorder] = None
        self._fx: Optional[VoiceModifier] = None
        self._fx_enabled = False
        self._on_activity = on_activity
        self._on_level = on_level
        self._last_level_at = 0.0
        self._speaking = False
        self._vad = VoiceActivityDetector(sample_rate=sample_rate, mode=2, energy_threshold=150.0)
        self._stream = self._open_stream_guarded(device, sample_rate, channels, frame_samples)

    OPEN_TIMEOUT = 4.0

    def _open_stream_guarded(self, device, sample_rate: int, channels: int, frame_samples: int):
        box: Dict[str, Any] = {}

        def work() -> None:
            try:
                stream = self._open_stream(device, sample_rate, channels, frame_samples)
                stream.start()
                box["stream"] = stream
            except BaseException as exc:  # noqa: BLE001 - handed back to the caller
                box["error"] = exc

        worker = threading.Thread(target=work, name="finet-mic-open", daemon=True)
        worker.start()
        worker.join(self.OPEN_TIMEOUT)
        if worker.is_alive():
            self._reap_late_stream(worker, box)
            raise RuntimeError(f"input device did not open within {self.OPEN_TIMEOUT:.0f}s")
        if "error" in box:
            raise box["error"]
        return box["stream"]

    @staticmethod
    def _reap_late_stream(worker: threading.Thread, box: Dict[str, Any]) -> None:
        """Close a device that opened after we stopped waiting for it."""

        def reap() -> None:
            worker.join(15.0)
            stream = box.get("stream")
            if stream is None:
                return
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass

        threading.Thread(target=reap, name="finet-mic-reap", daemon=True).start()

    def _open_stream(self, device, sample_rate: int, channels: int, frame_samples: int):
        """Open the capture device, falling back to its native rate.

        Requesting 48 kHz on a device that only advertises 44.1 kHz used to raise
        and leave the room without a microphone.  Retrying at the device's own
        default rate keeps capture alive; the real rate is then used to label
        frames and to drive the VAD, so pitch stays correct.
        """
        assert sd is not None
        attempts: list[tuple[int, int]] = [(sample_rate, frame_samples)]
        try:
            default_rate = int(sd.query_devices(device, "input")["default_samplerate"])
        except Exception:
            default_rate = 0
        if default_rate and default_rate != sample_rate:
            attempts.append((default_rate, max(1, int(default_rate * frame_samples / sample_rate))))
        last_error: Optional[Exception] = None
        for rate, block in attempts:
            try:
                stream = sd.InputStream(
                    device=device,
                    samplerate=rate,
                    channels=channels,
                    blocksize=block,
                    dtype="int16",
                    callback=self._callback,
                )
                self.sample_rate = rate
                self.frame_samples = block
                self._vad = VoiceActivityDetector(sample_rate=rate, mode=2, energy_threshold=150.0)
                if self._fx is not None:
                    self._fx.set_sample_rate(rate)
                return stream
            except Exception as exc:  # noqa: BLE001 - probe each fallback
                last_error = exc
                logger.debug("Input device rejected %s Hz: %s", rate, exc)
        assert last_error is not None
        raise last_error

    def _push(self, data) -> None:
        if self._queue.full():
            try:
                self._queue.get_nowait()
            except Exception:
                pass
        try:
            self._queue.put_nowait(data)
        except Exception:
            pass

    def _callback(self, indata, frames, time_info, status) -> None:
        if status:
            logger.debug("microphone status: %s", status)
        processed = indata.copy()
        if self.noise_gate > 0:
            processed, self._gate_hold, _opened = apply_noise_gate(
                processed, self.noise_gate, self._gate_hold
            )
        level = float(np.sqrt(np.mean(processed.astype(np.float64) ** 2)))
        active = not self.muted and self._vad.is_speech(processed.tobytes(), self.sample_rate)
        if active != self._speaking:
            self._speaking = active
            if self._on_activity and not self._loop.is_closed():
                try:
                    self._loop.call_soon_threadsafe(self._on_activity, active)
                except RuntimeError:
                    pass
        now = time.monotonic()
        if self._on_level and now - self._last_level_at >= 0.12 and not self._loop.is_closed():
            self._last_level_at = now
            try:
                self._loop.call_soon_threadsafe(self._on_level, level, active)
            except RuntimeError:
                pass
        if self._recorder is not None and not self.muted:
            try:
                self._recorder.write_local(processed, self.sample_rate, self.channels)
            except Exception:
                pass
        if not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(self._push, processed)
            except RuntimeError:
                pass

    def set_noise_gate(self, gate_percent: int) -> None:
        self.noise_gate = max(0, min(100, int(gate_percent or 0)))

    async def recv(self):
        assert np is not None
        assert AudioFrame is not None
        if self.readyState == "ended":
            raise MediaStreamError
        data = await self._queue.get()
        if data is None or self.readyState == "ended":
            raise MediaStreamError
        if self.muted:
            data = np.zeros_like(data)
        elif self._fx_enabled:
            if self._fx is None:
                self._fx = VoiceModifier(sample_rate=self.sample_rate, pitch=DEFAULT_PITCH)
                self._fx.set_sample_rate(self.sample_rate)
            data = self._fx.process(data)
        arr = data.reshape(-1, self.channels)
        n_samples = arr.shape[0]
        samples = np.ascontiguousarray(arr).reshape(1, -1)
        frame = AudioFrame.from_ndarray(samples, format="s16", layout="mono" if self.channels == 1 else "stereo")
        frame.sample_rate = self.sample_rate
        frame.pts = self._pts
        frame.time_base = Fraction(1, self.sample_rate)
        self._pts += n_samples
        return frame

    def set_voice_effect(self, enabled: bool) -> None:
        """Turn the giant/nuclear voice modifier on or off for this track."""
        enabled = bool(enabled)
        if enabled == self._fx_enabled:
            return
        self._fx_enabled = enabled
        if enabled:
            if self._fx is None:
                self._fx = VoiceModifier(sample_rate=self.sample_rate, pitch=DEFAULT_PITCH)
            self._fx.set_sample_rate(self.sample_rate)
            self._fx.reset()

    @property
    def voice_effect(self) -> bool:
        """True when the giant/nuclear voice modifier is active."""
        return bool(self._fx_enabled)

    def stop(self) -> None:
        try:
            self._stream.stop()
            self._stream.close()
        except Exception:
            pass
        if not self._loop.is_closed():
            try:
                self._loop.call_soon_threadsafe(self._push, None)
            except RuntimeError:
                pass
        super().stop()


class SharedMicrophone:
    """One capture device, relayed as independent WebRTC tracks per peer."""

    def __init__(self, on_activity=None, on_level=None, device=None):
        if not AIORTC_AVAILABLE or MediaRelay is None:
            raise RuntimeError("aiortc is required for WebRTC voice")
        self.source = MicrophoneAudioTrack(on_activity=on_activity, on_level=on_level, device=device)
        self.relay = MediaRelay()

    def subscribe(self):
        return self.relay.subscribe(self.source)

    def set_muted(self, muted: bool) -> None:
        self.source.muted = muted

    def set_voice_effect(self, enabled: bool) -> None:
        """Toggle the giant/nuclear voice modifier for every subscribed peer."""
        self.source.set_voice_effect(enabled)

    @property
    def voice_effect(self) -> bool:
        return bool(self.source.voice_effect)

    def close(self) -> None:
        self.source.stop()


def _frame_to_pcm(frame) -> tuple[Any, int, int]:
    """Convert an incoming aiortc audio frame to interleaved int16 PCM.

    aiortc always decodes Opus to **stereo** ``s16`` and ``to_ndarray()`` then
    returns a *packed* array shaped ``(1, samples * channels)``.  The previous
    ``arr.T`` heuristic assumed ``(channels, samples)`` and therefore read the
    interleaved L/R pairs as a single mono stream: every sample appeared twice,
    stretching time by 2x and dropping the pitch a full octave (the "very low
    bass" artifact).  Derive the channel count from the frame layout instead.

    Returns ``(samples_x_channels_int16, sample_rate, channels)``.
    """
    if np is None:
        return None, 48000, 1
    try:
        channels = len(frame.layout.channels)
    except Exception:
        channels = 1
    channels = max(1, int(channels))

    arr = frame.to_ndarray()
    if arr.ndim == 1:
        arr = arr.reshape(-1, 1)
    elif arr.shape[0] == 1 and channels > 1:
        arr = arr.reshape(-1, channels)
    elif arr.shape[0] == channels and arr.shape[1] != channels:
        arr = arr.T
    elif arr.shape[0] < arr.shape[1] and arr.shape[0] <= 8:
        arr = arr.T

    arr = np.ascontiguousarray(arr)
    if arr.dtype in (np.float32, np.float64):
        arr = (np.clip(arr, -1.0, 1.0) * 32767.0).astype(np.int16)
    elif arr.dtype == np.int32:
        arr = (arr >> 16).astype(np.int16)
    elif arr.dtype != np.int16:
        arr = arr.astype(np.int16)

    sample_rate = int(getattr(frame, "sample_rate", 0) or 48000)
    return arr, sample_rate, arr.shape[1] if arr.ndim == 2 else 1


class RemoteAudioPlayer:
    """Non-blocking sounddevice sink; WebRTC's asyncio loop only enqueues."""
    def __init__(self, sample_rate: int, channels: int, device=None):
        self._queue = deque()
        self._lock = threading.Lock()
        self._closed = False
        self.channels = channels
        self.sample_rate = sample_rate
        self._prefetch = 3
        self._primed = False
        self._overflow = self._prefetch + 8

        def callback(outdata, frames, _time, status):
            if status:
                logger.debug("speaker status: %s", status)
            outdata.fill(0)
            with self._lock:
                if not self._primed:
                    if len(self._queue) < self._prefetch:
                        return
                    self._primed = True
                if not self._queue:
                    return
                pos = 0
                while pos < frames and self._queue:
                    chunk = self._queue[0]
                    take = min(frames - pos, len(chunk))
                    outdata[pos:pos + take] = chunk[:take]
                    pos += take
                    if take == len(chunk):
                        self._queue.popleft()
                    else:
                        self._queue[0] = chunk[take:]

        self._callback = callback
        self.stream = self._open_stream(sample_rate, channels, device)

    def _open_stream(self, sample_rate: int, channels: int, device):
        """Open the output device, degrading gracefully on picky drivers.

        Many Windows/WASAPI endpoints refuse 48 kHz stereo or refuse a rate that
        is not their native one.  Retrying with fewer channels and finally with
        the device's own default rate keeps audio flowing instead of raising.
        """
        assert sd is not None
        attempts: list[tuple[int, int]] = [(sample_rate, channels)]
        if channels > 1:
            attempts.append((sample_rate, 1))
        try:
            default_rate = int(sd.query_devices(device, "output")["default_samplerate"])
        except Exception:
            default_rate = 0
        if default_rate and default_rate != sample_rate:
            attempts.append((default_rate, 1))
        last_error: Optional[Exception] = None
        for rate, ch in attempts:
            try:
                stream = sd.OutputStream(
                    device=device, samplerate=rate, channels=ch,
                    dtype="int16", callback=self._callback, blocksize=480, latency="low",
                )
                stream.start()
                self.sample_rate = rate
                self.channels = ch
                return stream
            except Exception as exc:  # noqa: BLE001 - probe each fallback
                last_error = exc
                logger.debug("Output device rejected %s Hz/%s ch: %s", rate, ch, exc)
        assert last_error is not None
        raise last_error

    def push(self, samples) -> None:
        if self._closed or not len(samples):
            return
        samples = self._match_channels(samples)
        with self._lock:
            self._queue.append(samples.copy())
            if len(self._queue) > self._overflow:
                while len(self._queue) > self._prefetch:
                    self._queue.popleft()

    def close(self) -> None:
        self._closed = True
        try:
            self.stream.stop()
            self.stream.close()
        except Exception:
            pass

    def _match_channels(self, samples):
        """Adapt interleaved PCM to the channel count the device actually opened."""
        if np is None:
            return samples
        arr = np.asarray(samples)
        if arr.ndim == 1:
            arr = arr.reshape(-1, 1)
        if arr.shape[1] == self.channels:
            return arr
        if self.channels == 1:
            return arr.astype(np.int32).mean(axis=1, keepdims=True).astype(np.int16)
        if arr.shape[1] == 1:
            return np.repeat(arr, self.channels, axis=1)
        return arr[:, : self.channels]


def _cancel_task_safely(task: Optional[asyncio.Task]) -> None:
    """Cancel a task from any thread.

    ``Task.cancel()`` schedules callbacks on the loop without holding its lock.
    A screen share is stopped from the GUI thread, so cancelling the network
    loop's tasks directly there races the loop and can freeze or abort the
    process — the "screen share hangs then crashes" report.
    """
    if task is None or task.done():
        return
    try:
        loop = task.get_loop()
    except Exception:
        return
    try:
        current = asyncio.get_running_loop()
    except RuntimeError:
        current = None
    if current is loop:
        task.cancel()
        return
    try:
        loop.call_soon_threadsafe(task.cancel)
    except RuntimeError:
        pass


class VoiceSession:
    """A WebRTC media session: audio by default, plus video when asked.

    Despite the name this is the general media transport.  A voice call uses it
    with nothing configured; a screen share uses it with a video track factory
    and, optionally, extra audio tracks (system sound and microphone are two
    separate tracks, chosen independently).  A viewer uses it in
    ``receive_only`` mode, where it publishes nothing at all.
    """

    def __init__(
        self,
        call_id: str,
        on_signal: Callable[[Dict[str, Any]], None],
        is_initiator: bool = True,
        on_activity=None,
        local_track_factory=None,
        output_device=None,
        input_device=None,
        on_state=None,
        video_track_factory=None,
        extra_audio_factories=None,
        on_video_track=None,
        on_audio_track=None,
        publish_audio: bool = True,
        receive_only: bool = False,
        play_remote_audio: bool = True,
        on_flags=None,
        noise_gate: int = 0,
    ):
        self.call_id = call_id
        self.on_signal = on_signal
        self.is_initiator = is_initiator
        self.pc: Any = None
        self._closed = False
        self.remote_audio_track = None
        self.muted = False
        self.deafened = False
        self.remote_muted = False
        self.recording = False
        self._noise_gate = max(0, min(100, int(noise_gate or 0)))
        self._recorder: Optional[CallRecorder] = None
        self._on_flags = on_flags
        self.volume = 1.0
        self.local_audio_track: Optional[MicrophoneAudioTrack] = None
        self._remote_task: Optional[asyncio.Task] = None
        self._on_activity = on_activity
        self._local_track_factory = local_track_factory
        self._owns_local_track = local_track_factory is None
        self._output_device = output_device
        self._input_device = input_device
        self._on_state = on_state
        self._pending_ice: list[Any] = []
        self._connect_timeout: Optional[asyncio.Task] = None
        self.remote_description_set = False
        self.state = "idle"

        # ── screen sharing ──────────────────────────────────────────────────
        self._extra_audio_factories = list(extra_audio_factories or [])
        self.local_extra_audio_tracks: list[Any] = []
        self._video_track_factory = video_track_factory
        self.local_video_track: Optional[Any] = None
        self.remote_video_track: Optional[Any] = None
        self._on_video_track = on_video_track
        self._on_audio_track = on_audio_track
        self.play_remote_audio = bool(play_remote_audio)
        self.remote_audio_tracks: list[Any] = []
        self._remote_audio_tasks: list[asyncio.Task] = []
        self.publish_audio = bool(publish_audio)
        self.receive_only = bool(receive_only)

        if AIORTC_AVAILABLE:
            assert RTCPeerConnection is not None
            assert RTCConfiguration is not None
            assert RTCIceServer is not None
            ice = [
                RTCIceServer(urls=s["urls"], username=s.get("username"), credential=s.get("credential"))
                for s in webrtc_ice_servers()
            ]
            self.pc = RTCPeerConnection(RTCConfiguration(iceServers=ice))
            try:
                self.loop = asyncio.get_running_loop()
            except RuntimeError:
                self.loop = None
            self._wire_pc()
        else:
            raise RuntimeError("aiortc is required for WebRTC calls")

    def _wire_pc(self) -> None:
        @self.pc.on("icecandidate")
        def on_ice(candidate):
            if not candidate:
                return
            try:
                value: Any = candidate_to_sdp(candidate) if candidate_to_sdp else str(candidate)
                if isinstance(value, str) and not value.startswith("candidate:"):
                    value = "candidate:" + value
                self.on_signal(
                    {
                        "kind": "call_ice",
                        "call_id": self.call_id,
                        "candidate": {
                            "candidate": value,
                            "sdpMid": getattr(candidate, "sdpMid", None),
                            "sdpMLineIndex": getattr(candidate, "sdpMLineIndex", None),
                        },
                    }
                )
            except Exception as exc:
                logger.debug("ICE serialize failed: %s", exc)

        @self.pc.on("track")
        def on_track(track):
            if track.kind == "video":
                self.remote_video_track = track
                logger.info("Remote video track received")
                if self._on_state:
                    self._on_state("receiving-video")
                if self._on_video_track:
                    try:
                        self._on_video_track(track)
                    except Exception as exc:
                        logger.warning("Remote video handler failed: %s", exc)
                return
            if track.kind == "audio":
                self.remote_audio_tracks.append(track)
                if self.remote_audio_track is None:
                    self.remote_audio_track = track
                logger.info("Remote audio track received")
                if self._on_state:
                    self._on_state("receiving-audio")
                if self._on_audio_track:
                    try:
                        self._on_audio_track(track)
                    except Exception as exc:
                        logger.warning("Remote audio handler failed: %s", exc)
                if AUDIO_IO_AVAILABLE and self.play_remote_audio:
                    task = asyncio.create_task(self._play_remote_audio(track))
                    self._remote_audio_tasks.append(task)
                    if self._remote_task is None:
                        self._remote_task = task

        @self.pc.on("connectionstatechange")
        async def on_state():
            pc = self.pc
            # Close() detaches the peer connection while a queued state event may still arrive; reading it through self w...
            if pc is None:
                return
            state = pc.connectionState
            logger.info("WebRTC state: %s", state)
            self.state = state
            if self._on_state:
                self._on_state(state)
            if state == "connected" and self._connect_timeout:
                self._connect_timeout.cancel()
                self._connect_timeout = None
            if state in ("failed", "closed"):
                await self.close(send_signal=False)

    def _start_connect_timeout(self) -> None:
        if self._connect_timeout or not self.pc:
            return

        async def expire() -> None:
            try:
                await asyncio.sleep(25)
                if not self._closed and self.pc and self.pc.connectionState != "connected":
                    logger.warning("WebRTC connection timed out: %s", self.call_id)
                    await self.close(send_signal=True)
            except asyncio.CancelledError:
                pass

        self._connect_timeout = asyncio.create_task(expire())

    def _ensure_local_audio(self) -> bool:
        if not self.pc:
            return False
        if self.local_audio_track:
            return True
        if not AUDIO_IO_AVAILABLE:
            return False
        try:
            self.local_audio_track = (
                self._local_track_factory() if self._local_track_factory
                else MicrophoneAudioTrack(
                    on_activity=self._on_activity, device=self._input_device
                )
            )
            self.local_audio_track.muted = self.muted
            if hasattr(self.local_audio_track, "set_noise_gate"):
                self.local_audio_track.set_noise_gate(self._noise_gate)
            if self._recorder is not None:
                self.local_audio_track._recorder = self._recorder
            self.pc.addTrack(self.local_audio_track)
            return True
        except Exception as exc:
            logger.warning("Microphone track unavailable: %s", exc)
            self.local_audio_track = None
            return False

    def _ensure_media_senders(self) -> None:
        """Attach every local track this session is configured to publish.

        Doing it in one place is what keeps the offer and the answer
        advertising the same media.  Splitting it is how a viewer ends up
        receiving a black rectangle: the publisher offers video, the answer
        omits it, and the track has nowhere to land.

        A ``receive_only`` session publishes nothing on purpose.  Its remote
        offer already created the transceivers it needs, and adding our own
        would append empty m-lines to the answer.
        """
        if self._closed or not self.pc or self.receive_only:
            return
        published_audio = (
            self._ensure_local_audio()
            if (self._local_track_factory is not None or self.publish_audio)
            else False
        )
        for factory in self._extra_audio_factories:
            try:
                track = factory()
            except Exception as exc:
                logger.warning("Extra audio track unavailable: %s", exc)
                continue
            try:
                self.pc.addTrack(track)
                self.local_extra_audio_tracks.append(track)
                published_audio = True
            except Exception as exc:
                logger.warning("Extra audio track rejected: %s", exc)
        if self._video_track_factory and self.local_video_track is None:
            try:
                track = self._video_track_factory()
                self.pc.addTrack(track)
                self.local_video_track = track
            except Exception as exc:
                logger.warning("Video track unavailable: %s", exc)
                self.local_video_track = None
        if not published_audio:
            try:
                self.pc.addTransceiver("audio", direction="recvonly")
            except Exception:
                pass

    async def _play_remote_audio(self, track) -> None:
        assert np is not None
        assert sd is not None
        player = None
        player_key = None
        try:
            while not self._closed:
                frame = await track.recv()
                if self.deafened or self.remote_muted:
                    continue
                arr, sample_rate, channels = _frame_to_pcm(frame)
                if arr is None:
                    continue
                if self.volume != 1.0:
                    arr = np.clip(arr.astype(np.float32) * self.volume, -32768, 32767).astype(np.int16)
                if self._recorder is not None:
                    try:
                        self._recorder.write_remote(arr, sample_rate, channels)
                    except Exception:
                        pass
                key = (sample_rate, channels)
                if player is None or player_key != key:
                    if player is not None:
                        player.close()
                    player = RemoteAudioPlayer(
                        sample_rate,
                        channels,
                        device=self._output_device,
                    )
                    player_key = key
                player.push(arr)
        except MediaStreamError:
            pass
        except Exception as exc:
            logger.warning("Remote audio playback stopped: %s", exc)
            try:
                self._on_state(f"error:audio:{exc}")
            except Exception:
                pass
        finally:
            if player:
                player.close()

    async def create_offer(self) -> str:
        if not self.pc:
            raise RuntimeError("WebRTC peer connection is unavailable")
        self._ensure_media_senders()
        offer = await self.pc.createOffer()
        await self.pc.setLocalDescription(offer)
        self._start_connect_timeout()
        sdp = self.pc.localDescription.sdp
        self.on_signal({"kind": "call_offer", "call_id": self.call_id, "sdp": sdp})
        return sdp

    async def handle_offer(self, sdp: str) -> str:
        if not self.pc or not isinstance(sdp, str) or len(sdp) > 1_000_000 or not sdp.startswith("v=0"):
            raise ValueError("invalid WebRTC offer")
        assert RTCSessionDescription is not None
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
        self.remote_description_set = True
        await self._flush_pending_ice()
        self._ensure_media_senders()
        answer = await self.pc.createAnswer()
        await self.pc.setLocalDescription(answer)
        self._start_connect_timeout()
        sdp_out = self.pc.localDescription.sdp
        self.on_signal({"kind": "call_answer", "call_id": self.call_id, "sdp": sdp_out})
        return sdp_out

    async def handle_answer(self, sdp: str) -> None:
        if not self.pc or not isinstance(sdp, str) or len(sdp) > 1_000_000 or not sdp.startswith("v=0"):
            raise ValueError("invalid WebRTC answer")
        assert RTCSessionDescription is not None
        await self.pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="answer"))
        self.remote_description_set = True
        await self._flush_pending_ice()

    async def add_ice(self, candidate: Any) -> None:
        if not self.pc or not candidate:
            return
        if not self.remote_description_set:
            if len(self._pending_ice) < 128:
                self._pending_ice.append(candidate)
            else:
                logger.warning("Dropping excess pending ICE candidates for %s", self.call_id)
            return
        try:
            if isinstance(candidate, dict):
                value = candidate.get("candidate", "")
                if value.startswith("candidate:"):
                    value = value[len("candidate:") :]
                ice = candidate_from_sdp(value) if candidate_from_sdp else None
                if ice:
                    ice.sdpMid = candidate.get("sdpMid")
                    ice.sdpMLineIndex = candidate.get("sdpMLineIndex")
                    await self.pc.addIceCandidate(ice)
            elif isinstance(candidate, str) and candidate_from_sdp:
                value = candidate[len("candidate:") :] if candidate.startswith("candidate:") else candidate
                await self.pc.addIceCandidate(candidate_from_sdp(value))
        except Exception as e:
            logger.debug("ICE add failed: %s", e)

    async def _flush_pending_ice(self) -> None:
        pending, self._pending_ice = self._pending_ice, []
        for candidate in pending:
            await self.add_ice(candidate)

    def set_muted(self, muted: bool) -> None:
        muted = bool(muted)
        if muted == self.muted:
            return
        self.muted = muted
        if self.local_audio_track:
            self.local_audio_track.muted = muted
        self._notify_flags()

    def set_deafened(self, deafened: bool) -> None:
        """Mute the speakers — and the microphone with them.

        "Mute sound and me too" is a single action: a deafened user cannot
        hear the call, so leaving their microphone live would be surprising
        and is not what the button promises.  Un-deafening restores both.
        """
        deafened = bool(deafened)
        if deafened == self.deafened:
            return
        self.deafened = deafened
        self.muted = deafened
        if self.local_audio_track:
            self.local_audio_track.muted = self.muted
        self._notify_flags()

    def _notify_flags(self) -> None:
        if not self._on_flags:
            return
        try:
            self._on_flags({
                "muted": bool(self.muted),
                "deafened": bool(self.deafened),
                "recording": bool(self.recording),
            })
        except Exception as exc:  # noqa: BLE001 - a UI callback must not break audio
            logger.debug("call flags callback failed: %s", exc)

    def set_noise_gate(self, gate_percent: int) -> None:
        self._noise_gate = max(0, min(100, int(gate_percent or 0)))
        if self.local_audio_track is not None and hasattr(self.local_audio_track, "set_noise_gate"):
            self.local_audio_track.set_noise_gate(self._noise_gate)

    def start_recording(self, path: Path | str) -> Path:
        self.stop_recording()
        rec = CallRecorder(path)
        self._recorder = rec
        if self.local_audio_track is not None:
            self.local_audio_track._recorder = rec
        self.recording = True
        self._notify_flags()
        return rec.path

    def stop_recording(self) -> Optional[Path]:
        rec, self._recorder = self._recorder, None
        if self.local_audio_track is not None:
            self.local_audio_track._recorder = None
        saved = rec.stop() if rec is not None else None
        if self.recording:
            self.recording = False
            self._notify_flags()
        return saved

    def set_volume(self, volume: float) -> None:
        self.volume = max(0.0, min(2.0, volume))

    def set_remote_muted(self, muted: bool) -> None:
        """Locally mute or unmute playback of this peer's incoming audio."""
        self.remote_muted = bool(muted)

    async def collect_stats(self) -> Dict[str, Any]:
        """Sample live WebRTC route (P2P/Relay), RTT (ms), and packet loss (%)."""
        out: Dict[str, Any] = {
            "state": self.state,
            "route": "—",
            "rtt_ms": None,
            "loss_pct": None,
        }
        pc = self.pc
        if pc is None or self._closed:
            return out
        try:
            report = await pc.getStats()
        except Exception:
            return out
        candidates: Dict[str, Any] = {}
        pairs: list[Any] = []
        recv_pkts = 0
        lost_pkts = 0
        saw_rtp = False
        for stat in report.values():
            stype = str(getattr(stat, "type", "") or "")
            if stype in ("local-candidate", "remote-candidate"):
                sid = str(getattr(stat, "id", "") or "")
                if sid:
                    candidates[sid] = stat
            elif stype == "candidate-pair":
                pairs.append(stat)
            elif stype == "inbound-rtp" and str(getattr(stat, "kind", "") or getattr(stat, "mediaType", "") or "") == "audio":
                saw_rtp = True
                recv_pkts += max(0, int(getattr(stat, "packetsReceived", 0) or 0))
                lost_pkts += max(0, int(getattr(stat, "packetsLost", 0) or 0))
        chosen = None
        for pair in pairs:
            if getattr(pair, "nominated", False) or str(getattr(pair, "state", "") or "") == "succeeded":
                chosen = pair
                if getattr(pair, "nominated", False):
                    break
        if chosen is not None:
            lc = candidates.get(str(getattr(chosen, "localCandidateId", "") or ""))
            rc = candidates.get(str(getattr(chosen, "remoteCandidateId", "") or ""))
            types = {
                str(getattr(lc, "candidateType", "") or "").lower(),
                str(getattr(rc, "candidateType", "") or "").lower(),
            }
            out["route"] = "Relay" if "relay" in types else "P2P"
            rtt = getattr(chosen, "currentRoundTripTime", None)
            if isinstance(rtt, (int, float)) and rtt >= 0:
                out["rtt_ms"] = int(round(float(rtt) * 1000.0))
        if saw_rtp and (recv_pkts + lost_pkts) > 0:
            out["loss_pct"] = round(lost_pkts * 100.0 / (recv_pkts + lost_pkts), 1)
        return out

    async def reconnect_ice(self) -> bool:
        """Renegotiate ICE/audio on the active session without tearing it down."""
        pc = self.pc
        if pc is None or self._closed:
            return False
        try:
            self._ensure_media_senders()
            offer = await pc.createOffer()
            await pc.setLocalDescription(offer)
            sdp = pc.localDescription.sdp
            self.on_signal({"kind": "call_offer", "call_id": self.call_id, "sdp": sdp})
            return True
        except Exception as exc:
            logger.warning("ICE renegotiation failed for %s: %s", self.call_id, exc)
            return False

    def _teardown(self, send_signal: bool = True) -> bool:
        """Release everything except the peer connection.  Returns True if it ran.

        Split out of :meth:`close` because ``close`` is a coroutine and the
        callers that matter most are not: a screen share is stopped from the
        GUI thread, where there is no loop to schedule a coroutine on.  If the
        teardown only existed inside ``close``, dropping the coroutine would
        leave the capture track running — still grabbing the user's screen and
        still holding the frame buffer — long after they pressed stop.

        Idempotent, and safe to call with no event loop at all.
        """
        if self._closed:
            return False
        self._closed = True
        self.state = "ended"
        try:
            self.stop_recording()
        except Exception:
            pass
        if send_signal:
            self.on_signal({"kind": "call_hangup", "call_id": self.call_id, "sdp": ""})
        for task in self._remote_audio_tasks:
            _cancel_task_safely(task)
        self._remote_audio_tasks.clear()
        self._remote_task = None
        if self._connect_timeout:
            _cancel_task_safely(self._connect_timeout)
            self._connect_timeout = None
        self._pending_ice.clear()
        if self.local_audio_track and self._owns_local_track:
            self.local_audio_track.stop()
            self.local_audio_track = None
        for track in self.local_extra_audio_tracks:
            try:
                stop = getattr(track, "stop", None)
                if callable(stop):
                    stop()
            except Exception:
                pass
        self.local_extra_audio_tracks.clear()
        if self.local_video_track is not None:
            try:
                stop = getattr(self.local_video_track, "stop", None)
                if callable(stop):
                    stop()
            except Exception:
                pass
            self.local_video_track = None
        self.remote_video_track = None
        self.remote_audio_tracks.clear()
        return True

    async def close(self, send_signal: bool = True) -> None:
        self._teardown(send_signal)
        pc, self.pc = self.pc, None
        if pc is not None:
            try:
                await pc.close()
            except Exception as exc:
                logger.debug("Peer connection close failed: %s", exc)
