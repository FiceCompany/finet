"""Screen sharing: capture, transport, and host-side fan-out.

Three problems live here, and they are kept apart on purpose:

* **Capture.**  Qt can only be touched from the GUI thread, while aiortc pulls
  frames from the asyncio thread.  :class:`ScreenCaptureSource` is a one-slot
  buffer between them: the GUI thread publishes the newest frame, the track
  reads whatever is there.  Dropping stale frames is correct for a screen
  share — a stream that falls behind should skip ahead, never replay history.

* **Transport.**  :class:`ScreenVideoTrack` is an ordinary aiortc video track,
  so the pixels travel as a real WebRTC video stream.  Nothing about a screen
  frame ever goes through the JSON relay.

* **Fan-out.**  :class:`ScreenRelay` is why screen sharing is routed through
  the host server rather than peer-to-peer.  A viewer then only has to reach
  the one address it already connected to, so a broadcaster behind a router
  that refuses inbound connections is still watchable.  ``MediaRelay``
  forwards packets without decoding them, so the host pays bandwidth per
  viewer but almost no CPU per frame.

System audio is captured by :mod:`finet.network.webrtc.loopback`, which owns
the platform-specific backend ladder; this module stays about pixels.
"""
from __future__ import annotations

import asyncio
import logging
import sys
import threading
import time
from fractions import Fraction
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("finet.screen")

try:
    import numpy as np
except ImportError:  # pragma: no cover - numpy is a hard dependency in practice
    np = None  # type: ignore

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

from finet.network.webrtc.session import (
    AIORTC_AVAILABLE,
    MediaRelay,
    MediaStreamError,
    VIDEO_IO_AVAILABLE,
    VideoFrame,
    VideoStreamTrack,
)

#: Screens are far wider than they need to be for a chat window, and the host
#: pays for every viewer.  Scaling to this width is the single biggest lever on
#: bandwidth *and* on CPU: every frame is encoded in software, once per viewer
#: on the host, and 1280 wide is ~40% fewer pixels than the old 1600.
MAX_CAPTURE_WIDTH = 1280
#: Screen content is mostly static, so a low frame rate costs little visually
#: and a great deal in bandwidth.  Twelve is smooth enough for reading,
#: scrolling and video playback without turning the relay into a space heater.
DEFAULT_CAPTURE_FPS = 12


def screen_capture_available() -> bool:
    """True when the local stack can actually publish a screen track."""
    return bool(AIORTC_AVAILABLE and VIDEO_IO_AVAILABLE and np is not None)


# ── capture ──────────────────────────────────────────────────────────────────
class ScreenCaptureSource:
    """One-slot buffer between the GUI grabber and the WebRTC track.

    Deliberately not a queue.  A screen share has no value in old frames: if
    the consumer is slow, the right answer is to send the *current* screen, not
    to work through a backlog of everything that has happened since.
    """

    def __init__(self, max_width: int = MAX_CAPTURE_WIDTH) -> None:
        self.max_width = max(160, int(max_width))
        self._lock = threading.Lock()
        self._frame = None
        self._seq = 0
        self._published = 0
        self._closed = False

    @property
    def size(self) -> Tuple[int, int]:
        with self._lock:
            frame = self._frame
        if frame is None:
            return (0, 0)
        return (int(frame.shape[1]), int(frame.shape[0]))

    def scale_to_width(self, width: int) -> int:
        """Target width for a grab of ``width`` pixels, preserving aspect."""
        if width <= 0:
            return 0
        return min(int(width), self.max_width)

    def publish(self, frame, *, owned: bool = False) -> None:
        """Hand the newest captured frame over.  Callable from any thread.

        The array is copied unless the caller hands over a buffer it will never
        touch again (``owned``): a frame sliced out of a ``QImage`` is a view
        into memory Qt frees as soon as the grab function returns, and a video
        track reading it a moment later would be reading freed pixels.
        """
        if self._closed or frame is None or np is None:
            return
        arr = np.asarray(frame)
        if arr.ndim != 3 or arr.shape[2] != 3 or arr.dtype != np.uint8:
            return
        if owned and arr.flags["C_CONTIGUOUS"] and arr.flags["OWNDATA"]:
            stored = arr
        else:
            # ``ascontiguousarray`` is not enough here: for an already
            # contiguous input it returns the very same object, so the source
            # would end up holding the caller's buffer.  The copy has to be
            # unconditional, and it has to force C order because the frame we
            # are handed is a stride-sliced view of the QImage.
            stored = np.array(arr, dtype=np.uint8, order="C", copy=True)
        with self._lock:
            self._frame = stored
            self._seq += 1
            self._published += 1

    def latest(self):
        """Newest frame, or ``None`` before the first grab.  Never blocks."""
        with self._lock:
            return self._frame

    @property
    def frames_published(self) -> int:
        with self._lock:
            return self._published

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._frame = None


class ScreenVideoTrack(VideoStreamTrack):  # type: ignore[misc]
    """aiortc video track fed by a :class:`ScreenCaptureSource`.

    Pacing is derived from a start timestamp rather than from the capture
    rate, so a slow grabber produces a low-frame-rate stream instead of a
    stream whose timestamps drift and make the receiver buffer forever.
    """

    kind = "video"

    def __init__(
        self,
        source: ScreenCaptureSource,
        fps: int = DEFAULT_CAPTURE_FPS,
        on_first_frame: Optional[Callable[[int, int], None]] = None,
        on_quality_changed: Optional[Callable[[bool], None]] = None,
    ) -> None:
        super().__init__()
        if not screen_capture_available():
            raise RuntimeError("aiortc, av and numpy are required for screen sharing")
        self._source = source
        self._fps = max(1, int(fps))
        self._pts = 0
        self._started_at: Optional[float] = None
        self._blank = None
        self._on_first_frame = on_first_frame
        self._on_quality_changed = on_quality_changed
        self._announced = False
        self._degraded = False
        self._scale = 1.0
        self._slow_streak = 0
        self._good_streak = 0
        self._last_frame_at: Optional[float] = None

    def _update_adaptive_quality(self, now: float) -> None:
        if self._last_frame_at is None:
            self._last_frame_at = now
            return
        dt = now - self._last_frame_at
        self._last_frame_at = now
        target = 1.0 / max(1, self._fps)
        if dt > target * 1.8:
            self._slow_streak += 1
            self._good_streak = 0
            if self._slow_streak >= 6 and not self._degraded:
                self._degraded = True
                self._scale = 0.5
                if self._on_quality_changed:
                    try:
                        self._on_quality_changed(True)
                    except Exception:
                        pass
        else:
            self._good_streak += 1
            if dt <= target * 1.3:
                self._slow_streak = max(0, self._slow_streak - 1)
            if self._degraded and self._good_streak >= 15:
                self._degraded = False
                self._scale = 1.0
                self._slow_streak = 0
                if self._on_quality_changed:
                    try:
                        self._on_quality_changed(False)
                    except Exception:
                        pass

    async def recv(self):
        if np is None or VideoFrame is None:
            raise MediaStreamError
        if self.readyState == "ended":
            raise MediaStreamError
        if self._started_at is None:
            self._started_at = time.monotonic()
            self._pts = 0
        self._pts += 1
        # Adaptive cadence drops effective rate when links or CPU fall behind.
        step_fps = max(4, self._fps // 2) if self._degraded and self._fps > 6 else self._fps
        delay = self._started_at + self._pts / step_fps - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self._update_adaptive_quality(time.monotonic())
        frame = self._source.latest()
        if frame is None:
            if self._blank is None:
                self._blank = np.zeros((360, 640, 3), dtype=np.uint8)
            frame = self._blank
        else:
            if not self._announced and self._on_first_frame:
                self._announced = True
                try:
                    self._on_first_frame(int(frame.shape[1]), int(frame.shape[0]))
                except Exception:
                    pass
            if self._scale < 0.99 and frame.shape[0] >= 120 and frame.shape[1] >= 120:
                frame = frame[::2, ::2]
        video = VideoFrame.from_ndarray(np.ascontiguousarray(frame), format="rgb24")
        video.pts = self._pts
        video.time_base = Fraction(1, step_fps)
        return video

    def stop(self) -> None:
        try:
            self._source.close()
        except Exception:
            pass
        super().stop()


class VideoFramePump:
    """Drains a remote video track into a callback, newest frame at a time.

    A viewer cannot use the track directly: ``recv`` has to be driven from an
    async task, and Qt cannot be touched from that task.  The pump therefore
    does the awaiting and hands plain RGB arrays to a callback, which the
    caller is free to marshal onto the GUI thread.

    ``start`` and ``close`` are safe to call from any thread.  Both hop onto the
    network loop rather than touching an asyncio Task from outside it, because
    ``Task.cancel`` is not thread-safe and cancelling one from the GUI thread
    is a race that shows up as a task that never dies.
    """

    def __init__(
        self,
        track,
        on_frame: Callable[[Any], None],
        on_closed: Optional[Callable[[], None]] = None,
        max_width: int = 0,
    ) -> None:
        self.track = track
        self.on_frame = on_frame
        self.on_closed = on_closed
        #: Frames wider than this are scaled down during the colour conversion,
        #: which costs nothing extra there and saves the GUI a full-size copy.
        self.max_width = max(0, int(max_width or 0))
        self._task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._closed = False
        self.frames = 0
        self.dropped = 0

    def start(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        if self._task is not None or self._closed:
            return
        if loop is None:
            self._task = asyncio.ensure_future(self._run())
            return
        self._loop = loop
        loop.call_soon_threadsafe(self._create_task)

    def _create_task(self) -> None:
        if self._closed or self._task is not None:
            return
        self._task = asyncio.ensure_future(self._run())

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        try:
            while not self._closed:
                frame = await self.track.recv()
                frame, skipped = _skip_to_newest(self.track, frame)
                self.dropped += skipped
                if self._closed:
                    break
                # The conversion runs on a worker thread.  This loop is the
                # network loop: every millisecond spent converting pixels here
                # delayed every packet of every room, and a decoder that fell
                # behind made the picture lag further and further.
                arr = await loop.run_in_executor(None, _video_frame_to_rgb, frame, self.max_width)
                if arr is None or self._closed:
                    continue
                self.frames += 1
                try:
                    self.on_frame(arr)
                except Exception as exc:
                    logger.debug("Video frame consumer failed: %s", exc)
        except (MediaStreamError, asyncio.CancelledError):
            pass
        except Exception as exc:
            logger.info("Video pump stopped: %s", exc)
        finally:
            if not self._closed and self.on_closed:
                try:
                    self.on_closed()
                except Exception:
                    pass

    def close(self, loop: Optional[asyncio.AbstractEventLoop] = None) -> None:
        self._closed = True
        task, self._task = self._task, None
        if task is None:
            return
        target_loop = loop or self._loop
        try:
            if target_loop is not None and not target_loop.is_closed():
                target_loop.call_soon_threadsafe(task.cancel)
            else:
                task.cancel()
        except Exception:
            pass


def _skip_to_newest(track, frame):
    """Drop decoded frames that are already stale; returns ``(frame, skipped)``.

    aiortc hands decoded video to an unbounded queue on the remote track.  A
    viewer that is slower than the stream for a while used to work through that
    backlog frame by frame, so the picture fell further and further behind —
    the "the demo lags more the longer you watch" report.  A live share has no
    use for old frames: everything queued behind the newest one is discarded.
    """
    queue = getattr(track, "_queue", None)
    if not isinstance(queue, asyncio.Queue):
        return frame, 0
    skipped = 0
    while True:
        try:
            newer = queue.get_nowait()
        except asyncio.QueueEmpty:
            return frame, skipped
        if newer is None:
            # End of stream: leave the marker for the next ``recv``.
            queue.put_nowait(None)
            return frame, skipped
        frame = newer
        skipped += 1


def _fit_width(width: int, height: int, max_width: int) -> Tuple[int, int]:
    """Even-sized ``(w, h)`` no wider than ``max_width``, keeping the aspect."""
    if not max_width or width <= max_width:
        return width, height
    scaled_h = max(2, int(round(height * max_width / float(width))))
    return max_width - (max_width % 2), scaled_h - (scaled_h % 2)


def _video_frame_to_rgb(frame, max_width: int = 0):
    """Decoded aiortc video frame -> contiguous ``(h, w, 3)`` uint8 RGB.

    ``to_ndarray`` honours the frame's own pixel format, so the conversion is
    driven by ``frame.format.name`` rather than assumed.  Getting this wrong is
    the classic "everything is blue" or "the image is sheared" bug, and it only
    shows up on whichever machine negotiated the other format.  When
    ``max_width`` is set, the scaling happens inside the same conversion.
    """
    if np is None:
        return None
    fmt = ""
    try:
        fmt = str(frame.format.name)
    except Exception:
        fmt = ""
    try:
        width, height = int(frame.width), int(frame.height)
    except Exception:
        width = height = 0
    target_w, target_h = _fit_width(width, height, max_width) if width and height else (width, height)
    scaling = (target_w, target_h) != (width, height)
    # Planar/encoded formats must be converted by the frame itself *before* any
    # shape juggling.  aiortc hands back the raw planes for yuv420p, which is a
    # single 2-D array the width of one plane and 1.5x the height — stacking it
    # into three channels (the old order of operations) produced a squashed
    # black-and-white image, which is exactly the "the share is monochrome"
    # report.
    if scaling or (fmt and fmt not in ("rgb24", "rgb32", "rgba", "bgr24", "bgra", "argb")):
        try:
            arr = frame.reformat(width=target_w, height=target_h, format="rgb24").to_ndarray()
            if arr.dtype != np.uint8:
                arr = np.clip(arr, 0, 255).astype(np.uint8)
            return np.ascontiguousarray(arr)
        except Exception:
            return None
    try:
        arr = frame.to_ndarray()
    except Exception:
        return None
    if arr.ndim == 2:
        arr = np.stack([arr] * 3, axis=-1)
    elif arr.ndim == 3 and arr.shape[2] == 4:
        # RGBA/ARGB/BGRA/RGB32: drop the alpha plane, then fix the channel order.
        if fmt == "argb":
            arr = arr[:, :, 1:4]
        else:
            arr = arr[:, :, :3]
    elif arr.ndim == 3 and arr.shape[0] in (3, 4) and arr.shape[2] != 3:
        # Planar layout that slipped through: (planes, h, w).
        try:
            arr = frame.reformat(width=frame.width, height=frame.height, format="rgb24").to_ndarray()
        except Exception:
            return None
    if arr.ndim == 3 and arr.shape[2] == 3 and fmt in ("bgr24", "bgra"):
        arr = arr[:, :, ::-1]
    if arr.dtype != np.uint8:
        arr = np.clip(arr, 0, 255).astype(np.uint8)
    return np.ascontiguousarray(arr)


# ── host-side fan-out ────────────────────────────────────────────────────────
class ScreenRelay:
    """Fans one broadcaster's tracks out to many viewers, without transcoding.

    ``MediaRelay`` is the whole trick: the first subscriber drives the source
    and everybody else is fed from the same decoded stream, so ten viewers cost
    one decode, not ten.  The host still pays one upload per viewer — that is
    the honest price of routing media through a server instead of a mesh.
    """

    def __init__(self) -> None:
        if MediaRelay is None:
            raise RuntimeError("aiortc is required to relay a screen share")
        self._relay = MediaRelay()
        self.video = None
        self.audio: Dict[str, Any] = {}
        self.viewers = 0

    def attach_video(self, track) -> None:
        self.video = track

    def attach_audio(self, label: str, track) -> None:
        self.audio[str(label)] = track

    @property
    def ready(self) -> bool:
        return self.video is not None

    def subscribe_video(self):
        if self.video is None:
            raise RuntimeError("no video to relay yet")
        # Unbuffered: a subscriber always gets the newest frame.  The default
        # buffered relay queues every frame without limit, so a viewer whose
        # encoder was slower than the stream accumulated latency and memory for
        # as long as it watched — lag first, then the host ran out of memory.
        return self._relay.subscribe(self.video, buffered=False)

    def subscribe_audio(self, label: str):
        track = self.audio.get(str(label))
        if track is None:
            raise RuntimeError(f"no {label} audio to relay")
        return self._relay.subscribe(track)

    def describe(self) -> Dict[str, Any]:
        return {"video": self.video is not None, "audio": sorted(self.audio), "viewers": self.viewers}


# ── platform discovery ───────────────────────────────────────────────────────
# Windows style bits used to filter the window list down to real, switchable
# top-level windows.
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_APPWINDOW = 0x00040000
_GW_OWNER = 4


#: ``PrintWindow`` flag: make the window render its full content (not just the
#: visible part) even when it is occluded or minimised.
_PW_RENDERFULLCONTENT = 0x00000002


def window_geometry(hwnd: int) -> Optional[Tuple[int, int, int, int]]:
    """``(left, top, width, height)`` of a window, or ``None``.

    Used to pick the right monitor when falling back to a screen blit: grabbing
    from the primary screen always returns the wrong rectangle for a window that
    lives on a second display.
    """
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        rect = wintypes.RECT()
        if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            return None
        return (int(rect.left), int(rect.top),
                int(rect.right - rect.left), int(rect.bottom - rect.top))
    except Exception:  # noqa: BLE001 - best effort
        return None


if sys.platform == "win32":
    class _BITMAPINFOHEADER(ctypes.Structure):
        """``BITMAPINFOHEADER`` for :func:`capture_window`.

        At module scope on purpose: ``GetDIBits`` needs its ``argtypes`` to name
        this type, and without argtypes ctypes raises ``OverflowError: int too
        long to convert`` for a sign-extended GDI handle — an error that a broad
        ``except`` turns into "capture is not available" rather than the bug it is.
        """

        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]
else:  # pragma: no cover - the GDI capture path is Windows-only
    _BITMAPINFOHEADER = None  # type: ignore[assignment]


def capture_window(hwnd: int):
    """Capture a window's own pixels as ``(h, w, 3)`` uint8 RGB, or ``None``.

    ``QScreen.grabWindow`` copies from the *screen*, so a window that is partly
    covered, offscreen or on another monitor comes back wrong or blank — which
    is what "sharing a window shows the wrong thing" looks like.  ``PrintWindow``
    asks the window to draw itself into a bitmap instead, so the result is that
    window's own content no matter what is on top of it.

    Best-effort by design: any failure returns ``None`` and the caller falls
    back to the screen blit.
    """
    bgra = capture_window_bgra(hwnd)
    if bgra is None:
        return None
    return np.ascontiguousarray(bgra[:, :, 2::-1])


def capture_window_bgra(hwnd: int):
    """``capture_window``, but as an owned ``(h, w, 4)`` BGRA array."""
    if sys.platform != "win32" or np is None:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        # Without argtypes ctypes truncates 64-bit handles and coordinates,
        # which shows up as a blank capture rather than as an error.
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.GetWindowDC.argtypes = [wintypes.HWND]
        user32.GetWindowDC.restype = wintypes.HDC
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        user32.PrintWindow.restype = wintypes.BOOL
        gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteDC.argtypes = [wintypes.HDC]
        gdi32.GetDIBits.argtypes = [
            wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
            ctypes.c_void_p, ctypes.POINTER(_BITMAPINFOHEADER), wintypes.UINT,
        ]
        gdi32.GetDIBits.restype = ctypes.c_int

        rect = wintypes.RECT()
        if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            return None
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        if width <= 0 or height <= 0 or width > 20000 or height > 20000:
            return None

        window_dc = user32.GetWindowDC(wintypes.HWND(hwnd))
        if not window_dc:
            return None
        mem_dc = bitmap = prev = None
        try:
            mem_dc = gdi32.CreateCompatibleDC(window_dc)
            bitmap = gdi32.CreateCompatibleBitmap(window_dc, width, height)
            if not mem_dc or not bitmap:
                return None
            prev = gdi32.SelectObject(mem_dc, bitmap)
            if not user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, _PW_RENDERFULLCONTENT):
                return None

            header = _BITMAPINFOHEADER()
            header.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            header.biWidth = width
            header.biHeight = -height  # negative = top-down rows
            header.biPlanes = 1
            header.biBitCount = 32
            header.biCompression = 0  # BI_RGB

            buffer = ctypes.create_string_buffer(width * height * 4)
            if not gdi32.GetDIBits(
                mem_dc, bitmap, 0, height, buffer, ctypes.byref(header), 0
            ):
                return None
        finally:
            if mem_dc and prev:
                gdi32.SelectObject(mem_dc, prev)
            if bitmap:
                gdi32.DeleteObject(bitmap)
            if mem_dc:
                gdi32.DeleteDC(mem_dc)
            user32.ReleaseDC(wintypes.HWND(hwnd), window_dc)

        # BGRA, top-down.  A copy is mandatory: the buffer dies here.
        bgra = np.frombuffer(buffer, dtype=np.uint8, count=width * height * 4)
        return bgra.reshape(height, width, 4).copy()
    except Exception as exc:  # noqa: BLE001 - capture is best-effort
        logger.debug("PrintWindow capture failed: %s", exc)
        return None


def window_minimized(hwnd: int) -> bool:
    """True for a minimised (or vanished) window, which has nothing to show."""
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        user32 = ctypes.windll.user32
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.IsWindow.argtypes = [wintypes.HWND]
        user32.IsWindow.restype = wintypes.BOOL
        return (not user32.IsWindow(wintypes.HWND(hwnd))) or bool(user32.IsIconic(wintypes.HWND(hwnd)))
    except Exception:  # noqa: BLE001 - best effort
        return False


_SRCCOPY = 0x00CC0020
#: Include layered windows (tooltips, many modern apps); what Qt's grab uses.
_CAPTUREBLT = 0x40000000


class ScreenRectGrabber:
    """Copies desktop rectangles with GDI ``BitBlt``, for a capture thread.

    The device contexts and the bitmap are created once and reused while the
    size stays the same: allocating them per frame is most of the cost of a
    naive grab.  Everything is created, used and released on the thread that
    calls :meth:`grab` / :meth:`close`, and nothing here touches Qt — which is
    the point: Qt's own ``grabWindow`` must run on the GUI thread, and a 30 fps
    capture there froze the whole client while sharing.

    :meth:`grab` returns a *view* of an internal buffer; convert it (see
    :func:`bgra_to_rgb`) before the next grab.
    """

    def __init__(self) -> None:
        self._user32 = None
        self._gdi32 = None
        self._screen_dc = None
        self._mem_dc = None
        self._bitmap = None
        self._previous = None
        self._size = (0, 0)
        self._buffer = None
        self._header = None
        if sys.platform == "win32":
            self._bind()

    def _bind(self) -> None:
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        user32.GetDC.argtypes = [wintypes.HWND]
        user32.GetDC.restype = wintypes.HDC
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        gdi32.SelectObject.restype = wintypes.HGDIOBJ
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteDC.argtypes = [wintypes.HDC]
        gdi32.BitBlt.argtypes = [
            wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HDC, ctypes.c_int, ctypes.c_int, wintypes.DWORD,
        ]
        gdi32.BitBlt.restype = wintypes.BOOL
        gdi32.GetDIBits.argtypes = [
            wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
            ctypes.c_void_p, ctypes.POINTER(_BITMAPINFOHEADER), wintypes.UINT,
        ]
        gdi32.GetDIBits.restype = ctypes.c_int
        self._user32, self._gdi32 = user32, gdi32

    def _prepare(self, width: int, height: int) -> bool:
        if self._size == (width, height) and self._bitmap:
            return True
        self._release_bitmap()
        gdi32, user32 = self._gdi32, self._user32
        if self._screen_dc is None:
            self._screen_dc = user32.GetDC(None)
            if not self._screen_dc:
                self._screen_dc = None
                return False
        if self._mem_dc is None:
            self._mem_dc = gdi32.CreateCompatibleDC(self._screen_dc)
            if not self._mem_dc:
                self._mem_dc = None
                return False
        self._bitmap = gdi32.CreateCompatibleBitmap(self._screen_dc, width, height)
        if not self._bitmap:
            self._bitmap = None
            return False
        self._previous = gdi32.SelectObject(self._mem_dc, self._bitmap)
        header = _BITMAPINFOHEADER()
        header.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        header.biWidth = width
        header.biHeight = -height  # negative = top-down rows
        header.biPlanes = 1
        header.biBitCount = 32
        header.biCompression = 0  # BI_RGB
        self._header = header
        self._buffer = ctypes.create_string_buffer(width * height * 4)
        self._size = (width, height)
        return True

    def grab(self, left: int, top: int, width: int, height: int):
        """The rectangle as an ``(h, w, 4)`` BGRA view, or ``None``."""
        if self._gdi32 is None or np is None:
            return None
        width, height = int(width), int(height)
        if width <= 0 or height <= 0 or width > 20000 or height > 20000:
            return None
        try:
            if not self._prepare(width, height):
                return None
            if not self._gdi32.BitBlt(
                self._mem_dc, 0, 0, width, height, self._screen_dc,
                int(left), int(top), _SRCCOPY | _CAPTUREBLT,
            ):
                return None
            if not self._gdi32.GetDIBits(
                self._mem_dc, self._bitmap, 0, height, self._buffer,
                ctypes.byref(self._header), 0,
            ):
                return None
        except Exception as exc:  # noqa: BLE001 - capture is best-effort
            logger.debug("GDI screen grab failed: %s", exc)
            return None
        flat = np.frombuffer(self._buffer, dtype=np.uint8, count=width * height * 4)
        return flat.reshape(height, width, 4)

    def _release_bitmap(self) -> None:
        gdi32 = self._gdi32
        if gdi32 is None:
            return
        if self._mem_dc and self._previous:
            gdi32.SelectObject(self._mem_dc, self._previous)
        self._previous = None
        if self._bitmap:
            gdi32.DeleteObject(self._bitmap)
        self._bitmap = None
        self._buffer = None
        self._size = (0, 0)

    def close(self) -> None:
        try:
            self._release_bitmap()
            if self._mem_dc and self._gdi32 is not None:
                self._gdi32.DeleteDC(self._mem_dc)
            self._mem_dc = None
            if self._screen_dc and self._user32 is not None:
                self._user32.ReleaseDC(None, self._screen_dc)
            self._screen_dc = None
        except Exception:  # noqa: BLE001 - teardown must not raise
            pass


def monitor_rects() -> Dict[str, Tuple[int, int, int, int]]:
    """Every monitor's ``(left, top, width, height)`` in physical pixels.

    Keyed by the device name (``\\\\.\\DISPLAY1``), which is what
    ``QScreen.name()`` reports on Windows — Qt's own geometry is in scaled
    pixels and is wrong for a blit on any display with a scale factor.
    """
    if sys.platform != "win32":
        return {}

    class _MonitorInfoEx(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    out: Dict[str, Tuple[int, int, int, int]] = {}
    try:
        user32 = ctypes.windll.user32
        enum_proc = ctypes.WINFUNCTYPE(
            ctypes.c_int, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(wintypes.RECT), wintypes.LPARAM
        )
        user32.EnumDisplayMonitors.argtypes = [wintypes.HDC, ctypes.POINTER(wintypes.RECT), enum_proc, wintypes.LPARAM]
        user32.EnumDisplayMonitors.restype = wintypes.BOOL
        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MonitorInfoEx)]
        user32.GetMonitorInfoW.restype = wintypes.BOOL

        def visit(hmonitor, _hdc, _rect, _lparam):
            info = _MonitorInfoEx()
            info.cbSize = ctypes.sizeof(_MonitorInfoEx)
            if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
                r = info.rcMonitor
                out[str(info.szDevice)] = (int(r.left), int(r.top), int(r.right - r.left), int(r.bottom - r.top))
            return 1

        user32.EnumDisplayMonitors(None, None, enum_proc(visit), 0)
    except Exception as exc:  # noqa: BLE001 - best effort
        logger.debug("Monitor enumeration failed: %s", exc)
    return out


def bgra_to_rgb(bgra, max_width: int = MAX_CAPTURE_WIDTH):
    """BGRA capture -> owned, contiguous RGB no wider than ``max_width``.

    OpenCV does the area-averaged downscale and the channel swap in native code
    with the GIL released, so a capture thread never competes with the GUI.
    """
    height, width = int(bgra.shape[0]), int(bgra.shape[1])
    target_w, target_h = _fit_width(width, height, max_width)
    try:
        import cv2

        if (target_w, target_h) != (width, height):
            bgra = cv2.resize(bgra, (target_w, target_h), interpolation=cv2.INTER_AREA)
        return cv2.cvtColor(bgra, cv2.COLOR_BGRA2RGB)
    except ImportError:
        step = max(1, int(round(width / float(target_w)))) if target_w < width else 1
        return np.array(bgra[::step, ::step, 2::-1], dtype=np.uint8, order="C", copy=True)


def list_capturable_windows(limit: int = 40, exclude: Optional[List[int]] = None) -> List[Tuple[int, str]]:
    """Visible top-level windows as ``(handle, title)``.

    Windows-only, and deliberately best-effort: on any other platform this
    returns an empty list and the caller offers whole-screen capture alone.
    That is better than listing windows the grabber cannot actually reach.

    The ``argtypes`` matter.  Without them ctypes truncates the 64-bit ``HWND``
    to a 32-bit int and every call returns nonsense, which looks like "no
    windows are open" rather than like a bug.
    """
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [enum_proc, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsWindowVisible.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetWindow.restype = wintypes.HWND
    except Exception as exc:
        logger.debug("Window enumeration unavailable: %s", exc)
        return []

    skip = {int(h) for h in (exclude or [])}
    found: List[Tuple[int, str]] = []
    seen_titles: set = set()

    def _visit(hwnd, _lparam):
        try:
            if not user32.IsWindowVisible(hwnd):
                return True
            # A minimised window has no drawable content: PrintWindow returns
            # either a stale frame or a black one, which shows up as a frozen
            # stream.  Excluding it here beats explaining a blank tile.
            if user32.IsIconic(hwnd):
                return True
            length = int(user32.GetWindowTextLengthW(hwnd))
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if not title or title in seen_titles:
                return True
            handle = int(hwnd or 0)
            if handle in skip:
                return True
            style = int(user32.GetWindowLongW(hwnd, _GWL_EXSTYLE))
            if style & _WS_EX_TOOLWINDOW:
                return True
            # An owned window is a dialog belonging to another window; showing
            # it in a picker just offers the same picture under two names.
            if user32.GetWindow(hwnd, _GW_OWNER) and not (style & _WS_EX_APPWINDOW):
                return True
            seen_titles.add(title)
            found.append((handle, title))
            return True
        except Exception:
            return True

    try:
        user32.EnumWindows(enum_proc(_visit), 0)
    except Exception as exc:
        logger.debug("Window enumeration failed: %s", exc)
        return []
    return found[:limit]
