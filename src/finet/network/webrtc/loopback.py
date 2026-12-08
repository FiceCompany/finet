"""System-audio capture: the sound this machine is *playing*.

Screen sharing offers two independent audio sources, because they are two
different things and users want them separately: the microphone (you talking)
and system audio (the video you are showing).  The microphone already exists as
:class:`~finet.network.webrtc.session.MicrophoneAudioTrack`; this module is the
second one.

There is no portable way to capture system audio, so this is a small backend
ladder rather than one implementation:

1. **``soundcard``** — talks to WASAPI directly and exposes each render
   endpoint as a loopback microphone.  This is the only path that works on a
   stock Windows install, because PortAudio (what ``sounddevice`` uses) does
   not enumerate WASAPI loopback endpoints at all.
2. **A PortAudio loopback device** — on PulseAudio, ``<sink>.monitor`` is a
   genuine input device, and some PortAudio builds do expose WASAPI loopback.
   Matched by name against the default output so the *right* endpoint wins.
3. **Nothing.**  Reported as "unavailable" with a reason, never silently
   substituted with the microphone: sending someone's voice under a "system
   audio" label would be both wrong and a privacy surprise.

Two platform facts worth recording, because both cost real time to find:

* On Windows, the classic "Stereo Mix" / "Стерео микшер" device is a *WDM-KS*
   endpoint.  PortAudio refuses to open WDM-KS devices in blocking mode
   (``Blocking API not supported yet``), so a device that looks perfect in the
   control panel is unusable from here.  It is deliberately not in the ladder.
* ``soundcard`` calls the binary form of ``numpy.fromstring``, which NumPy 2
   removed.  The compatibility shim below is applied to *soundcard's* module
   namespace only, so nothing else in the process sees a patched NumPy.
"""
from __future__ import annotations

import asyncio
import itertools
import logging
import queue
import sys
import threading
import time
from fractions import Fraction
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("finet.loopback")

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None  # type: ignore

from finet.network.webrtc.session import (
    AUDIO_IO_AVAILABLE,
    AudioFrame,
    MediaStreamError,
    MediaStreamTrack,
    sd,
)

#: Names that mark a capture endpoint as "the sound this machine is playing".
#: WASAPI uses "Loopback"; PulseAudio uses "<sink>.monitor"; the rest are the
#: Windows "Stereo Mix" family under their various localised names.
_LOOPBACK_HINTS = (
    "loopback",
    ".monitor",
    "monitor of",
    "stereo mix",
    "стерео микшер",
    "stereomix",
    "what u hear",
    "wave out mix",
)

_soundcard_lock = threading.Lock()
_soundcard_ready: Optional[bool] = None


# ── backend 1: soundcard (WASAPI) ────────────────────────────────────────────
def _load_soundcard():
    """Import ``soundcard`` and repair it for NumPy >= 2.

    Returns the module, or ``None`` when it is missing or unusable.  The result
    is cached: the shim only needs installing once, and the import is not free.
    """
    global _soundcard_ready
    with _soundcard_lock:
        if _soundcard_ready is False:
            return None
        # ``soundcard.mediafoundation`` is a Windows-only backend.  Elsewhere
        # the PortAudio ladder below already finds PulseAudio ``<sink>.monitor``
        # devices, and macOS simply has no loopback endpoint to offer.
        if sys.platform != "win32":
            _soundcard_ready = False
            return None
        try:
            import soundcard
            import soundcard.mediafoundation as mediafoundation
        except Exception as exc:
            logger.info("soundcard unavailable: %s", exc)
            _soundcard_ready = False
            return None
        if np is not None:
            mediafoundation.numpy = _NumpyCompat()
            logger.info("Applied the NumPy 2 compatibility shim to soundcard")
        _install_propvariant_fix(mediafoundation)
        _soundcard_ready = True
        return soundcard


class _NumpyCompat:
    """NumPy >= 2 removed the binary form of ``fromstring``.

    The trap is that ``np.fromstring`` still *exists* in NumPy 2 — it just
    raises ``ValueError`` the moment it is used in binary mode.  So this cannot
    be installed conditionally on the attribute being missing; it has to be
    installed unconditionally, and it has to keep the text mode working in case
    anything else in soundcard ever uses it.

    Only ``soundcard``'s own module namespace sees this object, so nothing else
    in the process runs against a patched NumPy.
    """

    def __getattr__(self, name: str):
        return getattr(np, name)

    @staticmethod
    def fromstring(data, dtype=None, count=-1, sep="", **kwargs):
        if sep:
            return np.fromstring(data, dtype=dtype, count=count, sep=sep)
        try:
            # Zero-copy: the WASAPI buffer already supports the protocol.
            return np.frombuffer(data, dtype=dtype, count=count)
        except (TypeError, ValueError):
            return np.frombuffer(bytes(data), dtype=dtype, count=count)


def _install_propvariant_fix(mediafoundation) -> None:
    """Allocate ``soundcard``'s PROPVARIANT at the size Windows writes.

    ``mediafoundation.py.h`` models the variant's union as a single pointer, so
    cffi computes ``sizeof(PROPVARIANT)`` as 16 bytes; the real structure is 24
    (an eight-byte header plus a sixteen-byte union).  ``GetValue`` writes the
    native shape, so every property read — the default speaker's name, each
    loopback endpoint's name — runs eight bytes past a ``CoTaskMemAlloc`` block.
    The COM heap absorbs that quietly and the damage surfaces later as an access
    violation in whatever unrelated allocation now shares the block: the reports
    pointed at Qt text layout, combo-box relayout and the crypto KDF, never at
    audio.  Same field offsets as soundcard expects, real size for the rest.
    """
    ffi = mediafoundation._ffi
    ole32 = mediafoundation._ole32

    class _PropVariant:
        _SIZE = 24  # sizeof(PROPVARIANT) on x86 and x64 alike

        def __init__(self):
            self.ptr = ffi.cast("PROPVARIANT *", ole32.CoTaskMemAlloc(self._SIZE))

        def __del__(self):
            if self.ptr:
                ole32.PropVariantClear(self.ptr)
                ole32.CoTaskMemFree(self.ptr)
                self.ptr = None

    mediafoundation._PropVariant = _PropVariant
    logger.info("Allocated soundcard PROPVARIANTs at the Windows ABI size")


class _SoundcardLoopback:
    """Loopback reader backed by ``soundcard``'s WASAPI recorder."""

    def __init__(self, microphone, samplerate: int, channels: int) -> None:
        self.name = str(getattr(microphone, "name", "") or "")
        self.samplerate = int(samplerate)
        self.channels = int(channels)
        self._recorder = microphone.recorder(samplerate=samplerate, channels=channels)
        self._recorder.__enter__()

    def read(self, frames: int):
        data = self._recorder.record(numframes=int(frames))
        return np.asarray(data, dtype=np.float32)

    def close(self) -> None:
        try:
            self._recorder.__exit__(None, None, None)
        except Exception:
            pass


def _open_soundcard(samplerate: int, channels: int):
    soundcard = _load_soundcard()
    if soundcard is None or np is None:
        return None
    try:
        speaker = soundcard.default_speaker()
    except Exception as exc:
        logger.info("No default output device: %s", exc)
        return None
    try:
        # Resolving *by the default speaker's name* is what makes this capture
        # the sound the user actually hears.  Picking any loopback would just
        # as happily record a different, silent endpoint.
        microphone = soundcard.get_microphone(id=str(speaker.name), include_loopback=True)
    except Exception as exc:
        logger.info("No loopback endpoint for %s: %s", speaker, exc)
        return None
    if microphone is None:
        return None
    want = max(1, min(int(channels), int(getattr(microphone, "channels", 2) or 2)))
    for rate in (samplerate, 48000, 44100):
        try:
            return _SoundcardLoopback(microphone, rate, want)
        except Exception as exc:
            logger.debug("Loopback refused %s Hz: %s", rate, exc)
    return None


# ── backend 2: a PortAudio loopback input device ─────────────────────────────
def find_loopback_device() -> Optional[int]:
    """Input device index carrying the machine's own playback, if any.

    Matching against the default *output* name is what keeps the loopback of
    the right endpoint from losing to the loopback of an unused one.
    """
    if sd is None:
        return None
    try:
        devices = list(sd.query_devices())
    except Exception as exc:
        logger.debug("Could not enumerate audio devices: %s", exc)
        return None
    default_out = ""
    try:
        default_out = str(sd.query_devices(kind="output").get("name", "") or "")
    except Exception:
        pass
    candidates: List[Tuple[int, str]] = []
    for index, dev in enumerate(devices):
        try:
            if int(dev.get("max_input_channels", 0) or 0) <= 0:
                continue
        except Exception:
            continue
        name = str(dev.get("name", "") or "")
        low = name.lower()
        if not any(hint in low for hint in _LOOPBACK_HINTS):
            continue
        candidates.append((index, name))
    if not candidates:
        return None
    if default_out:
        base = default_out.lower().split(" (")[0].strip()
        if base:
            for index, name in candidates:
                if base in name.lower():
                    return index
    return candidates[0][0]


class _PortAudioLoopback:
    """Loopback reader backed by a PortAudio input device (PulseAudio monitor)."""

    def __init__(self, device: int, samplerate: int, channels: int) -> None:
        assert sd is not None
        self.name = str(sd.query_devices(device).get("name", "") or "")
        self.samplerate = int(samplerate)
        self.channels = int(channels)
        self._stream = sd.InputStream(
            device=device,
            samplerate=samplerate,
            channels=channels,
            dtype="int16",
            blocksize=480,
        )
        self._stream.start()

    def read(self, frames: int):
        data, _overflow = self._stream.read(int(frames))
        return data.astype(np.float32) / 32768.0

    def close(self) -> None:
        try:
            self._stream.stop()
            self._stream.close()
        except Exception:
            pass


def _open_portaudio(samplerate: int, channels: int):
    device = find_loopback_device()
    if device is None or sd is None:
        return None
    try:
        info = sd.query_devices(device)
    except Exception:
        return None
    want = max(1, min(int(channels), int(info.get("max_input_channels", 1) or 1)))
    for rate in (samplerate, int(info.get("default_samplerate", 0) or 0), 48000, 44100):
        if not rate:
            continue
        try:
            return _PortAudioLoopback(device, int(rate), want)
        except Exception as exc:
            logger.debug("Loopback device %s refused %s Hz: %s", device, rate, exc)
    return None


# ── public surface ───────────────────────────────────────────────────────────
def _open_here(samplerate: int, channels: int):
    """Open a reader.  Runs on the audio thread and nowhere else."""
    reader = _open_soundcard(samplerate, channels)
    if reader is not None:
        return reader
    return _open_portaudio(samplerate, channels)


def open_loopback(samplerate: int = 48000, channels: int = 2):
    """Best available system-audio reader, or ``None`` when there is none.

    The device is opened on the audio thread, never on the caller's: a WASAPI
    recorder is a COM object and belongs to the apartment that created it.
    Opening it on the Qt thread and reading it from the pump thread is exactly
    the cross-apartment use that produced the native access violations — the
    process died inside a driver, with no Python frame anywhere near audio.
    What comes back is a proxy that forwards every read to that one thread.
    """
    if np is None or not AUDIO_IO_AVAILABLE:
        return None
    if threading.current_thread().name == _STATUS_THREAD_NAME:
        reader = _open_here(int(samplerate), int(channels))
        return reader
    reply = _audio_job(
        "open", samplerate=int(samplerate), channels=int(channels), timeout=_OPEN_TIMEOUT
    )
    if not isinstance(reply, dict) or not reply.get("ok"):
        return None
    return _LoopbackProxy(reply)


def _soundcard_loopback_microphone(soundcard):
    """The loopback endpoint of the default speaker, without opening it.

    ``all_microphones`` only reads WASAPI endpoint properties; it creates no
    audio client.  That matters: opening and closing a recorder just to answer
    "is system audio supported?" crashed the whole process on some drivers
    (the sign-in ``DeviceProbe`` asks this every launch), so availability is
    decided by enumeration and the device is opened only when it is used.
    """
    try:
        speaker = soundcard.default_speaker()
        speaker_name = str(getattr(speaker, "name", "") or "")
        if not speaker_name:
            return None
        for microphone in soundcard.all_microphones(include_loopback=True):
            if not bool(getattr(microphone, "isloopback", False)):
                continue
            if str(getattr(microphone, "name", "") or "") == speaker_name:
                return microphone
    except Exception as exc:  # noqa: BLE001 - an absent endpoint is normal
        logger.debug("WASAPI loopback enumeration failed: %s", exc)
    return None


#: Name of the one thread allowed to touch WASAPI at all: enumeration, opening
#: a recorder and reading frames.  Everything below exists because COM objects
#: are apartment-affine — see :func:`_status_worker`.
_STATUS_THREAD_NAME = "finet-audio-status"
#: How long a caller waits for an enumeration before giving up.  The probe runs
#: behind a picker that already says "checking devices", so a wedged driver
#: costs a note there, not a frozen client.
_STATUS_TIMEOUT = 4.0
#: Opening a device costs a driver round-trip; a read costs one audio period.
_OPEN_TIMEOUT = 6.0
_READ_TIMEOUT = 3.0
#: Reads jump the queue: a probe that enumerates for 200 ms must not add that
#: 200 ms to every frame, or the call turns into a stutter.
_PRIORITY = {"read": 0, "close": 1, "open": 2}
_status_jobs: "queue.PriorityQueue" = queue.PriorityQueue()
_job_seq = itertools.count()
_status_thread: Optional[threading.Thread] = None
_status_thread_lock = threading.Lock()
#: The recorder the worker currently owns, and its token, so a proxy that is
#: superseded cannot close its replacement.
_current_reader = None
_current_token = 0


def _unavailable(reason: str) -> Dict[str, Any]:
    return {"available": False, "backend": "", "device": "", "reason": reason}


def _probe_status() -> Dict[str, Any]:
    """The actual enumeration.  Must run on ``_status_thread`` only."""
    if np is None or not AUDIO_IO_AVAILABLE:
        return _unavailable("no-audio-stack")
    soundcard = _load_soundcard()
    if soundcard is not None:
        microphone = _soundcard_loopback_microphone(soundcard)
        if microphone is not None:
            return {
                "available": True,
                "backend": "soundcard",
                "device": str(getattr(microphone, "name", "") or ""),
                "reason": "",
            }
    device = find_loopback_device()
    if device is not None:
        name = ""
        try:
            if sd is not None:
                name = str(sd.query_devices(device).get("name", "") or "")
        except Exception:
            pass
        return {
            "available": True,
            "backend": "portaudio",
            "device": name,
            "reason": "",
        }
    return _unavailable("no-loopback-endpoint")


def _status_worker() -> None:
    # soundcard initialises COM in the apartment of whichever thread imports
    # it, and its module-level ``_com`` is shared from then on.  A fresh probe
    # thread per picker therefore created WASAPI objects in an apartment that
    # died with that thread; the leftovers were released later on the GUI
    # thread, which is a native access violation no Python handler can see
    # (the "screen demonstration kills the whole client" report).  One worker
    # lives for the process, so every enumeration stays in one live apartment.
    #
    # The same rule then applies to the *device*: opening a recorder on the Qt
    # thread and reading it from the pump thread is the same violation with a
    # longer fuse.  So this thread owns the recorder too, and reads arrive here
    # as jobs.  Python never sees the fault that used to follow.
    global _current_reader, _current_token
    if "soundcard" in sys.modules:
        _co_initialize()
    while True:
        entry = _status_jobs.get()
        if entry is None:
            _close_quietly(_current_reader)
            _current_reader = None
            return
        _priority, _seq, job = entry
        kind = job.get("kind") or "probe"
        try:
            if kind == "open":
                _close_quietly(_current_reader)
                _current_reader = None
                reader = _open_here(int(job["samplerate"]), int(job["channels"]))
                if reader is None:
                    job["result"] = {"ok": False}
                else:
                    _current_token += 1
                    _current_reader = reader
                    job["result"] = {
                        "ok": True,
                        "token": _current_token,
                        "name": str(getattr(reader, "name", "") or ""),
                        "samplerate": int(getattr(reader, "samplerate", job["samplerate"])),
                        "channels": int(getattr(reader, "channels", job["channels"])),
                    }
            elif kind == "read":
                if _current_reader is None:
                    job["result"] = None
                else:
                    job["result"] = _current_reader.read(int(job["frames"]))
            elif kind == "close":
                if job.get("token") in (None, _current_token):
                    _close_quietly(_current_reader)
                    _current_reader = None
                job["result"] = True
            else:
                job["result"] = _probe_status()
        except Exception:  # noqa: BLE001 - the caller gets "unavailable"
            logger.debug("System audio job %r failed", kind, exc_info=True)
            job["result"] = {"ok": False} if kind == "open" else None
        finally:
            job["done"].set()


def _co_initialize() -> None:
    """Join this thread to the COM apartment, if soundcard is already loaded.

    When soundcard has not been imported yet it initialises COM itself on the
    importing thread, and calling CoInitializeEx first would make its own call
    fail with S_FALSE — so this runs only when the module is already in play.
    """
    if sys.platform != "win32":
        return
    try:
        import ctypes

        COINIT_MULTITHREADED = 0x0
        ctypes.windll.ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    except Exception:  # noqa: BLE001 - a failed join only disables the probe
        logger.debug("COM init for the audio probe failed", exc_info=True)


def _status_worker_thread() -> threading.Thread:
    global _status_thread
    with _status_thread_lock:
        if _status_thread is None or not _status_thread.is_alive():
            _status_thread = threading.Thread(
                target=_status_worker, name=_STATUS_THREAD_NAME, daemon=True
            )
            _status_thread.start()
        return _status_thread


def _close_quietly(reader) -> None:
    if reader is None:
        return
    try:
        reader.close()
    except Exception:  # noqa: BLE001 - a dead driver is not our problem
        logger.debug("Closing the loopback device failed", exc_info=True)


def _audio_job(kind: str, timeout: float = _READ_TIMEOUT, **fields):
    """Run one job on the audio thread and wait for its result.

    ``None`` on any failure — a missing device, a wedged driver or a timeout
    all mean the same thing to the caller: no audio.  Nothing here raises,
    because it is called from the pump thread and from the Qt thread.
    """
    job: Dict[str, Any] = {"kind": kind, "done": threading.Event(), "result": None}
    job.update(fields)
    try:
        _status_worker_thread()
        _status_jobs.put((_PRIORITY.get(kind, 3), next(_job_seq), job))
        if not job["done"].wait(timeout):
            logger.warning("System audio %s timed out after %.0f s", kind, timeout)
            return None
    except Exception:  # noqa: BLE001 - audio must never break the caller
        logger.debug("System audio %s could not be scheduled", kind, exc_info=True)
        return None
    return job["result"]


class _LoopbackProxy:
    """A reader whose device lives on the audio thread.

    Handed out by :func:`open_loopback`.  It carries the device's name, rate
    and channel count so the track can describe itself without touching WASAPI,
    and forwards ``read``/``close`` as jobs.  Being a plain Python object, it is
    safe to garbage-collect on any thread: the recorder is closed by the worker.
    """

    def __init__(self, info: Dict[str, Any]) -> None:
        self.name = str(info.get("name") or "")
        self.samplerate = int(info.get("samplerate") or 48000)
        self.channels = int(info.get("channels") or 2)
        self._token = info.get("token")
        self._closed = False

    def read(self, frames: int):
        if self._closed:
            return None
        return _audio_job("read", frames=int(frames))

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        _audio_job("close", token=self._token)


def system_audio_status() -> Dict[str, Any]:
    """What the UI needs to explain whether "share with sound" can work.

    Enumeration only — never opens the device, and always on the same
    long-lived thread: COM apartments belong to threads, and enumerating from
    a thread that then exits corrupted native WASAPI state in the full client
    (see :func:`_status_worker`).  A real open happens in
    :func:`open_loopback` when the user actually shares sound; a listed
    endpoint that then refuses to open is still reported as a failure at that
    point, where it can be shown without taking the app down.
    """
    if threading.current_thread().name == _STATUS_THREAD_NAME:
        return _probe_status()
    result = _audio_job("probe", timeout=_STATUS_TIMEOUT)
    if not isinstance(result, dict):
        return _unavailable("probe-timeout" if result is None else "probe-failed")
    return result or _unavailable("probe-failed")


def system_audio_available() -> bool:
    """True when this machine can capture its own playback."""
    return bool(system_audio_status().get("available"))


def loopback_device_name() -> str:
    """Human-readable name of the system-audio endpoint, or ``""``."""
    status = system_audio_status()
    return str(status.get("device") or "") if status.get("available") else ""


class SystemAudioTrack(MediaStreamTrack):  # type: ignore[misc]
    """aiortc audio track carrying the machine's own playback.

    Reads on a dedicated thread: both backends are blocking, and an audio
    device that has stopped producing samples must never be able to stall the
    asyncio loop that is also carrying the call's signalling.

    The pump thread starts on the first :meth:`recv` rather than in the
    constructor, so it can capture the *running* event loop.  Building the
    track happens on the Qt thread, where there is no running loop to capture.
    """

    kind = "audio"

    def __init__(self, reader, samplerate: int = 48000, frame_samples: int = 960) -> None:
        super().__init__()
        if np is None or AudioFrame is None:
            raise RuntimeError("numpy and av are required for system audio")
        self._reader = reader
        self.sample_rate = int(samplerate)
        self.channels = int(getattr(reader, "channels", 2) or 2)
        self.frame_samples = int(frame_samples)
        self._queue: Optional[asyncio.Queue] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._pts = 0
        self.muted = False

    def _start_pump(self) -> None:
        if self._thread is not None:
            return
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._queue = asyncio.Queue(maxsize=8)
        self._thread = threading.Thread(
            target=self._pump, name="finet-system-audio", daemon=True
        )
        self._thread.start()

    def _pump(self) -> None:
        assert self._queue is not None
        try:
            while not self._stop.is_set():
                if getattr(self._reader, "_closed", False):
                    break
                try:
                    data = self._reader.read(self.frame_samples)
                except Exception as exc:
                    logger.info("System audio capture stopped: %s", exc)
                    break
                if data is None or not len(data):
                    time.sleep(0.02)
                    continue
                loop = self._loop
                if loop is None or loop.is_closed():
                    break
                try:
                    loop.call_soon_threadsafe(self._push, data)
                except RuntimeError:
                    break
        finally:
            self._signal_end()

    def _signal_end(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed() or self._queue is None:
            return
        try:
            loop.call_soon_threadsafe(self._push, None)
        except RuntimeError:
            pass

    def _push(self, data) -> None:
        if self._queue is None:
            return
        # A backlog of audio is worse than a gap: it turns into permanent
        # latency.  Dropping the oldest frame keeps playback near live.
        if self._queue.full():
            try:
                self._queue.get_nowait()
            except Exception:
                pass
        try:
            self._queue.put_nowait(data)
        except Exception:
            pass

    async def recv(self):
        if self.readyState == "ended":
            raise MediaStreamError
        self._start_pump()
        if self._queue is None:
            raise MediaStreamError
        data = await self._queue.get()
        if data is None or self.readyState == "ended":
            raise MediaStreamError
        if self.muted:
            data = np.zeros_like(data)
        # PyAV wants packed s16 audio as shape (1, samples * channels).
        pcm = np.clip(data, -1.0, 1.0)
        pcm = (pcm * 32767.0).astype(np.int16)
        if pcm.ndim == 1:
            pcm = pcm.reshape(-1, 1)
        n_samples = pcm.shape[0]
        pcm = np.ascontiguousarray(pcm[:, : self.channels]).reshape(1, -1)
        frame = AudioFrame.from_ndarray(
            pcm, format="s16", layout="mono" if self.channels == 1 else "stereo"
        )
        frame.sample_rate = self.sample_rate
        frame.pts = self._pts
        frame.time_base = Fraction(1, self.sample_rate)
        self._pts += n_samples
        return frame

    def stop(self) -> None:
        self._stop.set()
        try:
            self._reader.close()
        except Exception:
            pass
        self._signal_end()
        super().stop()


def make_system_audio_track(samplerate: int = 48000):
    """Convenience factory: an open reader wrapped in a track, or ``None``."""
    reader = open_loopback(samplerate=samplerate)
    if reader is None:
        return None
    try:
        return SystemAudioTrack(reader, samplerate=int(getattr(reader, "samplerate", samplerate)))
    except Exception as exc:
        logger.warning("System audio track unavailable: %s", exc)
        try:
            reader.close()
        except Exception:
            pass
        return None
