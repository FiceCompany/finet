"""Shared attachment mini-preview bar, clipboard paste, and optimized DnD helpers."""
from __future__ import annotations

import os
import time
import uuid
from pathlib import Path
from typing import List, Optional

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QImage, QPixmap
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from finet.core.config import DATA_DIR
from finet.core.media_compress import compress_attachment
from finet.ui.i18n import T
from finet.ui.icons import theme_icon
from finet.ui.media import VIDEO_SUFFIXES

PHOTO_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"})


def has_droppable_content(mime_data) -> bool:
    """Fast O(1) dragEnter check — touches zero filesystem paths until drop."""
    if mime_data is None:
        return False
    return bool(mime_data.hasUrls() or mime_data.hasImage() or mime_data.hasText())


def human_size(size: int) -> str:
    val = float(max(0, int(size or 0)))
    for unit in ("B", "KB", "MB", "GB"):
        if val < 1024.0 or unit == "GB":
            return f"{val:.0f} {unit}" if unit == "B" else f"{val:.1f} {unit}"
        val /= 1024.0
    return f"{val:.1f} GB"


def _pasted_dir() -> Path:
    d = DATA_DIR / "temp" / "pasted"
    d.mkdir(parents=True, exist_ok=True)
    return d


def extract_clipboard_files(mime_data) -> List[Path]:
    """Return local file paths or materialize clipboard image into a temp PNG."""
    if mime_data is None:
        return []
    out: List[Path] = []
    if mime_data.hasUrls():
        for url in mime_data.urls():
            if url.isLocalFile():
                p = Path(url.toLocalFile())
                if p.is_file():
                    out.append(p)
        if out:
            return out
    if mime_data.hasImage():
        img = mime_data.imageData()
        if isinstance(img, QImage) and not img.isNull():
            target = _pasted_dir() / f"paste_{int(time.time())}_{uuid.uuid4().hex[:6]}.png"
            if img.save(str(target), "PNG"):
                out.append(target)
    return out


def _video_thumb_pixmap(path: Path, size: int = 44) -> Optional[QPixmap]:
    try:
        import cv2  # type: ignore

        cap = cv2.VideoCapture(str(path))
        ok, frame = cap.read()
        cap.release()
        if not ok or frame is None:
            return None
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        h, w, ch = rgb.shape
        qimg = QImage(rgb.data, w, h, ch * w, QImage.Format.Format_RGB888).copy()
        return QPixmap.fromImage(qimg).scaled(
            size,
            size,
            Qt.AspectRatioMode.KeepAspectRatioByExpanding,
            Qt.TransformationMode.SmoothTransformation,
        )
    except Exception:
        return None


class AttachPreviewBar(QFrame):
    """Horizontal mini-preview strip for staged photos, videos, and files."""

    send_requested = pyqtSignal()
    cleared = pyqtSignal()

    def __init__(self, theme: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._items: List[Path] = []
        self.setObjectName("AttachPreviewBar")
        self.setVisible(False)

        root = QHBoxLayout(self)
        root.setContentsMargins(6, 4, 6, 4)
        root.setSpacing(6)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setMaximumHeight(68)
        self._strip = QWidget()
        self._strip_layout = QHBoxLayout(self._strip)
        self._strip_layout.setContentsMargins(0, 0, 0, 0)
        self._strip_layout.setSpacing(6)
        self._strip_layout.addStretch(1)
        self._scroll.setWidget(self._strip)
        root.addWidget(self._scroll, 1)

        self.chk_compress = QCheckBox(T("compress_attach_chk"))
        root.addWidget(self.chk_compress)

        self.btn_send_all = QPushButton(T("attach_send_all"))
        self.btn_send_all.setIcon(theme_icon("send", self._theme, size=14))
        self.btn_send_all.clicked.connect(self.send_requested.emit)
        root.addWidget(self.btn_send_all)

        self.btn_clear = QPushButton()
        self.btn_clear.setIcon(theme_icon("cancel", self._theme, size=14))
        self.btn_clear.setToolTip(T("attach_clear_all"))
        self.btn_clear.setFixedSize(26, 26)
        self.btn_clear.clicked.connect(self.clear)
        root.addWidget(self.btn_clear)

    def compress_enabled(self) -> bool:
        return bool(self.chk_compress.isChecked())

    def set_theme(self, theme: str) -> None:
        self._theme = theme
        self.chk_compress.setText(T("compress_attach_chk"))
        self.btn_send_all.setText(T("attach_send_all"))
        self.btn_send_all.setIcon(theme_icon("send", self._theme, size=14))
        self.btn_clear.setIcon(theme_icon("cancel", self._theme, size=14))
        self._rebuild()

    def add_paths(self, paths: List[Path]) -> None:
        added = False
        existing = {str(p) for p in self._items}
        for raw in paths:
            p = Path(raw)
            if p.is_file() and str(p) not in existing:
                self._items.append(p)
                existing.add(str(p))
                added = True
        if added:
            self._rebuild()

    def items(self) -> List[Path]:
        return list(self._items)

    def take_all(self) -> List[Path]:
        taken = list(self._items)
        do_compress = self.compress_enabled()
        self.clear()
        if not do_compress:
            return taken
        out: List[Path] = []
        for p in taken:
            sfx = p.suffix.lower()
            comp_path, _changed = compress_attachment(
                p,
                is_photo=sfx in PHOTO_SUFFIXES,
                is_video=sfx in VIDEO_SUFFIXES,
            )
            out.append(comp_path)
        return out

    def has_items(self) -> bool:
        return bool(self._items)

    def remove_at(self, idx: int) -> None:
        if 0 <= idx < len(self._items):
            self._items.pop(idx)
            self._rebuild()
            if not self._items:
                self.cleared.emit()

    def clear(self) -> None:
        self._items.clear()
        self._rebuild()
        self.cleared.emit()

    def _rebuild(self) -> None:
        while self._strip_layout.count() > 1:
            child = self._strip_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()
        self.setVisible(bool(self._items))
        for idx, path in enumerate(self._items):
            chip = self._make_chip(idx, path)
            self._strip_layout.insertWidget(idx, chip)

    def _make_chip(self, idx: int, path: Path) -> QWidget:
        card = QFrame()
        card.setFrameShape(QFrame.Shape.StyledPanel)
        row = QHBoxLayout(card)
        row.setContentsMargins(6, 4, 4, 4)
        row.setSpacing(6)

        thumb = QLabel()
        thumb.setFixedSize(40, 40)
        thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        suffix = path.suffix.lower()
        if suffix in PHOTO_SUFFIXES:
            pix = QPixmap(str(path))
            if not pix.isNull():
                thumb.setPixmap(
                    pix.scaled(
                        40,
                        40,
                        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
            else:
                thumb.setPixmap(theme_icon("image", self._theme, size=24).pixmap(24, 24))
        elif suffix in VIDEO_SUFFIXES:
            vpix = _video_thumb_pixmap(path, 40)
            if vpix is not None and not vpix.isNull():
                thumb.setPixmap(vpix)
            else:
                thumb.setPixmap(theme_icon("video", self._theme, size=24).pixmap(24, 24))
        else:
            thumb.setPixmap(theme_icon("paperclip", self._theme, size=22).pixmap(22, 22))
        row.addWidget(thumb)

        meta = QVBoxLayout()
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setSpacing(1)
        short_name = path.name if len(path.name) <= 20 else path.name[:17] + "..."
        lbl_name = QLabel(short_name)
        lbl_name.setToolTip(str(path))
        lbl_name.setStyleSheet("font-weight:600;font-size:11px;")
        try:
            sz_txt = human_size(os.path.getsize(path))
        except OSError:
            sz_txt = ""
        lbl_sz = QLabel(sz_txt)
        lbl_sz.setStyleSheet("color:#8b8f98;font-size:10px;")
        meta.addWidget(lbl_name)
        meta.addWidget(lbl_sz)
        row.addLayout(meta)

        btn_rm = QPushButton()
        btn_rm.setIcon(theme_icon("cancel", self._theme, size=12))
        btn_rm.setFixedSize(20, 20)
        btn_rm.clicked.connect(lambda _=False, i=idx: self.remove_at(i))
        row.addWidget(btn_rm)
        return card
