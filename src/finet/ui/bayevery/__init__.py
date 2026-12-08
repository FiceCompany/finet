"""Fi.BayEvery global chat UI."""
from __future__ import annotations

import base64
import html
from pathlib import Path
from urllib.parse import unquote

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from finet.core.config import BAYEVERY_MAX_ATTACHMENT_BYTES, BAYEVERY_MAX_CHARS
from finet.ui.attachments import attachment_from_url, render_attachment_html
from finet.ui.composer import Composer
from finet.ui.i18n import T
from finet.ui.network_scope import network_badge
from finet.ui.widgets import (
    PROFILE_HREF_PREFIX,
    ProfileDialog,
    nick_html,
    system_html,
)


class BayEveryView(QWidget):
    def __init__(self, account, bay_service, parent=None):
        super().__init__(parent)
        self.account = account
        self.svc = bay_service
        self._pending_attach = None
        self._attachments = {}

        root = QHBoxLayout(self)
        left = QVBoxLayout()
        self.chat = QTextBrowser()
        self.chat.setOpenExternalLinks(False)  # We'll handle file clicks manually
        self.chat.setOpenLinks(False)
        self.chat.anchorClicked.connect(self._handle_file_click)
        # Fi.BayEvery gets the same composer as every other chat: the attach and
        # photo actions are round glyphs inside the rounded field, next to the
        # send arrow.
        self.input = QLineEdit()
        self.input.setMaxLength(BAYEVERY_MAX_CHARS)
        self.input.returnPressed.connect(self._send)
        self.composer = Composer(self.input, actions=("attach", "photo"))
        self.btn_send = self.composer.btn_send
        self.btn_send.clicked.connect(self._send)
        self.btn_attach = self.composer.action("attach")
        self.btn_attach.clicked.connect(self._attach)
        self.btn_photo = self.composer.action("photo")
        self.btn_photo.clicked.connect(self._attach_photo)
        for btn, key in ((self.btn_send, "send"), (self.btn_attach, "attach"),
                         (self.btn_photo, "photo")):
            btn.setText(T(key))
        # The action buttons are glyphs, so the name of the file waiting to be
        # sent needs its own line — otherwise attaching something looks like
        # nothing happened.
        self.attach_chip = QLabel("")
        self.attach_chip.setObjectName("bayAttachChip")
        self.attach_chip.setVisible(False)
        self.attach_chip.setWordWrap(True)
        self.title_label = QLabel("Fi.BayEvery")
        self.network_label = QLabel("")
        self.network_label.setStyleSheet("color: palette(mid);")
        left.addWidget(self.title_label)
        left.addWidget(self.network_label)
        left.addWidget(self.chat, 1)
        self.refresh_network_label()
        left.addWidget(self.attach_chip)
        left.addWidget(self.composer)

        right = QVBoxLayout()
        self.peers_label = QLabel(T("online_peers"))
        right.addWidget(self.peers_label)
        self.users = QListWidget()
        self.users.itemDoubleClicked.connect(self._open_user_profile)
        right.addWidget(self.users)

        root.addLayout(left, 3)
        root.addLayout(right, 1)
        self.chat.append(system_html(T("welcome")))
        self._prune_timer = QTimer(self)
        self._prune_timer.setInterval(5000)
        self._prune_timer.timeout.connect(self._prune_tick)
        self._prune_timer.start()

    def _prune_tick(self) -> None:
        if self.svc.prune_inactive():
            self._refresh_users()

    def on_peer_lost(self, peer_id: str) -> None:
        if self.svc.remove_peer(peer_id):
            self._refresh_users()

    def closeEvent(self, event) -> None:
        try:
            self._prune_timer.stop()
        except Exception:
            pass
        super().closeEvent(event)

    def retranslate(self) -> None:
        self.btn_send.setText(T("send"))
        self.btn_attach.setText(T("attach"))
        self.btn_photo.setText(T("photo"))
        self.peers_label.setText(T("online_peers"))
        self.refresh_network_label()

    def refresh_network_label(self) -> None:
        """Show which network(s) BayEvery currently travels over."""
        badge = network_badge(self.account)
        self.network_label.setText(T("net_via", network=badge) if badge else "")
        self.network_label.setVisible(bool(badge))

    def _render_attachment(self, att: dict) -> None:
        self.chat.append(render_attachment_html(att, self._attachments))

    def _attach(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, T("attach"))
        if not path:
            return
        file_path = Path(path)
        try:
            if file_path.stat().st_size > BAYEVERY_MAX_ATTACHMENT_BYTES:
                QMessageBox.warning(self, T("msg_err"), T("bay_attach_limit"))
                return
            data = file_path.read_bytes()
        except OSError as exc:
            QMessageBox.warning(self, T("msg_err"), str(exc))
            return
        self._pending_attach = {
            "name": Path(path).name,
            "size": len(data),
            "data_b64": base64.b64encode(data).decode("ascii"),
            "is_photo": False,
        }
        self._show_pending(file_path.name)

    def _attach_photo(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, T("photo"), "", "Images (*.png *.jpg *.jpeg *.bmp *.gif)")
        if not path:
            return
        file_path = Path(path)
        try:
            if file_path.stat().st_size > BAYEVERY_MAX_ATTACHMENT_BYTES:
                QMessageBox.warning(self, T("msg_err"), T("bay_attach_limit"))
                return
            data = file_path.read_bytes()
        except OSError as exc:
            QMessageBox.warning(self, T("msg_err"), str(exc))
            return
        self._pending_attach = {
            "name": Path(path).name,
            "size": len(data),
            "data_b64": base64.b64encode(data).decode("ascii"),
            "is_photo": True,
        }
        self._show_pending(file_path.name)

    def _send(self) -> None:
        text = str(self.input.text() or "").strip()
        if not text and not self._pending_attach:
            return
        pending_attach = self._pending_attach
        ok, reason = self.svc.send(text, pending_attach)
        if not ok:
            if reason.startswith("slow:"):
                QMessageBox.information(self, T("msg_err"), T("slow_mode", sec=reason.split(":")[1]))
            elif reason == "banword":
                QMessageBox.warning(self, T("msg_err"), T("banword"))
            elif reason == "char_limit":
                QMessageBox.warning(self, T("msg_err"), T("char_limit"))
            elif reason == "attach_limit":
                QMessageBox.warning(self, T("msg_err"), T("bay_attach_limit"))
            else:
                QMessageBox.warning(self, T("msg_err"), T(reason))
            return
        self.input.clear()
        self._pending_attach = None
        self._show_pending("")
        # Display own message locally
        self.chat.append(nick_html(self.account.name, self.account.color, self.account.n_font, self.account.snpid) + f": {html.escape(text)}")
        if pending_attach:
            self._render_attachment(pending_attach)

    def _show_pending(self, name: str) -> None:
        """Show (or clear) the file waiting to go out with the next message."""
        label = str(name or "")
        self.attach_chip.setText(T("bay_attach_pending", name=label) if label else "")
        self.attach_chip.setVisible(bool(label))

    def on_envelope(self, envelope: dict) -> None:
        info = self.svc.on_envelope(envelope)
        self.svc.prune_inactive()
        self._refresh_users()
        if not info:
            return
        if info["kind"] == "chat":
            p = info["payload"]
            # Skip if it's our own message (already displayed locally)
            if p.get("sender_nid") == self.account.nid:
                return
            name = p.get("display", "?")
            color = p.get("color", "#fff")
            font = p.get("n_font", "Verdana")
            text = str(p.get("text") or "")
            self.chat.append(
                nick_html(
                    name,
                    color,
                    font,
                    p.get("sender_snpid", ""),
                    nid=str(p.get("sender_nid") or ""),
                )
                + f": {html.escape(text)}"
            )
            att = p.get("attachment")
            if att:
                self._render_attachment(att)

    def _refresh_users(self) -> None:
        self.users.clear()
        own = str(getattr(self.account, "nid", "") or "")
        visible = [u for u in self.svc.active_users.values() if u.get("nid") != own]
        for u in sorted(visible, key=lambda x: x.get("display") or ""):
            display_name = u.get("display") or u.get("nid", "")[:8]
            snpid = u.get("snpid", "")
            if snpid:
                display_name = f"{display_name} {snpid}"
            item = QListWidgetItem(display_name)
            item.setData(Qt.ItemDataRole.UserRole, str(u.get("nid") or ""))
            item.setForeground(Qt.GlobalColor.white)
            self.users.addItem(item)

    def _profile_for(self, nid: str) -> dict:
        nid = (nid or "").strip()
        if not nid:
            return {}
        if nid == str(self.account.nid):
            return self.account.public_profile(include_media=True)
        profile = dict(self.svc.active_users.get(nid) or {})
        if not profile:
            return {"nid": nid, "name": nid[:8]}
        profile.setdefault("nid", nid)
        profile.setdefault("name", profile.get("display") or nid[:8])
        return profile

    def _open_profile(self, nid: str) -> None:
        ProfileDialog(self._profile_for(nid), self).exec()

    def _open_profile_link(self, link: str) -> None:
        link = str(link or "")
        if link.startswith(PROFILE_HREF_PREFIX):
            self._open_profile(unquote(link[len(PROFILE_HREF_PREFIX):]))

    def _open_user_profile(self, item: QListWidgetItem) -> None:
        nid = str(item.data(Qt.ItemDataRole.UserRole) or "") if item else ""
        if nid:
            self._open_profile(nid)

    def _handle_file_click(self, url) -> None:
        """Handle profile and file clicks in chat."""
        url_str = url.toString()
        if url_str.startswith(PROFILE_HREF_PREFIX):
            self._open_profile_link(url_str)
            return
        if url_str.startswith(("finet-file:", "file:")):
            try:
                file_data, filename = attachment_from_url(self._attachments, url_str)
                save_path, _ = QFileDialog.getSaveFileName(self, T("dlg_save_file"), filename, "All Files (*)")
                if save_path:
                    Path(save_path).write_bytes(file_data)
                    QMessageBox.information(self, T("file_saved"), T("file_saved_to", path=save_path))
            except Exception as e:
                QMessageBox.warning(self, T("error_title"), T("file_save_failed", error=T(str(e))))
