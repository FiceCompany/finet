"""Screen-sharing UI: the picker, the preview tile, and the viewer window.

The two threads meet here.  Qt may only be touched from the GUI thread, and
aiortc pulls and pushes frames from the asyncio thread, so:

* **outbound** frames are grabbed by a ``QTimer`` on the GUI thread and dropped
  into a one-slot buffer the video track reads;
* **inbound** frames are decoded on the asyncio thread and handed to the GUI
  thread through a Qt signal carrying a plain numpy array.

Nothing in this module ever blocks a thread on the other one.
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from PyQt6 import sip
from PyQt6.QtCore import QPoint, QRect, Qt, QObject, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)

#: Fastest the viewer repaints a decoded frame, ~30 fps.  Anything quicker is
#: invisible to the eye and only starves the GUI thread; frames arriving faster
#: are coalesced into the newest one.
MIN_FRAME_INTERVAL_MS = 33
#: How often a live preview tile is refreshed.  It is a thumbnail: twice a
#: second reads as live, and a full-rate tile doubled the GUI's work per frame.
TILE_FRAME_INTERVAL = 0.5
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from finet.network.webrtc import screen as screen_mod
from finet.network.webrtc.loopback import system_audio_status
from finet.ui.devices import DeviceProbe
from finet.ui.i18n import T

logger = logging.getLogger("finet.ui.screen")

#: Offered frame rates.  Screen content is mostly static, so the low end is
#: usually indistinguishable and costs a fraction of the bandwidth.
FPS_CHOICES = (5, 12, 20, 30)
DEFAULT_FPS = 12

#: Preview tile size, in pixels.
TILE_WIDTH = 148
TILE_HEIGHT = 84


def rgb_image(rgb) -> Optional[QImage]:
    """A ``QImage`` *view* of an ``(h, w, 3)`` uint8 RGB array, or ``None``.

    No pixels are copied, so the array must outlive the image — callers keep a
    reference next to it.
    """
    try:
        if rgb is None or getattr(rgb, "ndim", 0) != 3 or rgb.shape[2] != 3:
            return None
        h, w = int(rgb.shape[0]), int(rgb.shape[1])
        if w <= 0 or h <= 0 or not rgb.flags["C_CONTIGUOUS"]:
            return None
        return QImage(rgb.data, w, h, w * 3, QImage.Format.Format_RGB888)
    except Exception as exc:
        logger.debug("Frame view failed: %s", exc)
        return None


def rgb_to_pixmap(rgb) -> Optional[QPixmap]:
    """numpy ``(h, w, 3)`` uint8 RGB -> ``QPixmap``.

    ``QImage`` wraps the buffer rather than copying it, so the array has to stay
    alive until the copy below; building the pixmap from the QImage directly
    would hand Qt a pointer into freed memory.
    """
    try:
        if rgb is None:
            return None
        h, w = int(rgb.shape[0]), int(rgb.shape[1])
        if w <= 0 or h <= 0:
            return None
        import numpy as np

        buf = np.ascontiguousarray(rgb)
        image = QImage(buf.data, w, h, w * 3, QImage.Format.Format_RGB888)
        return QPixmap.fromImage(image.copy())
    except Exception as exc:
        logger.debug("Frame conversion failed: %s", exc)
        return None


class ScreenGrabber(QObject):
    """Grabs a screen or a window into a capture source.

    ``window`` is a platform window handle; ``0`` means a whole monitor,
    selected by ``screen_index`` (``-1`` falls back to the primary screen).

    On Windows the capture runs on its own thread with GDI (``BitBlt`` for a
    monitor, ``PrintWindow`` for a window).  It used to run on a ``QTimer`` on
    the GUI thread: a full-resolution grab, a scale and three copies per frame
    at up to 30 fps saturated the thread that draws the whole client, which is
    why everything lagged — and stuttered the share itself — while sharing.
    Other platforms keep Qt's grab, which can only run on the GUI thread.

    A closed or minimised window yields no frame, which is skipped rather than
    published: the stream keeps its last picture instead of going black.
    """

    def __init__(
        self,
        source,
        window: int = 0,
        fps: int = DEFAULT_FPS,
        parent=None,
        screen_index: int = -1,
    ) -> None:
        super().__init__(parent)
        self._source = source
        self._window = int(window or 0)
        self._screen_index = int(screen_index)
        self._fps = max(1, int(fps))
        self.grabs = 0
        self.misses = 0
        self._threaded = sys.platform == "win32"
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._rect: Optional[Tuple[int, int, int, int]] = None
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._timer.setInterval(max(33, int(1000 / self._fps)))
        self._timer.timeout.connect(self._grab)

    def start(self) -> None:
        if not self._threaded:
            self._timer.start()
            return
        if self._running:
            return
        # Resolved here, on the GUI thread: QScreen may only be read there.
        self._rect = None if self._window else self._monitor_rect()
        self._running = True
        self._thread = threading.Thread(
            target=self._capture_loop, name="finet-screen-grab", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._timer.stop()
        self._running = False
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            # Kept short: ``PrintWindow`` on one of our own windows waits for
            # the GUI thread, which is the thread waiting here.
            thread.join(timeout=1.0)

    @property
    def running(self) -> bool:
        return self._running if self._threaded else self._timer.isActive()

    # ── threaded capture (Windows) ──────────────────────────────────────────
    def _monitor_rect(self) -> Optional[Tuple[int, int, int, int]]:
        """The chosen monitor in physical pixels."""
        screens = QGuiApplication.screens()
        if 0 <= self._screen_index < len(screens):
            screen = screens[self._screen_index]
        else:
            screen = QGuiApplication.primaryScreen()
        if screen is None:
            return None
        rect = screen_mod.monitor_rects().get(screen.name())
        if rect:
            return rect
        geo = screen.geometry()
        ratio = float(screen.devicePixelRatio() or 1.0)
        return (
            int(geo.x() * ratio), int(geo.y() * ratio),
            int(geo.width() * ratio), int(geo.height() * ratio),
        )

    def _capture_loop(self) -> None:
        grabber = screen_mod.ScreenRectGrabber()
        interval = 1.0 / self._fps
        deadline = time.monotonic()
        try:
            while self._running:
                try:
                    rgb = self._grab_once(grabber)
                except Exception as exc:  # noqa: BLE001 - one bad frame is not fatal
                    logger.debug("Screen grab failed: %s", exc)
                    rgb = None
                if rgb is not None:
                    self._source.publish(rgb, owned=True)
                    self.grabs += 1
                    self.misses = 0
                else:
                    self.misses += 1
                    if self.misses in (1, 30):
                        logger.warning("Screen grab produced no frame (%d in a row)", self.misses)
                deadline += interval
                delay = deadline - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                else:
                    # Fell behind (a slow PrintWindow): never try to catch up,
                    # a live share only needs the current picture.
                    deadline = time.monotonic()
        finally:
            grabber.close()

    def _grab_once(self, grabber):
        max_width = int(getattr(self._source, "max_width", screen_mod.MAX_CAPTURE_WIDTH))
        if self._window:
            if screen_mod.window_minimized(self._window):
                return None
            bgra = screen_mod.capture_window_bgra(self._window)
            # Some GPU-composited windows answer PrintWindow with a black
            # bitmap instead of refusing; the screen blit shows the real thing.
            if bgra is not None and int(bgra[::16, ::16, :3].max()) == 0:
                bgra = None
            if bgra is None:
                geometry = screen_mod.window_geometry(self._window)
                if not geometry:
                    return None
                bgra = grabber.grab(*geometry)
        else:
            if not self._rect:
                return None
            bgra = grabber.grab(*self._rect)
        if bgra is None:
            return None
        return screen_mod.bgra_to_rgb(bgra, max_width)

    # ── GUI-thread capture (other platforms) ────────────────────────────────
    def _grab(self) -> None:
        try:
            screen = self._screen_for_window()
            if screen is None:
                return
            pixmap = screen.grabWindow(self._window)
            if pixmap.isNull() or pixmap.width() <= 0 or pixmap.height() <= 0:
                self.misses += 1
                return
            target = self._source.scale_to_width(pixmap.width())
            if target and target < pixmap.width():
                pixmap = pixmap.scaledToWidth(target, Qt.TransformationMode.FastTransformation)
            rgb = self._as_rgb_array(pixmap.toImage())
            if rgb is None:
                return
            self._source.publish(rgb, owned=True)
            self.grabs += 1
            self.misses = 0
        except Exception as exc:
            self.misses += 1
            if self.misses in (1, 30):
                logger.warning("Screen grab failed (%d in a row): %s", self.misses, exc)
            else:
                logger.debug("Screen grab failed: %s", exc)

    def _screen_for_window(self):
        """The screen to blit from, so a whole-monitor share reads the right one.

        Grabbing from the primary screen returns the wrong rectangle — often a
        black one — for a window (or a monitor) that is not the primary.
        """
        screens = QGuiApplication.screens()
        if not self._window and 0 <= self._screen_index < len(screens):
            return screens[self._screen_index]
        primary = QGuiApplication.primaryScreen()
        if not self._window:
            return primary
        try:
            from finet.network.webrtc import screen as screen_mod

            geometry = screen_mod.window_geometry(self._window)
        except Exception:  # noqa: BLE001
            geometry = None
        if not geometry:
            return primary
        left, top, width, height = geometry
        if width <= 0 or height <= 0:
            return primary
        centre = QPoint(left + width // 2, top + height // 2)
        return QGuiApplication.screenAt(centre) or primary

    @staticmethod
    def _as_rgb_array(image):
        """QImage -> contiguous ``(h, w, 3)`` uint8 RGB, or ``None``."""
        import numpy as np

        image = image.convertToFormat(QImage.Format.Format_RGB888)
        width, height = image.width(), image.height()
        stride = image.bytesPerLine()
        if width <= 0 or height <= 0 or stride <= 0:
            return None
        pointer = image.constBits()
        pointer.setsize(stride * height)
        flat = np.frombuffer(pointer, dtype=np.uint8, count=stride * height)
        # Rows are padded to a 4-byte boundary, so the stride is not always
        # width*3 and slicing it off is what stops the picture shearing.
        rgb = flat.reshape(height, stride)[:, : width * 3].reshape(height, width, 3)
        # Must be an *owning* copy, not a view.  The buffer belongs to ``image``,
        # which is destroyed when this function returns; handing back a view
        # means every later read touches freed memory.
        #
        # ``ascontiguousarray`` is not enough: when the row stride happens to
        # equal width*3 the reshape above is already contiguous, so it returns
        # the very same object.  That made capture crash only for *some* window
        # widths — an access violation that looks like "screen sharing randomly
        # stops working" rather than a deterministic bug.
        return np.array(rgb, dtype=np.uint8, order="C", copy=True)


def camera_available() -> bool:
    """Whether the OpenCV package needed for camera capture is installed."""
    try:
        import cv2  # noqa: F401
    except Exception:
        return False
    return True


#: Highest cv2 index probed.  A laptop with an IR or depth camera exposes two
#: devices, and virtual cameras (OBS, phone-as-webcam tools) often claim a high
#: index, so stopping at 3 hides real hardware.
MAX_CAMERA_INDEX = 10
#: MSMF usually needs a couple of reads before the first frame arrives; one
#: failed read right after open does not mean the camera is broken.
CAMERA_WARMUP_READS = 4
#: Whole probe budget.  A driver that opens but never delivers must not keep
#: the settings picker on "Searching for cameras…" forever.
CAMERA_PROBE_BUDGET = 8.0
#: DirectShow indexes tried when Qt cannot say how many cameras exist.  Its
#: filter graph lists entries Qt does not (duplicate pins of one physical
#: camera), so probing every index through it invents phantom devices.
DSHOW_UNKNOWN_LIMIT = 4


def _camera_backends(cv2) -> List[int]:
    """Backends to try, best first.  DSHOW is the fallback on Windows."""
    if sys.platform.startswith("win"):
        return [cv2.CAP_ANY, cv2.CAP_DSHOW]
    return [cv2.CAP_ANY]


def _open_capture(cv2, index: int, backend: int):
    try:
        return cv2.VideoCapture(int(index), int(backend))
    except Exception:
        logger.debug("Camera %s could not be opened with backend %s", index, backend, exc_info=True)
        return None


def _read_first_frame(cap, attempts: int = CAMERA_WARMUP_READS) -> bool:
    for attempt in range(max(1, int(attempts))):
        try:
            ok, frame = cap.read()
        except Exception:
            ok, frame = False, None
        if ok and frame is not None and getattr(frame, "size", 0):
            return True
        if attempt + 1 < attempts:
            time.sleep(0.08)
    return False


def list_camera_indexes(
    max_tried: int = MAX_CAMERA_INDEX,
    qt_count: Optional[int] = None,
) -> List[int]:
    """Probe camera indexes and keep only devices that deliver a frame.

    Some drivers report a phantom device as "open" but never deliver a frame,
    so each candidate must actually produce one read.  Both the default
    backend and DirectShow are tried: some cameras (and nearly every virtual
    one) open through only one of them.

    ``qt_count`` is how many cameras Qt Multimedia sees, and it bounds the
    indexes tried.  OpenCV's own enumeration is not reliable for this: even
    ``CAP_ANY`` silently falls back to DirectShow, whose filter graph exposes
    entries Qt does not list (duplicate pins of one physical camera).  Probing
    every index turned a single webcam into "Camera 0" plus a phantom
    "Camera 6".  A negative count means Qt could not enumerate; only then are
    all indexes walked, with DirectShow limited to the first few.
    """
    try:
        import cv2
    except Exception:
        return []
    if qt_count is None:
        qt_count = camera_device_count()
    try:
        known = int(qt_count)
    except (TypeError, ValueError):
        known = -1
    if known >= 0:
        limit = min(int(max_tried), known if known > 0 else 1)
    else:
        limit = int(max_tried)
    found: List[int] = []
    deadline = time.monotonic() + CAMERA_PROBE_BUDGET
    for index in range(max(1, limit)):
        if time.monotonic() >= deadline:
            break
        for backend in _camera_backends(cv2):
            if backend != cv2.CAP_ANY and known < 0 and index >= DSHOW_UNKNOWN_LIMIT:
                continue
            cap = None
            try:
                cap = _open_capture(cv2, index, backend)
                if cap is not None and cap.isOpened() and _read_first_frame(cap):
                    found.append(index)
                    break
            except Exception:
                logger.debug("Camera probe %s failed", index, exc_info=True)
            finally:
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
    return found


def camera_device_count() -> int:
    """How many cameras Qt Multimedia reports, or ``-1`` when it cannot say.

    Zero is a real answer ("no cameras"), while ``-1`` means the query failed
    and the caller may fall back to probing every index.  The first call costs
    about 0.4 s (several seconds on a busy machine) and warms Qt's cache, so it
    belongs in a worker: :class:`finet.ui.devices.DeviceProbe` asks from its
    own thread before handing the number to :func:`list_camera_indexes`.
    """
    try:
        from PyQt6.QtMultimedia import QMediaDevices

        return len(list(QMediaDevices.videoInputs()))
    except Exception:
        logger.debug("Qt Multimedia camera count unavailable", exc_info=True)
        return -1


def camera_device_names() -> Dict[int, str]:
    """Human-readable camera names, keyed by the index cv2 uses.

    OpenCV exposes no device names, so the picker used to list bare numbers and
    a user with several cameras could not tell which was which.  Qt Multimedia
    reports the same devices with their real descriptions; on Windows it walks
    them in the same order as OpenCV's MSMF backend, which is the mapping used
    here.  Absent Qt Multimedia, an empty map keeps the numbered labels.
    """
    try:
        from PyQt6.QtMultimedia import QMediaDevices

        devices = list(QMediaDevices.videoInputs())
    except Exception:
        logger.debug("Qt Multimedia camera names unavailable", exc_info=True)
        return {}
    names: Dict[int, str] = {}
    for index, device in enumerate(devices):
        try:
            name = str(device.description() or "").strip()
        except Exception:
            name = ""
        if name:
            names[index] = name
    return names


class CameraGrabber(QObject):
    """Streams webcam frames into a capture source, off the GUI thread.

    ``cv2.read()`` blocks until the camera produces the next frame (~30-80 ms
    on USB), which a GUI-thread QTimer could never afford — hence a dedicated
    daemon thread mirroring ScreenGrabber's start/stop interface.

    ``failed`` carries a short reason ("open-failed", "read-failed") so the
    window can say *why* the preview never appeared instead of showing a black
    tile forever.
    """

    failed = pyqtSignal(str)

    def __init__(
        self,
        source,
        camera_index: int = 0,
        fps: int = DEFAULT_FPS,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._source = source
        self._index = int(camera_index)
        self._fps = max(1, int(fps))
        self.grabs = 0
        self.misses = 0
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._loop, name=f"finet-camera-{self._index}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    @property
    def running(self) -> bool:
        return self._running

    def _loop(self) -> None:
        try:
            import cv2
            import numpy as np
        except Exception:
            logger.warning("Camera capture unavailable: opencv-python is not installed")
            self._running = False
            try:
                self.failed.emit("no-opencv")
            except RuntimeError:
                pass
            return
        cap = None
        try:
            for backend in _camera_backends(cv2):
                candidate = _open_capture(cv2, self._index, backend)
                if candidate is not None and candidate.isOpened():
                    cap = candidate
                    break
                if candidate is not None:
                    try:
                        candidate.release()
                    except Exception:
                        pass
            if cap is None:
                logger.warning("Camera %s could not be opened", self._index)
                self._running = False
                try:
                    self.failed.emit("open-failed")
                except RuntimeError:
                    pass
                return
            # Do not call ``cap.set(CAP_PROP_FPS)`` here.  On Windows the MSMF
            # backend then reconfigures the capture source, and from a worker
            # thread every following ``read()`` waits ten seconds and fails
            # (error -2147483638) — the camera looked dead only in Fi.Net,
            # while opening it on the main thread worked.  The loop below
            # already paces itself by sleeping the leftover interval.
            interval = 1.0 / max(1, self._fps)
            # Five silent seconds is a dead device, not a hiccup.  Without
            # this the preview (and the self-view window) waited forever.
            miss_limit = max(30, self._fps * 5)
            while self._running:
                started = time.monotonic()
                ok, frame = cap.read()
                if not ok or frame is None:
                    self.misses += 1
                    if self.misses in (1, 30):
                        logger.warning("Camera %s read failed (%d in a row)", self._index, self.misses)
                    if self.misses >= miss_limit:
                        logger.warning(
                            "Camera %s produced no frame for %d attempts", self._index, self.misses
                        )
                        try:
                            self.failed.emit("read-failed")
                        except RuntimeError:
                            pass
                        break
                    time.sleep(interval)
                    continue
                # cv2 hands back BGR; the pipeline expects contiguous RGB.
                rgb = np.ascontiguousarray(frame[:, :, ::-1])
                width = int(rgb.shape[1])
                target = self._source.scale_to_width(width)
                if target and target < width:
                    height = max(1, int(rgb.shape[0] * target / width))
                    rgb = cv2.resize(rgb, (target, height), interpolation=cv2.INTER_AREA)
                self._source.publish(rgb)
                self.grabs += 1
                self.misses = 0
                # Read blocks to the camera's own cadence; only top up when
                # the camera runs faster than the share's fps setting.
                spare = interval - (time.monotonic() - started)
                if spare > 0:
                    time.sleep(spare)
        except Exception:
            logger.warning("Camera capture loop failed for device %s", self._index, exc_info=True)
        finally:
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
            self._running = False


#: Marker colour.  Red because that is what "circle the thing I mean" looks
#: like, and because it stays legible over any screenshot.  A display concern,
#: so it lives here rather than in the relay.
ANNOTATION_COLOR = "#ff2d2d"
#: How long a mark stays up before it fades.  Long enough to point something
#: out and be understood, short enough that a lively session does not end up
#: with an opaque screen.
ANNOTATION_TTL_SECONDS = 6.0
#: A drawer's strokes are capped so one enthusiastic participant cannot bury
#: the picture (or the painter).
MAX_STROKES_PER_DRAWER = 60


class ScreenOverlay(QWidget):
    """Red marker annotations drawn over a live share.

    Coordinates travel normalised to 0..1 and are scaled at paint time, so a
    mark lands on the same part of the picture whatever the window size or the
    capture resolution — the one thing that makes this work between two
    different machines.  Each drawer's marks fade out on their own timer, and
    every drawer is labelled with their name, like the Boards.
    """

    #: Normalised points of a stroke chunk, whether it has ended, and the
    #: stroke id.  The id is what keeps a new line from being glued onto the
    #: previous one: without it every continuation packet looked like more of
    #: whatever was drawn last.
    stroke_ready = pyqtSignal(list, bool, int)
    #: Normalised cursor position of the local user, or None when it leaves.
    cursor_moved = pyqtSignal(object)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setMouseTracking(True)
        #: When False the overlay is purely decorative and clicks pass through.
        self.drawing = False
        self._strokes: Dict[str, List[List[tuple]]] = {}
        self._colors: Dict[str, str] = {}
        self._cursors: Dict[str, tuple] = {}
        self._seen: Dict[str, float] = {}
        self._current: List[tuple] = []
        #: Per-drawer id of the stroke still being received.  A packet carrying
        #: a different id starts a new line even though the previous one has
        #: not timed out yet.
        self._open: Dict[str, int] = {}
        self._sid = 0
        self._sent = False
        self._sweeper = QTimer(self)
        self._sweeper.setInterval(400)
        self._sweeper.timeout.connect(self._sweep)
        self._sweeper.start()

    # -- incoming ----------------------------------------------------------
    def apply(self, payload: Dict[str, Any]) -> None:
        """Fold one annotation packet into what is on screen."""
        nid = str(payload.get("nid") or "")
        if not nid:
            return
        self._seen[nid] = time.monotonic()
        color = str(payload.get("color") or "")
        if color:
            self._colors[nid] = color
        elif nid not in self._colors:
            self._colors[nid] = ANNOTATION_COLOR
        sub = str(payload.get("mark") or "stroke")
        if sub == "clear":
            self._strokes.pop(nid, None)
            self._cursors.pop(nid, None)
            self._open.pop(nid, None)
            self.update()
            return
        if sub == "cursor":
            x, y = self._normalised(payload.get("x"), payload.get("y"))
            if x is None:
                self._cursors.pop(nid, None)
            else:
                self._cursors[nid] = (x, y, str(payload.get("name") or T("member_unknown")))
            self.update()
            return
        points = []
        for point in payload.get("points") or []:
            x, y = self._normalised(*point[:2]) if len(point) >= 2 else (None, None)
            if x is not None:
                points.append((x, y))
        if not points:
            return
        self._cursors[nid] = (points[-1][0], points[-1][1], str(payload.get("name") or T("member_unknown")))
        try:
            sid = int(payload.get("sid")) if payload.get("sid") is not None else None
        except (TypeError, ValueError):
            sid = None
        book = self._strokes.setdefault(nid, [])
        if sid is not None:
            if self._open.get(nid) != sid or not book:
                # A new stroke id means a new line, even if the old one is still
                # on screen.  This is the bug where every fresh line started at
                # the end of the previous one.
                book.append(points)
                self._open[nid] = sid
            else:
                last = book[-1]
                # Chunks overlap on their boundary point so the own line is
                # continuous; drop the repeated point instead of doubling it.
                if last and last[-1] == points[0]:
                    last.extend(points[1:])
                else:
                    last.extend(points)
            if payload.get("done"):
                self._open.pop(nid, None)
        elif payload.get("done") or not book:
            # Older clients send the whole stroke once, with no id.
            book.append(points)
        else:
            book[-1].extend(points)
        del book[:-MAX_STROKES_PER_DRAWER]
        self.update()

    @staticmethod
    def _normalised(x, y):
        try:
            fx, fy = float(x), float(y)
        except (TypeError, ValueError):
            return None, None
        if fx != fx or fy != fy:  # NaN
            return None, None
        return min(1.0, max(0.0, fx)), min(1.0, max(0.0, fy))

    def clear(self) -> None:
        self._strokes.clear()
        self._cursors.clear()
        self._seen.clear()
        self._open.clear()
        self.update()

    def drawers(self) -> List[str]:
        """Names currently marked on the picture, for a "who is drawing" hint."""
        names = []
        for x, y, name in self._cursors.values():
            if name and name not in names:
                names.append(name)
        return names

    def _sweep(self) -> None:
        now = time.monotonic()
        stale = [nid for nid, at in self._seen.items() if now - at > ANNOTATION_TTL_SECONDS]
        if stale:
            for nid in stale:
                self._strokes.pop(nid, None)
                self._cursors.pop(nid, None)
                self._seen.pop(nid, None)
                self._open.pop(nid, None)
            self.update()

    # -- painting ----------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        if not self._strokes and not self._cursors:
            return
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            width, height = max(1, self.width()), max(1, self.height())
            pen = QPen(QColor(ANNOTATION_COLOR))
            pen.setWidth(max(2, min(width, height) // 180))
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            for nid, strokes in self._strokes.items():
                colour = QColor(self._colors.get(nid) or ANNOTATION_COLOR)
                pen.setColor(colour)
                painter.setPen(pen)
                for points in strokes:
                    if len(points) == 1:
                        x, y = points[0]
                        painter.drawPoint(int(x * width), int(y * height))
                        continue
                    path = QPainterPath()
                    path.moveTo(points[0][0] * width, points[0][1] * height)
                    for x, y in points[1:]:
                        path.lineTo(x * width, y * height)
                    painter.drawPath(path)
            # Cursors last, so a name is never hidden under a stroke.
            font = painter.font()
            font.setBold(True)
            painter.setFont(font)
            for nid, (x, y, name) in self._cursors.items():
                cx, cy = int(x * width), int(y * height)
                colour = QColor(self._colors.get(nid) or ANNOTATION_COLOR)
                painter.setPen(QPen(colour, 2))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                radius = max(4, min(width, height) // 90)
                painter.drawEllipse(cx - radius, cy - radius, radius * 2, radius * 2)
                if name:
                    painter.setPen(QPen(colour))
                    painter.drawText(cx + radius + 4, cy - radius, name)
        finally:
            painter.end()

    # -- drawing -----------------------------------------------------------
    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if not self.drawing or event.button() != Qt.MouseButton.LeftButton:
            event.ignore()
            return
        self._sid = (self._sid + 1) % (2**31)
        self._sent = False
        self._current = [self._point_for(event)]
        event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt override
        if not self.drawing:
            return
        if self._current:
            self._current.append(self._point_for(event))
            # Sent as it grows so the others see the line being drawn, not just
            # the finished shape.  Two points carry the join to the previous
            # chunk; the receiver drops the repeated boundary point.
            self._sent = True
            self.stroke_ready.emit(list(self._current[-2:]), False, self._sid)
        else:
            x, y = self._point_for(event)
            self.cursor_moved.emit([x, y])

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt override
        if not self.drawing or not self._current:
            return
        self._current.append(self._point_for(event))
        # Only the tail is new when moves already streamed the line.  Sending
        # the whole stroke again (the old behaviour) drew it twice.
        tail = [self._current[-1]] if self._sent else list(self._current)
        self.stroke_ready.emit(tail, True, self._sid)
        self._current = []
        self._sent = False
        event.accept()

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt override
        if self.drawing:
            self.cursor_moved.emit(None)
        super().leaveEvent(event)

    def _point_for(self, event) -> tuple:
        width, height = max(1, self.width()), max(1, self.height())
        return (
            min(1.0, max(0.0, event.position().x() / width)),
            min(1.0, max(0.0, event.position().y() / height)),
        )


class DrawBlockDialog(QDialog):
    """Let the broadcaster tick the people who may no longer draw."""

    def __init__(self, members: List[Dict[str, str]], blocked: List[str], parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(T("screen_block_title"))
        self.resize(340, 380)
        layout = QVBoxLayout(self)
        hint = QLabel(T("screen_block_dialog_hint"))
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self._boxes: Dict[str, QCheckBox] = {}
        blocked_set = {str(n) for n in blocked}
        for member in members:
            nid = str(member.get("nid") or "")
            if not nid:
                continue
            box = QCheckBox(str(member.get("name") or nid[:8]))
            box.setChecked(nid in blocked_set)
            layout.addWidget(box)
            self._boxes[nid] = box
        if not self._boxes:
            layout.addWidget(QLabel(T("screen_block_nobody")))
        layout.addStretch(1)
        row = QHBoxLayout()
        row.addStretch(1)
        cancel = QPushButton(T("cancel"))
        cancel.clicked.connect(self.reject)
        ok = QPushButton(T("save"))
        ok.clicked.connect(self.accept)
        row.addWidget(cancel)
        row.addWidget(ok)
        layout.addLayout(row)

    def blocked(self) -> List[str]:
        return [nid for nid, box in self._boxes.items() if box.isChecked()]


#: Probing cameras and the loopback endpoint happens off the GUI thread; the
#: implementation is shared with the voice window and the settings tabs.
_DeviceProbe = DeviceProbe


class ScreenPickerDialog(QDialog):
    """Choose what to share, and which of the two audio sources to send.

    The two audio checkboxes are independent because the sources are genuinely
    independent: showing a video with its sound and talking over it are
    different intentions, and plenty of people want one without the other.
    """

    def __init__(
        self,
        parent=None,
        *,
        allowed: bool = True,
        reason: str = "",
        default_camera: Optional[int] = None,
    ) -> None:
        super().__init__(parent)
        # The account's pinned camera, if it has one.  Without this the picker
        # always opened on index 0, so the device chosen in the voice window or
        # in Settings was silently ignored by the share.
        self._default_camera = (
            int(default_camera) if isinstance(default_camera, int) and default_camera >= 0 else None
        )
        self.setWindowTitle(T("screen_pick_title"))
        self.setMinimumWidth(430)
        layout = QVBoxLayout(self)

        self.warning = QLabel("")
        self.warning.setWordWrap(True)
        self.warning.setVisible(False)
        layout.addWidget(self.warning)

        layout.addWidget(QLabel(T("screen_pick_kind")))
        # Probed in the background, see _DeviceProbe: a blocking camera probe
        # here froze the whole client for as long as the webcam driver took.
        self._cameras: List[int] = []
        self._probing = True
        self.kind_box = QComboBox()
        self.kind_box.addItem(T("screen_pick_kind_screen"), "screen")
        self.kind_box.addItem(T("screen_pick_kind_camera"), "camera")
        # A camera entry with no camera (or no opencv) behind it would just
        # start a share that publishes nothing.
        self.kind_box.model().item(1).setEnabled(False)
        layout.addWidget(self.kind_box)

        layout.addWidget(QLabel(T("screen_pick_source")))
        self.sources = QListWidget()
        self.sources.setMinimumHeight(180)
        layout.addWidget(self.sources, 1)
        # Connected only now: switching kind rebuilds the list, and the very
        # first addItem would otherwise fire the signal before the widgets
        # below (fps, audio_note) exist.
        self.kind_box.currentIndexChanged.connect(self._populate_sources)
        self._populate_sources()

        form = QFormLayout()
        self.fps = QComboBox()
        for value in FPS_CHOICES:
            self.fps.addItem(T("screen_fps_value", fps=value), value)
        self.fps.setCurrentIndex(max(0, self.fps.findData(DEFAULT_FPS)))
        form.addRow(QLabel(T("screen_pick_fps")), self.fps)

        self.system_audio = QCheckBox(T("screen_pick_system_audio"))
        self.microphone = QCheckBox(T("screen_pick_microphone"))
        self.microphone.setChecked(True)
        form.addRow(self.system_audio)
        form.addRow(self.microphone)
        layout.addLayout(form)

        self.audio_note = QLabel("")
        self.audio_note.setWordWrap(True)
        layout.addWidget(self.audio_note)
        self.audio_note.setText(T("screen_probing"))

        self._probe = _DeviceProbe(self)
        self._probe.cameras_ready.connect(self._on_cameras_ready)
        self._probe.audio_ready.connect(self._on_audio_ready)
        self._probe.start()

        buttons = QHBoxLayout()
        buttons.addStretch()
        self.cancel = QPushButton(T("screen_pick_cancel"))
        self.cancel.clicked.connect(self.reject)
        self.start = QPushButton(T("screen_pick_start"))
        self.start.setDefault(True)
        self.start.clicked.connect(self.accept)
        buttons.addWidget(self.cancel)
        buttons.addWidget(self.start)
        layout.addLayout(buttons)

        if not allowed:
            self.start.setEnabled(False)
            self.warning.setText(T(reason or "screen_denied_disabled"))
            self.warning.setVisible(True)

    def _populate_sources(self, *_ignored) -> None:
        self.sources.clear()
        if self.kind_box.currentData() == "camera":
            names = camera_device_names()
            for index in self._cameras:
                name = names.get(int(index), "")
                label = (
                    T("screen_pick_camera_named", index=index, name=name)
                    if name
                    else T("screen_pick_camera", index=index)
                )
                entry = QListWidgetItem(label)
                entry.setData(
                    Qt.ItemDataRole.UserRole,
                    {"kind": "camera", "camera_index": int(index)},
                )
                self.sources.addItem(entry)
            if not self._cameras and hasattr(self, "audio_note"):
                self.audio_note.setText(T("screen_camera_none"))
            self.sources.setCurrentRow(self._default_camera_row())
            return
        for i, screen in enumerate(QGuiApplication.screens()):
            geo = screen.geometry()
            item = QListWidgetItem(
                T("screen_pick_monitor", index=i + 1, name=screen.name() or "",
                  width=geo.width(), height=geo.height())
            )
            item.setData(Qt.ItemDataRole.UserRole, {"kind": "monitor", "screen_index": i})
            self.sources.addItem(item)
        windows = screen_mod.list_capturable_windows()
        for handle, title in windows:
            entry = QListWidgetItem(title)
            entry.setData(Qt.ItemDataRole.UserRole, {"kind": "window", "window": int(handle)})
            self.sources.addItem(entry)
        self.sources.setCurrentRow(0)
        if not windows and hasattr(self, "audio_note"):
            self.audio_note.setText(T("screen_no_windows"))

    def _default_camera_row(self) -> int:
        """The row holding the account's saved camera, or the first camera.

        A saved index that is not plugged in right now (a webcam on a dock) must
        not select nothing: row 0 keeps the dialog usable and the user sees
        which cameras exist.
        """
        if self._default_camera is not None:
            for row, index in enumerate(self._cameras):
                if int(index) == self._default_camera:
                    return row
        return 0

    def _on_cameras_ready(self, cameras: list) -> None:
        """The background camera probe answered."""
        self._cameras = [int(c) for c in (cameras or [])]
        self._cameras_done = True
        try:
            self.kind_box.model().item(1).setEnabled(bool(self._cameras))
            if self.kind_box.currentData() == "camera":
                self._populate_sources()
            self._refresh_probe_note()
        except RuntimeError:
            pass

    def _on_audio_ready(self, available: bool) -> None:
        """Say up front whether system sound can actually be captured.

        Leaving the box enabled on a machine that has no loopback endpoint
        would let the user ask for something that silently does nothing, and
        "I shared with sound and nobody heard anything" is a bug report nobody
        can act on.
        """
        self._audio_done = True
        self._audio_available = bool(available)
        try:
            if not available:
                self.system_audio.setEnabled(False)
                self.system_audio.setChecked(False)
                self.system_audio.setToolTip(T("screen_audio_unavailable"))
                self.audio_note.setText(T("screen_audio_unavailable"))
            else:
                self.system_audio.setEnabled(True)
            self._refresh_probe_note()
        except RuntimeError:
            pass

    def _refresh_probe_note(self) -> None:
        if self._probing and getattr(self, "_cameras_done", False) and getattr(self, "_audio_done", False):
            self._probing = False
            if self._audio_available:
                self.audio_note.setText("")

    def done(self, result: int) -> None:
        # The probe thread outlives the dialog otherwise, and a signal emitted
        # into a destroyed widget is how a modal dialog turns into a crash.
        try:
            self._probe.cancel()
        except Exception:
            pass
        super().done(result)

    def selection(self) -> Dict[str, Any]:
        current = self.sources.currentItem()
        data = current.data(Qt.ItemDataRole.UserRole) if current else None
        if not isinstance(data, dict):
            data = {}
        kind = str(data.get("kind") or "monitor")
        # Explicit None test: index 0 is a real camera and `or` used to discard
        # it in favour of whichever device happened to be first.
        chosen = data.get("camera_index")
        if chosen is None:
            chosen = self._default_camera
        if chosen is None:
            chosen = self._cameras[0] if self._cameras else 0
        camera_index = int(chosen)
        return {
            "kind": kind,
            "window": int(data.get("window") or 0),
            "screen_index": int(data.get("screen_index", -1)) if kind == "monitor" else -1,
            "camera_index": camera_index if kind == "camera" else -1,
            "whole_screen": kind == "monitor",
            "system_audio": bool(self.system_audio.isChecked() and self.system_audio.isEnabled()),
            "microphone": bool(self.microphone.isChecked()),
            "fps": int(self.fps.currentData() or DEFAULT_FPS),
        }


class ScreenThumbnail(QFrame):
    """The clickable tile that appears under a broadcaster's nickname.

    Before any frames arrive it is a placeholder with a screen glyph, so the
    member list does not jump around when a share starts.  Once the local user
    is watching, the same tile shows live frames for free — the decoder is
    already running, so a second preview costs nothing.
    """

    clicked = pyqtSignal(str)

    def __init__(self, nid: str, name: str, parent=None) -> None:
        super().__init__(parent)
        self.nid = str(nid)
        self._name = str(name or "")
        self._kind = "screen"
        self._viewers = 0
        self._audio: List[str] = []
        self.setFrameShape(QFrame.Shape.StyledPanel)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedWidth(TILE_WIDTH)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(3, 3, 3, 3)
        layout.setSpacing(2)

        self.preview = QLabel(T("screen_live"))
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setFixedSize(TILE_WIDTH - 8, TILE_HEIGHT)
        self.preview.setStyleSheet("background: rgba(0,0,0,0.55); color: #fff; font-weight: bold;")
        layout.addWidget(self.preview)

        self.caption = QLabel(name or T("member_unknown"))
        self.caption.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.caption.setWordWrap(True)
        layout.addWidget(self.caption)

        self.audio_label = QLabel("")
        self.audio_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.audio_label)

        self.setToolTip(T("screen_watch"))
        self._last_frame_at = 0.0

    def set_audio(self, labels: List[str]) -> None:
        self._audio = list(labels or [])
        marks = []
        if "microphone" in self._audio:
            marks.append(T("screen_audio_mic_short"))
        if "system" in self._audio:
            marks.append(T("screen_audio_system_short"))
        self.audio_label.setText(" ".join(marks))

    def set_kind(self, kind: str) -> None:
        """Say whether this tile is a desktop or a face.

        The first frame may take a moment, and until it lands the only clue a
        member has is the placeholder and the tooltip.
        """
        self._kind = "camera" if str(kind or "") == "camera" else "screen"
        camera = self._kind == "camera"
        self.preview.setText(T("screen_live_camera") if camera else T("screen_live"))
        self.setToolTip(T("screen_watch_camera") if camera else T("screen_watch"))

    def set_viewers(self, count: int) -> None:
        self._viewers = max(0, int(count))
        self._refresh_caption()

    def _refresh_caption(self) -> None:
        """Draw "name" or "name · N watching" from the tile's own data.

        Re-reading the caption and appending to it used to cut a nickname that
        contained the separator, and left the old language behind.
        """
        name = self._name or T("member_unknown")
        if self._viewers > 0:
            name = f"{name} · {T('screen_viewers', count=self._viewers)}"
        self.caption.setText(name)

    def retranslate(self) -> None:
        """Redraw every caption on this tile in the newly chosen language."""
        self.set_kind(self._kind)
        self.set_audio(self._audio)
        self._refresh_caption()

    def set_live_frame(self, rgb) -> None:
        now = time.monotonic()
        if now - self._last_frame_at < TILE_FRAME_INTERVAL:
            return
        self._last_frame_at = now
        image = rgb_image(rgb)
        if image is None:
            return
        # Scaled straight from a view of the frame: only the thumbnail is
        # allocated, never a full-size copy of the picture.
        thumb = image.scaled(
            self.preview.width(),
            self.preview.height(),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.FastTransformation,
        )
        self.preview.setPixmap(QPixmap.fromImage(thumb))

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit(self.nid)
        super().mousePressEvent(event)


class VideoSurface(QWidget):
    """Paints the newest frame, scaled to fit, straight from its numpy buffer.

    The old path converted every frame into a QPixmap, copied it, scaled it
    into a second pixmap and handed that to a QLabel — three full-frame copies
    per frame on the GUI thread.  Here the frame is wrapped (no copy) and Qt
    scales it while painting, only when the widget is actually repainted.
    """

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._image: Optional[QImage] = None
        #: Keeps the numpy array behind ``_image`` alive.
        self._buffer = None

    def set_frame(self, rgb) -> bool:
        image = rgb_image(rgb)
        if image is None:
            return False
        self._buffer, self._image = rgb, image
        self.update()
        return True

    def frame_size(self) -> Tuple[int, int]:
        image = self._image
        return (image.width(), image.height()) if image is not None else (0, 0)

    def pixmap(self) -> QPixmap:
        """The current frame as a pixmap (for inspection, not for drawing)."""
        return QPixmap.fromImage(self._image) if self._image is not None else QPixmap()

    def image_rect(self) -> QRect:
        """Where the frame lands inside the widget (KeepAspectRatio, centred)."""
        width, height = max(1, self.width()), max(1, self.height())
        image_w, image_h = self.frame_size()
        if image_w <= 0 or image_h <= 0:
            return QRect(0, 0, width, height)
        scale = min(width / image_w, height / image_h)
        shown_w, shown_h = max(1, int(image_w * scale)), max(1, int(image_h * scale))
        return QRect((width - shown_w) // 2, (height - shown_h) // 2, shown_w, shown_h)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor(0, 0, 0))
            image = self._image
            if image is not None:
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
                painter.drawImage(self.image_rect(), image)
        finally:
            painter.end()


class ScreenViewerWindow(QDialog):
    """The window a viewer watches in.

    Frames arrive on the asyncio thread and are re-emitted through a Qt signal
    so the picture is built on the GUI thread, which is the only thread allowed
    to touch Qt.
    """

    frame_ready = pyqtSignal(object)
    #: The local user turned the marker on or off.
    draw_toggled = pyqtSignal(bool)
    #: The broadcaster wants to share a different window or screen.
    repick_requested = pyqtSignal()
    #: Clear everything this user drew on this stream.
    clear_requested = pyqtSignal()
    #: The broadcaster changed who may draw: list of blocked Fi.nIDs.
    block_changed = pyqtSignal(list)
    #: Normalised stroke points + whether it ended + stroke id, and cursor.
    stroke_ready = pyqtSignal(list, bool, int)
    cursor_moved = pyqtSignal(object)

    def __init__(self, broadcaster: str, parent=None) -> None:
        super().__init__(parent)
        # Freed when closed.  A closed viewer used to stay alive, hidden, with
        # its marker overlay's timer still ticking — one more per watch.
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle(T("screen_viewer_title", name=broadcaster or T("member_unknown")))
        self.resize(960, 580)
        self._closed_by_user = False
        self._is_broadcaster = False
        self._pip_mode = False
        self._normal_geometry = None
        #: The captions are built from this state, so a language switch can redo
        #: them without asking the room for a fresh snapshot.
        self._broadcaster = str(broadcaster or "")
        self._title_key = "screen_viewer_title"
        self._waiting = True
        self._viewer_count = 0
        self._viewer_names: Optional[List[str]] = None
        self._blocked_self = False
        self._members: List[Dict[str, str]] = []
        self._blocked: List[str] = []
        layout = QVBoxLayout(self)
        self.status = QLabel(T("screen_waiting"))
        self.status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.status)
        # Live "who is watching" line.  For a viewer it is a curiosity; for the
        # broadcaster it is the answer to "how many and who" that the host
        # already tracks and the room state carries for free.
        self.viewers_label = QLabel("")
        self.viewers_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.viewers_label.setStyleSheet("color: palette(mid);")
        layout.addWidget(self.viewers_label)
        # Marker toggle.  Off by default so a stray click on the picture does
        # not scrawl on somebody's broadcast.
        self.btn_draw = QPushButton(T("screen_draw"))
        self.btn_draw.setCheckable(True)
        self.btn_draw.setToolTip(T("screen_draw_hint"))
        self.btn_draw.toggled.connect(self._on_draw_toggled)
        self.btn_clear = QPushButton(T("screen_clear_mine"))
        self.btn_clear.setToolTip(T("screen_clear_mine_hint"))
        self.btn_clear.clicked.connect(self.clear_requested.emit)
        draw_row = QHBoxLayout()
        draw_row.addWidget(self.btn_draw)
        draw_row.addWidget(self.btn_clear)
        # Only meaningful in the broadcaster's own window; hidden otherwise.
        self.btn_repick = QPushButton(T("screen_change_source"))
        self.btn_repick.setToolTip(T("screen_change_source_hint"))
        self.btn_repick.setVisible(False)
        self.btn_repick.clicked.connect(self.repick_requested.emit)
        draw_row.addWidget(self.btn_repick)
        # The broadcaster decides who may mark the stream; viewers never see it.
        self.btn_block = QPushButton(T("screen_block"))
        self.btn_block.setToolTip(T("screen_block_hint"))
        self.btn_block.setVisible(False)
        self.btn_block.clicked.connect(self._open_block_dialog)
        draw_row.addWidget(self.btn_block)
        self.drawers_label = QLabel("")
        self.drawers_label.setStyleSheet("color: palette(mid);")
        draw_row.addWidget(self.drawers_label, 1)
        self.btn_pip = QPushButton(T("screen_pip"))
        self.btn_pip.setCheckable(True)
        self.btn_pip.setToolTip(T("screen_pip_hint"))
        self.btn_pip.toggled.connect(self.set_pip_mode)
        draw_row.addWidget(self.btn_pip)
        layout.addLayout(draw_row)
        # Shown only to somebody the broadcaster has forbidden to draw.
        self.blocked_notice = QLabel("")
        self.blocked_notice.setStyleSheet("color:#ffab00;")
        self.blocked_notice.setWordWrap(True)
        self.blocked_notice.setVisible(False)
        layout.addWidget(self.blocked_notice)
        self.quality_banner = QLabel(T("screen_quality_degraded"))
        self.quality_banner.setStyleSheet(
            "background: rgba(245, 158, 11, 0.16); color: #fbbf24; "
            "border: 1px solid rgba(245, 158, 11, 0.4); border-radius: 6px; "
            "padding: 5px 10px; font-weight: 600;"
        )
        self.quality_banner.setWordWrap(True)
        self.quality_banner.setVisible(False)
        layout.addWidget(self.quality_banner)
        # The picture and the marker live in one stage.  The overlay is resized
        # to the *letterboxed image*, not to the whole widget: otherwise a mark
        # would land beside the picture rather than on the thing being pointed
        # at, which is the only thing annotation is for.
        self.stage = QWidget()
        self.stage.setMinimumSize(320, 180)
        self.stage.setStyleSheet("background: rgba(0,0,0,0.85);")
        self.view = VideoSurface(self.stage)
        self.view.setGeometry(0, 0, 320, 180)
        self.overlay = ScreenOverlay(self.stage)
        self.overlay.setGeometry(0, 0, 320, 180)
        self.overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.overlay.stroke_ready.connect(self.stroke_ready.emit)
        self.overlay.cursor_moved.connect(self.cursor_moved.emit)
        layout.addWidget(self.stage, 1)
        self._frame_size = (0, 0)
        self.frame_ready.connect(self._on_frame)
        self.frames = 0
        self.on_frame_hook: Optional[Callable[[Any], None]] = None
        # ── render coalescing ────────────────────────────────────────────────
        # Frames are parked in a one-slot mailbox and painted at most once per
        # interval, so a burst collapses into the newest frame and the display
        # shows "now" instead of a backlog.  The mailbox sits in front of the
        # signal as well: a signal is only emitted when the slot was empty, so
        # a busy GUI thread can never accumulate a queue of pending frames (each
        # one a full picture in memory) behind it.
        self._mail = None
        self._mail_lock = threading.Lock()
        self._pending = None
        self._last_paint = 0
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._paint_pending)

    def show_frame(self, rgb) -> None:
        """Callable from any thread.  Posts the frame and returns.

        The signal is the *only* thread-safe way in: Qt objects have thread
        affinity, and touching a ``QTimer`` from the asyncio thread is
        undefined behaviour (typically a silent no-op).
        """
        if rgb is None or sip.isdeleted(self):
            return
        with self._mail_lock:
            idle = self._mail is None
            self._mail = rgb
        if idle:
            try:
                if not sip.isdeleted(self):
                    self.frame_ready.emit(rgb)
            except RuntimeError:
                pass

    def _on_frame(self, _rgb) -> None:
        """GUI thread: take the newest frame and make sure a paint is pending.

        The timer is only *started* here, never restarted, and that is what
        makes the coalescing work: a continuous stream would otherwise keep
        pushing the deadline back and the picture would never repaint at all.
        """
        with self._mail_lock:
            rgb, self._mail = self._mail, None
        if rgb is None:
            return
        self._pending = rgb
        if not self._render_timer.isActive():
            self._render_timer.start(MIN_FRAME_INTERVAL_MS)

    def _paint_pending(self) -> None:
        rgb = self._pending
        self._pending = None
        if rgb is None:
            return
        self._last_paint = time.monotonic()
        self._render(rgb)

    def _render(self, rgb) -> None:
        self.frames += 1
        if self.frames == 1:
            self._waiting = False
            self.status.setText("")
        if self.view.set_frame(rgb):
            size = self.view.frame_size()
            if size != self._frame_size:
                self._frame_size = size
                self._layout_stage()
        if self.on_frame_hook:
            try:
                self.on_frame_hook(rgb)
            except Exception:
                pass

    def _layout_stage(self) -> None:
        """Fit the picture (and therefore the overlay) inside the stage."""
        width, height = max(1, self.stage.width()), max(1, self.stage.height())
        self.view.setGeometry(0, 0, width, height)
        # The overlay covers exactly the pixels the picture occupies, so a mark
        # lands on the thing pointed at rather than beside the picture.
        self.overlay.setGeometry(self.view.image_rect())
        self.overlay.raise_()

    def _on_draw_toggled(self, enabled: bool) -> None:
        self.set_drawing(enabled)
        self.btn_draw.setText(T("screen_draw_on") if enabled else T("screen_draw"))
        self.draw_toggled.emit(bool(enabled))

    def set_title_key(self, key: str) -> None:
        """Which caption the title bar carries — "Screen" or "Your stream"."""
        self._title_key = str(key)
        self.setWindowTitle(
            T(self._title_key, name=self._broadcaster or T("member_unknown"))
        )

    def set_broadcaster(self, enabled: bool = True) -> None:
        """Mark this window as the broadcaster's own stream.

        Only the broadcaster may forbid somebody to draw, so the control is
        invisible everywhere else.
        """
        self._is_broadcaster = bool(enabled)
        self.btn_block.setVisible(self._is_broadcaster)

    def set_annotators(self, members: List[Dict[str, str]], blocked: List[str]) -> None:
        """Refresh the participant list the block dialog works from."""
        self._members = [
            {"nid": str(m.get("nid") or ""), "name": str(m.get("name") or "")}
            for m in members
            if str(m.get("nid") or "")
        ]
        self._blocked = [str(n) for n in (blocked or []) if str(n)]
        if not self._is_broadcaster:
            return
        count = len(self._blocked)
        self.btn_block.setText(T("screen_block_count", count=count) if count else T("screen_block"))
        names = [
            m.get("name") or m.get("nid", "")[:8]
            for m in self._members
            if m.get("nid") in self._blocked
        ]
        self.btn_block.setToolTip(
            T("screen_blocked_names", names=", ".join(names)) if names else T("screen_block_hint")
        )

    def set_blocked_self(self, blocked: bool) -> None:
        """The broadcaster forbade this user from drawing on the stream."""
        self._blocked_self = bool(blocked)
        if blocked:
            if self.btn_draw.isChecked():
                self.btn_draw.setChecked(False)
            self.btn_draw.setEnabled(False)
            self.btn_draw.setToolTip(T("screen_draw_blocked"))
            self.blocked_notice.setText(T("screen_draw_blocked"))
            self.blocked_notice.setVisible(True)
            return
        self.btn_draw.setEnabled(True)
        self.btn_draw.setToolTip(T("screen_draw_hint"))
        self.blocked_notice.setVisible(False)

    def _open_block_dialog(self) -> None:
        if not self._is_broadcaster:
            return
        dialog = DrawBlockDialog(self._members, self._blocked, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.block_changed.emit(dialog.blocked())

    def apply_annotation(self, payload: Dict[str, Any]) -> None:
        """Show somebody else's mark on this stream."""
        self.overlay.apply(payload)
        self._refresh_drawers_label()

    def _refresh_drawers_label(self) -> None:
        names = self.overlay.drawers()
        self.drawers_label.setText(T("screen_drawing_by", names=", ".join(names)) if names else "")

    def _refresh_viewers_label(self) -> None:
        count = self._viewer_count
        names = self._viewer_names or []
        label = T("screen_viewers", count=count)
        if names:
            label += " — " + ", ".join(names[:6]) + ("…" if len(names) > 6 else "")
        self.viewers_label.setText(label)

    def set_drawing(self, enabled: bool) -> None:
        self.overlay.drawing = bool(enabled)
        # While drawing, the overlay must swallow clicks; otherwise it must not
        # steal them from anything underneath.
        self.overlay.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents, not enabled
        )
        self.overlay.setCursor(
            Qt.CursorShape.CrossCursor if enabled else Qt.CursorShape.ArrowCursor
        )

    def set_status(self, text: str) -> None:
        self.status.setText(text)

    def set_quality_degraded(self, degraded: bool) -> None:
        self.quality_banner.setVisible(bool(degraded))

    def set_pip_mode(self, enabled: bool) -> None:
        """Toggle compact Picture-in-Picture mini-window pinned on top."""
        enabled = bool(enabled)
        if enabled == self._pip_mode:
            return
        self._pip_mode = enabled
        self.btn_pip.blockSignals(True)
        self.btn_pip.setChecked(enabled)
        self.btn_pip.blockSignals(False)
        self.btn_pip.setText(T("screen_pip_exit") if enabled else T("screen_pip"))
        was_visible = self.isVisible()
        if enabled:
            self._normal_geometry = self.geometry()
            for w in (
                self.status, self.viewers_label, self.btn_draw, self.btn_clear,
                self.btn_repick, self.btn_block, self.drawers_label, self.blocked_notice,
            ):
                w.setVisible(False)
            self.stage.setMinimumSize(240, 135)
            self.setMinimumSize(260, 180)
            self.resize(380, 240)
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        else:
            for w in (self.status, self.viewers_label, self.btn_draw, self.btn_clear, self.drawers_label):
                w.setVisible(True)
            self.btn_repick.setVisible(self._is_broadcaster)
            self.btn_block.setVisible(self._is_broadcaster)
            self.blocked_notice.setVisible(self._blocked_self)
            self.stage.setMinimumSize(320, 180)
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, False)
            if self._normal_geometry is not None:
                self.setGeometry(self._normal_geometry)
        if was_visible:
            self.show()
            if enabled:
                self.raise_()

    def toggle_pip(self) -> None:
        self.set_pip_mode(not self._pip_mode)

    def set_viewers(self, count: int, names: Optional[List[str]] = None) -> None:
        """Show how many people are watching, and who.

        Called whenever the host broadcasts the room's share state.  An empty
        list collapses the line, so a share with nobody watching shows nothing
        instead of a permanent "0 viewers".
        """
        if count <= 0:
            self._viewer_count = 0
            self._viewer_names = None
            self.viewers_label.setText("")
            return
        self._viewer_count = int(count)
        self._viewer_names = list(names or [])
        self._refresh_viewers_label()

    def retranslate(self) -> None:
        """Redraw the viewer's captions after a language switch.

        The picture is left exactly as it is — only the chrome follows the
        language, and the two state lines are rebuilt from what the room last
        told this window rather than from a fresh round trip.
        """
        self.setWindowTitle(
            T(self._title_key, name=self._broadcaster or T("member_unknown"))
        )
        if self._waiting:
            self.status.setText(T("screen_waiting"))
        self.btn_draw.setText(
            T("screen_draw_on") if self.btn_draw.isChecked() else T("screen_draw")
        )
        self.btn_clear.setText(T("screen_clear_mine"))
        self.btn_clear.setToolTip(T("screen_clear_mine_hint"))
        self.btn_repick.setText(T("screen_change_source"))
        self.btn_repick.setToolTip(T("screen_change_source_hint"))
        self.btn_pip.setText(T("screen_pip_exit") if self._pip_mode else T("screen_pip"))
        self.btn_pip.setToolTip(T("screen_pip_hint"))
        self.quality_banner.setText(T("screen_quality_degraded"))
        self.set_annotators(self._members, self._blocked)
        self.set_blocked_self(self._blocked_self)
        if self._viewer_count > 0:
            self._refresh_viewers_label()
        self._refresh_drawers_label()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._layout_stage()

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._closed_by_user = True
        super().closeEvent(event)
