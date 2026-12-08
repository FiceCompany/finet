"""The "you have unsaved changes" reminder used by every settings screen.

Fi.Net has two kinds of settings.  Some apply the moment they are touched (the
network tab writes through on focus-out), and some only apply when the user
presses Save (theme, profile, devices).  The second kind is what people report
as "I changed it, closed the window, nothing happened" — the fields look like
they took effect.  This bar makes the pending state visible, puts a Save button
where one is actually needed, and asks before a window with pending edits closes.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, List, Optional

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractButton,
    QAbstractSlider,
    QComboBox,
    QDoubleSpinBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QWidget,
    QTextEdit,
)

from finet.ui.i18n import T

logger = logging.getLogger("finet.ui.unsaved")


def _value(widget: Any) -> Any:
    """The widget's current value, in a form comparable across calls."""
    if isinstance(widget, (QTextEdit, QPlainTextEdit)):
        return widget.toPlainText()
    if isinstance(widget, QLineEdit):
        return widget.text()
    # A combo is keyed by both row and item data: a picker whose items carry no
    # data would otherwise look unchanged however much the user moves it.
    if isinstance(widget, QComboBox):
        return (widget.currentIndex(), widget.currentData())
    if isinstance(widget, (QAbstractSlider, QSpinBox, QDoubleSpinBox)):
        return widget.value()
    if isinstance(widget, QAbstractButton):
        return widget.isChecked() if widget.isCheckable() else None
    getter = getattr(widget, "currentText", None)
    if callable(getter):
        return getter()
    return None


class UnsavedBar(QWidget):
    """A banner that appears while watched fields differ from their last save.

    ``on_save`` is the settings screen's own save routine; the banner's button
    calls it, and the banner re-baselines when the save returns without raising.
    """

    #: True when something is still pending.  Screens use it to decide whether
    #: closing needs asking.
    dirty_changed = pyqtSignal(bool)

    def __init__(self, on_save: Optional[Callable[[], None]] = None, parent=None,
                 show_button: bool = True):
        super().__init__(parent)
        self.on_save = on_save
        self._watched: List[Any] = []
        self._getters: List[Callable[[], Any]] = []
        self._baseline: List[Any] = []
        self._dirty = False
        self._loading = False

        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 4, 8, 4)
        self.label = QLabel(T("unsaved_changes"))
        self.label.setWordWrap(True)
        self.label.setStyleSheet(
            "background: rgba(255, 193, 7, 0.18); border: 1px solid rgba(255, 193, 7, 0.6);"
            " border-radius: 6px; padding: 6px 8px;"
        )
        layout.addWidget(self.label, 1)
        self.button = QPushButton(T("save"))
        self.button.clicked.connect(self._save)
        self.button.setVisible(show_button)
        layout.addWidget(self.button)
        # Nothing is pending until the user moves something.
        self.setVisible(False)

    # ── wiring ───────────────────────────────────────────────────────────────
    def watch(self, *widgets: Any) -> "UnsavedBar":
        """Start tracking ``widgets`` and take the current state as saved."""
        for widget in widgets:
            if widget is None or widget in self._watched:
                continue
            self._watched.append(widget)
            for signal in self._signals(widget):
                signal.connect(self._check)
        self.set_saved()
        return self

    def watch_value(self, getter: Callable[[], Any], *signals) -> "UnsavedBar":
        """Track a value that lives outside a widget.

        The picked avatar is a path on the dialog, not a widget: without this the
        banner would stay hidden after the user chose a new picture, which is
        exactly the change that most needs saving.
        """
        self._getters.append(getter)
        try:
            self._baseline.append(getter())
        except Exception:  # noqa: BLE001 - unreadable now, compared once it works
            self._baseline.append(None)
        for signal in signals:
            if signal is not None:
                signal.connect(self._check)
        self._check()
        return self

    @staticmethod
    def _signals(widget: Any) -> list:
        if isinstance(widget, QAbstractButton):
            return [widget.toggled] if widget.isCheckable() else []
        if isinstance(widget, QComboBox):
            return [widget.currentIndexChanged]
        if isinstance(widget, (QLineEdit, QTextEdit, QPlainTextEdit)):
            return [widget.textChanged]
        if isinstance(widget, (QAbstractSlider, QSpinBox, QDoubleSpinBox)):
            return [widget.valueChanged]
        return []

    def _snapshot(self) -> List[Any]:
        values = []
        for widget in self._watched:
            try:
                values.append(_value(widget))
            except RuntimeError:
                # A watched widget that Qt destroyed: keep its slot so the
                # comparison against the baseline stays index-aligned.
                values.append(None)
        for getter in self._getters:
            try:
                values.append(getter())
            except Exception:  # noqa: BLE001 - an unreadable value is not a change
                values.append(None)
        return values

    # ── state ────────────────────────────────────────────────────────────────
    @property
    def dirty(self) -> bool:
        return self._dirty

    def _check(self, *_ignored) -> None:
        if self._loading:
            return
        self._set_dirty(self._snapshot() != self._baseline)

    def _set_dirty(self, dirty: bool) -> None:
        dirty = bool(dirty)
        if dirty == self._dirty:
            return
        self._dirty = dirty
        self.setVisible(dirty)
        self.dirty_changed.emit(dirty)

    def set_saved(self) -> None:
        """Accept the current field values as the new baseline (and hide)."""
        self._loading = True
        try:
            self._baseline = self._snapshot()
        finally:
            self._loading = False
        self._set_dirty(False)

    def rebaseline(self, widget: Any) -> None:
        """Re-read one widget's baseline, leaving the others untouched."""
        try:
            position = self._watched.index(widget)
        except ValueError:
            return
        self._loading = True
        try:
            self._baseline[position] = _value(widget)
        except RuntimeError:
            pass
        finally:
            self._loading = False
        self._check()

    def fill(self, widget: Any, apply: Callable[[], Any]) -> None:
        """Populate ``widget`` from code and treat the result as saved state.

        Used by the asynchronous pickers: the camera list arrives seconds after
        the dialog is built, and refilling a combo is not the user changing it.
        """
        widget.blockSignals(True)
        try:
            apply()
        finally:
            widget.blockSignals(False)
        self.rebaseline(widget)

    def mark_dirty(self) -> None:
        """Force the banner for a screen whose state lives outside its widgets."""
        self._set_dirty(True)

    def retranslate(self) -> None:
        self.label.setText(T("unsaved_changes"))
        self.button.setText(T("save"))

    # ── actions ──────────────────────────────────────────────────────────────
    def _save(self) -> None:
        # A failed save must leave the banner up: the changes are still unsaved.
        if self.save():
            self.set_saved()

    def save(self) -> bool:
        """Run the screen's save routine.  Returns whether it succeeded."""
        if self.on_save is None:
            return False
        try:
            outcome = self.on_save()
        except Exception as exc:  # noqa: BLE001 - a failed save must stay pending
            logger.warning("unsaved-changes save failed: %s", exc)
            QMessageBox.warning(self.window(), T("msg_err"), str(exc))
            return False
        # A screen may reject a value it cannot store (an invalid server
        # address).  Treat that as "not saved" so the close prompt stays open.
        return outcome is not False

    def confirm_close(self) -> bool:
        """Ask about pending edits.  True means "it is safe to close"."""
        if not self._dirty:
            return True
        box = QMessageBox(self.window())
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(T("unsaved_changes"))
        box.setText(T("unsaved_close"))
        box.setStandardButtons(
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel
        )
        chosen = box.exec()
        if chosen == QMessageBox.StandardButton.Cancel:
            return False
        if chosen == QMessageBox.StandardButton.Save:
            if not self.save():
                return False
            # The changes are stored now: the banner must stop claiming they
            # are not, especially since this window closes on the spot.
            self.set_saved()
            return True
        return True


def confirm_unsaved(*bars: Optional[UnsavedBar]) -> bool:
    """Ask every screen that still has pending edits.  True means safe to close.

    The hub hosts several settings tabs and a window closes all of them at
    once, so each tab has to be asked before the window goes away.
    """
    for bar in bars:
        if bar is not None and not bar.confirm_close():
            return False
    return True
