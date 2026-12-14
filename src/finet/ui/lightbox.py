"""In-app image lightbox viewer with zoom, rotation, and save support."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPixmap, QTransform
from PyQt6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
)

from finet.ui.i18n import T


class ImageLightboxDialog(QDialog):
    """Modal image viewer supporting zoom in/out/reset, 90-degree rotation, and Save As."""

    def __init__(
        self,
        source: bytes | Path | str,
        name: str = "image.png",
        parent=None,
    ):
        super().__init__(parent)
        self._name = str(name or "image.png")
        self._raw_bytes: bytes = b""
        self._source_path: Optional[Path] = None
        self._zoom: float = 1.0
        self._angle: int = 0

        self.setWindowTitle(f"{T('lightbox_title')} — {self._name}")
        self.resize(780, 600)

        pix = QPixmap()
        if isinstance(source, (bytes, bytearray, memoryview)):
            self._raw_bytes = bytes(source)
            pix.loadFromData(self._raw_bytes)
        else:
            p = Path(str(source))
            self._source_path = p
            if p.exists():
                pix = QPixmap(str(p))
                try:
                    self._raw_bytes = p.read_bytes()
                except OSError:
                    pass
        self._base_pixmap = pix

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        self.scroll = QScrollArea(self)
        self.scroll.setWidgetResizable(True)
        self.scroll.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image_label = QLabel(self.scroll)
        self.image_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.scroll.setWidget(self.image_label)
        root.addWidget(self.scroll, 1)

        bar = QHBoxLayout()
        bar.setSpacing(6)
        self.btn_zoom_out = QPushButton(T("lightbox_zoom_out"), self)
        self.btn_zoom_out.clicked.connect(lambda: self._set_zoom(self._zoom / 1.25))
        self.btn_reset = QPushButton(T("lightbox_reset"), self)
        self.btn_reset.clicked.connect(self._reset_view)
        self.btn_zoom_in = QPushButton(T("lightbox_zoom_in"), self)
        self.btn_zoom_in.clicked.connect(lambda: self._set_zoom(self._zoom * 1.25))
        self.btn_rotate = QPushButton(T("lightbox_rotate"), self)
        self.btn_rotate.clicked.connect(self._rotate_cw)
        self.btn_save = QPushButton(T("lightbox_save"), self)
        self.btn_save.clicked.connect(self._save_as)
        self.btn_close = QPushButton(T("close"), self)
        self.btn_close.clicked.connect(self.accept)
        for btn in (
            self.btn_zoom_out,
            self.btn_reset,
            self.btn_zoom_in,
            self.btn_rotate,
        ):
            bar.addWidget(btn)
        bar.addStretch(1)
        bar.addWidget(self.btn_save)
        bar.addWidget(self.btn_close)
        root.addLayout(bar)

        self._render_pixmap()

    def _set_zoom(self, value: float) -> None:
        self._zoom = max(0.15, min(5.0, float(value)))
        self._render_pixmap()

    def _reset_view(self) -> None:
        self._zoom = 1.0
        self._angle = 0
        self._render_pixmap()

    def _rotate_cw(self) -> None:
        self._angle = (self._angle + 90) % 360
        self._render_pixmap()

    def _render_pixmap(self) -> None:
        if self._base_pixmap.isNull():
            self.image_label.setText(T("attachment_unavailable"))
            return
        pix = self._base_pixmap
        if self._angle:
            pix = pix.transformed(
                QTransform().rotate(self._angle),
                Qt.TransformationMode.SmoothTransformation,
            )
        target_w = max(24, int(pix.width() * self._zoom))
        target_h = max(24, int(pix.height() * self._zoom))
        if abs(self._zoom - 1.0) > 1e-3:
            pix = pix.scaled(
                target_w,
                target_h,
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        self.image_label.setPixmap(pix)

    def _save_as(self) -> None:
        dest, _ = QFileDialog.getSaveFileName(self, T("lightbox_save"), self._name)
        if not dest:
            return
        try:
            data = self._raw_bytes
            if not data and self._source_path and self._source_path.exists():
                data = self._source_path.read_bytes()
            if data:
                Path(dest).write_bytes(data)
            elif not self._base_pixmap.isNull():
                self._base_pixmap.save(dest)
        except Exception as exc:
            QMessageBox.warning(self, T("error_title"), str(exc))
