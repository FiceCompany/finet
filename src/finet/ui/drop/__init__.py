"""Fi.Drop tab: hand a file, a folder or a note to a nearby machine once.

The tab has one job the rest of Fi.Net does not: it has to work between two
people who have never met.  So the whole flow is one link — the sender shows a
browser URL and a QR square, and a phone that scans it downloads the payload
from the local web-share page without installing anything.  A receiver running
Fi.Net can instead paste the encrypted code shown under the link.  No contact
is added, and the drop dies the moment the transfer completes.

The view only talks to the network thread through ``drop_*`` commands and
signals; every byte of the transfer lives on the asyncio thread.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Dict, Optional

from PyQt6.QtCore import Qt, QTimer, QUrl
from PyQt6.QtGui import QColor, QDesktopServices, QImage, QPainter, QPixmap
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from finet.core.account import update_mutable_profile
from finet.ui.i18n import T

logger = logging.getLogger("finet.drop_ui")

QR_PX = 220


def _human_bytes(n: int) -> str:
    try:
        value = float(int(n or 0))
    except (TypeError, ValueError):
        return "0 B"
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} TB"


def _qr_matrix(text: str):
    """A QR module matrix from OpenCV, or ``None`` when it cannot be made."""
    try:
        import cv2
    except Exception:
        return None
    try:
        encoder = cv2.QRCodeEncoder_create()
    except Exception:
        return None
    # OpenCV 4 exposes ``encodeString``; the 5.x binding reduced it to
    # ``encode``.  Either one takes the payload and returns a module matrix.
    for name in ("encodeString", "encode"):
        method = getattr(encoder, name, None)
        if method is None:
            continue
        try:
            matrix = method(text)
        except Exception:
            continue
        try:
            if matrix is not None and len(matrix):
                return matrix
        except Exception:
            continue
    return None


def qr_pixmap(link: str, size: int = QR_PX) -> QPixmap:
    """Render a drop link as a square QR; an empty pixmap means no encoder."""
    matrix = _qr_matrix(str(link or ""))
    if matrix is None:
        return QPixmap()
    try:
        rows, cols = len(matrix), len(matrix[0])
    except Exception:
        return QPixmap()
    border = 4
    modules = max(rows, cols) + border * 2
    scale = max(1, size // max(1, modules))
    side = modules * scale
    image = QImage(side, side, QImage.Format.Format_RGB32)
    image.fill(QColor(255, 255, 255))
    painter = QPainter(image)
    try:
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0))
        for y in range(rows):
            row = matrix[y]
            for x in range(cols):
                if int(row[x]):
                    painter.drawRect((border + x) * scale, (border + y) * scale, scale, scale)
    finally:
        painter.end()
    return QPixmap.fromImage(image)


def _default_dir() -> str:
    home = Path.home()
    for name in ("Downloads", "Загрузки"):
        candidate = home / name
        if candidate.is_dir():
            return str(candidate)
    return str(home)


class DropView(QWidget):
    def __init__(self, account, network, parent=None, password: str = ""):
        super().__init__(parent)
        self.account = account
        self.network = network
        self.password = str(password or "")
        self._share: Dict[str, Any] = {}
        self._receive_id = ""
        self._receive_dir = _default_dir()
        self._last_path = ""
        self._share_state = ""
        #: Last Guest Portal snapshot from the network thread.
        self._guest: Dict[str, Any] = {}
        # The countdown used to freeze at "1 min" because it was only redrawn
        # on a signal; a cheap timer keeps it true while the panel is open.
        self._expiry_timer = QTimer(self)
        self._expiry_timer.setInterval(15_000)
        self._expiry_timer.timeout.connect(self._refresh_expiry)
        # The portal's invitation is short-lived, so its clock is shown to the
        # second; one timer also decides when "New QR" becomes clickable.
        self._guest_timer = QTimer(self)
        self._guest_timer.setInterval(1_000)
        self._guest_timer.timeout.connect(self._refresh_guest_clock)
        try:
            network.drop_shared.connect(self._on_shared)
            network.drop_progress.connect(self._on_progress)
            network.drop_done.connect(self._on_done)
            network.drop_error.connect(self._on_error)
            network.guest_portal_changed.connect(self._on_guest_portal)
            network.guest_devices_changed.connect(self._on_guest_devices)
        except Exception:
            logger.debug("drop signals are unavailable on this network object")

        root = QVBoxLayout(self)
        self.lbl_hint = QLabel(T("drop_hint"))
        self.lbl_hint.setWordWrap(True)
        self.lbl_hint.setStyleSheet("color:#8b8f98;")
        root.addWidget(self.lbl_hint)

        root.addWidget(self._build_send_box(), 0)
        root.addWidget(self._build_receive_box(), 0)
        root.addWidget(self._build_guest_box(), 0)
        root.addStretch(1)
        self._set_share_visible(False)
        self._apply_guest_state({})

    # ── construction ────────────────────────────────────────────────────────
    def _build_send_box(self) -> QGroupBox:
        self.send_box = QGroupBox(T("drop_send_title"))
        layout = QVBoxLayout(self.send_box)

        row = QHBoxLayout()
        self.btn_file = QPushButton(T("drop_send_file"))
        self.btn_file.clicked.connect(self._pick_file)
        self.btn_folder = QPushButton(T("drop_send_folder"))
        self.btn_folder.clicked.connect(self._pick_folder)
        self.btn_text = QPushButton(T("drop_send_text"))
        self.btn_text.clicked.connect(self._send_text)
        row.addWidget(self.btn_file)
        row.addWidget(self.btn_folder)
        row.addWidget(self.btn_text)
        row.addStretch(1)
        layout.addLayout(row)

        self.text_edit = QPlainTextEdit()
        self.text_edit.setPlaceholderText(T("drop_text_placeholder"))
        self.text_edit.setMaximumHeight(72)
        layout.addWidget(self.text_edit)

        self.share_panel = QWidget()
        panel = QVBoxLayout(self.share_panel)
        panel.setContentsMargins(0, 4, 0, 0)

        self.lbl_code_title = QLabel(T("drop_code_title"))
        panel.addWidget(self.lbl_code_title)
        code_row = QHBoxLayout()
        self.code_view = QLineEdit()
        self.code_view.setReadOnly(True)
        self.btn_copy = QPushButton(T("drop_copy"))
        self.btn_copy.clicked.connect(self._copy_link)
        code_row.addWidget(self.code_view, 1)
        code_row.addWidget(self.btn_copy)
        panel.addLayout(code_row)

        self.lbl_web_hint = QLabel(T("drop_web_hint"))
        self.lbl_web_hint.setWordWrap(True)
        self.lbl_web_hint.setStyleSheet("color:#8b8f98;")
        panel.addWidget(self.lbl_web_hint)

        self.wan_row = QWidget()
        wan_layout = QHBoxLayout(self.wan_row)
        wan_layout.setContentsMargins(0, 0, 0, 0)
        self.lbl_wan = QLabel(T("drop_wan_link"))
        self.wan_view = QLineEdit()
        self.wan_view.setReadOnly(True)
        self.btn_copy_wan = QPushButton(T("drop_copy"))
        self.btn_copy_wan.clicked.connect(self._copy_wan)
        wan_layout.addWidget(self.lbl_wan)
        wan_layout.addWidget(self.wan_view, 1)
        wan_layout.addWidget(self.btn_copy_wan)
        self.wan_row.setVisible(False)
        panel.addWidget(self.wan_row)
        self.lbl_wan_hint = QLabel(T("drop_wan_hint"))
        self.lbl_wan_hint.setWordWrap(True)
        self.lbl_wan_hint.setStyleSheet("color:#8b8f98;")
        self.lbl_wan_hint.setVisible(False)
        panel.addWidget(self.lbl_wan_hint)

        # A link that only this computer can open is not a link.  When Windows
        # has not authorised the share port, say so and offer the one click
        # that fixes it (it raises a single UAC prompt).
        self.lan_row = QWidget()
        lan_layout = QHBoxLayout(self.lan_row)
        lan_layout.setContentsMargins(0, 0, 0, 0)
        self.lbl_lan = QLabel(T("drop_lan_blocked"))
        self.lbl_lan.setWordWrap(True)
        self.lbl_lan.setStyleSheet("color:#f2c14e;")
        self.btn_allow_lan = QPushButton(T("drop_allow_lan"))
        self.btn_allow_lan.clicked.connect(self._allow_lan)
        lan_layout.addWidget(self.lbl_lan, 1)
        lan_layout.addWidget(self.btn_allow_lan)
        self.lan_row.setVisible(False)
        panel.addWidget(self.lan_row)

        self.app_code_row = QWidget()
        app_row = QHBoxLayout(self.app_code_row)
        app_row.setContentsMargins(0, 0, 0, 0)
        self.lbl_app_code = QLabel(T("drop_app_code"))
        self.app_code_view = QLineEdit()
        self.app_code_view.setReadOnly(True)
        self.btn_copy_code = QPushButton(T("drop_copy"))
        self.btn_copy_code.clicked.connect(self._copy_app_code)
        app_row.addWidget(self.lbl_app_code)
        app_row.addWidget(self.app_code_view, 1)
        app_row.addWidget(self.btn_copy_code)
        panel.addWidget(self.app_code_row)
        self.lbl_web_hint.setVisible(False)
        self.app_code_row.setVisible(False)

        self.lbl_code_hint = QLabel(T("drop_code_hint"))
        self.lbl_code_hint.setWordWrap(True)
        self.lbl_code_hint.setStyleSheet("color:#8b8f98;")
        panel.addWidget(self.lbl_code_hint)

        qr_row = QHBoxLayout()
        lan_col = QVBoxLayout()
        self.lbl_qr_lan = QLabel(T("drop_qr_lan"))
        self.lbl_qr_lan.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_qr_lan.setStyleSheet("color:#8b8f98;")
        self.lbl_qr_lan.setVisible(False)
        self.qr_label = QLabel()
        self.qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_label.setVisible(False)
        lan_col.addWidget(self.lbl_qr_lan)
        lan_col.addWidget(self.qr_label)
        wan_col = QVBoxLayout()
        self.lbl_qr_wan = QLabel(T("drop_qr_wan"))
        self.lbl_qr_wan.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_qr_wan.setStyleSheet("color:#8b8f98;")
        self.lbl_qr_wan.setVisible(False)
        self.qr_wan_label = QLabel()
        self.qr_wan_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.qr_wan_label.setVisible(False)
        wan_col.addWidget(self.lbl_qr_wan)
        wan_col.addWidget(self.qr_wan_label)
        qr_row.addLayout(lan_col, 1)
        qr_row.addLayout(wan_col, 1)
        panel.addLayout(qr_row)

        self.share_expiry = QLabel("")
        self.share_expiry.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.share_expiry.setStyleSheet("color:#8b8f98;")
        panel.addWidget(self.share_expiry)

        self.share_bar = QProgressBar()
        self.share_bar.setRange(0, 1000)
        self.share_bar.setValue(0)
        panel.addWidget(self.share_bar)

        status_row = QHBoxLayout()
        self.share_status = QLabel("")
        self.btn_cancel_send = QPushButton(T("drop_cancel"))
        self.btn_cancel_send.clicked.connect(self._cancel_send)
        status_row.addWidget(self.share_status, 1)
        status_row.addWidget(self.btn_cancel_send)
        panel.addLayout(status_row)

        layout.addWidget(self.share_panel)
        return self.send_box

    def _build_receive_box(self) -> QGroupBox:
        self.receive_box = QGroupBox(T("drop_receive_title"))
        layout = QVBoxLayout(self.receive_box)

        code_row = QHBoxLayout()
        self.code_edit = QLineEdit()
        self.code_edit.setPlaceholderText(T("drop_code_placeholder"))
        self.btn_paste = QPushButton(T("drop_paste"))
        self.btn_paste.clicked.connect(self._paste_code)
        code_row.addWidget(self.code_edit, 1)
        code_row.addWidget(self.btn_paste)
        layout.addLayout(code_row)

        dest_row = QHBoxLayout()
        self.lbl_dest = QLabel(T("drop_dest_label"))
        self.dest_view = QLineEdit(self._receive_dir)
        self.dest_view.setReadOnly(True)
        self.btn_dest = QPushButton(T("drop_choose_dest"))
        self.btn_dest.clicked.connect(self._choose_dest)
        dest_row.addWidget(self.lbl_dest)
        dest_row.addWidget(self.dest_view, 1)
        dest_row.addWidget(self.btn_dest)
        layout.addLayout(dest_row)

        action_row = QHBoxLayout()
        self.btn_receive = QPushButton(T("drop_receive_btn"))
        self.btn_receive.clicked.connect(self._receive)
        self.btn_open = QPushButton(T("drop_open_folder"))
        self.btn_open.clicked.connect(self._open_folder)
        self.btn_open.setEnabled(False)
        action_row.addWidget(self.btn_receive)
        action_row.addWidget(self.btn_open)
        action_row.addStretch(1)
        layout.addLayout(action_row)

        self.receive_bar = QProgressBar()
        self.receive_bar.setRange(0, 1000)
        self.receive_bar.setValue(0)
        layout.addWidget(self.receive_bar)
        self.receive_status = QLabel("")
        layout.addWidget(self.receive_status)

        self.lbl_text_result = QLabel(T("drop_text_received"))
        self.text_result = QPlainTextEdit()
        self.text_result.setReadOnly(True)
        self.text_result.setMaximumHeight(120)
        layout.addWidget(self.lbl_text_result)
        layout.addWidget(self.text_result)
        self.lbl_text_result.setVisible(False)
        self.text_result.setVisible(False)
        return self.receive_box

    def _build_guest_box(self) -> QGroupBox:
        """The QR/browser door into this machine's Servers and Fields."""
        self.guest_box = QGroupBox(T("guest_title"))
        layout = QVBoxLayout(self.guest_box)

        self.lbl_guest_hint = QLabel(T("guest_hint"))
        self.lbl_guest_hint.setWordWrap(True)
        self.lbl_guest_hint.setStyleSheet("color:#8b8f98;")
        layout.addWidget(self.lbl_guest_hint)

        row = QHBoxLayout()
        self.btn_guest_toggle = QPushButton(T("guest_start"))
        self.btn_guest_toggle.clicked.connect(self._toggle_guest_portal)
        self.btn_guest_regen = QPushButton(T("guest_regenerate"))
        self.btn_guest_regen.clicked.connect(self._regenerate_guest_portal)
        self.btn_guest_regen.setEnabled(False)
        row.addWidget(self.btn_guest_toggle)
        row.addWidget(self.btn_guest_regen)
        row.addStretch(1)
        layout.addLayout(row)

        self.lbl_guest_status = QLabel(T("guest_off"))
        self.lbl_guest_status.setWordWrap(True)
        self.lbl_guest_status.setStyleSheet("color:#8b8f98;")
        layout.addWidget(self.lbl_guest_status)

        self.guest_panel = QWidget()
        panel = QVBoxLayout(self.guest_panel)
        panel.setContentsMargins(0, 4, 0, 0)

        link_row = QHBoxLayout()
        self.lbl_guest_link = QLabel(T("guest_link"))
        self.guest_url = QLineEdit()
        self.guest_url.setReadOnly(True)
        self.btn_guest_copy = QPushButton(T("guest_copy"))
        self.btn_guest_copy.clicked.connect(self._copy_guest_link)
        link_row.addWidget(self.lbl_guest_link)
        link_row.addWidget(self.guest_url, 1)
        link_row.addWidget(self.btn_guest_copy)
        panel.addLayout(link_row)

        self.lbl_guest_qr_hint = QLabel(T("guest_qr_hint"))
        self.lbl_guest_qr_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_guest_qr_hint.setStyleSheet("color:#8b8f98;")
        panel.addWidget(self.lbl_guest_qr_hint)
        self.guest_qr = QLabel()
        self.guest_qr.setAlignment(Qt.AlignmentFlag.AlignCenter)
        panel.addWidget(self.guest_qr)

        self.lbl_guest_clock = QLabel("")
        self.lbl_guest_clock.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_guest_clock.setStyleSheet("color:#8b8f98;")
        panel.addWidget(self.lbl_guest_clock)

        self.lbl_guest_devices = QLabel("")
        self.lbl_guest_devices.setStyleSheet("color:#8b8f98;")
        panel.addWidget(self.lbl_guest_devices)
        self.guest_device_list = QListWidget()
        # Eight rows fit without scrolling; the list is capped there anyway.
        self.guest_device_list.setMaximumHeight(170)
        self.guest_device_list.setVisible(False)
        panel.addWidget(self.guest_device_list)

        self.lbl_guest_error = QLabel("")
        self.lbl_guest_error.setWordWrap(True)
        self.lbl_guest_error.setStyleSheet("color:#f2c14e;")
        self.lbl_guest_error.setVisible(False)
        panel.addWidget(self.lbl_guest_error)

        self.guest_panel.setVisible(False)
        layout.addWidget(self.guest_panel)
        return self.guest_box

    # ── sending ─────────────────────────────────────────────────────────────
    def _pick_file(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(self, T("drop_send_file"))
        if not path:
            return
        self._start_share(path=path)

    def _pick_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(self, T("drop_send_folder"))
        if not path:
            return
        self._start_share(path=path)

    def _send_text(self) -> None:
        text = self.text_edit.toPlainText()
        if not text.strip():
            self.share_status.setText(T("drop_need_text"))
            return
        self._start_share(text=text)
        self.text_edit.clear()

    def _start_share(self, path: str = "", text: str = "") -> None:
        self._set_share_visible(True)
        self._share = {}
        self.code_view.clear()
        for label in (self.qr_label, self.qr_wan_label):
            label.clear()
            label.setVisible(False)
        for caption in (self.lbl_qr_lan, self.lbl_qr_wan):
            caption.setVisible(False)
        self.share_bar.setValue(0)
        self.btn_cancel_send.setEnabled(False)
        self.share_status.setStyleSheet("color:#8b8f98;")
        self.share_status.setText(T("drop_state_preparing"))
        cmd: Dict[str, Any] = {"op": "drop_share"}
        if path:
            cmd["path"] = path
        else:
            cmd["text"] = text
        self.network.submit(cmd)

    def _allow_lan(self) -> None:
        """Ask Windows to open the share port, then re-read the share."""
        drop_id = str((self._share or {}).get("drop_id") or "")
        if not drop_id:
            return
        self.btn_allow_lan.setEnabled(False)
        self.lbl_lan.setText(T("drop_lan_asking"))
        self.network.submit({"op": "drop_allow_inbound", "drop_id": drop_id})

    def _copy_link(self) -> None:
        code = self.code_view.text().strip()
        if not code:
            return
        QApplication.clipboard().setText(code)
        self.share_status.setText(T("drop_copied"))

    def _copy_app_code(self) -> None:
        code = self.app_code_view.text().strip()
        if not code:
            return
        QApplication.clipboard().setText(code)
        self.share_status.setText(T("drop_copied"))

    def _copy_wan(self) -> None:
        url = self.wan_view.text().strip()
        if not url:
            return
        QApplication.clipboard().setText(url)
        self.share_status.setText(T("drop_copied"))

    def _cancel_send(self) -> None:
        drop_id = str(self._share.get("drop_id") or "")
        if not drop_id:
            return
        self.network.submit({"op": "drop_cancel", "drop_id": drop_id, "direction": "send"})

    # ── receiving ───────────────────────────────────────────────────────────
    def _paste_code(self) -> None:
        text = QApplication.clipboard().text().strip()
        if text:
            self.code_edit.setText(text)

    def _choose_dest(self) -> None:
        path = QFileDialog.getExistingDirectory(self, T("drop_choose_dest"), self._receive_dir)
        if not path:
            return
        self._receive_dir = path
        self.dest_view.setText(path)

    def _receive(self) -> None:
        code = self.code_edit.text().strip()
        if not code:
            self.receive_status.setText(T("drop_need_code"))
            return
        self.receive_bar.setValue(0)
        self.receive_status.setStyleSheet("color:#8b8f98;")
        self.receive_status.setText(T("drop_state_connecting"))
        self.btn_open.setEnabled(False)
        self.lbl_text_result.setVisible(False)
        self.text_result.setVisible(False)
        self.text_result.clear()
        self._last_path = ""
        self.network.submit(
            {"op": "drop_accept", "code": code, "dest": self._receive_dir}
        )

    def _open_folder(self) -> None:
        if not self._last_path:
            return
        path = Path(self._last_path)
        target = path if path.is_dir() else path.parent
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    # ── guest portal ────────────────────────────────────────────────────────
    def _toggle_guest_portal(self) -> None:
        active = bool(self._guest.get("active"))
        self.btn_guest_toggle.setEnabled(False)
        self.lbl_guest_status.setText(
            T("guest_stopping") if active else T("guest_starting")
        )
        self.network.submit(
            {"op": "guest_portal_stop" if active else "guest_portal_start"}
        )

    def _regenerate_guest_portal(self) -> None:
        if not self._guest.get("active"):
            return
        if self._guest.get("devices"):
            answer = QMessageBox.question(
                self, T("guest_regenerate"), T("guest_regenerate_confirm")
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.btn_guest_regen.setEnabled(False)
        self.network.submit({"op": "guest_portal_regenerate"})

    def _copy_guest_link(self) -> None:
        url = self.guest_url.text().strip()
        if not url:
            return
        QApplication.clipboard().setText(url)
        # The clock timer restores the countdown a second later; using the
        # status line here would keep saying "copied" until the next signal.
        self.lbl_guest_clock.setText(T("guest_copied"))

    def _on_guest_portal(self, state: dict) -> None:
        self._apply_guest_state(dict(state or {}))

    def _on_guest_devices(self, devices: list) -> None:
        """Persist the signed guest rows into the encrypted account file."""
        rows = [dict(row) for row in (devices or []) if isinstance(row, dict)]
        if not rows or not self.password or self.account is None:
            return
        try:
            update_mutable_profile(self.account, self.password, devices=rows)
        except Exception:
            logger.debug("the guest device table was not saved", exc_info=True)

    def _apply_guest_state(self, state: Dict[str, Any]) -> None:
        self._guest = dict(state or {})
        active = bool(self._guest.get("active"))
        url = str(self._guest.get("url") or "")
        self.btn_guest_toggle.setEnabled(True)
        self.btn_guest_toggle.setText(T("guest_stop") if active else T("guest_start"))
        self.lbl_guest_status.setText(T("guest_active") if active else T("guest_off"))
        self.guest_panel.setVisible(active)
        self.guest_url.setText(url)
        self.btn_guest_copy.setEnabled(bool(url))
        show_qr = bool(url)
        if show_qr:
            pixmap = qr_pixmap(url)
            show_qr = not pixmap.isNull()
            if show_qr:
                self.guest_qr.setPixmap(pixmap)
        if not show_qr:
            self.guest_qr.clear()
        self.guest_qr.setVisible(show_qr)
        self.lbl_guest_qr_hint.setVisible(show_qr)
        self._render_guest_devices(self._guest.get("devices") or [])
        error = str(self._guest.get("error") or "")
        self.lbl_guest_error.setText(self._guest_error_text(error) if error else "")
        self.lbl_guest_error.setVisible(bool(error))
        if active:
            self._guest_timer.start()
        else:
            self._guest_timer.stop()
        self._refresh_guest_clock()

    def _render_guest_devices(self, devices: list) -> None:
        self.guest_device_list.clear()
        rows = [row for row in (devices or []) if isinstance(row, dict)]
        for device in rows:
            name = str(device.get("name") or "guest_zero")
            platform = str(device.get("platform") or "")
            text = T("guest_device_row", name=name, platform=platform) if platform else name
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, str(device.get("device_id") or ""))
            self.guest_device_list.addItem(item)
        self.guest_device_list.setVisible(bool(rows))
        if rows:
            try:
                limit = int(self._guest.get("max_devices") or 8)
            except (TypeError, ValueError):
                limit = 8
            self.lbl_guest_devices.setText(
                T("guest_devices_count", count=len(rows), limit=limit)
            )
        else:
            self.lbl_guest_devices.setText(T("guest_no_devices"))

    def _refresh_guest_clock(self) -> None:
        if not self._guest.get("active"):
            self.lbl_guest_clock.clear()
            self.btn_guest_regen.setEnabled(False)
            return
        now = time.time()
        try:
            expires = float(self._guest.get("expires") or 0.0)
            regenerate_at = float(self._guest.get("regenerate_at") or 0.0)
        except (TypeError, ValueError):
            expires = regenerate_at = 0.0
        if expires and now >= expires:
            self.lbl_guest_clock.setText(T("guest_expired"))
        elif expires:
            left = max(0, int(expires - now))
            self.lbl_guest_clock.setText(
                T("guest_expires", minutes=f"{left // 60:02d}", seconds=f"{left % 60:02d}")
            )
        else:
            self.lbl_guest_clock.clear()
        self.btn_guest_regen.setEnabled(bool(regenerate_at) and now >= regenerate_at)

    @staticmethod
    def _guest_error_text(code: str) -> str:
        key = str(code or "").split(":", 1)[0]
        return T({
            "no-lan": "guest_err_no_lan",
            "no-port": "guest_err_no_port",
            "no-identity": "guest_err_no_identity",
        }.get(key, "guest_err_generic"))

    # ── network signals ─────────────────────────────────────────────────────
    def _on_shared(self, info: dict) -> None:
        incoming = dict(info or {})
        drop_id = str(incoming.get("drop_id") or "")
        previous = str((self._share or {}).get("drop_id") or "")
        new_share = drop_id != previous
        if not new_share and self._share_state in ("done", "expired", "cancelled", "failed"):
            # A late firewall or router update must not resurrect a spent
            # code, re-enable its copy button, or wipe "used".
            self._share = incoming
            return
        self._share = incoming
        # The browser URL is what a phone camera can open; the bare code stays
        # available underneath for a receiver running Fi.Net itself.
        url = str(self._share.get("url") or "").strip()
        code = str(self._share.get("code") or "").strip()
        if not code:
            code = str(self._share.get("link") or "").strip()
        shown = url or code
        self._set_share_visible(True)
        self.code_view.setText(shown)
        self.lbl_web_hint.setVisible(bool(url))
        wan = str(self._share.get("wan_url") or "").strip()
        wan_refused = bool(url) and not wan and self._share.get("wan_ok") is False
        blocked = bool(url) and not bool(self._share.get("fw_ok", True)) and not wan
        wrong_address = bool(url) and not bool(self._share.get("local_ok", True))
        if hasattr(self, "lan_row"):
            self.lan_row.setVisible(blocked or wrong_address)
            self.btn_allow_lan.setVisible(blocked)
            self.btn_allow_lan.setEnabled(blocked)
            self.btn_allow_lan.setText(T("drop_allow_lan"))
            self.lbl_lan.setText(
                T("drop_lan_address_wrong") if wrong_address else T("drop_lan_blocked")
            )
        self.wan_row.setVisible(bool(wan))
        self.lbl_wan_hint.setVisible(bool(wan) or wan_refused)
        self.wan_view.setText(wan)
        self._apply_wan_hint()
        self.app_code_row.setVisible(bool(url))
        self.app_code_view.setText(code if url else "")
        self.btn_copy_code.setEnabled(bool(url))
        cert_fp = str(self._share.get("cert_fp") or "")
        self.code_view.setToolTip(
            T("drop_cert_fp") + ": " + cert_fp if cert_fp else ""
        )
        local_pixmap = qr_pixmap(shown)
        show_local = bool(shown) and not local_pixmap.isNull()
        if show_local:
            self.qr_label.setPixmap(local_pixmap)
        else:
            self.qr_label.clear()
        self.qr_label.setVisible(show_local)
        self.lbl_qr_lan.setVisible(show_local)
        public_pixmap = qr_pixmap(wan) if wan and wan != shown else None
        show_public = public_pixmap is not None and not public_pixmap.isNull()
        if show_public:
            self.qr_wan_label.setPixmap(public_pixmap)
        else:
            self.qr_wan_label.clear()
        self.qr_wan_label.setVisible(show_public)
        self.lbl_qr_wan.setVisible(show_public)
        self._refresh_expiry()
        if new_share:
            # Progress begins at zero once per invitation.  Re-running this
            # on every firewall/WAN update used to restart a transfer that
            # was already halfway through.
            self._share_state = "ready"
            self.btn_cancel_send.setEnabled(True)
            self.share_bar.setValue(0)
            self.share_status.setStyleSheet("color:#8b8f98;")
            self.share_status.setText(T("drop_state_ready"))
        self._expiry_timer.start()

    def _apply_wan_hint(self) -> None:
        """Explain the absence of a WAN link instead of showing nothing."""
        wan = str(self._share.get("wan_url") or "").strip()
        if wan:
            self.lbl_wan_hint.setText(T("drop_wan_hint"))
        elif self._share.get("wan_ok") is False:
            self.lbl_wan_hint.setText(T("drop_wan_lan_only"))

    def _refresh_expiry(self) -> None:
        expires = float(self._share.get("expires") or 0.0)
        if not expires:
            self.share_expiry.clear()
            return
        minutes = max(0, int((expires - time.time()) // 60) + 1)
        self.share_expiry.setText(T("drop_expires", minutes=minutes))

    def _on_progress(self, event: dict) -> None:
        event = dict(event or {})
        direction = str(event.get("direction") or "")
        state = str(event.get("state") or "")
        done = int(event.get("transferred") or 0)
        total = int(event.get("total") or 0)
        percent = int(min(1000, (done * 1000 // total) if total > 0 else 0))
        if direction == "send":
            if state:
                self._share_state = state
            self._set_share_visible(True)
            self.share_bar.setValue(percent)
            self.share_status.setStyleSheet("color:#8b8f98;")
            if state in ("preparing", "ready", "connecting"):
                self.share_status.setText(T(f"drop_state_{state}"))
            elif state in ("sending", "receiving"):
                self.share_status.setText(
                    T("drop_sending", done=_human_bytes(done), total=_human_bytes(total))
                )
            elif state == "sent":
                self.share_status.setText(T("drop_waiting_confirm"))
            elif state == "paused":
                self.share_status.setText(T("drop_paused"))
            elif state == "expired":
                self.share_status.setText(T("drop_expired_state"))
                self.btn_cancel_send.setEnabled(False)
                self._set_share_visible(True, used=True)
            elif state == "cancelled":
                self.share_status.setText(T("drop_cancelled"))
                self.btn_cancel_send.setEnabled(False)
            elif state == "done":
                self.share_status.setText(T("drop_sent_done", name=event.get("name") or ""))
                self.btn_cancel_send.setEnabled(False)
                self._set_share_visible(True, used=True)
            return
        if direction == "receive":
            self._receive_id = str(event.get("drop_id") or self._receive_id)
            self.receive_bar.setValue(percent)
            self.receive_status.setStyleSheet("color:#8b8f98;")
            if state == "connecting":
                self.receive_status.setText(T("drop_state_connecting"))
            elif state == "receiving":
                self.receive_status.setText(
                    T("drop_receiving", done=_human_bytes(done), total=_human_bytes(total))
                )
            elif state == "done":
                self.receive_status.setText(T("drop_received", name=event.get("name") or ""))
            elif state == "cancelled":
                self.receive_status.setText(T("drop_cancelled"))
            elif state == "expired":
                self.receive_status.setText(T("drop_expired_state"))

    def _on_done(self, event: dict) -> None:
        event = dict(event or {})
        direction = str(event.get("direction") or "")
        name = str(event.get("name") or "")
        if direction == "send":
            self._share_state = "done"
            self.share_bar.setValue(1000)
            self.share_status.setText(T("drop_sent_done", name=name))
            self.btn_cancel_send.setEnabled(False)
            self._set_share_visible(True, used=True)
            return
        self.receive_bar.setValue(1000)
        self.receive_status.setText(T("drop_received", name=name))
        self._last_path = str(event.get("path") or "")
        self.btn_open.setEnabled(bool(self._last_path))
        if str(event.get("kind") or "") == "x":
            self.lbl_text_result.setVisible(True)
            self.text_result.setVisible(True)
            self.text_result.setPlainText(str(event.get("text") or ""))
        self.code_edit.clear()
        self._receive_id = ""

    def _on_error(self, event: dict) -> None:
        event = dict(event or {})
        code = str(event.get("code") or event.get("message") or "drop_corrupt")
        message = T(code)
        if str(event.get("direction") or "") == "send":
            self._share_state = "failed"
            self.share_status.setStyleSheet("color:#c0392b;")
            self.share_status.setText(message)
            return
        self.receive_status.setStyleSheet("color:#c0392b;")
        self.receive_status.setText(message)
        self._receive_id = ""

    # ── helpers ─────────────────────────────────────────────────────────────
    def _set_share_visible(self, visible: bool, used: bool = False) -> None:
        if not visible or used:
            self._expiry_timer.stop()
        self.share_panel.setVisible(visible)
        self.btn_copy.setEnabled(visible and not used)
        if not visible or used:
            self.lbl_web_hint.setVisible(False)
            self.app_code_row.setVisible(False)
        if used:
            self.code_view.setText("")
            self.app_code_view.setText("")
            for label in (self.qr_label, self.qr_wan_label):
                label.clear()
                label.setVisible(False)
            for caption in (self.lbl_qr_lan, self.lbl_qr_wan):
                caption.setVisible(False)
            self.share_expiry.setText(T("drop_used_note"))

    def retranslate(self) -> None:
        self.lbl_hint.setText(T("drop_hint"))
        self.send_box.setTitle(T("drop_send_title"))
        self.btn_file.setText(T("drop_send_file"))
        self.btn_folder.setText(T("drop_send_folder"))
        self.btn_text.setText(T("drop_send_text"))
        self.text_edit.setPlaceholderText(T("drop_text_placeholder"))
        self.lbl_code_title.setText(T("drop_code_title"))
        self.lbl_code_hint.setText(T("drop_code_hint"))
        self.lbl_web_hint.setText(T("drop_web_hint"))
        self.lbl_wan.setText(T("drop_wan_link"))
        self.lbl_qr_lan.setText(T("drop_qr_lan"))
        self.lbl_qr_wan.setText(T("drop_qr_wan"))
        self.lbl_lan.setText(T("drop_lan_blocked"))
        self.btn_allow_lan.setText(T("drop_allow_lan"))
        self._apply_wan_hint()
        self.btn_copy_wan.setText(T("drop_copy"))
        self.lbl_app_code.setText(T("drop_app_code"))
        self.btn_copy.setText(T("drop_copy"))
        self.btn_copy_code.setText(T("drop_copy"))
        self.btn_cancel_send.setText(T("drop_cancel"))
        self.receive_box.setTitle(T("drop_receive_title"))
        self.code_edit.setPlaceholderText(T("drop_code_placeholder"))
        self.btn_paste.setText(T("drop_paste"))
        self.lbl_dest.setText(T("drop_dest_label"))
        self.btn_dest.setText(T("drop_choose_dest"))
        self.btn_receive.setText(T("drop_receive_btn"))
        self.btn_open.setText(T("drop_open_folder"))
        self.lbl_text_result.setText(T("drop_text_received"))
        self._refresh_expiry()
        self.guest_box.setTitle(T("guest_title"))
        self.lbl_guest_hint.setText(T("guest_hint"))
        self.btn_guest_toggle.setText(
            T("guest_stop") if self._guest.get("active") else T("guest_start")
        )
        self.btn_guest_regen.setText(T("guest_regenerate"))
        self.lbl_guest_status.setText(
            T("guest_active") if self._guest.get("active") else T("guest_off")
        )
        self.lbl_guest_link.setText(T("guest_link"))
        self.btn_guest_copy.setText(T("guest_copy"))
        self.lbl_guest_qr_hint.setText(T("guest_qr_hint"))
        self._render_guest_devices(self._guest.get("devices") or [])
        self._refresh_guest_clock()
