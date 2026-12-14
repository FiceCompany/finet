"""The one message composer every chat in Fi.Net uses.

Telegram and Discord converged on the same shape: the send arrow *lives inside*
the field, the attach/photo/GIF actions are quiet round glyphs on the field's
left edge, and the whole thing is one rounded surface rather than a bare edit
box with a row of full-width buttons underneath.  Fi.Net had the opposite: a
square ``QLineEdit`` next to a "Send" button, with a second row of word-buttons
("Attach", "Photo", "Video", "GIF") stealing vertical space from the
conversation.

This widget is that shape, built once and reused by Fi.t2t, Fi.Servers rooms,
Fields and Fi.BayEvery.  It *wraps an existing line edit* instead of replacing
it, so the per-surface behaviour (draft saving, pasted images, return-to-send,
room access rules) keeps working untouched — the composer only changes how the
field looks and where the buttons sit.

Two details that matter in practice:

* the action buttons are ``QToolButton``\\ s in icon-only mode, but their
  ``text()`` is still the localised word, so the language switch keeps
  translating them and screen readers announce something meaningful;
* actions a surface does not support are hidden rather than disabled, because
  a permanently greyed "Video" button reads as a bug to the user.
"""
from __future__ import annotations

from typing import Dict, Optional

from PyQt6.QtCore import QEasingCurve, QRectF, QSize, Qt, QVariantAnimation, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QPainter, QPen
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QSizePolicy,
    QToolButton,
    QWidget,
)

from finet.ui import icons, themes

ACTION_SPECS = {
    "attach": ("paperclip", "attach"),
    "photo": ("image", "photo"),
    "video": ("video", "video"),
    "gif": ("gif", "gif"),
    "emoji": ("smile", "emoji"),
    "voice": ("mic", "voice"),
    "call": ("phone", "call"),
    "poll": ("poll", "poll_btn"),
}

ACTION_PX = 30
SEND_PX = 32
GLYPH_PX = 16
CLASSIC_PX = 26


class RoundActionButton(QToolButton):
    """A glyph-only button that still carries its localised label.

    ``QToolButton`` in ``IconOnly`` mode paints the icon and keeps ``text()``
    intact, which is exactly what the language switch needs: the window calls
    ``setText(T("photo"))`` and the tooltip follows automatically.

    Three presentations exist: ``icon`` is the thin Modern-like glyph inside
    the glass field, ``solid`` is the filled Dark10's silhouette, ``china`` is
    Chinatown's lacquer line family, and ``text`` is the classic word-button the
    older themes were designed around.
    """

    def __init__(self, name: str, glyph: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.action_name = name
        self._mode = "icon"
        self.setObjectName("composerAction")
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAutoRaise(True)
        self.setFixedSize(ACTION_PX, ACTION_PX)
        self.setIconSize(QSize(GLYPH_PX, GLYPH_PX))
        self.setIcon(icons.icon(glyph, colors().glyph, GLYPH_PX))
        self.setText("")
        self.setAccessibleName(name)

    def setText(self, text: str) -> None:  # noqa: N802 - Qt name
        super().setText(text)
        if text:
            self.setToolTip(text)
            self.setAccessibleName(text)

    def set_mode(self, mode: str) -> None:
        """Switch between the four action-button presentations."""
        self._mode = mode if mode in ("icon", "solid", "china") else "text"
        if self._mode == "text":
            self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
            self.setIcon(QIcon())
            self.setMinimumSize(0, 0)
            self.setMaximumSize(16_777_215, 16_777_215)
            self.setFixedHeight(CLASSIC_PX)
            return
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.setFixedSize(ACTION_PX, ACTION_PX)
        self.setMinimumSize(ACTION_PX, ACTION_PX)
        self.retint(colors().glyph)

    def set_compact(self, compact: bool) -> None:
        """Glyph-only inside the glass field, a word-button in the old themes.

        The classic themes predate the round composer and users know them as
        ``ФОТО`` / ``ВИДЕО`` / ``GIF``: an icon there is a silent redesign of a
        surface someone chose for its familiarity, so it is not done.
        """
        self.set_mode("icon" if compact else "text")

    @property
    def compact(self) -> bool:
        return bool(getattr(self, "_mode", "icon") != "text")

    @property
    def solid(self) -> bool:
        return bool(getattr(self, "_mode", "icon") == "solid")

    @property
    def china(self) -> bool:
        return bool(getattr(self, "_mode", "icon") == "china")

    def retint(self, colour: str) -> None:
        if not self.compact:
            return
        glyph, _key = ACTION_SPECS.get(self.action_name, ("chat", "chat"))
        if self.solid:
            self.setIcon(icons.solid_icon(glyph, colour, GLYPH_PX))
            return
        if self.china:
            self.setIcon(icons.chinatown_icon(glyph, colour, GLYPH_PX))
            return
        self.setIcon(icons.icon(glyph, colour, GLYPH_PX))


class colors:  # noqa: N801 - tiny palette holder, mirrors dsstyle's vocabulary
    """The composer palette, kept as a class so tests can pin exact values."""

    surface = "rgba(255, 255, 255, 0.040)"
    surface_focus = "rgba(255, 255, 255, 0.060)"
    border = "rgba(255, 255, 255, 0.090)"
    border_focus = "rgba(34, 211, 238, 0.55)"
    glyph = "#c4c9d1"
    glyph_hover = "#e8eaed"
    text = "#e8eaed"
    accent = "#22d3ee"
    accent_press = "#0fb6d0"


COMPOSER_CLASSIC_QSS = """
QFrame#composer {
    background: transparent;
    border: none;
}
QToolButton#composerAction {
    background: transparent;
    border: none;
    border-radius: 6px;
    color: #b9bec6;
    font-size: 12px;
    font-weight: 600;
    padding: 2px 8px;
}
QToolButton#composerAction:hover {
    background: rgba(255, 255, 255, 0.08);
    color: #ffffff;
}
QToolButton#composerAction:pressed {
    background: rgba(255, 255, 255, 0.14);
}
QToolButton#composerSend {
    background: rgba(255, 255, 255, 0.10);
    border: none;
    border-radius: 6px;
    color: #ffffff;
    font-size: 12px;
    font-weight: 600;
    padding: 2px 12px;
}
QToolButton#composerSend:hover {
    background: rgba(255, 255, 255, 0.16);
}
QToolButton#composerSend:disabled {
    background: transparent;
    color: #7c8189;
}
"""

COMPOSER_FLAT_QSS = COMPOSER_CLASSIC_QSS

# Dark10's replaces the word buttons with solid attachment silhouettes, but
# keeps the graphite canvas, a hairline hover tile and the green word send
# button so the row still matches the rest of that theme.
COMPOSER_DARK10_QSS = """
QFrame#composer {
    background: transparent;
    border: none;
}
QToolButton#composerAction {
    background: transparent;
    border: 1px solid transparent;
    border-radius: 4px;
    color: #9E9E9E;
    padding: 0;
}
QToolButton#composerAction:hover {
    background: #32312F;
    border-color: #3A3937;
    color: #FFFFFF;
}
QToolButton#composerAction:pressed {
    background: #3E3D3A;
    border-color: #4A4946;
}
QToolButton#composerSend {
    background: #6BC260;
    border: none;
    border-radius: 4px;
    color: #FFFFFF;
    font-size: 12px;
    font-weight: 600;
    padding: 2px 12px;
}
QToolButton#composerSend:hover {
    background: #59A84F;
}
QToolButton#composerSend:pressed {
    background: #4C9443;
}
QToolButton#composerSend:disabled {
    background: transparent;
    color: #777777;
}
"""

# Chinatown keeps the rounded field of Modern-like but paints it as a lacquered
# tray: smoked chestnut under a bronze hairline, an amber send bead, and the
# dew-drop glyphs of its own icon family on the left.  The amber halo around a
# focused field is drawn by ``ComposerField.paintEvent``.
CHINATOWN_ACCENT = "#E89B3C"
CHINATOWN_ACCENT_PRESS = "#D68A2F"
CHINATOWN_GLYPH = "#D8B99A"

COMPOSER_CHINATOWN_QSS = f"""
QFrame#composer {{
    background: qlineargradient(x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 #2E1D1F, stop: 1 #231618);
    border: 1px solid rgba(245, 176, 65, 0.28);
    border-radius: 18px;
}}
QFrame#composer[focused="true"] {{
    background: #2B1B1D;
    border: 1px solid {CHINATOWN_ACCENT};
}}
QFrame#composer QLineEdit {{
    background: transparent;
    border: none;
    padding: 6px 2px;
    color: #F5EBE1;
    selection-background-color: {CHINATOWN_ACCENT};
    selection-color: #1A1011;
    font-size: 14px;
}}
QToolButton#composerAction {{
    background: transparent;
    border: none;
    border-radius: 15px;
    padding: 0;
}}
QToolButton#composerAction:hover {{
    background: rgba(245, 176, 65, 0.10);
}}
QToolButton#composerAction:pressed {{
    background: rgba(245, 176, 65, 0.18);
}}
QToolButton#composerAction:disabled {{
    background: transparent;
}}
QToolButton#composerSend {{
    background: qlineargradient(x1: 0, y1: 0, x2: 0, y2: 1,
        stop: 0 #F5B041, stop: 1 {CHINATOWN_ACCENT});
    border: none;
    border-radius: 16px;
    padding: 0;
}}
QToolButton#composerSend:hover {{
    background: #F7BE63;
}}
QToolButton#composerSend:pressed {{
    background: {CHINATOWN_ACCENT_PRESS};
}}
QToolButton#composerSend:disabled {{
    background: #3A2825;
}}
"""

COMPOSER_QSS = f"""
QFrame#composer {{
    background: {colors.surface};
    border: 1px solid {colors.border};
    border-radius: 18px;
}}
QFrame#composer[focused="true"] {{
    background: {colors.surface_focus};
    border: 1px solid {colors.border_focus};
}}
QFrame#composer QLineEdit {{
    background: transparent;
    border: none;
    padding: 6px 2px;
    color: {colors.text};
    selection-background-color: {colors.accent};
    selection-color: #0b0d10;
    font-size: 14px;
}}
QToolButton#composerAction {{
    background: transparent;
    border: none;
    border-radius: 15px;
    padding: 0;
}}
QToolButton#composerAction:hover {{
    background: rgba(255, 255, 255, 0.08);
}}
QToolButton#composerAction:pressed {{
    background: rgba(255, 255, 255, 0.14);
}}
QToolButton#composerAction:disabled {{
    background: transparent;
}}
QToolButton#composerSend {{
    background: {colors.accent};
    border: none;
    border-radius: 16px;
    padding: 0;
}}
QToolButton#composerSend:hover {{
    background: #3adcf5;
}}
QToolButton#composerSend:pressed {{
    background: {colors.accent_press};
}}
QToolButton#composerSend:disabled {{
    background: #3a3c42;
}}
"""


class SendButton(QToolButton):
    """The round arrow inside the field; keeps the localised label in ``text``."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("composerSend")
        self._compact = True
        self._glyph_style = "modern"
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAutoRaise(True)
        self.setFixedSize(SEND_PX, SEND_PX)
        self.setIconSize(QSize(18, 18))
        self._paint_glyph()
        self.setText("")

    def _paint_glyph(self) -> None:
        if self._glyph_style == "chinatown":
            self.setIcon(icons.chinatown_icon("send", "#1A1011", 18))
            return
        self.setIcon(icons.icon("send", "#0b0d10", 18))

    def setText(self, text: str) -> None:  # noqa: N802 - Qt name
        super().setText(text)
        if text:
            self.setToolTip(text)
            self.setAccessibleName(text)

    def set_compact(self, compact: bool, glyph_style: str = "modern") -> None:
        """A round arrow in the glass field, the word "Отправить" in the rest."""
        self._compact = bool(compact)
        self._glyph_style = "chinatown" if glyph_style == "chinatown" else "modern"
        if compact:
            self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            self._paint_glyph()
            self.setFixedSize(SEND_PX, SEND_PX)
            self.setMinimumSize(SEND_PX, SEND_PX)
            return
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.setIcon(QIcon())
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16_777_215, 16_777_215)
        self.setFixedHeight(CLASSIC_PX)

    @property
    def compact(self) -> bool:
        return bool(getattr(self, "_compact", True))


class Composer(QFrame):
    """A rounded field with the actions inside it and the send arrow at the end.

    ``line_edit`` is adopted, not replaced: the caller keeps owning it (and its
    return-pressed / draft behaviour).  ``actions`` lists the action names to
    show, in order; the matching buttons are available as
    ``composer.actions["photo"]`` (also re-exported as ``btn_photo`` etc. so the
    existing window code and its retranslate pass are unchanged).
    """

    send_requested = pyqtSignal()

    def __init__(
        self,
        line_edit: QLineEdit,
        parent: Optional[QWidget] = None,
        actions: tuple = ("attach", "photo"),
    ) -> None:
        super().__init__(parent)
        self.setObjectName("composer")
        self._actions: Dict[str, RoundActionButton] = {}
        self._mode: Optional[str] = None
        self._sheet = ""
        self._glow = 0.0
        self._glow_anim = QVariantAnimation(self)
        self._glow_anim.setDuration(220)
        self._glow_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._glow_anim.valueChanged.connect(self._advance_glow)
        self.sync_theme()
        self.setProperty("focused", "false")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        row = QHBoxLayout(self)
        row.setContentsMargins(6, 3, 5, 3)
        row.setSpacing(3)
        self._row = row

        self.input = line_edit
        self.input.setParent(self)
        self.input.setFrame(False)
        self.input.setAttribute(Qt.WidgetAttribute.WA_MacShowFocusRect, False)
        self.input.installEventFilter(self)

        for name in actions:
            self.add_action(name)
        for button in self._actions.values():
            row.addWidget(button)
        row.addSpacing(2)
        row.addWidget(self.input, 1)

        self.btn_send = SendButton(self)
        self.btn_send.clicked.connect(self.send_requested.emit)
        row.addWidget(self.btn_send)
        self._mode = None
        self._apply_mode()
        self.retint(self._icon_colour())

    # -- actions -------------------------------------------------------------
    def add_action(self, name: str) -> RoundActionButton:
        """Add one action button, already dressed for the current theme."""
        glyph, _key = ACTION_SPECS.get(name, ("chat", "chat"))
        button = RoundActionButton(name, glyph, self)
        button.set_mode(self._mode or self._presentation_mode())
        button.retint(self._icon_colour())
        self._actions[name] = button
        return button

    @property
    def actions(self) -> Dict[str, RoundActionButton]:
        """The round buttons by action name (never ``QWidget.actions()``)."""
        return self._actions

    def action(self, name: str) -> Optional[RoundActionButton]:
        return self._actions.get(name)

    def set_actions(self, names: tuple) -> None:
        """Show exactly these actions, in this order.

        Surfaces that cannot send video or GIFs simply never create the button,
        which is why unsupported actions are absent instead of greyed out.
        """
        row = self.layout()
        if row is None:
            return
        labels = {name: button.text() for name, button in self._actions.items()}
        while row.count():
            item = row.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None and widget not in (self.input, self.btn_send):
                widget.hide()
                widget.deleteLater()
        self._actions.clear()
        for name in names:
            glyph, _key = ACTION_SPECS.get(name, ("chat", "chat"))
            button = RoundActionButton(name, glyph, self)
            button.setText(labels.get(name, ""))
            self._actions[name] = button
            row.addWidget(button)
        row.addSpacing(2)
        row.addWidget(self.input, 1)
        row.addWidget(self.btn_send)
        self._mode = None
        self._apply_mode()
        self.retint(self._icon_colour())

    def set_action_visible(self, name: str, visible: bool) -> None:
        """Show or hide one action without rebuilding the row.

        Used by the room window, where a host can switch photos, video or GIFs
        off for the whole room: the button then disappears instead of offering
        a file picker that the host would reject.
        """
        button = self._actions.get(name)
        if button is None:
            return
        if button.isVisible() != bool(visible):
            button.setVisible(bool(visible))

    def set_send_visible(self, visible: bool) -> None:
        self.btn_send.setVisible(visible)

    def set_send_enabled(self, enabled: bool) -> None:
        self.btn_send.setEnabled(enabled)

    # -- look ----------------------------------------------------------------

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt name
        """Repaint the field's border when the line edit gains or loses focus."""
        if obj is self.input:
            kind = event.type()
            if kind == event.Type.FocusIn:
                self._set_focused(True)
            elif kind == event.Type.FocusOut:
                self._set_focused(False)
        return super().eventFilter(obj, event)

    def _set_focused(self, focused: bool) -> None:
        self.setProperty("focused", "true" if focused else "false")
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self._light(focused)
        self.update()

    # -- light ---------------------------------------------------------------

    def _light(self, on: bool) -> None:
        """Fade the accent bloom in or out instead of snapping the border."""
        try:
            self._glow_anim.stop()
            self._glow_anim.setStartValue(float(self._glow))
            self._glow_anim.setEndValue(1.0 if on else 0.0)
            if abs(self._glow - self._glow_anim.endValue()) > 0.01:
                self._glow_anim.start()
        except (RuntimeError, AttributeError):
            self._glow = 1.0 if on else 0.0

    def _advance_glow(self, value) -> None:
        self._glow = float(value)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt name
        """Draw the soft accent halo that makes the field read as lit glass."""
        super().paintEvent(event)
        if self._glow <= 0.01:
            return
        if themes.is_modern_theme():
            accent = QColor(colors.accent)
        elif themes.is_chinatown_theme():
            accent = QColor(CHINATOWN_ACCENT)
        else:
            return
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            radius = 18.0
            for inset, alpha, width in (
                (1.0, 44, 1.4),
                (3.2, 14, 2.6),
            ):
                rect = QRectF(self.rect()).adjusted(inset, inset, -inset, -inset)
                if rect.width() <= 0 or rect.height() <= 0:
                    continue
                colour = QColor(accent)
                colour.setAlpha(int(alpha * self._glow))
                pen = QPen(colour)
                pen.setWidthF(width)
                painter.setPen(pen)
                r = max(2.0, radius - inset * 0.5)
                painter.drawRoundedRect(rect, r, r)
        finally:
            painter.end()

    def sync_theme(self) -> None:
        """Follow the application theme, including a switch made after build.

        Modern-like is the glass composer: a pill with round glyphs inside it.
        Dark10's keeps its classic graphite row but swaps the attachment words
        for solid silhouettes.  Chinatown keeps the pill, lacquers it in warm
        chestnut and uses its own dew-drop line glyphs.  The other themes keep
        the field and the word buttons they have always had.
        """
        modern = themes.is_modern_theme()
        if modern:
            sheet = COMPOSER_QSS
        elif themes.is_dark10_theme():
            sheet = COMPOSER_DARK10_QSS
        elif themes.is_chinatown_theme():
            sheet = COMPOSER_CHINATOWN_QSS
        else:
            sheet = COMPOSER_CLASSIC_QSS
        if sheet != self._sheet:
            self._sheet = sheet
            self.setStyleSheet(sheet)
        self._apply_mode()
        self.retint(self._icon_colour())

    def _presentation_mode(self) -> str:
        if themes.is_modern_theme():
            return "icon"
        if themes.is_dark10_theme():
            return "solid"
        if themes.is_chinatown_theme():
            return "china"
        return "text"

    def _icon_colour(self) -> str:
        if themes.is_chinatown_theme():
            return CHINATOWN_GLYPH
        if themes.is_dark10_theme():
            return "#BDBDB7"
        if themes.is_dark_theme():
            return colors.glyph
        return "#4a4a4a"

    def _apply_mode(self, mode: Optional[str] = None) -> None:
        """Lay the row out for the current theme.

        Modern-like: ``[glyphs] [field] (send arrow)`` inside one rounded pill.
        Dark10's: ``[solid glyphs] [field] [Отправить]`` on the graphite row.
        Chinatown: ``[dew-drop glyphs] [lacquered field] (amber send bead)``.
        Everything else: ``[field] [ФОТО] [ВИДЕО] … [Отправить]``, the way the
        composer looked before the round buttons existed.
        """
        if mode is None:
            mode = self._presentation_mode()
        if getattr(self, "_mode", None) == mode:
            return
        self._mode = mode
        row = getattr(self, "_row", None)
        for button in self._actions.values():
            button.set_mode(mode)
        send = getattr(self, "btn_send", None)
        if send is not None:
            send.set_compact(
                mode in ("icon", "china"),
                "chinatown" if mode == "china" else "modern",
            )
        if row is None:
            return
        if mode in ("icon", "solid", "china"):
            index = 0
        else:
            index = row.indexOf(self.input) + 1
            if index <= 0:
                index = 1
        for button in self._actions.values():
            row.removeWidget(button)
        for offset, button in enumerate(self._actions.values()):
            row.insertWidget(index + offset, button)
        self.setProperty("mode", "field" if mode == "icon" else mode)
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt name
        self.sync_theme()
        super().showEvent(event)

    def retint(self, glyph: str = colors.glyph) -> None:
        """Re-colour every glyph, for a light theme or a theme switch."""
        for button in self._actions.values():
            button.retint(glyph)

    def retranslate(self) -> None:
        """Refresh the tooltips from the buttons' own (already translated) text."""
        for button in self._actions.values():
            if button.text():
                button.setToolTip(button.text())
        if self.btn_send.text():
            self.btn_send.setToolTip(self.btn_send.text())

    # -- compatibility -------------------------------------------------------
    def text(self) -> str:
        return self.input.text()

    def setText(self, text: str) -> None:  # noqa: N802 - mirrors QLineEdit
        self.input.setText(text)

    def clear(self) -> None:
        self.input.clear()

    def setPlaceholderText(self, text: str) -> None:  # noqa: N802
        self.input.setPlaceholderText(text)

    def setEnabled(self, enabled: bool) -> None:  # noqa: N802
        super().setEnabled(enabled)
        self.input.setEnabled(enabled)
        for button in self._actions.values():
            button.setEnabled(enabled)
        self.btn_send.setEnabled(enabled)


def wrap(
    line_edit: QLineEdit,
    actions: tuple = ("attach", "photo"),
    parent: Optional[QWidget] = None,
) -> Composer:
    """Convenience constructor used by the four surfaces."""
    return Composer(line_edit, parent=parent, actions=actions)


__all__ = [
    "ACTION_SPECS",
    "Composer",
    "COMPOSER_QSS",
    "RoundActionButton",
    "SendButton",
    "colors",
    "wrap",
]
