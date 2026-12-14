"""E2EE Safety Number verification dialog with QR code and fingerprint copy."""
from __future__ import annotations

import io
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QFont, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from finet.ui.i18n import T
from finet.ui.icons import theme_icon


class SafetyNumberDialog(QDialog):
    """Display symmetric 60-digit E2EE safety number, hex fingerprint, and optional QR."""

    def __init__(
        self,
        peer_name: str,
        safety_digits: str,
        hex_fp: str,
        theme: str = "",
        parent=None,
    ):
        super().__init__(parent)
        self._safety_digits = str(safety_digits or "").strip()
        self._hex_fp = str(hex_fp or "").strip()
        self.setWindowTitle(f"{T('safety_num_title')} — {peer_name}")
        self.setMinimumWidth(440)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        hint = QLabel(T("safety_num_hint").format(name=peer_name), self)
        hint.setWordWrap(True)
        root.addWidget(hint)

        self.qr_label = QLabel(self)
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        qr_pix = self._build_qr(self._safety_digits or self._hex_fp)
        if qr_pix is not None:
            self.qr_label.setPixmap(qr_pix)
            root.addWidget(self.qr_label)
        else:
            self.qr_label.hide()

        groups = self._safety_digits.split()
        rows = ["   ".join(groups[i : i + 4]) for i in range(0, len(groups), 4)]
        self.lbl_digits = QLabel("\n".join(rows) if rows else "—", self)
        self.lbl_digits.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mono = QFont("Consolas", 13)
        mono.setBold(True)
        self.lbl_digits.setFont(mono)
        self.lbl_digits.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.lbl_digits)

        self.lbl_hex = QLabel(
            f"{T('safety_num_fingerprint')}: {self._hex_fp or '—'}", self
        )
        self.lbl_hex.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_hex.setWordWrap(True)
        self.lbl_hex.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        root.addWidget(self.lbl_hex)

        btns = QHBoxLayout()
        self.btn_copy = QPushButton(T("safety_num_copy"), self)
        self.btn_copy.setIcon(theme_icon("copy", theme))
        self.btn_copy.clicked.connect(self._copy_value)
        self.btn_close = QPushButton(T("close"), self)
        self.btn_close.clicked.connect(self.accept)
        btns.addWidget(self.btn_copy)
        btns.addStretch(1)
        btns.addWidget(self.btn_close)
        root.addLayout(btns)

    @staticmethod
    def _build_qr(data: str) -> QPixmap | None:
        if not data:
            return None
        try:
            import qrcode  # type: ignore

            img = qrcode.make(data)
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            pix = QPixmap()
            pix.loadFromData(buf.getvalue(), "PNG")
            if not pix.isNull():
                return pix.scaled(160, 160, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation)
        except Exception:
            pass
        return None

    def _copy_value(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(f"{self._safety_digits}\nSHA-256: {self._hex_fp}".strip())
        self.btn_copy.setText(T("safety_num_copied"))
