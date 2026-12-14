"""Right-click copy for every chat surface.

``QTextBrowser`` copies a *selection* out of the box.  A chat is read line by
line, though, and expecting the user to select the line first is the reason
people keep asking for "copy message".  This helper finds the block under the
cursor, falls back to the selection, and puts the result on the clipboard.

The callers that know a message id (Fi.t2t) pass their exact stored text as
``preferred`` so the copied line never contains the rendered nickname prefix.
"""
from __future__ import annotations

from typing import Optional

from PyQt6.QtGui import QTextCursor
from PyQt6.QtWidgets import QApplication, QMenu, QTextBrowser, QWidget

from finet.ui.clipboard_history import record_clipboard_text
from finet.ui.i18n import T


def selected_text(browser: QTextBrowser) -> str:
    cursor = browser.textCursor()
    return cursor.selectedText().replace("\u2029", "\n").strip() if cursor else ""


def block_text_at(browser: QTextBrowser, pos) -> str:
    cursor = browser.cursorForPosition(pos)
    if cursor is None:
        return ""
    cursor.select(QTextCursor.SelectionType.BlockUnderCursor)
    return cursor.selectedText().replace("\u2029", "\n").strip()


def show_copy_menu(
    browser: QTextBrowser,
    pos,
    parent: Optional[QWidget] = None,
    preferred: str = "",
) -> None:
    """Offer "Copy message" for the line under ``pos`` (selection wins)."""
    selected = selected_text(browser)
    text = selected or str(preferred or "").strip() or block_text_at(browser, pos)
    if not text:
        return
    def _copy() -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(text)
        record_clipboard_text(text, source="copy")

    menu = QMenu(parent or browser)
    menu.addAction(T("t2t_copy_message"), _copy)
    menu.exec(browser.mapToGlobal(pos))
