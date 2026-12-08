"""Local tab: discover LAN Fi.Net devices and send files (up to 2.5 GiB), photos, videos, or text."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List

from PyQt6.QtCore import QUrl, Qt, pyqtSignal
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QFileDialog,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from finet.core.account import account_downloads_dir
from finet.core.config import LOCAL_MAX_BYTES
from finet.ui import dsstyle
from finet.ui.i18n import T
from finet.ui.media import VIDEO_DIALOG_FILTER

logger = logging.getLogger("finet.ui.local")

PHOTO_DIALOG_FILTER = "Images (*.png *.jpg *.jpeg *.webp *.gif *.bmp)"


def _human_bytes(size: int) -> str:
    value = float(max(0, int(size or 0)))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{int(size)} B"


def _format_speed(bps: float) -> str:
    if bps <= 0:
        return ""
    if bps >= 1024 * 1024:
        return f"{bps / (1024 * 1024):.1f} MB/s"
    if bps >= 1024:
        return f"{bps / 1024:.0f} KB/s"
    return f"{bps:.0f} B/s"


class LocalView(QWidget):
    """LAN device picker and direct request sender/receiver up to 2.5 GiB."""

    local_notice = pyqtSignal(str, str)

    def __init__(self, account, network, parent=None):
        super().__init__(parent)
        self.account = account
        self.network = network
        self._peers: List[Dict[str, Any]] = []
        self._pending_offer: Dict[str, Any] = {}
        self._active_transfer_id = ""
        self._last_path = ""

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        self.lbl_hint = QLabel(T("local_hint"))
        self.lbl_hint.setWordWrap(True)
        self.lbl_hint.setStyleSheet("color:#8b8f98;")
        root.addWidget(self.lbl_hint)

        splitter = QSplitter()

        # Left column: discovered LAN devices
        left = QWidget()
        left_l = QVBoxLayout(left)
        left_l.setContentsMargins(0, 0, 8, 0)
        top_row = QHBoxLayout()
        self.lbl_devices = QLabel(T("local_devices_title"))
        self.btn_refresh = QPushButton(T("local_refresh"))
        self.btn_refresh.clicked.connect(self.refresh_peers)
        top_row.addWidget(self.lbl_devices, 1)
        top_row.addWidget(self.btn_refresh)
        left_l.addLayout(top_row)

        self.device_list = QListWidget()
        dsstyle.apply_ds_list(self.device_list)
        self.device_list.currentItemChanged.connect(lambda _c, _p: self._sync_target_state())
        left_l.addWidget(self.device_list, 1)

        self.lbl_empty = QLabel(T("local_no_devices"))
        self.lbl_empty.setWordWrap(True)
        self.lbl_empty.setStyleSheet("color:#8b8f98;")
        left_l.addWidget(self.lbl_empty)
        splitter.addWidget(left)

        # Right column: send actions + incoming request + transfer status
        right = QWidget()
        right_l = QVBoxLayout(right)
        right_l.setContentsMargins(8, 0, 0, 0)

        self.send_box = QGroupBox(T("local_send_title"))
        send_l = QVBoxLayout(self.send_box)
        self.target_label = QLabel(T("local_pick_device"))
        self.target_label.setWordWrap(True)
        send_l.addWidget(self.target_label)

        btn_row = QHBoxLayout()
        self.btn_send_file = QPushButton(T("local_send_file"))
        self.btn_send_photo = QPushButton(T("local_send_photo"))
        self.btn_send_video = QPushButton(T("local_send_video"))
        self.btn_send_file.clicked.connect(lambda: self._pick_and_send("file"))
        self.btn_send_photo.clicked.connect(lambda: self._pick_and_send("photo"))
        self.btn_send_video.clicked.connect(lambda: self._pick_and_send("video"))
        for b in (self.btn_send_file, self.btn_send_photo, self.btn_send_video):
            btn_row.addWidget(b)
        send_l.addLayout(btn_row)

        self.text_edit = QPlainTextEdit()
        self.text_edit.setPlaceholderText(T("local_text_placeholder"))
        self.text_edit.setMaximumHeight(90)
        send_l.addWidget(self.text_edit)

        self.btn_send_text = QPushButton(T("local_send_text"))
        self.btn_send_text.clicked.connect(self._send_text)
        send_l.addWidget(self.btn_send_text, 0, Qt.AlignmentFlag.AlignRight)
        right_l.addWidget(self.send_box)

        # Incoming offer panel
        self.offer_box = QGroupBox(T("local_offer_title"))
        offer_l = QVBoxLayout(self.offer_box)
        self.offer_summary = QLabel("")
        self.offer_summary.setWordWrap(True)
        offer_l.addWidget(self.offer_summary)
        offer_btns = QHBoxLayout()
        self.btn_accept = QPushButton(T("local_accept"))
        self.btn_decline = QPushButton(T("local_decline"))
        self.btn_accept.clicked.connect(self._accept_offer)
        self.btn_decline.clicked.connect(self._decline_offer)
        offer_btns.addWidget(self.btn_accept)
        offer_btns.addWidget(self.btn_decline)
        offer_btns.addStretch(1)
        offer_l.addLayout(offer_btns)
        self.offer_box.setVisible(False)
        right_l.addWidget(self.offer_box)

        # Transfer progress panel
        self.status_box = QGroupBox(T("local_status_title"))
        stat_l = QVBoxLayout(self.status_box)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        stat_l.addWidget(self.progress_bar)
        stat_row = QHBoxLayout()
        self.transfer_status = QLabel(T("local_idle"))
        self.transfer_status.setWordWrap(True)
        self.btn_cancel = QPushButton(T("cancel"))
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._cancel_transfer)
        self.btn_open = QPushButton(T("drop_open_folder"))
        self.btn_open.setEnabled(False)
        self.btn_open.clicked.connect(self._open_folder)
        stat_row.addWidget(self.transfer_status, 1)
        stat_row.addWidget(self.btn_cancel)
        stat_row.addWidget(self.btn_open)
        stat_l.addLayout(stat_row)

        self.lbl_received_text = QLabel(T("drop_text_received"))
        self.received_text = QPlainTextEdit()
        self.received_text.setReadOnly(True)
        self.received_text.setMaximumHeight(96)
        self.lbl_received_text.setVisible(False)
        self.received_text.setVisible(False)
        stat_l.addWidget(self.lbl_received_text)
        stat_l.addWidget(self.received_text)
        right_l.addWidget(self.status_box)
        right_l.addStretch(1)

        splitter.addWidget(right)
        splitter.setStretchFactor(1, 2)
        root.addWidget(splitter, 1)

        if hasattr(network, "lan_peers_changed"):
            network.lan_peers_changed.connect(self.set_peers)
        if hasattr(network, "local_offer"):
            network.local_offer.connect(self._on_offer)
        if hasattr(network, "local_progress"):
            network.local_progress.connect(self._on_progress)
        if hasattr(network, "local_done"):
            network.local_done.connect(self._on_done)
        if hasattr(network, "local_error"):
            network.local_error.connect(self._on_error)
        self._sync_target_state()

    def refresh_peers(self) -> None:
        node = getattr(self.network, "node", None)
        if node is not None and hasattr(node, "list_lan_peers"):
            self.set_peers(node.list_lan_peers())
        if hasattr(self.network, "submit"):
            self.network.submit({"op": "refresh_lan_peers"})

    def set_peers(self, peers: list) -> None:
        selected_key = ""
        cur = self.device_list.currentItem()
        if cur is not None:
            selected_key = str((cur.data(Qt.ItemDataRole.UserRole) or {}).get("peer_key") or "")
        self._peers = [dict(p) for p in (peers or []) if isinstance(p, dict)]
        self.device_list.clear()
        for peer in self._peers:
            name = str(peer.get("name") or peer.get("linklocal") or peer.get("host") or "?")
            dev = str(peer.get("device_name") or "").strip()
            plat = str(peer.get("device_platform") or "").strip()
            host = str(peer.get("host") or "")
            port = int(peer.get("port") or 0)
            extra_parts = [p for p in (dev, plat, f"{host}:{port}" if host and port else host) if p]
            label = f"{name} ({' · '.join(extra_parts)})" if extra_parts else name
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, peer)
            self.device_list.addItem(item)
            if selected_key and str(peer.get("peer_key") or "") == selected_key:
                self.device_list.setCurrentItem(item)
        self.lbl_empty.setVisible(not bool(self._peers))
        self._sync_target_state()

    def _selected_peer(self) -> Dict[str, Any]:
        item = self.device_list.currentItem()
        if item is None:
            return {}
        data = item.data(Qt.ItemDataRole.UserRole)
        return dict(data) if isinstance(data, dict) else {}

    def _sync_target_state(self) -> None:
        peer = self._selected_peer()
        has_peer = bool(peer.get("host") and peer.get("port"))
        if has_peer:
            name = str(peer.get("name") or peer.get("host") or "")
            dev = str(peer.get("device_name") or "").strip()
            desc = f"{name} · {dev}" if dev else name
            self.target_label.setText(T("local_target_selected", name=desc))
        else:
            self.target_label.setText(T("local_pick_device"))
        for b in (self.btn_send_file, self.btn_send_photo, self.btn_send_video, self.btn_send_text):
            b.setEnabled(has_peer)

    def _pick_and_send(self, kind: str) -> None:
        peer = self._selected_peer()
        if not peer:
            return
        if kind == "photo":
            path, _ = QFileDialog.getOpenFileName(self, T("local_send_photo"), "", PHOTO_DIALOG_FILTER)
        elif kind == "video":
            path, _ = QFileDialog.getOpenFileName(self, T("local_send_video"), "", VIDEO_DIALOG_FILTER)
        else:
            path, _ = QFileDialog.getOpenFileName(self, T("local_send_file"))
        if not path:
            return
        try:
            size = Path(path).stat().st_size
        except OSError:
            return
        if size > LOCAL_MAX_BYTES:
            QMessageBox.warning(self, T("msg_err"), T("local_too_large"))
            return
        self.network.submit({"op": "local_send", "target": peer, "kind": kind, "path": path})

    def _send_text(self) -> None:
        peer = self._selected_peer()
        text = self.text_edit.toPlainText()
        if not peer or not text.strip():
            return
        self.network.submit({"op": "local_send", "target": peer, "kind": "text", "text": text})
        self.text_edit.clear()

    def _on_offer(self, offer: dict) -> None:
        self._pending_offer = dict(offer or {})
        sender = str(self._pending_offer.get("sender_name") or "LAN")
        dev = str(self._pending_offer.get("device_name") or "")
        who = f"{sender} ({dev})" if dev else sender
        kind = str(self._pending_offer.get("kind") or "file")
        if kind == "text":
            preview = " ".join(str(self._pending_offer.get("text") or "").split())[:120]
            summary = T("local_offer_text", sender=who, preview=preview)
        else:
            summary = T(
                "local_offer_file",
                sender=who,
                name=str(self._pending_offer.get("name") or ""),
                size=_human_bytes(int(self._pending_offer.get("size") or 0)),
            )
        self.offer_summary.setText(summary)
        self.offer_box.setVisible(True)
        self.local_notice.emit(who, summary)

    def _accept_offer(self) -> None:
        tid = str(self._pending_offer.get("transfer_id") or "")
        if not tid:
            return
        self.offer_box.setVisible(False)
        self._active_transfer_id = tid
        self.btn_cancel.setEnabled(True)
        self.network.submit({"op": "local_accept", "transfer_id": tid})

    def _decline_offer(self) -> None:
        tid = str(self._pending_offer.get("transfer_id") or "")
        self.offer_box.setVisible(False)
        self._pending_offer = {}
        if tid:
            self.network.submit({"op": "local_decline", "transfer_id": tid})

    def _cancel_transfer(self) -> None:
        tid = self._active_transfer_id
        if tid:
            self.network.submit({"op": "local_cancel", "transfer_id": tid})

    def _on_progress(self, event: dict) -> None:
        data = dict(event or {})
        tid = str(data.get("transfer_id") or "")
        if tid:
            self._active_transfer_id = tid
        state = str(data.get("state") or "")
        done = int(data.get("transferred") or 0)
        total = int(data.get("total") or 0)
        pct = int(min(1000, (done * 1000 // total) if total > 0 else 0))
        self.progress_bar.setValue(pct)
        spd = _format_speed(float(data.get("speed_bps") or 0.0))
        spd_suffix = f" · {spd}" if spd else ""
        self.btn_cancel.setEnabled(state in ("waiting", "sending", "receiving"))
        if state == "waiting":
            self.transfer_status.setText(T("local_state_waiting", name=data.get("name") or ""))
        elif state in ("sending", "receiving"):
            self.transfer_status.setText(
                T("local_state_moving", done=_human_bytes(done), total=_human_bytes(total)) + spd_suffix
            )
        elif state == "declined":
            self.transfer_status.setText(T("local_state_declined"))
            self._active_transfer_id = ""
        elif state == "cancelled":
            self.transfer_status.setText(T("local_state_cancelled"))
            self._active_transfer_id = ""
        elif state == "sent":
            self.transfer_status.setText(T("drop_waiting_confirm"))

    def _on_done(self, event: dict) -> None:
        data = dict(event or {})
        self.progress_bar.setValue(1000)
        self.btn_cancel.setEnabled(False)
        self._active_transfer_id = ""
        direction = str(data.get("direction") or "")
        kind = str(data.get("kind") or "file")
        if direction == "send":
            self.transfer_status.setText(T("local_sent_done", name=data.get("name") or ""))
            return
        path = str(data.get("path") or "")
        if path:
            self._last_path = path
            self.btn_open.setEnabled(True)
        if kind == "text":
            text = str(data.get("text") or "")
            self.lbl_received_text.setVisible(True)
            self.received_text.setVisible(True)
            self.received_text.setPlainText(text)
            self.transfer_status.setText(T("local_received_text_done"))
        else:
            self.transfer_status.setText(T("local_received_done", name=data.get("name") or ""))

    def _on_error(self, event: dict) -> None:
        data = dict(event or {})
        code = str(data.get("code") or data.get("message") or "local_connect_failed")
        msg = T(code)
        self.btn_cancel.setEnabled(False)
        self._active_transfer_id = ""
        self.transfer_status.setText(msg)

    def _open_folder(self) -> None:
        folder = str(Path(self._last_path).parent) if self._last_path else str(account_downloads_dir(self.account))
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def retranslate(self) -> None:
        self.lbl_hint.setText(T("local_hint"))
        self.lbl_devices.setText(T("local_devices_title"))
        self.btn_refresh.setText(T("local_refresh"))
        self.lbl_empty.setText(T("local_no_devices"))
        self.send_box.setTitle(T("local_send_title"))
        self.btn_send_file.setText(T("local_send_file"))
        self.btn_send_photo.setText(T("local_send_photo"))
        self.btn_send_video.setText(T("local_send_video"))
        self.text_edit.setPlaceholderText(T("local_text_placeholder"))
        self.btn_send_text.setText(T("local_send_text"))
        self.offer_box.setTitle(T("local_offer_title"))
        self.btn_accept.setText(T("local_accept"))
        self.btn_decline.setText(T("local_decline"))
        self.status_box.setTitle(T("local_status_title"))
        self.btn_cancel.setText(T("cancel"))
        self.btn_open.setText(T("drop_open_folder"))
        self.lbl_received_text.setText(T("drop_text_received"))
        if not self._active_transfer_id:
            self.transfer_status.setText(T("local_idle"))
        self._sync_target_state()
