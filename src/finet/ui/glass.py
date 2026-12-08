"""Windows glass: the OS backdrop behind Fi.Net's frosted panels.

The Modern-like sheet paints its surfaces as translucent white over the window,
which only reads as *glass* when something is visible behind it.  On Windows 11
the Desktop Window Manager can supply exactly that: the Mica system backdrop
(DWMWA_SYSTEMBACKDROP_TYPE = 2) blurs the desktop wallpaper and the windows
behind Fi.Net.  On Windows 10 the same attribute does not exist and the call
fails harmlessly — the translucent panels then simply sit on the flat shell,
which is the look the theme already had.

Two details that make this worth a module instead of three lines in ``app.py``:

* the dark title bar is requested for *every* theme, because a light title strip
  above a charcoal shell is the single most visible "this is a Qt app" tell;
* the call is idempotent and cached per window.  Qt re-creates the native handle
  when a window is shown again after being hidden, and re-applying the backdrop
  on every ``Show`` event is what turns a cheap DWM flag into a repaint storm.

Everything here is best-effort: a platform without DWM, a remote session, or a
locked-down policy simply keeps the fallback look.  Nothing raises.
"""
from __future__ import annotations

import logging
import sys
from typing import Any, Set

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, QPointF, Qt
from PyQt6.QtGui import QColor, QPainter, QRadialGradient
from PyQt6.QtWidgets import QWidget

logger = logging.getLogger("finet.ui.glass")

#: ``DwmSetWindowAttribute`` attribute ids, from dwmapi.h.
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
#: Windows 11 22H2 (build 22621) and later.
DWMWA_SYSTEMBACKDROP_TYPE = 38
#: Backdrop kinds for the attribute above.
DWMSBT_NONE = 1
DWMSBT_MAINWINDOW = 2  # Mica: wallpaper blurred behind the client area
DWMSBT_TRANSIENTWINDOW = 3  # Acrylic: heavier blur, for transient windows
DWMSBT_TABBEDWINDOW = 4
#: Windows 11's first release, where the backdrop attribute exists at all.
_WINDOWS_11_BUILD = 22000

#: Native handles that already carry the backdrop, so ``Show`` events are free.
_applied: Set[int] = set()
#: Cached capability answer; the OS does not change under a running process.
_supported: bool | None = None


def _dwm() -> Any:
    """The dwmapi binding, or ``None`` off Windows."""
    if not sys.platform.startswith("win"):
        return None
    try:
        import ctypes

        return ctypes.windll.dwmapi
    except Exception:  # noqa: BLE001 - an absent API only disables the glass look
        logger.debug("dwmapi is unavailable", exc_info=True)
        return None


def _build_number() -> int:
    """The Windows build number, or 0 when it cannot be read.

    ``RtlGetVersion`` is the honest source: ``GetVersionEx`` lies unless the
    executable carries a compatibility manifest, and this build does not.
    """
    if not sys.platform.startswith("win"):
        return 0
    try:
        import ctypes

        class _OsVersionInfo(ctypes.Structure):
            _fields_ = [
                ("dwOSVersionInfoSize", ctypes.c_ulong),
                ("dwMajorVersion", ctypes.c_ulong),
                ("dwMinorVersion", ctypes.c_ulong),
                ("dwBuildNumber", ctypes.c_ulong),
                ("dwPlatformId", ctypes.c_ulong),
                ("szCSDVersion", ctypes.c_wchar * 128),
            ]

        info = _OsVersionInfo()
        info.dwOSVersionInfoSize = ctypes.sizeof(info)
        if ctypes.windll.ntdll.RtlGetVersion(ctypes.byref(info)) == 0:
            return int(info.dwBuildNumber)
    except Exception:  # noqa: BLE001 - fall through to the platform string
        logger.debug("RtlGetVersion failed", exc_info=True)
    try:
        import platform

        parts = platform.version().split(".")
        return int(parts[2]) if len(parts) > 2 else 0
    except (AttributeError, ValueError, IndexError):
        return 0


def supported() -> bool:
    """True when the Mica backdrop can be requested on this machine."""
    global _supported
    if _supported is not None:
        return _supported
    _supported = False
    if not sys.platform.startswith("win"):
        return _supported
    if _dwm() is None:
        return _supported
    build = _build_number()
    # ``platform.version()`` reports the real build on Windows 11 (22000+); a
    # compatibility-shimmed 6.2 answer means the API is not there either.
    _supported = build >= _WINDOWS_11_BUILD
    return _supported


def _set_attribute(handle: int, attribute: int, value: int) -> bool:
    api = _dwm()
    if api is None:
        return False
    try:
        import ctypes

        data = ctypes.c_int(int(value))
        result = api.DwmSetWindowAttribute(
            ctypes.c_void_p(handle), int(attribute), ctypes.byref(data), ctypes.sizeof(data)
        )
        return int(result) == 0
    except Exception:  # noqa: BLE001 - a failed flag is not an error worth raising
        logger.debug("DwmSetWindowAttribute(%s) failed", attribute, exc_info=True)
        return False


def apply(window: QWidget, transient: bool = False) -> bool:
    """Ask the DWM for the glass backdrop behind ``window``.

    Returns True when the backdrop was accepted.  The dark title bar is set even
    when the backdrop is not available: it is the difference between a window
    that looks like part of a dark product and one that looks bolted together.
    """
    if window is None or sip.isdeleted(window):
        return False
    try:
        handle = int(window.winId())
    except Exception:  # noqa: BLE001 - no native window yet
        return False
    if not handle:
        return False
    if handle in _applied:
        return True
    # Attribute 20 is the modern name; 19 is the 1809-1909 spelling.
    if not _set_attribute(handle, DWMWA_USE_IMMERSIVE_DARK_MODE, 1):
        _set_attribute(handle, 19, 1)
    ok = False
    if supported():
        kind = DWMSBT_TRANSIENTWINDOW if transient else DWMSBT_MAINWINDOW
        ok = _set_attribute(handle, DWMWA_SYSTEMBACKDROP_TYPE, kind)
    _applied.add(handle)
    window.destroyed.connect(lambda *_args, h=handle: _applied.discard(h))
    return ok


def release(window: QWidget) -> None:
    """Forget a window's backdrop (call when its native handle goes away)."""
    if window is None or sip.isdeleted(window):
        return
    try:
        _applied.discard(int(window.winId()))
    except Exception:  # noqa: BLE001
        pass


def reset() -> None:
    """Drop the cache; used by the tests and after a theme switch."""
    _applied.clear()


__all__ = [
    "DWMWA_SYSTEMBACKDROP_TYPE",
    "DWMWA_USE_IMMERSIVE_DARK_MODE",
    "DWMSBT_ACRYLIC",
    "DWMSBT_MAINWINDOW",
    "DWMSBT_NONE",
    "Backdrop",
    "apply",
    "install_backdrop",
    "release",
    "reset",
    "supported",
]

#: Alias kept readable at call sites that ask for the heavier blur.
DWMSBT_ACRYLIC = DWMSBT_TRANSIENTWINDOW


# ── the light behind the glass ───────────────────────────────────────────────
#: Soft colour fields painted behind the shell, as ``(x, y, radius, colour,
#: alpha)`` in fractions of the window.  A radial gradient *is* an out-of-focus
#: blob, so this reads as defocused light instead of as painted circles — and it
#: costs one gradient fill, not a blur pass over the window.
AURORA = (
    # One cool light in the top-left corner and a faint counterpart in the
    # bottom-right: enough for the glass to have something to hold, quiet
    # enough to stay out of the text's way.
    (0.06, -0.12, 0.86, "#22d3ee", 34),
    (1.04, 1.02, 1.00, "#5b6bff", 26),
    (0.72, -0.16, 0.55, "#ffffff", 7),
)


class Backdrop(QWidget):
    """The coloured light the frosted panels are supposed to be seen through.

    Qt can paint translucent surfaces but cannot blur what is behind them, so
    "glass" needs something *worth* being behind.  On Windows 11 the DWM Mica
    backdrop supplies that; everywhere else — and on every Windows 10 machine —
    this widget does, with three very wide, very soft gradients.  It follows the
    window's size, never takes the mouse, and paints nothing outside
    Modern-like, so the five classic themes are untouched.
    """

    def __init__(self, window: QWidget) -> None:
        super().__init__(window)
        self.setObjectName("FiBackdrop")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setGeometry(window.rect())
        window.installEventFilter(self)
        self._window = window
        self.lower()
        self.show()

    # -- geometry ------------------------------------------------------------
    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt name
        if obj is self._window and event.type() in (QEvent.Type.Resize, QEvent.Type.Show):
            self.setGeometry(self._window.rect())
            self.lower()
        return False

    # -- paint ---------------------------------------------------------------
    def paintEvent(self, event) -> None:  # noqa: N802 - Qt name
        from finet.ui import themes

        if not themes.is_modern_theme():
            return
        width, height = self.width(), self.height()
        if width <= 0 or height <= 0:
            return
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setPen(Qt.PenStyle.NoPen)
            span = float(max(width, height))
            for fx, fy, radius, colour, alpha in AURORA:
                tint = QColor(colour)
                gradient = QRadialGradient(
                    QPointF(fx * width, fy * height), max(64.0, radius * span * 0.62)
                )
                gradient.setColorAt(0.0, QColor(tint.red(), tint.green(), tint.blue(), alpha))
                gradient.setColorAt(0.55, QColor(tint.red(), tint.green(), tint.blue(), int(alpha * 0.34)))
                gradient.setColorAt(1.0, QColor(tint.red(), tint.green(), tint.blue(), 0))
                painter.setBrush(gradient)
                painter.drawRect(self.rect())
        finally:
            painter.end()


def install_backdrop(window: QWidget) -> "Backdrop | None":
    """Put the aurora behind ``window``'s children, once.

    Only the shell gets one: a dialog is a card floating over it and already
    shows the light through its own translucent sheet.
    """
    try:
        from PyQt6.QtWidgets import QApplication

        application = QApplication.instance()
        if application is not None and application.closingDown():
            return None
        if sip.isdeleted(window) or not window.isWindow():
            return None
        if getattr(window, "_finet_backdrop", None) is not None:
            return window._finet_backdrop
        if not (window.inherits("QMainWindow") or window.objectName() == "FiShell"):
            return None
        if any(type(child).__name__ == "QVideoWidget" for child in window.findChildren(QWidget)):
            return None
        backdrop = Backdrop(window)
        window._finet_backdrop = backdrop
        return backdrop
    except (RuntimeError, AttributeError):
        logger.debug("glass backdrop widget failed", exc_info=True)
        return None
