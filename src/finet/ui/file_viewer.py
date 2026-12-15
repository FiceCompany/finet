"""Built-in text, source code, and ZIP archive viewer."""
from __future__ import annotations

import zipfile
from pathlib import Path

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QDesktopServices, QFont, QTextCursor
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from finet.ui.i18n import T
from finet.ui.icons import theme_icon

PREVIEW_TEXT_EXTS = frozenset({
    ".txt", ".md", ".markdown", ".json", ".jsonl", ".py", ".pyw", ".rs",
    ".ts", ".tsx", ".js", ".jsx", ".html", ".htm", ".css", ".scss", ".xml",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".csv", ".tsv",
    ".log", ".sh", ".bat", ".ps1", ".sql", ".c", ".h", ".cpp", ".hpp",
    ".java", ".go", ".rb", ".php", ".env",
})
PREVIEW_ARCHIVE_EXTS = frozenset({".zip"})
MAX_PREVIEW_BYTES = 2 * 1024 * 1024
MAX_ZIP_ENTRIES = 1000


def can_preview_file(path: Path) -> bool:
    ext = Path(path).suffix.lower()
    return ext in PREVIEW_TEXT_EXTS or ext in PREVIEW_ARCHIVE_EXTS


def _human_size(n: int) -> str:
    val = float(max(0, int(n or 0)))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{int(val)} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{n} B"


class FilePreviewDialog(QDialog):
    """Lightweight read-only viewer for text/code files and ZIP archives."""

    def __init__(self, path: Path, theme: str = "", parent=None, *, title: str = "", raw_bytes: bytes | None = None) -> None:
        super().__init__(parent)
        self._path = Path(path)
        self._theme = theme
        display_name = title or self._path.name
        self.setWindowTitle(T("file_viewer_title", name=display_name))
        self.resize(740, 540)
        lay = QVBoxLayout(self)

        is_zip = raw_bytes is None and self._path.suffix.lower() in PREVIEW_ARCHIVE_EXTS
        if is_zip:
            self.table = QTableWidget(0, 3)
            self.table.setHorizontalHeaderLabels([
                T("file_viewer_zip_col_name"),
                T("file_viewer_zip_col_size"),
                T("file_viewer_zip_col_comp"),
            ])
            self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            self.table.cellDoubleClicked.connect(self._preview_zip_entry)
            lay.addWidget(self.table, 1)
            self._load_zip()
        else:
            find_row = QHBoxLayout()
            self.find_edit = QLineEdit()
            self.find_edit.setPlaceholderText(T("file_viewer_find_ph"))
            self.find_edit.returnPressed.connect(self._find_next)
            self.btn_find = QPushButton(T("file_viewer_find_next"))
            self.btn_find.setIcon(theme_icon("search", theme, size=14))
            self.btn_find.clicked.connect(self._find_next)
            self.btn_copy = QPushButton(T("file_viewer_copy"))
            self.btn_copy.setIcon(theme_icon("copy", theme, size=14))
            self.btn_copy.clicked.connect(self._copy_all)
            find_row.addWidget(self.find_edit, 1)
            find_row.addWidget(self.btn_find)
            find_row.addWidget(self.btn_copy)
            lay.addLayout(find_row)

            self.editor = QPlainTextEdit()
            self.editor.setReadOnly(True)
            self.editor.setFont(QFont("Consolas", 10))
            lay.addWidget(self.editor, 1)

            self.lbl_note = QLabel("")
            self.lbl_note.setStyleSheet("color: palette(mid);")
            self.lbl_note.setVisible(False)
            lay.addWidget(self.lbl_note)
            self._load_text(raw_bytes)

        bottom = QHBoxLayout()
        if raw_bytes is None and self._path.exists():
            self.btn_open_ext = QPushButton(T("file_viewer_open_ext"))
            self.btn_open_ext.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self._path))))
            bottom.addWidget(self.btn_open_ext)
        bottom.addStretch(1)
        box = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        box.rejected.connect(self.reject)
        bottom.addWidget(box)
        lay.addLayout(bottom)

    def _load_text(self, raw_bytes: bytes | None) -> None:
        if raw_bytes is not None:
            data = raw_bytes[:MAX_PREVIEW_BYTES]
            truncated = len(raw_bytes) > MAX_PREVIEW_BYTES
        else:
            try:
                size = self._path.stat().st_size
                truncated = size > MAX_PREVIEW_BYTES
                with self._path.open("rb") as h:
                    data = h.read(MAX_PREVIEW_BYTES)
            except OSError as exc:
                self.editor.setPlainText(str(exc))
                return
        text = data.decode("utf-8", errors="replace")
        self.editor.setPlainText(text)
        if truncated:
            self.lbl_note.setText(T("file_viewer_truncated"))
            self.lbl_note.setVisible(True)

    def _load_zip(self) -> None:
        self._zip_entries: list[zipfile.ZipInfo] = []
        try:
            with zipfile.ZipFile(self._path, "r") as zf:
                infos = zf.infolist()[:MAX_ZIP_ENTRIES]
        except Exception as exc:
            self.table.setRowCount(1)
            self.table.setItem(0, 0, QTableWidgetItem(str(exc)))
            return
        self._zip_entries = infos
        self.table.setRowCount(len(infos))
        for i, info in enumerate(infos):
            self.table.setItem(i, 0, QTableWidgetItem(info.filename))
            self.table.setItem(i, 1, QTableWidgetItem(_human_size(info.file_size)))
            self.table.setItem(i, 2, QTableWidgetItem(_human_size(info.compress_size)))

    def _preview_zip_entry(self, row: int, _col: int) -> None:
        if not (0 <= row < len(getattr(self, "_zip_entries", []))):
            return
        info = self._zip_entries[row]
        if info.is_dir():
            return
        ext = Path(info.filename).suffix.lower()
        if ext not in PREVIEW_TEXT_EXTS and info.file_size > MAX_PREVIEW_BYTES:
            return
        try:
            with zipfile.ZipFile(self._path, "r") as zf:
                with zf.open(info, "r") as member:
                    raw = member.read(MAX_PREVIEW_BYTES + 1)
        except Exception:
            return
        FilePreviewDialog(
            Path(info.filename),
            theme=self._theme,
            parent=self,
            title=f"{self._path.name}/{info.filename}",
            raw_bytes=raw,
        ).exec()

    def _find_next(self) -> None:
        needle = self.find_edit.text()
        if not needle or not hasattr(self, "editor"):
            return
        if not self.editor.find(needle):
            cursor = self.editor.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.Start)
            self.editor.setTextCursor(cursor)
            self.editor.find(needle)

    def _copy_all(self) -> None:
        if hasattr(self, "editor"):
            QApplication.clipboard().setText(self.editor.toPlainText())
