"""Device pickers shared by the voice window, the settings tabs and screen sharing.

Microphones and speakers are enumerated from ``sounddevice`` without opening a
stream, which is fast.  A camera is not: a driver can report a device as open
and then take seconds to produce the first frame, and every one of those seconds
would be spent inside the dialog the user is waiting for.  Camera discovery
therefore happens in :class:`DeviceProbe`, which answers through a signal.
"""
from __future__ import annotations

import logging
import threading
from typing import List, Optional

from PyQt6 import sip
from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import QComboBox

from finet.ui.i18n import T

logger = logging.getLogger("finet.ui.devices")

#: Probes whose worker thread has not finished yet.  A probe has to outlive the
#: window that started it: it used to be a child of that window, so closing the
#: dialog deleted the C++ object while the thread was still inside a camera
#: driver, and the next emission hit freed memory — a RuntimeError followed by
#: an access violation with no traceback (the "crashes right after login"
#: report).  The registry keeps the Python reference, and the probe releases it
#: on its own thread once the work is done.
_LIVE_PROBES: "set[DeviceProbe]" = set()

#: The three device kinds an account can pin a default for.
KINDS = ("input", "output", "camera")


def audio_devices(kind: str) -> List[tuple]:
    """Return selectable sounddevice endpoints without opening a stream."""
    try:
        import sounddevice as sounddevice

        default_index = sounddevice.default.device[0 if kind == "input" else 1]
        channel_key = "max_input_channels" if kind == "input" else "max_output_channels"
        options = [(T("device_system_default_index", index=default_index), None)]
        for index, device in enumerate(sounddevice.query_devices()):
            if int(device.get(channel_key, 0) or 0) > 0:
                options.append((f"{index}: {device['name']}", index))
        return options
    except Exception as exc:  # noqa: BLE001 - no audio is a normal headless state
        logger.warning("Unable to list %s audio devices: %s", kind, exc)
        return [(T("device_system_default"), None)]


def camera_label(index: int, name: str = "") -> str:
    if name:
        return T("screen_pick_camera_named", index=int(index), name=name)
    return T("screen_pick_camera", index=int(index))


def fill_audio_combo(combo: QComboBox, kind: str, current: Optional[int]) -> int:
    """Fill one picker and preselect the device saved on the account.

    Returns the index of the selected row; ``findData`` maps a saved device that
    has disappeared (a unplugged headset) back to the system default instead of
    leaving the picker on a stale entry.
    """
    combo.clear()
    for label, index in audio_devices(kind):
        combo.addItem(label, index)
    position = combo.findData(current)
    combo.setCurrentIndex(position if position >= 0 else 0)
    return combo.currentIndex()


def fill_camera_combo(
    combo: QComboBox, indexes: List[int], current: Optional[int]
) -> int:
    """Fill the camera picker; the first entry means "the account has no pin"."""
    combo.clear()
    combo.addItem(T("device_camera_default"), None)
    try:
        # Lazy: ``screen_share`` imports DeviceProbe from this module, so a
        # module-level import would be circular.
        from finet.ui.screen_share import camera_device_names

        names = camera_device_names()
    except Exception:
        names = {}
    for index in indexes or []:
        combo.addItem(camera_label(index, names.get(int(index), "")), int(index))
    position = combo.findData(current)
    combo.setCurrentIndex(position if position >= 0 else 0)
    return combo.currentIndex()


def camera_probing_combo(combo: QComboBox) -> None:
    """The placeholder row shown while the background probe is still running.

    Kept distinct from the filled list on purpose: saving a picker that has not
    answered yet would overwrite a real pin with "no preference".
    """
    combo.clear()
    combo.addItem(T("device_camera_probing"), None)


def selected_device(combo: QComboBox) -> Optional[int]:
    """The picked device index, or ``None`` for "use the system default"."""
    value = combo.currentData()
    return int(value) if isinstance(value, int) and value >= 0 else None


def save_default_device(account, password: str, kind: str, index: Optional[int]) -> None:
    """Remember one device pick on the account.

    ``camera_device``/``input_device``/``output_device`` are only mutable through
    the account's own writer, so the file on disk and the live object cannot
    drift apart.
    """
    from finet.core.account import update_mutable_profile

    if kind not in KINDS:
        raise ValueError(f"unknown device kind: {kind}")
    update_mutable_profile(account, password, **{f"{kind}_device": index})


def device_accounts(account) -> dict:
    """The three stored defaults of an account, for baselining a picker."""
    return {kind: getattr(account, f"{kind}_device", None) for kind in KINDS}


class DeviceProbe(QObject):
    """Probes cameras and the system-audio endpoint off the GUI thread.

    ``cv2.VideoCapture.read()`` can block for seconds on a device that reports
    itself as open but never delivers a frame, and opening the WASAPI loopback
    endpoint is not fast either.  Both used to run inside the picker's
    constructor, i.e. on the GUI thread, which is exactly the "press screen
    sharing and the program hangs" report.
    """

    cameras_ready = pyqtSignal(list)
    audio_ready = pyqtSignal(bool)
    #: The worker is done; the probe no longer needs to be kept alive.
    finished = pyqtSignal()

    def __init__(self, parent=None) -> None:
        # ``parent`` is accepted for call-site compatibility but deliberately
        # not used: a parent destroys the probe together with its window, while
        # the daemon thread may still be blocked inside a camera driver.
        super().__init__(None)
        self._alive = True
        self._thread: Optional[threading.Thread] = None
        #: Cameras Qt sees, asked here so the worker does not touch Qt
        #: Multimedia from a non-GUI thread.  ``-1`` means "not known".
        self._qt_camera_count = -1
        self.finished.connect(self._release, Qt.ConnectionType.QueuedConnection)

    def start(self, qt_camera_count: Optional[int] = None) -> None:
        """Start the worker.  Never touches the device catalogue itself.

        ``QMediaDevices.videoInputs()`` takes 0.4 s on an idle machine and was
        measured at 7 s on a loaded one, and it used to run right here — i.e.
        inside the picker's constructor, the very freeze this class exists to
        remove.  The worker now asks for the count itself (that keeps the
        filter that hides phantom camera indexes), while callers that already
        know it may pass ``qt_camera_count`` and skip the query.
        """
        if self._thread is not None:
            return
        if qt_camera_count is not None:
            try:
                self._qt_camera_count = int(qt_camera_count)
            except (TypeError, ValueError):
                self._qt_camera_count = -1
        _LIVE_PROBES.add(self)
        self._thread = threading.Thread(
            target=self._run, name="finet-device-probe", daemon=True
        )
        self._thread.start()

    def cancel(self) -> None:
        self._alive = False

    def _run(self) -> None:
        try:
            self._probe_once()
        finally:
            try:
                self.finished.emit()
            except RuntimeError:
                # The C++ half is gone, so the queued ``finished`` will never
                # be delivered: release the keep-alive slot here.
                try:
                    self._release()
                except Exception:  # noqa: BLE001 - a dead wrapper must not crash
                    pass

    def _resolve_camera_count(self) -> int:
        """How many cameras Qt sees, asked from the worker thread.

        Kept off the GUI thread on purpose (see :meth:`start`); ``-1`` means
        "could not tell", and :func:`list_camera_indexes` then walks the
        indexes itself.  The call also warms Qt's cache, so a later picker in
        the same run gets the answer instantly.
        """
        if self._qt_camera_count >= 0:
            return self._qt_camera_count
        try:
            from finet.ui.screen_share import camera_device_count

            count = int(camera_device_count())
        except Exception:  # noqa: BLE001 - an absent catalogue is not an error
            logger.debug("Qt camera count failed", exc_info=True)
            return -1
        return count if count >= 0 else -1

    def _probe_once(self) -> None:
        # Both callables are looked up on ``finet.ui.screen_share`` at call time:
        # that module owns how a device is opened, and this keeps a patched
        # ``screen_share.list_camera_indexes`` (or ``system_audio_status``) in
        # effect for the probe as well.
        from finet.ui import screen_share as ui_screen

        cameras: List[int] = []
        if self._alive:
            try:
                cameras = list(
                    ui_screen.list_camera_indexes(qt_count=self._resolve_camera_count())
                )
            except Exception:  # noqa: BLE001 - an absent camera is not an error
                logger.debug("Camera probe failed", exc_info=True)
                cameras = []
            self._emit("cameras_ready", cameras)
        available = False
        if self._alive:
            try:
                available = bool(ui_screen.system_audio_status().get("available"))
            except Exception:  # noqa: BLE001
                logger.debug("System audio probe failed", exc_info=True)
                available = False
            self._emit("audio_ready", available)

    def _release(self) -> None:
        _LIVE_PROBES.discard(self)

    def _emit(self, signal_name: str, *args) -> None:
        # The signal must be looked up *inside* the guard: evaluating
        # ``self.cameras_ready`` on a wrapper whose C++ object is already gone
        # raises before this method is even entered, which killed the probe
        # thread with "wrapped C/C++ object ... has been deleted".
        try:
            if not self._alive or sip.isdeleted(self):
                return
            getattr(self, signal_name).emit(*args)
        except RuntimeError:
            self._alive = False
