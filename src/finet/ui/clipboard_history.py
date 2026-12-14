"""In-app clipboard history dialog and manager (Ctrl+Shift+V)."""
from __future__ import annotations

import time
from typing import Callable, List, Optional

from PyQt6.QtCore import QObject, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from finet.ui.i18n import T
from finet.ui.icons import theme_icon

MAX_CLIPBOARD_ENTRIES = 50

_GLOBAL_MANAGER: Optional["ClipboardHistoryManager"] = None


def clipboard_manager() -> Optional["ClipboardHistoryManager"]:
    return _GLOBAL_MANAGER


def record_clipboard_text(text: str, source: str = "copy") -> None:
    mgr = _GLOBAL_MANAGER
    if mgr is not None:
        mgr.record(text, source=source)


class ClipboardHistoryManager(QObject):
    """Tracks a bounded history of text copied or pasted inside Fi.Net."""

    changed = pyqtSignal()

    def __init__(self, parent: Optional[QObject] = None, max_items: int = MAX_CLIPBOARD_ENTRIES) -> None:
        super().__init__(parent)
        self._max_items = max(10, int(max_items))
        self._entries: List[dict] = []
        self._enabled = True

    @classmethod
    def install_global(cls, parent: Optional[QObject] = None) -> "ClipboardHistoryManager":
        global _GLOBAL_MANAGER
        mgr = cls(parent=parent)
        _GLOBAL_MANAGER = mgr
        cb = QApplication.clipboard()
        if cb is not None:
            cb.dataChanged.connect(mgr._on_system_clipboard_changed)
        return mgr

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    def _on_system_clipboard_changed(self) -> None:
        if not self._enabled:
            return
        app = QApplication.instance()
        if app is None or app.activeWindow() is None:
            return
        cb = QApplication.clipboard()
        if cb is None:
            return
        txt = str(cb.text() or "").strip()
        if txt:
            self.record(txt, source="copy")

    def record(self, text: str, source: str = "copy") -> None:
        if not self._enabled:
            return
        cleaned = str(text or "").strip()
        if not cleaned:
            return
        # Deduplicate most recent identical entry and promote to top
        self._entries = [row for row in self._entries if row.get("text") != cleaned]
        self._entries.insert(
            0,
            {"text": cleaned[:4000], "ts": time.time(), "source": str(source or "copy")},
        )
        del self._entries[self._max_items :]
        self.changed.emit()

    def entries(self) -> List[dict]:
        return list(self._entries)

    def clear(self) -> None:
        self._entries.clear()
        self.changed.emit()


class ClipboardHistoryDialog(QDialog):
    """Searchable popup showing Fi.Net's internal copy/paste buffer."""

    def __init__(
        self,
        manager: ClipboardHistoryManager,
        theme: str = "",
        on_insert: Optional[Callable[[str], None]] = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self._manager = manager
        self._theme = theme
        self._on_insert = on_insert
        self.setWindowTitle(T("clip_title"))
        self.resize(500, 420)

        lay = QVBoxLayout(self)
        top = QHBoxLayout()
        hdr = QLabel(T("clip_hint"))
        hdr.setWordWrap(True)
        top.addWidget(hdr, 1)
        self.btn_clear = QPushButton(T("clip_clear"))
        self.btn_clear.setIcon(theme_icon("clear", self._theme, size=16))
        self.btn_clear.clicked.connect(self._clear)
        top.addWidget(self.btn_clear)
        lay.addLayout(top)

        self.search = QLineEdit()
        self.search.setPlaceholderText(T("clip_search_placeholder"))
        self.search.textChanged.connect(self._populate)
        lay.addWidget(self.search)

        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(lambda _it: self._activate_selected(insert=True))
        lay.addWidget(self.list, 1)

        btns = QHBoxLayout()
        self.btn_copy = QPushButton(T("clip_copy_btn"))
        self.btn_copy.setIcon(theme_icon("copy", self._theme, size=16))
        self.btn_copy.clicked.connect(lambda: self._activate_selected(insert=False))
        btns.addWidget(self.btn_copy)
        if self._on_insert is not None:
            self.btn_insert = QPushButton(T("clip_insert_btn"))
            self.btn_insert.setIcon(theme_icon("send", self._theme, size=16))
            self.btn_insert.clicked.connect(lambda: self._activate_selected(insert=True))
            btns.addWidget(self.btn_insert)
        btns.addStretch(1)
        self.btn_close = QPushButton(T("btn_close"))
        self.btn_close.clicked.connect(self.accept)
        btns.addWidget(self.btn_close)
        lay.addLayout(btns)

        self._manager.changed.connect(self._populate)
        self._populate()

    def _populate(self) -> None:
        q = str(self.search.text() or "").strip().lower()
        self.list.clear()
        for row in self._manager.entries():
            txt = str(row.get("text") or "")
            if q and q not in txt.lower():
                continue
            stamp = time.strftime("%H:%M", time.localtime(float(row.get("ts") or time.time())))
            preview = " ".join(txt.splitlines())
            if len(preview) > 96:
                preview = preview[:93] + "..."
            item = QListWidgetItem(f"[{stamp}]  {preview}")
            item.setData(Qt.ItemDataRole.UserRole, txt)
            item.setToolTip(txt[:800])
            self.list.addItem(item)
        if self.list.count() > 0:
            self.list.setCurrentRow(0)

    def _activate_selected(self, insert: bool = False) -> None:
        item = self.list.currentItem()
        if item is None:
            return
        txt = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not txt:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(txt)
        if insert and self._on_insert is not None:
            self._on_insert(txt)
            self.accept()

    def _clear(self) -> None:
        self._manager.clear()
        self._populate()
