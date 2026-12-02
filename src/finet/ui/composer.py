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

#: Glyph and i18n key per action.  The order here is the order on screen.
ACTION_SPECS = {
    "attach": ("paperclip", "attach"),
    "photo": ("image", "photo"),
    "video": ("video", "video"),
    "gif": ("gif", "gif"),
    "emoji": ("smile", "emoji"),
    "call": ("phone", "call"),
}

#: Round action buttons are 30 px, the send button 32 px: the send arrow is the
#: primary control and reads as slightly heavier without shouting.
ACTION_PX = 30
SEND_PX = 32
GLYPH_PX = 16
#: Height of a word button in the classic themes, and of the send button there.
CLASSIC_PX = 26


class RoundActionButton(QToolButton):
    """A glyph-only button that still carries its localised label.

    ``QToolButton`` in ``IconOnly`` mode paints the icon and keeps ``text()``
    intact, which is exactly what the language switch needs: the window calls
    ``setText(T("photo"))`` and the tooltip follows automatically.
    """

    def __init__(self, name: str, glyph: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.action_name = name
        self._compact = True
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
        # Icon-only means the label is invisible; the tooltip and the accessible
        # name are then the only way to know what the button does.
        if text:
            self.setToolTip(text)
            self.setAccessibleName(text)

    def set_compact(self, compact: bool) -> None:
        """Glyph-only inside the glass field, a word-button in the old themes.

        The classic themes predate the round composer and users know them as
        ``ФОТО`` / ``ВИДЕО`` / ``GIF``: an icon there is a silent redesign of a
        surface someone chose for its familiarity, so it is not done.
        """
        self._compact = bool(compact)
        if compact:
            self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            self.setFixedSize(ACTION_PX, ACTION_PX)
            self.setMinimumSize(ACTION_PX, ACTION_PX)
            self.retint(colors().glyph)
            return
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.setIcon(QIcon())
        # Fixed size is what makes a glyph button round; word buttons size
        # themselves from their text (and from the language).
        self.setMinimumSize(0, 0)
        self.setMaximumSize(16_777_215, 16_777_215)
        self.setFixedHeight(CLASSIC_PX)

    @property
    def compact(self) -> bool:
        return bool(getattr(self, "_compact", True))

    def retint(self, colour: str) -> None:
        if not self.compact:
            return  # a word button has nothing to tint
        glyph, _key = ACTION_SPECS.get(self.action_name, ("chat", "chat"))
        self.setIcon(icons.icon(glyph, colour, GLYPH_PX))


class colors:  # noqa: N801 - tiny palette holder, mirrors dsstyle's vocabulary
    """The composer palette, kept as a class so tests can pin exact values."""

    #: Frosted glass: a translucent white fill over the window's ambient light,
    #: so the field reads as glass rather than as a painted rectangle.  Focus
    #: lifts it one step and warms the border to the accent.
    surface = "rgba(255, 255, 255, 0.040)"
    surface_focus = "rgba(255, 255, 255, 0.060)"
    border = "rgba(255, 255, 255, 0.090)"
    border_focus = "rgba(34, 211, 238, 0.55)"
    glyph = "#c4c9d1"
    glyph_hover = "#e8eaed"
    text = "#e8eaed"
    accent = "#22d3ee"
    accent_press = "#0fb6d0"


#: The classic themes keep the composer they always had: a plain field with a
#: row of word buttons.  No pill, no glass, no glyphs — the theme's own input
#: styling is left alone so Darkness stays Darkness.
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

#: Kept for the callers that still name the old constant.
COMPOSER_FLAT_QSS = COMPOSER_CLASSIC_QSS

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
        self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAutoRaise(True)
        self.setFixedSize(SEND_PX, SEND_PX)
        self.setIconSize(QSize(18, 18))
        self.setIcon(icons.icon("send", "#0b0d10", 18))
        self.setText("")

    def setText(self, text: str) -> None:  # noqa: N802 - Qt name
        super().setText(text)
        if text:
            self.setToolTip(text)
            self.setAccessibleName(text)

    def set_compact(self, compact: bool) -> None:
        """A round arrow in the glass field, the word "Отправить" in the rest."""
        self._compact = bool(compact)
        if compact:
            self.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            self.setIcon(icons.icon("send", "#0b0d10", 18))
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
        #: ``QWidget`` already has an ``actions()`` method, so the round buttons
        #: live in ``_actions`` and are exposed through the ``actions`` property.
        self._actions: Dict[str, RoundActionButton] = {}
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
        # ``sync_theme`` ran before there were buttons to restyle, so the row is
        # laid out once more now that it is complete.
        self._modern = None
        self._apply_mode(themes.is_modern_theme())

    # -- actions -------------------------------------------------------------
    def add_action(self, name: str) -> RoundActionButton:
        """Add one action button, already dressed for the current theme."""
        glyph, _key = ACTION_SPECS.get(name, ("chat", "chat"))
        button = RoundActionButton(name, glyph, self)
        button.set_compact(self._modern if self._modern is not None else themes.is_modern_theme())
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
        # Keep whichever labels the window already resolved, so a rebuild after
        # a room-config change does not silently drop back to English.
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
        # Rebuilt buttons start compact; put the row back the way this theme
        # wants it (glyphs on the left, or words after the field).
        self._modern = None
        self._apply_mode(themes.is_modern_theme())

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
            # The composer was torn down between the focus event and now.
            self._glow = 1.0 if on else 0.0

    def _advance_glow(self, value) -> None:
        self._glow = float(value)
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt name
        """Draw the soft accent halo that makes the field read as lit glass."""
        super().paintEvent(event)
        if self._glow <= 0.01 or not themes.is_modern_theme():
            return
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            radius = 18.0
            # One ring of light, not a glow: the border already turns cyan on
            # focus, and a stack of haloes read as a toy.
            for inset, alpha, width in (
                (1.0, 44, 1.4),
                (3.2, 14, 2.6),
            ):
                rect = QRectF(self.rect()).adjusted(inset, inset, -inset, -inset)
                if rect.width() <= 0 or rect.height() <= 0:
                    continue
                colour = QColor(colors.accent)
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

        Only Modern-like is the glass composer: a pill with round glyphs inside
        it.  The five classic themes keep the field and the word buttons they
        have always had — see :meth:`_apply_mode`.
        """
        modern = themes.is_modern_theme()
        sheet = COMPOSER_QSS if modern else COMPOSER_CLASSIC_QSS
        if sheet != self._sheet:
            self._sheet = sheet
            self.setStyleSheet(sheet)
        self._apply_mode(modern)
        glyph = colors.glyph if themes.is_dark_theme() else "#4a4a4a"
        for button in self._actions.values():
            button.retint(glyph)

    def _apply_mode(self, modern: bool) -> None:
        """Lay the row out for the current theme.

        Modern-like: ``[glyphs] [field] (send arrow)`` inside one rounded pill.
        Everything else: ``[field] [ФОТО] [ВИДЕО] … [Отправить]``, the way the
        composer looked before the round buttons existed.
        """
        if getattr(self, "_modern", None) == modern:
            return
        self._modern = bool(modern)
        row = getattr(self, "_row", None)
        for button in self._actions.values():
            button.set_compact(modern)
        send = getattr(self, "btn_send", None)
        if send is not None:
            send.set_compact(modern)
        if row is None:
            return
        if modern:
            index = 0
        else:
            index = row.indexOf(self.input) + 1
            if index <= 0:
                index = 1
        for button in self._actions.values():
            row.removeWidget(button)
        for offset, button in enumerate(self._actions.values()):
            row.insertWidget(index + offset, button)
        self.setProperty("mode", "field" if modern else "row")
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt name
        # A theme may have changed while this chat was hidden behind another tab.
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
