"""Web-style micro-interactions, scoped to the Modern-like theme.

Qt style sheets have no transitions: ``QPushButton:hover`` repaints instantly
and a tab switch is a hard cut.  The rest of the Modern-like look is built from
QSS, so the moving parts live here instead — an application event filter plus a
few small overlay widgets:

* the page of a tab fades in after a switch, and the accent underline glides
  from the old tab to the new one;
* pressing a button sends out a soft accent ripple, clipped to its rounded
  corner, and hovering one eases in a highlight instead of snapping;
* dialogs, menus and drop-down lists fade in instead of popping onto the
  screen;
* a jump to a message glides the transcript instead of teleporting;
* the header carries a small link-state dot that breathes while connecting.

Keyboard focus gets the same treatment as the mouse: a thin accent ring fades
in around a field or a button reached with Tab, so the two input methods feel
like one interface.

Everything is installed by :func:`set_theme` and removed again when another
theme is chosen, so the five classic sheets keep their immediate, motionless
feel.  Animations are deliberately short (150–240 ms): they should read as
polish, not as a delay before the window answers.
"""
from __future__ import annotations

import logging

from PyQt6 import sip
from PyQt6.QtCore import (
    QAbstractAnimation,
    QEasingCurve,
    QEvent,
    QObject,
    QPointF,
    QRect,
    QRectF,
    QTimer,
    QVariantAnimation,
    Qt,
)
from PyQt6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath
from PyQt6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGraphicsOpacityEffect,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QRadioButton,
    QTabBar,
    QTabWidget,
    QTextEdit,
    QToolButton,
    QWidget,
)

from finet.ui import glass

logger = logging.getLogger("finet.ui.motion")

#: The only theme that animates.  Kept as a name instead of a flag so a future
#: sheet can opt in by joining this tuple without touching themes.py again.
MOTION_THEMES = ("Modern-like",)

ACCENT = "#22d3ee"
ONLINE = "#4ade80"
OFFLINE = "#5c6178"
#: ACCENT as RGB, for the alpha-blended overlays that paint it directly.
_ACCENT_RGB = (34, 211, 238)

_FADE_MS = 170
_RIPPLE_MS = 420
_UNDERLINE_MS = 210
_SHEEN_MS = 2600
_DIALOG_MS = 150
_MENU_MS = 110
_WINDOW_MS = 200
#: The sheen that drifts across the app bar of the shell, like the highlight on
#: a pane of glass.  Slow enough to be noticed only out of the corner of the eye.
_SHEEN_BAR_MS = 9000
_FOCUS_MS = 150
_PULSE_MS = 1300
_HOVER_IN_MS = 100
_HOVER_OUT_MS = 160
_GLIDE_MS = 190

#: Fields whose focus ring fades in.  Kept as a tuple so the event filter can
#: answer in one isinstance call.
_INPUTS = (QLineEdit, QTextEdit, QPlainTextEdit, QComboBox, QAbstractSpinBox)

_manager: "MotionManager | None" = None


def motion_enabled() -> bool:
    return _manager is not None and _manager.active


def set_theme(app: QApplication, theme_name: str) -> None:
    """Install or remove the motion layer for ``theme_name``.

    Called from ``themes.apply_theme`` and therefore on every restyle; the
    manager is reused and stopped idempotently so a font-only save does not
    restart the animations.
    """
    global _manager
    wanted = theme_name in MOTION_THEMES
    if not wanted:
        if _manager is not None:
            _manager.shutdown()
            _manager = None
        return
    if _manager is not None and _manager.app is app:
        if not _manager.active:
            _manager.activate()
        return
    if _manager is not None:
        _manager.shutdown()
    _manager = MotionManager(app)
    _manager.activate()


def glide_scroll(bar, start: int, end: int, duration: int = _GLIDE_MS) -> None:
    """Ease a scrollbar from ``start`` to ``end``.

    A jump to an old message has already scrolled the pane to the anchor by the
    time this is called (``QTextBrowser.scrollToAnchor`` knows where the anchor
    sits, the scrollbar API does not), so the caller passes the position from
    before the jump as the start.  Outside Modern-like this is an immediate
    jump, exactly as the pane behaved before.
    """
    if int(start) == int(end):
        return
    if _manager is None or not _manager.active:
        bar.setValue(int(end))
        return
    _manager.glide(bar, int(start), int(end), duration)


class _Ripple(QWidget):
    """A short-lived circle that expands over a pressed button."""

    def __init__(self, button: QWidget, center: QPointF) -> None:
        super().__init__(button)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._center = QPointF(center)
        self._progress = 0.0
        self._radius = 0.0
        for corner in (
            QPointF(0, 0),
            QPointF(button.width(), 0),
            QPointF(0, button.height()),
            QPointF(button.width(), button.height()),
        ):
            delta = corner - self._center
            self._radius = max(self._radius, (delta.x() ** 2 + delta.y() ** 2) ** 0.5)
        self.setGeometry(button.rect())
        self.raise_()
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(_RIPPLE_MS)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._advance)
        self._anim.finished.connect(self.deleteLater)
        self._anim.start()
        self.show()

    def _advance(self, value) -> None:
        self._progress = float(value)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt name
        radius = 10.0 if not isinstance(self.parent(), QToolButton) else 8.0
        clip = QPainterPath()
        clip.addRoundedRect(QRectF(self.rect()).adjusted(0.0, 0.0, -1.0, -1.0), radius, radius)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setClipPath(clip)
        painter.setPen(Qt.PenStyle.NoPen)
        alpha = int(70 * (1.0 - self._progress))
        painter.setBrush(QColor(*_ACCENT_RGB, alpha))
        spread = max(0.0, self._radius * self._progress)
        painter.drawEllipse(self._center, spread, spread)


class _HoverWash(QWidget):
    """A soft highlight that eases in while the pointer rests on a button.

    QSS switches ``:hover`` instantly.  This overlay adds the missing ramp: a
    barely visible wash and a one-pixel accent edge fade in over 100 ms and,
    on the way out, over 160 ms, so a row of buttons reads like the web client
    instead of a strip of checkboxes.  The overlay never takes the mouse.
    """

    def __init__(self, target: QWidget) -> None:
        super().__init__(target)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._level = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.valueChanged.connect(self._advance)
        self._radius = 8.0 if isinstance(target, QToolButton) else 10.0
        self.setGeometry(target.rect())
        self.show()
        self.raise_()

    def _advance(self, value) -> None:
        self._level = float(value)
        self.update()

    def _run(self, end: float, duration: int, on_finished=None) -> None:
        self._anim.stop()
        try:
            self._anim.finished.disconnect()
        except TypeError:
            pass
        self._anim.setStartValue(self._level)
        self._anim.setEndValue(float(end))
        self._anim.setDuration(duration)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        if on_finished is not None:
            self._anim.finished.connect(on_finished)
        self._anim.start()

    def fade_in(self) -> None:
        if sip.isdeleted(self) or sip.isdeleted(self._anim):
            return
        self.show()
        self.raise_()
        self._run(1.0, _HOVER_IN_MS)

    def fade_out(self) -> None:
        if sip.isdeleted(self) or sip.isdeleted(self._anim):
            return
        self._run(0.0, _HOVER_OUT_MS, self._remove)

    def _remove(self) -> None:
        if sip.isdeleted(self):
            return
        target = self.parentWidget()
        if target is not None and not sip.isdeleted(target):
            try:
                if getattr(target, "_finet_hover_wash", None) is self:
                    del target._finet_hover_wash
            except (AttributeError, RuntimeError):
                pass
        self.deleteLater()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt name
        level = max(0.0, min(1.0, self._level))
        if level <= 0.0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setBrush(QColor(255, 255, 255, int(13 * level)))
        painter.setPen(QColor(*_ACCENT_RGB, int(55 * level)))
        pen = painter.pen()
        pen.setWidthF(1.0)
        painter.setPen(pen)
        painter.drawRoundedRect(rect, self._radius, self._radius)


class _TabUnderline(QWidget):
    """The accent line under the selected tab, animated between tab rects.

    The overlay always covers the whole tab bar and only the painted line
    moves.  Moving a small child widget instead left the line's old pixels on
    tabs the user had already visited — they looked selected at the same time.
    """

    HEIGHT = 3

    def __init__(self, tabs: QTabWidget) -> None:
        super().__init__(tabs.tabBar())
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._line = QRectF()
        self._sheen_phase = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setDuration(_UNDERLINE_MS)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._anim.valueChanged.connect(self._advance)
        # A slow highlight travels along the selected underline so the active
        # tab reads as live signal rather than a static rule.  One loop per tab
        # bar, started only while the line is visible and stopped on shutdown.
        self._sheen = QVariantAnimation(self)
        self._sheen.setStartValue(0.0)
        self._sheen.setEndValue(1.0)
        self._sheen.setDuration(_SHEEN_MS)
        self._sheen.setLoopCount(-1)
        self._sheen.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._sheen.valueChanged.connect(self._advance_sheen)
        self.hide()

    def _advance(self, value) -> None:
        self._line = QRectF(value)
        self.update()

    def _advance_sheen(self, value) -> None:
        self._sheen_phase = float(value)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt name
        if self._line.isEmpty():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(ACCENT))
        painter.drawRoundedRect(self._line, 1.5, 1.5)
        # The travelling sheen: a soft white band clipped to the line.
        width = self._line.width()
        if width > 0:
            centre = self._line.x() + width * self._sheen_phase
            band = min(28.0, width * 0.4)
            sheen = QLinearGradient(centre - band, 0.0, centre + band, 0.0)
            sheen.setColorAt(0.0, QColor(255, 255, 255, 0))
            sheen.setColorAt(0.5, QColor(255, 255, 255, 120))
            sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
            painter.setBrush(sheen)
            painter.drawRoundedRect(self._line, 1.5, 1.5)

    def slide_to(self, target: QRect, animate: bool = True) -> None:
        # Python attributes can retain wrappers after Qt deletes their objects.
        if sip.isdeleted(self) or sip.isdeleted(self._anim):
            return
        bar = self.parentWidget()
        if bar is None or sip.isdeleted(bar):
            return
        self.setGeometry(bar.rect())
        if target.isEmpty():
            self._anim.stop()
            self._sheen.stop()
            self._line = QRectF()
            self.hide()
            return
        was_hidden = not self.isVisible()
        self.show()
        self.raise_()
        if not sip.isdeleted(self._sheen) and self._sheen.state() != QAbstractAnimation.State.Running:
            self._sheen.start()
        end = QRectF(target)
        if was_hidden or not animate or self._line.isEmpty() or self._line == end:
            self._anim.stop()
            self._line = end
            self.update()
            return
        self._anim.stop()
        self._anim.setStartValue(self._line)
        self._anim.setEndValue(end)
        self._anim.start()


class _FocusGlow(QWidget):
    """An accent ring that fades in around a focused field.

    Painted into a transparent child instead of a QGraphicsOpacityEffect so the
    text widget keeps its own painting path (a line edit inside an effect is
    needlessly composited on every keystroke).
    """

    def __init__(self, target: QWidget) -> None:
        super().__init__(target)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._level = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.valueChanged.connect(self._advance)
        if isinstance(target, QToolButton):
            self._radius = 8.0
        elif isinstance(target, QAbstractButton):
            self._radius = 10.0
        else:
            self._radius = 9.0
        self.setGeometry(target.rect())
        self.show()
        self.raise_()

    def _advance(self, value) -> None:
        self._level = float(value)
        self.update()

    def _run(self, start: float, end: float, duration: int) -> None:
        self._anim.stop()
        self._anim.setStartValue(float(start))
        self._anim.setEndValue(float(end))
        self._anim.setDuration(duration)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        try:
            self._anim.finished.disconnect()
        except TypeError:
            pass
        self._anim.start()

    def fade_in(self) -> None:
        if sip.isdeleted(self) or sip.isdeleted(self._anim):
            return
        self.show()
        self.raise_()
        self._run(self._level, 1.0, _FOCUS_MS)

    def fade_out(self) -> None:
        if sip.isdeleted(self) or sip.isdeleted(self._anim):
            return
        self._run(self._level, 0.0, _FOCUS_MS)
        self._anim.finished.connect(self._remove)

    def _remove(self) -> None:
        if sip.isdeleted(self):
            return
        target = self.parentWidget()
        if target is not None and not sip.isdeleted(target):
            try:
                if getattr(target, "_finet_focus_glow", None) is self:
                    del target._finet_focus_glow
            except (AttributeError, RuntimeError):
                pass
        self.deleteLater()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt name
        level = max(0.0, min(1.0, self._level))
        if level <= 0.0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QColor(*_ACCENT_RGB, int(150 * level)))
        pen = painter.pen()
        pen.setWidthF(1.6)
        painter.setPen(pen)
        rect = QRectF(self.rect()).adjusted(1.0, 1.0, -1.0, -1.0)
        painter.drawRoundedRect(rect, self._radius, self._radius)


class PulseDot(QWidget):
    """The header's link-state dot: breathing while connecting, steady after."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._state = "offline"
        self._phase = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(_PULSE_MS)
        self._anim.setLoopCount(-1)
        self._anim.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._anim.valueChanged.connect(self._advance)
        self.sync_theme()

    def set_state(self, state: str) -> None:
        self._state = state if state in ("pending", "online", "offline") else "offline"
        self.sync_theme()

    def is_pulsing(self) -> bool:
        return self._anim.state() == QAbstractAnimation.State.Running

    def sync_theme(self) -> None:
        on = motion_enabled()
        self.setVisible(on)
        if on:
            self.setFixedSize(12, 12)
            if self._state == "pending":
                if self._anim.state() != QAbstractAnimation.State.Running:
                    self._anim.start()
            else:
                self._anim.stop()
                self._phase = 0.0
        else:
            self._anim.stop()
            self.setFixedSize(0, 0)
        self.update()

    def _advance(self, value) -> None:
        phase = float(value)
        self._phase = 1.0 - abs(2.0 * phase - 1.0)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt name
        if not motion_enabled():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        centre = QPointF(self.width() / 2.0, self.height() / 2.0)
        radius = 4.0
        if self._state == "pending":
            halo = radius + 1.5 + 1.5 * self._phase
            painter.setBrush(QColor(*_ACCENT_RGB, int(30 + 50 * self._phase)))
            painter.drawEllipse(centre, halo, halo)
            painter.setBrush(QColor(*_ACCENT_RGB, 165 + int(90 * self._phase)))
        elif self._state == "online":
            painter.setBrush(QColor(ONLINE))
        else:
            painter.setBrush(QColor(OFFLINE))
        painter.drawEllipse(centre, radius, radius)


class _BarSheen(QWidget):
    """A slow highlight drifting across the shell's app bar.

    Glass reads as glass because light moves across it.  This is the cheapest
    believable version of that: a wide, very faint white band that travels the
    width of the bar every few seconds.  It never takes the mouse and stops with
    the rest of the motion layer.
    """

    BAND_ALPHA = 9

    def __init__(self, target: QWidget) -> None:
        super().__init__(target)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._phase = 0.0
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(_SHEEN_BAR_MS)
        self._anim.setLoopCount(-1)
        self._anim.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._anim.valueChanged.connect(self._advance)
        self.setGeometry(target.rect())
        self.show()
        self.raise_()
        if motion_enabled():
            self._anim.start()

    def _advance(self, value) -> None:
        self._phase = float(value)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt name
        if not motion_enabled() or self.width() <= 0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        band = max(60.0, self.width() * 0.22)
        # Travel from well before the left edge to well past the right one, so
        # the band enters and leaves instead of appearing out of nowhere.
        centre = -band + (self.width() + 2 * band) * self._phase
        sheen = QLinearGradient(centre - band, 0.0, centre + band, 0.0)
        sheen.setColorAt(0.0, QColor(255, 255, 255, 0))
        sheen.setColorAt(0.5, QColor(255, 255, 255, self.BAND_ALPHA))
        sheen.setColorAt(1.0, QColor(255, 255, 255, 0))
        painter.setBrush(sheen)
        painter.drawRect(self.rect())


class MotionManager(QObject):
    """Watches widgets globally and drives the Modern-like interactions."""

    def __init__(self, app: QApplication) -> None:
        super().__init__(app)
        self.app = app
        self.active = False
        self._filtering = False

    # -- lifecycle -----------------------------------------------------------
    def activate(self) -> None:
        if self.active:
            return
        if not self._filtering:
            self.app.installEventFilter(self)
            self._filtering = True
        self.active = True
        for widget in self.app.allWidgets():
            if isinstance(widget, QTabWidget):
                self._watch_tabs(widget)
            elif isinstance(widget, PulseDot):
                widget.sync_theme()

    def shutdown(self) -> None:
        if sip.isdeleted(self) or (not self.active and not self._filtering):
            return
        self.active = False
        if self._filtering:
            self.app.removeEventFilter(self)
            self._filtering = False
        for anim in list(self.findChildren(QVariantAnimation)):
            if not sip.isdeleted(anim):
                anim.stop()
        try:
            widgets = self.app.allWidgets()
        except RuntimeError:
            return
        for widget in widgets:
            if sip.isdeleted(widget):
                continue
            effect = widget.graphicsEffect()
            if effect is not None and not sip.isdeleted(effect) and effect.property("finetMotion"):
                widget.setGraphicsEffect(None)
            sheen = getattr(widget, "_finet_sheen", None)
            if sheen is not None:
                if not sip.isdeleted(sheen):
                    if not sip.isdeleted(sheen._anim):
                        sheen._anim.stop()
                    sheen.hide()
                    sheen.deleteLater()
                try:
                    del widget._finet_sheen
                except (AttributeError, RuntimeError):
                    pass
            if isinstance(widget, (_Ripple, _FocusGlow, _HoverWash)):
                if not sip.isdeleted(widget._anim):
                    widget._anim.stop()
                widget.hide()
                widget.deleteLater()
            for attr in ("_finet_focus_glow", "_finet_hover_wash"):
                overlay = getattr(widget, attr, None)
                if overlay is not None:
                    try:
                        delattr(widget, attr)
                    except (AttributeError, RuntimeError):
                        pass
            if getattr(widget, "_finet_scroll_glide", None) is not None:
                try:
                    del widget._finet_scroll_glide
                except (AttributeError, RuntimeError):
                    pass
            if isinstance(widget, PulseDot) and not sip.isdeleted(widget._anim):
                widget.sync_theme()
            if isinstance(widget, QTabWidget):
                underline = getattr(widget, "_finet_motion_underline", None)
                if getattr(widget, "_finet_motion_watched", False):
                    try:
                        widget.currentChanged.disconnect(self._on_tab_changed)
                    except (TypeError, RuntimeError):
                        pass
                # Detach references before deleteLater: a tab change or restyle
                # can arrive while the old overlay is awaiting destruction.
                for attr in ("_finet_motion_watched", "_finet_motion_underline"):
                    if hasattr(widget, attr):
                        delattr(widget, attr)
                bar = widget.tabBar()
                if bar is not None and not sip.isdeleted(bar):
                    bar.removeEventFilter(self)
                if underline is not None and not sip.isdeleted(underline):
                    if not sip.isdeleted(underline._anim):
                        underline._anim.stop()
                    if not sip.isdeleted(underline._sheen):
                        underline._sheen.stop()
                    underline.hide()
                    underline.deleteLater()
        self.deleteLater()

    # -- event filter --------------------------------------------------------
    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt name
        if not self.active:
            return False
        kind = event.type()
        if kind == QEvent.Type.Show:
            if isinstance(obj, QWidget) and obj.isWindow():
                # Every window asks for the OS glass backdrop once: the panels
                # are translucent, and without something behind them "glass"
                # is just a lighter rectangle.
                try:
                    glass.apply(obj, transient=isinstance(obj, QMenu))
                    # The OS blur is only half of the glass: the other half is
                    # having light behind the panels on machines without Mica.
                    glass.install_backdrop(obj)
                except Exception:  # noqa: BLE001 - a lost backdrop is cosmetic
                    logger.debug("glass backdrop failed", exc_info=True)
                self._watch_app_bar(obj)
            if isinstance(obj, QTabWidget):
                self._watch_tabs(obj)
                if obj.isVisible():
                    self._queue_initial_underline(obj)
            elif isinstance(obj, QDialog):
                self._fade_dialog(obj)
            elif (
                isinstance(obj, QWidget)
                and obj.isWindow()
                and not isinstance(obj, QMenu)
                and not isinstance(obj.parent(), QComboBox)
            ):
                # The main windows arrive with a short fade as well; a hard cut
                # from a login screen to a 1100x700 client is the least elegant
                # moment in the whole app.
                self._fade_window(obj)
            elif isinstance(obj, QMenu):
                self._fade(obj, _MENU_MS)
            elif (
                isinstance(obj, QWidget)
                and obj.isWindow()
                and isinstance(obj.parent(), QComboBox)
            ):
                # A drop-down list is a popup QFrame owned by the combo box,
                # not a QMenu; the same short fade keeps every popup consistent.
                self._fade(obj, _MENU_MS)
        elif kind == QEvent.Type.MouseButtonPress:
            if (
                isinstance(obj, QAbstractButton)
                and not isinstance(obj, (QCheckBox, QRadioButton))
                and obj.isEnabled()
                and obj.isVisible()
            ):
                position = event.position() if hasattr(event, "position") else QPointF(obj.rect().center())
                _Ripple(obj, position)
        elif kind == QEvent.Type.Enter:
            if (
                isinstance(obj, QAbstractButton)
                and not isinstance(obj, (QCheckBox, QRadioButton))
                and obj.isEnabled()
                and obj.isVisible()
            ):
                self._hover_in(obj)
        elif kind == QEvent.Type.Leave:
            if isinstance(obj, QAbstractButton):
                self._hover_out(obj)
        elif kind == QEvent.Type.FocusIn:
            # The composer draws its own focus bloom around the whole pill; a
            # second ring inside the field would read as a double border.
            if (
                isinstance(obj, _INPUTS)
                and obj.isVisible()
                and type(obj.parent()).__name__ != "Composer"
            ):
                self._focus_in(obj)
            elif (
                isinstance(obj, QAbstractButton)
                and obj.isVisible()
                and event.reason()
                in (
                    Qt.FocusReason.TabFocusReason,
                    Qt.FocusReason.BacktabFocusReason,
                    Qt.FocusReason.ShortcutFocusReason,
                )
            ):
                # Mouse clicks focus buttons too; a ring on every click would
                # flicker, so only keyboard navigation gets the accent ring.
                self._focus_in(obj)
        elif kind == QEvent.Type.FocusOut:
            if isinstance(obj, (_INPUTS, QAbstractButton)):
                self._focus_out(obj)
        elif kind == QEvent.Type.Resize:
            if isinstance(obj, QFrame) and obj.objectName() == "HubAppBar":
                sheen = getattr(obj, "_finet_sheen", None)
                if sheen is not None and not sip.isdeleted(sheen):
                    sheen.setGeometry(obj.rect())
            if isinstance(obj, QTabBar):
                self._sync_underline(obj)
            elif isinstance(obj, _INPUTS):
                glow = getattr(obj, "_finet_focus_glow", None)
                if glow is not None and not sip.isdeleted(glow):
                    glow.setGeometry(obj.rect())
            elif isinstance(obj, QAbstractButton):
                wash = getattr(obj, "_finet_hover_wash", None)
                if wash is not None and not sip.isdeleted(wash):
                    wash.setGeometry(obj.rect())
        return False

    # -- tabs ----------------------------------------------------------------
    def _watch_tabs(self, tabs: QTabWidget) -> None:
        if sip.isdeleted(tabs) or getattr(tabs, "_finet_motion_watched", False):
            return
        bar = tabs.tabBar()
        if bar is None or sip.isdeleted(bar):
            return
        tabs._finet_motion_watched = True
        tabs.currentChanged.connect(self._on_tab_changed)
        bar.installEventFilter(self)
        underline = _TabUnderline(tabs)
        tabs._finet_motion_underline = underline
        self._sync_underline(bar)

    def _queue_initial_underline(self, tabs: QTabWidget) -> None:
        # Pages are laid out after the tab widget itself sees Show.  Both Qt
        # objects may have been destroyed before this callback is dispatched.
        QTimer.singleShot(
            0,
            lambda: self._sync_underline(tabs.tabBar())
            if not sip.isdeleted(self) and self.active and not sip.isdeleted(tabs)
            else None,
        )

    def _underline(self, bar: QTabBar) -> _TabUnderline | None:
        if bar is None or sip.isdeleted(bar):
            return None
        tabs = bar.parent()
        if tabs is None or sip.isdeleted(tabs):
            return None
        underline = getattr(tabs, "_finet_motion_underline", None)
        return underline if underline is not None and not sip.isdeleted(underline) else None

    def _underline_rect(self, bar: QTabBar, index: int) -> QRect:
        rect = bar.tabRect(index)
        if rect.isEmpty():
            return QRect()
        inset = min(6, max(0, rect.width() // 4))
        return QRect(
            rect.x() + inset,
            bar.height() - _TabUnderline.HEIGHT,
            max(8, rect.width() - inset * 2),
            _TabUnderline.HEIGHT,
        )

    def _sync_underline(self, bar: QTabBar) -> None:
        if sip.isdeleted(self) or not self.active:
            return
        underline = self._underline(bar)
        if underline is None:
            return
        tabs = bar.parent()
        if not isinstance(tabs, QTabWidget) or sip.isdeleted(tabs) or not tabs.isVisible():
            underline.hide()
            return
        underline.slide_to(self._underline_rect(bar, tabs.currentIndex()), animate=False)

    def _on_tab_changed(self, index: int) -> None:
        if sip.isdeleted(self) or not self.active:
            return
        tabs = self.sender()
        if not isinstance(tabs, QTabWidget) or sip.isdeleted(tabs):
            return
        bar = tabs.tabBar()
        underline = self._underline(bar)
        if underline is not None and tabs.isVisible():
            underline.slide_to(self._underline_rect(bar, index))
        page = tabs.widget(index)
        if page is not None and not sip.isdeleted(page) and tabs.isVisible():
            self._fade(page)

    # -- focus ---------------------------------------------------------------
    def _focus_in(self, widget: QWidget) -> None:
        if sip.isdeleted(widget):
            return
        glow = getattr(widget, "_finet_focus_glow", None)
        if glow is None or sip.isdeleted(glow):
            glow = _FocusGlow(widget)
            widget._finet_focus_glow = glow
        glow.fade_in()

    def _focus_out(self, widget: QWidget) -> None:
        if sip.isdeleted(widget):
            return
        glow = getattr(widget, "_finet_focus_glow", None)
        if glow is not None and not sip.isdeleted(glow):
            glow.fade_out()

    # -- hover ---------------------------------------------------------------
    def _hover_in(self, button: QWidget) -> None:
        if sip.isdeleted(button):
            return
        wash = getattr(button, "_finet_hover_wash", None)
        if wash is None or sip.isdeleted(wash):
            wash = _HoverWash(button)
            button._finet_hover_wash = wash
        wash.fade_in()

    def _hover_out(self, button: QWidget) -> None:
        if sip.isdeleted(button):
            return
        wash = getattr(button, "_finet_hover_wash", None)
        if wash is not None and not sip.isdeleted(wash):
            wash.fade_out()

    # -- scrolling -----------------------------------------------------------
    def glide(self, bar, start: int, end: int, duration: int) -> None:
        """Ease one scrollbar; a later call takes over from the previous one."""
        previous = getattr(bar, "_finet_scroll_glide", None)
        if previous is not None:
            try:
                previous.stop()
            except RuntimeError:
                pass
        try:
            bar.setValue(int(start))
        except RuntimeError:
            return
        anim = QVariantAnimation(self)
        anim.setStartValue(float(start))
        anim.setEndValue(float(end))
        anim.setDuration(duration)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        def apply(value) -> None:
            try:
                bar.setValue(int(round(float(value))))
            except RuntimeError:
                pass

        anim.valueChanged.connect(apply)
        try:
            bar._finet_scroll_glide = anim
        except (AttributeError, RuntimeError):
            pass
        anim.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)

    # -- fades ---------------------------------------------------------------
    def _fade(self, widget: QWidget, duration: int = _FADE_MS) -> None:
        if widget is None or not widget.isVisible():
            return
        if widget.graphicsEffect() is not None:
            # Somebody else already paints through an effect; two stacked
            # effects would double the compositing cost for no visual gain.
            return
        effect = QGraphicsOpacityEffect(widget)
        effect.setProperty("finetMotion", True)
        effect.setOpacity(0.0)
        widget.setGraphicsEffect(effect)
        anim = QVariantAnimation(self)
        anim.setStartValue(0.0)
        anim.setEndValue(1.0)
        anim.setDuration(duration)
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        def apply(value) -> None:
            try:
                effect.setOpacity(float(value))
            except RuntimeError:
                pass

        def finish() -> None:
            try:
                current = widget.graphicsEffect()
                if current is not None and current.property("finetMotion"):
                    widget.setGraphicsEffect(None)
            except RuntimeError:
                pass

        anim.valueChanged.connect(apply)
        anim.finished.connect(finish)
        anim.start(QAbstractAnimation.DeletionPolicy.DeleteWhenStopped)

    def _fade_window(self, window: QWidget) -> None:
        """A short fade for a main window, skipped where compositing is unsafe.

        Same rule as a dialog: a native video surface cannot be composited
        through an opacity effect and would flash black, so such a window keeps
        its immediate appearance.
        """
        if getattr(window, "_finet_window_faded", False):
            return
        if any(type(child).__name__ == "QVideoWidget" for child in window.findChildren(QWidget)):
            return
        window._finet_window_faded = True
        self._fade(window, _WINDOW_MS)

    def _watch_app_bar(self, window: QWidget) -> None:
        """Put the drifting highlight on the shell's app bar, once."""
        if not self.active:
            return
        try:
            bars = window.findChildren(QFrame, "HubAppBar")
        except Exception:  # noqa: BLE001 - an unusual window simply has none
            return
        for bar in bars:
            if sip.isdeleted(bar) or getattr(bar, "_finet_sheen", None) is not None:
                continue
            try:
                bar._finet_sheen = _BarSheen(bar)
            except Exception:  # noqa: BLE001 - cosmetic only
                logger.debug("app-bar sheen failed", exc_info=True)

    def _fade_dialog(self, dialog: QDialog) -> None:
        # A QGraphicsOpacityEffect turns the window into an offscreen pixmap;
        # native video surfaces cannot be composited that way and would flash
        # black, so those windows keep their immediate appearance.
        if any(type(child).__name__ == "QVideoWidget" for child in dialog.findChildren(QWidget)):
            return
        self._fade(dialog)
