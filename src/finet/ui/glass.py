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
from PyQt6.QtGui import QColor, QPainter, QPainterPath, QPen, QRadialGradient
from PyQt6.QtWidgets import QWidget

logger = logging.getLogger("finet.ui.glass")

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_SYSTEMBACKDROP_TYPE = 38
DWMSBT_NONE = 1
DWMSBT_MAINWINDOW = 2
DWMSBT_TRANSIENTWINDOW = 3
DWMSBT_TABBEDWINDOW = 4
_WINDOWS_11_BUILD = 22000

_applied: Set[int] = set()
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

DWMSBT_ACRYLIC = DWMSBT_TRANSIENTWINDOW


# ── the light behind the glass ───────────────────────────────────────────────
AURORA = (
    (0.06, -0.12, 0.86, "#22d3ee", 34),
    (1.04, 1.02, 1.00, "#5b6bff", 26),
    (0.72, -0.16, 0.55, "#ffffff", 7),
)

# Chinatown paints its own light: one amber lantern in the upper-left, a faint
# sakura reflection in the lower-right, a 4 % vignette and four short corner
# brackets.  The colours match the sheet's palette so the glow never fights it.
CHINATOWN_GLOW = (
    (0.18, -0.02, 0.95, "#E89B3C", 46),
    (0.96, 1.02, 0.68, "#F2A6B3", 16),
)

# The lower-right bouquet borrows the reference's peony, five-petal sprays,
# leaves and butterfly, but it is drawn in the same thin lacquer hand as the
# icon set.  Every colour is already muted by its alpha: the ornament should be
# discovered at the edge of vision, not compete with the conversation.
_FLORA_SAKURA = (242, 166, 179)
_FLORA_ROSE = (229, 122, 141)
_FLORA_AMBER = (232, 155, 60)
_FLORA_GOLD = (245, 176, 65)
_FLORA_BRONZE = (166, 142, 128)


def _flora_pen(rgb: tuple[int, int, int], alpha: int, width: float = 1.0) -> QPen:
    pen = QPen(QColor(rgb[0], rgb[1], rgb[2], alpha))
    pen.setWidthF(width)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    return pen


def _flora_petal(
    painter: QPainter,
    length: float,
    width: float,
    turn: float,
    rgb: tuple[int, int, int],
    fill_alpha: int = 10,
    line_alpha: int = 30,
    round_tip: bool = False,
    start: float = 0.0,
) -> None:
    """One softly cupped petal, growing up from the local origin."""
    painter.save()
    try:
        painter.rotate(turn)
        if start:
            painter.translate(0.0, -start)
        path = QPainterPath(QPointF(0.0, 0.0))
        if round_tip:
            path.cubicTo(
                QPointF(-width, -length * 0.18),
                QPointF(-width, -length * 0.78),
                QPointF(-width * 0.52, -length * 0.94),
            )
            path.cubicTo(
                QPointF(-width * 0.22, -length * 1.02),
                QPointF(width * 0.22, -length * 1.02),
                QPointF(width * 0.52, -length * 0.94),
            )
            path.cubicTo(
                QPointF(width, -length * 0.78),
                QPointF(width, -length * 0.18),
                QPointF(0.0, 0.0),
            )
        else:
            path.cubicTo(
                QPointF(-width * 0.72, -length * 0.18),
                QPointF(-width, -length * 0.66),
                QPointF(-width * 0.34, -length * 0.94),
            )
            path.cubicTo(
                QPointF(-width * 0.10, -length * 1.03),
                QPointF(width * 0.10, -length * 1.03),
                QPointF(width * 0.34, -length * 0.94),
            )
            path.cubicTo(
                QPointF(width, -length * 0.66),
                QPointF(width * 0.72, -length * 0.18),
                QPointF(0.0, 0.0),
            )
        painter.setBrush(QColor(rgb[0], rgb[1], rgb[2], fill_alpha))
        painter.setPen(_flora_pen(rgb, line_alpha, 1.0))
        painter.drawPath(path)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(_flora_pen(rgb, max(12, line_alpha - 12), 0.65))
        painter.drawLine(
            QPointF(0.0, -length * 0.20), QPointF(0.0, -length * 0.68)
        )
    finally:
        painter.restore()


def _flora_leaf(
    painter: QPainter,
    x: float,
    y: float,
    turn: float,
    length: float,
    width: float,
    rgb: tuple[int, int, int],
) -> None:
    painter.save()
    try:
        painter.translate(x, y)
        painter.rotate(turn)
        path = QPainterPath(QPointF(0.0, 0.0))
        path.cubicTo(
            QPointF(-width, -length * 0.22),
            QPointF(-width * 0.82, -length * 0.80),
            QPointF(0.0, -length),
        )
        path.cubicTo(
            QPointF(width * 0.82, -length * 0.80),
            QPointF(width, -length * 0.22),
            QPointF(0.0, 0.0),
        )
        painter.setBrush(QColor(rgb[0], rgb[1], rgb[2], 9))
        painter.setPen(_flora_pen(rgb, 25, 0.95))
        painter.drawPath(path)
        painter.setPen(_flora_pen(rgb, 20, 0.55))
        painter.drawLine(QPointF(0.0, -length * 0.10), QPointF(0.0, -length * 0.86))
        for step in (0.30, 0.52, 0.72):
            inset = width * (1.0 - step) * 0.72
            painter.drawLine(
                QPointF(0.0, -length * step),
                QPointF(-inset, -length * (step + 0.14)),
            )
            painter.drawLine(
                QPointF(0.0, -length * step),
                QPointF(inset, -length * (step + 0.14)),
            )
    finally:
        painter.restore()


def _flora_blossom(
    painter: QPainter,
    x: float,
    y: float,
    radius: float,
    rgb: tuple[int, int, int],
    core: tuple[int, int, int],
    turn: float = 0.0,
) -> None:
    painter.save()
    try:
        painter.translate(x, y)
        painter.rotate(turn)
        for index in range(5):
            _flora_petal(
                painter,
                radius,
                radius * 0.64,
                index * 72.0,
                rgb,
                fill_alpha=12,
                line_alpha=31,
                start=radius * 0.06,
            )
        painter.setBrush(QColor(core[0], core[1], core[2], 34))
        painter.setPen(_flora_pen(core, 44, 0.7))
        painter.drawEllipse(QPointF(0.0, 0.0), radius * 0.17, radius * 0.17)
    finally:
        painter.restore()


def _flora_bud(
    painter: QPainter,
    x: float,
    y: float,
    turn: float,
    length: float,
    width: float,
    rgb: tuple[int, int, int],
) -> None:
    painter.save()
    try:
        painter.translate(x, y)
        painter.rotate(turn)
        path = QPainterPath(QPointF(0.0, 0.0))
        path.cubicTo(
            QPointF(-width, -length * 0.24),
            QPointF(-width * 0.52, -length * 0.86),
            QPointF(0.0, -length),
        )
        path.cubicTo(
            QPointF(width * 0.52, -length * 0.86),
            QPointF(width, -length * 0.24),
            QPointF(0.0, 0.0),
        )
        painter.setBrush(QColor(rgb[0], rgb[1], rgb[2], 12))
        painter.setPen(_flora_pen(rgb, 28, 0.9))
        painter.drawPath(path)
        painter.setPen(_flora_pen(_FLORA_BRONZE, 22, 0.65))
        painter.drawLine(
            QPointF(-width * 0.55, -length * 0.05),
            QPointF(-width * 0.18, -length * 0.30),
        )
        painter.drawLine(
            QPointF(width * 0.55, -length * 0.05),
            QPointF(width * 0.18, -length * 0.30),
        )
    finally:
        painter.restore()


def _flora_peony(painter: QPainter, x: float, y: float, radius: float) -> None:
    """A layered peony: three rings of petals and a ring of gold stamens."""
    painter.save()
    try:
        painter.translate(x, y)
        for index in range(12):
            _flora_petal(
                painter,
                radius * (0.77 + 0.09 * (index % 3)),
                radius * 0.315,
                index * 30.0,
                _FLORA_ROSE,
                fill_alpha=6,
                line_alpha=27,
                round_tip=True,
                start=radius * 0.07,
            )
        for index in range(9):
            _flora_petal(
                painter,
                radius * (0.55 + 0.05 * (index % 2)),
                radius * 0.265,
                index * 40.0 + 15.0,
                _FLORA_SAKURA,
                fill_alpha=8,
                line_alpha=30,
                round_tip=True,
                start=radius * 0.07,
            )
        for index in range(7):
            _flora_petal(
                painter,
                radius * (0.36 + 0.04 * (index % 2)),
                radius * 0.215,
                index * (360.0 / 7) + 7.0,
                _FLORA_GOLD,
                fill_alpha=9,
                line_alpha=33,
                round_tip=True,
                start=radius * 0.06,
            )
        painter.setBrush(QColor(_FLORA_GOLD[0], _FLORA_GOLD[1], _FLORA_GOLD[2], 30))
        painter.setPen(_flora_pen(_FLORA_GOLD, 38, 0.75))
        painter.drawEllipse(QPointF(0.0, 0.0), radius * 0.11, radius * 0.11)
        painter.setPen(_flora_pen(_FLORA_GOLD, 42, 0.65))
        for index in range(8):
            angle = index * 45.0
            painter.save()
            try:
                painter.rotate(angle)
                painter.drawLine(
                    QPointF(0.0, -radius * 0.12),
                    QPointF(0.0, -radius * 0.22),
                )
                painter.setBrush(QColor(_FLORA_GOLD[0], _FLORA_GOLD[1], _FLORA_GOLD[2], 38))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QPointF(0.0, -radius * 0.23), radius * 0.013,
                                    radius * 0.013)
            finally:
                painter.restore()
    finally:
        painter.restore()


def _flora_butterfly(
    painter: QPainter, x: float, y: float, size: float, turn: float
) -> None:
    painter.save()
    try:
        painter.translate(x, y)
        painter.rotate(turn)
        upper = QPainterPath(QPointF(0.0, 0.0))
        upper.cubicTo(
            QPointF(-size * 0.46, -size * 0.88),
            QPointF(-size * 1.26, -size * 0.62),
            QPointF(-size * 1.02, -size * 0.08),
        )
        upper.cubicTo(
            QPointF(-size * 0.82, size * 0.14),
            QPointF(-size * 0.26, size * 0.08),
            QPointF(0.0, 0.0),
        )
        upper.cubicTo(
            QPointF(size * 0.26, size * 0.08),
            QPointF(size * 0.82, size * 0.14),
            QPointF(size * 1.02, -size * 0.08),
        )
        upper.cubicTo(
            QPointF(size * 1.26, -size * 0.62),
            QPointF(size * 0.46, -size * 0.88),
            QPointF(0.0, 0.0),
        )
        lower = QPainterPath(QPointF(0.0, size * 0.12))
        lower.cubicTo(
            QPointF(-size * 0.42, size * 0.48),
            QPointF(-size * 0.82, size * 0.86),
            QPointF(-size * 0.58, size * 0.24),
        )
        lower.cubicTo(
            QPointF(-size * 0.36, size * 0.02),
            QPointF(-size * 0.16, size * 0.04),
            QPointF(0.0, size * 0.12),
        )
        lower.cubicTo(
            QPointF(size * 0.16, size * 0.04),
            QPointF(size * 0.36, size * 0.02),
            QPointF(size * 0.58, size * 0.24),
        )
        lower.cubicTo(
            QPointF(size * 0.82, size * 0.86),
            QPointF(size * 0.42, size * 0.48),
            QPointF(0.0, size * 0.12),
        )
        painter.setBrush(QColor(_FLORA_SAKURA[0], _FLORA_SAKURA[1], _FLORA_SAKURA[2], 9))
        painter.setPen(_flora_pen(_FLORA_SAKURA, 28, 0.85))
        painter.drawPath(upper)
        painter.setBrush(QColor(_FLORA_GOLD[0], _FLORA_GOLD[1], _FLORA_GOLD[2], 7))
        painter.setPen(_flora_pen(_FLORA_GOLD, 24, 0.8))
        painter.drawPath(lower)
        painter.setPen(_flora_pen(_FLORA_SAKURA, 22, 0.55))
        painter.drawLine(QPointF(-size * 0.10, -size * 0.52), QPointF(-size * 0.78, -size * 0.28))
        painter.drawLine(QPointF(size * 0.10, -size * 0.52), QPointF(size * 0.78, -size * 0.28))
        painter.setPen(_flora_pen(_FLORA_AMBER, 40, 1.5))
        painter.drawLine(QPointF(0.0, -size * 0.34), QPointF(0.0, size * 0.28))
        painter.setPen(_flora_pen(_FLORA_AMBER, 30, 0.55))
        painter.drawLine(QPointF(0.0, -size * 0.35), QPointF(-size * 0.24, -size * 0.66))
        painter.drawLine(QPointF(0.0, -size * 0.35), QPointF(size * 0.24, -size * 0.66))
        painter.setBrush(QColor(_FLORA_AMBER[0], _FLORA_AMBER[1], _FLORA_AMBER[2], 36))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawEllipse(QPointF(0.0, -size * 0.35), size * 0.06, size * 0.06)
    finally:
        painter.restore()


def _paint_chinatown_flora(painter: QPainter, width: int, height: int) -> None:
    """A faint bouquet growing out of the lower-right corner.

    The motif is built around a peony, two branching stems and a small
    butterfly.  It is deliberately clipped by the window edge, like a painted
    screen that continues beyond the frame, and it scales with the shorter
    side so it never becomes a tiny sticker on a large window.
    """
    span = max(112.0, min(width, height) * 0.44)
    painter.save()
    try:
        painter.translate(width - span * 0.05, height + span * 0.06)

        stem = _flora_pen(_FLORA_BRONZE, 29, 1.35)
        twig = _flora_pen(_FLORA_BRONZE, 23, 0.85)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        painter.setPen(stem)
        main = QPainterPath(QPointF(-0.48 * span, 0.10 * span))
        main.cubicTo(
            QPointF(-0.58 * span, -0.12 * span),
            QPointF(-0.48 * span, -0.34 * span),
            QPointF(-0.50 * span, -0.56 * span),
        )
        painter.drawPath(main)

        painter.setPen(twig)
        left = QPainterPath(QPointF(-0.50 * span, -0.43 * span))
        left.cubicTo(
            QPointF(-0.72 * span, -0.36 * span),
            QPointF(-1.04 * span, -0.22 * span),
            QPointF(-1.34 * span, -0.08 * span),
        )
        painter.drawPath(left)
        high = QPainterPath(QPointF(-0.50 * span, -0.54 * span))
        high.cubicTo(
            QPointF(-0.68 * span, -0.78 * span),
            QPointF(-0.86 * span, -0.98 * span),
            QPointF(-1.04 * span, -1.19 * span),
        )
        painter.drawPath(high)
        right = QPainterPath(QPointF(-0.46 * span, -0.51 * span))
        right.cubicTo(
            QPointF(-0.32 * span, -0.61 * span),
            QPointF(-0.22 * span, -0.53 * span),
            QPointF(-0.13 * span, -0.42 * span),
        )
        painter.drawPath(right)

        # Leaves sit behind the flowers, the way the reference fans them out
        # from the bouquet's heart.
        for x, y, turn, length, leaf_width, colour in (
            (-0.55, -0.48, -50.0, 0.39, 0.155, _FLORA_BRONZE),
            (-0.44, -0.56, 40.0, 0.34, 0.140, _FLORA_BRONZE),
            (-0.48, -0.73, -12.0, 0.31, 0.125, _FLORA_AMBER),
            (-0.65, -0.40, 82.0, 0.36, 0.145, _FLORA_BRONZE),
            (-0.72, -0.33, -132.0, 0.33, 0.135, _FLORA_BRONZE),
            (-0.81, -0.80, -64.0, 0.32, 0.125, _FLORA_BRONZE),
            (-0.29, -0.44, 45.0, 0.28, 0.115, _FLORA_AMBER),
            (-0.93, -0.55, -105.0, 0.26, 0.105, _FLORA_BRONZE),
        ):
            _flora_leaf(
                painter,
                x * span,
                y * span,
                turn,
                length * span,
                leaf_width * span,
                colour,
            )

        for x, y, radius, colour, core, turn in (
            (-0.94, -1.12, 0.085, _FLORA_SAKURA, _FLORA_GOLD, 10.0),
            (-0.78, -1.27, 0.070, _FLORA_GOLD, _FLORA_AMBER, 24.0),
            (-1.12, -0.88, 0.080, _FLORA_ROSE, _FLORA_GOLD, 36.0),
            (-1.18, -0.55, 0.070, _FLORA_AMBER, _FLORA_SAKURA, 8.0),
            (-1.03, -0.27, 0.090, _FLORA_SAKURA, _FLORA_GOLD, 48.0),
            (-0.70, -0.16, 0.065, _FLORA_GOLD, _FLORA_AMBER, 18.0),
            (-0.30, -0.83, 0.070, _FLORA_ROSE, _FLORA_GOLD, 30.0),
            (-0.20, -0.40, 0.055, _FLORA_AMBER, _FLORA_SAKURA, 12.0),
        ):
            _flora_blossom(
                painter, x * span, y * span, radius * span, colour, core, turn
            )

        for x, y, turn, length, bud_width, colour in (
            (-1.31, -0.11, -52.0, 0.105, 0.037, _FLORA_ROSE),
            (-1.10, -1.09, -22.0, 0.085, 0.030, _FLORA_GOLD),
            (-0.60, -1.30, -72.0, 0.080, 0.028, _FLORA_SAKURA),
        ):
            _flora_bud(
                painter,
                x * span,
                y * span,
                turn,
                length * span,
                bud_width * span,
                colour,
            )

        _flora_peony(painter, -0.48 * span, -0.62 * span, 0.34 * span)
        _flora_butterfly(painter, -1.23 * span, -1.34 * span, 0.135 * span, -18.0)
    finally:
        painter.restore()


class Backdrop(QWidget):
    """The coloured light the frosted panels are supposed to be seen through.

    Qt can paint translucent surfaces but cannot blur what is behind them, so
    "glass" needs something *worth* being behind.  On Windows 11 the DWM Mica
    backdrop supplies that; everywhere else — and on every Windows 10 machine —
    this widget does, with three very wide, very soft gradients.  It follows the
    window's size, never takes the mouse, and paints nothing outside
    Modern-like and Chinatown, so the classic themes are untouched.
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

        width, height = self.width(), self.height()
        if width <= 0 or height <= 0:
            return
        if themes.is_chinatown_theme():
            painter = QPainter(self)
            try:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                self._paint_chinatown(painter, width, height)
            finally:
                painter.end()
            return
        if not themes.is_modern_theme():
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

    def _paint_chinatown(self, painter: QPainter, width: int, height: int) -> None:
        """Amber lantern light, a corner bouquet, grain and corner brackets."""
        span = float(max(width, height))
        painter.setPen(Qt.PenStyle.NoPen)
        for fx, fy, radius, colour, alpha in CHINATOWN_GLOW:
            tint = QColor(colour)
            gradient = QRadialGradient(
                QPointF(fx * width, fy * height), max(80.0, radius * span * 0.62)
            )
            gradient.setColorAt(0.0, QColor(tint.red(), tint.green(), tint.blue(), alpha))
            gradient.setColorAt(0.48, QColor(tint.red(), tint.green(), tint.blue(), int(alpha * 0.30)))
            gradient.setColorAt(1.0, QColor(tint.red(), tint.green(), tint.blue(), 0))
            painter.setBrush(gradient)
            painter.drawRect(self.rect())

        # A 4-5 % vignette, not a black frame: the canvas stays inside the
        # #140D0E..#1A1011 range and only the far corners cool down.
        vignette = QRadialGradient(
            QPointF(width * 0.5, height * 0.44), max(64.0, span * 0.72)
        )
        vignette.setColorAt(0.0, QColor(10, 4, 5, 0))
        vignette.setColorAt(0.74, QColor(10, 4, 5, 3))
        vignette.setColorAt(1.0, QColor(10, 4, 5, 12))
        painter.setBrush(vignette)
        painter.drawRect(self.rect())

        _paint_chinatown_flora(painter, width, height)

        # A barely visible diagonal grain reads as lacquer rather than a flat
        # fill, and costs one pen and a handful of lines.
        grain = QPen(QColor(245, 235, 225, 8))
        grain.setWidth(1)
        painter.setPen(grain)
        for x in range(-height, width, 92):
            painter.drawLine(x, 0, x + height, height)

        bracket = QPen(QColor(245, 176, 65, 70))
        bracket.setWidthF(1.2)
        painter.setPen(bracket)
        inset, length = 9.0, 22.0
        for x, y, dx, dy in (
            (inset, inset, 1, 1),
            (width - inset, inset, -1, 1),
            (inset, height - inset, 1, -1),
            (width - inset, height - inset, -1, -1),
        ):
            painter.drawLine(QPointF(x, y), QPointF(x + dx * length, y))
            painter.drawLine(QPointF(x, y), QPointF(x, y + dy * length))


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
