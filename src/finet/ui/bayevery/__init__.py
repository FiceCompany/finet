"""Fi.BayEvery global chat UI."""
from __future__ import annotations

import base64
import html
import time
from pathlib import Path
from urllib.parse import unquote

from PyQt6.QtCore import QEvent, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QKeySequence
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from finet.core.config import BAYEVERY_MAX_ATTACHMENT_BYTES, BAYEVERY_MAX_CHARS
from finet.ui.attachments import (
    IMG_HREF,
    VIDEO_HREF,
    attachment_by_id,
    attachment_from_url,
    decode_attachment,
    render_attachment_html,
)
from finet.ui import emoji_pack, icons as finet_icons
from finet.ui.attach_preview import (
    AttachPreviewBar,
    PHOTO_SUFFIXES,
    extract_clipboard_files,
    has_droppable_content,
)
from finet.ui.chat_helpers import (
    ScrollDownButton,
    anchor_id_at,
    attach_format_context_menu,
    clean_reply_dict,
    date_key_for_ts,
    date_separator_html,
    extract_drop_code,
    format_chat_markup,
    format_date_separator,
    linkify_html,
    quote_html,
)
from finet.ui.chat_menu import block_text_at, selected_text
from finet.ui.clipboard_history import record_clipboard_text
from finet.ui.composer import Composer
from finet.ui.file_viewer import FilePreviewDialog, can_preview_file
from finet.ui.i18n import T
from finet.ui.lightbox import ImageLightboxDialog
from finet.ui.media import MULTIMEDIA_AVAILABLE, VideoPlayerDialog
from finet.ui.network_scope import network_badge
from finet.ui.widgets import (
    PROFILE_HREF_PREFIX,
    ProfileDialog,
    nick_html,
    system_html,
)


class BayInput(QLineEdit):
    """BayEvery message line with Formatting context menu support."""

    def contextMenuEvent(self, event) -> None:  # noqa: N802 - Qt naming
        menu = self.createStandardContextMenu()
        attach_format_context_menu(self, menu)
        menu.exec(event.globalPos())


class BayEveryView(QWidget):
    drop_link_clicked = pyqtSignal(str)

    def __init__(self, account, bay_service, parent=None):
        super().__init__(parent)
        self.account = account
        self.svc = bay_service
        self._pending_attach = None
        self._attachments = {}
        self._revealed_spoilers: set[str] = set()
        self._feed_entries: list[dict] = []
        self._lines: dict[str, dict] = {}
        self._reply: dict | None = None
        self.on_forward_to_t2t = None
        self._last_date_key = ""
        self.setAcceptDrops(True)

        root = QHBoxLayout(self)
        left = QVBoxLayout()
        self.chat = QTextBrowser()
        self.chat.setOpenExternalLinks(False)
        self.chat.setOpenLinks(False)
        self.chat.anchorClicked.connect(self._handle_file_click)
        self.chat.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.chat.customContextMenuRequested.connect(self._chat_menu)
        self.scroll_down_btn = ScrollDownButton(self.chat, getattr(account, "theme", ""))
        self.scroll_down_btn.set_feature_enabled(bool(getattr(account, "show_scroll_down_btn", True)))
        self.input = BayInput()
        self.input.setMaxLength(BAYEVERY_MAX_CHARS)
        self.input.returnPressed.connect(self._send)
        self.input.installEventFilter(self)
        self.attach_bar = AttachPreviewBar(getattr(account, "theme", ""))
        self.attach_bar.send_requested.connect(self._send_staged_attach)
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
        self.attach_chip = QLabel("")
        self.attach_chip.setObjectName("bayAttachChip")
        self.attach_chip.setVisible(False)
        self.attach_chip.setWordWrap(True)
        self.reply_bar = QWidget()
        rep_row = QHBoxLayout(self.reply_bar)
        rep_row.setContentsMargins(0, 0, 0, 0)
        self.reply_label = QLabel("")
        self.reply_label.setTextFormat(Qt.TextFormat.RichText)
        self.btn_reply_clear = QPushButton("")
        self.btn_reply_clear.setIcon(finet_icons.theme_icon("cancel", getattr(account, "theme", ""), size=14))
        self.btn_reply_clear.setFixedWidth(28)
        self.btn_reply_clear.clicked.connect(self._clear_reply)
        rep_row.addWidget(self.reply_label, 1)
        rep_row.addWidget(self.btn_reply_clear)
        self.reply_bar.setVisible(False)
        self.title_label = QLabel("Fi.BayEvery")
        self.network_label = QLabel("")
        self.network_label.setStyleSheet("color: palette(mid);")
        left.addWidget(self.title_label)
        left.addWidget(self.network_label)
        left.addWidget(self.chat, 1)
        self.refresh_network_label()
        left.addWidget(self.attach_chip)
        left.addWidget(self.reply_bar)
        left.addWidget(self.attach_bar)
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

    def _start_reply(self, msg_id: str) -> None:
        line = self._lines.get(str(msg_id or ""))
        if not line:
            return
        self._reply = {
            "id": str(msg_id),
            "name": str(line.get("name") or "")[:48],
            "text": str(line.get("text") or "")[:300],
        }
        who = html.escape(self._reply["name"] or T("member_unknown"))
        snippet = html.escape(self._reply["text"][:100])
        self.reply_label.setText(
            f"<b>{html.escape(T('t2t_replying_to'))}</b> <span style='color:#808080'>{who}: {snippet}</span>"
        )
        self.reply_bar.setVisible(True)
        self.input.setFocus()

    def _clear_reply(self) -> None:
        self._reply = None
        self.reply_label.clear()
        self.reply_bar.setVisible(False)

    def _chat_menu(self, pos) -> None:
        """Copy, reply to, or forward the BayEvery line under the cursor."""
        anchor_id = anchor_id_at(self.chat, pos)
        sel = selected_text(self.chat)
        txt = sel or block_text_at(self.chat, pos)
        if not txt and not (anchor_id and anchor_id in self._lines):
            return
        theme = getattr(self.account, "theme", "")
        menu = QMenu(self)
        if anchor_id and anchor_id in self._lines:
            menu.addAction(
                finet_icons.theme_icon("reply", theme, size=15),
                T("t2t_reply"),
                lambda m=anchor_id: self._start_reply(m),
            )
            menu.addSeparator()

        if txt:
            def _copy() -> None:
                cb = QApplication.clipboard()
                if cb is not None:
                    cb.setText(txt)
                record_clipboard_text(txt, source="copy")

            menu.addAction(finet_icons.theme_icon("copy", theme, size=15), T("t2t_copy_message"), _copy)
            if callable(self.on_forward_to_t2t):
                menu.addAction(
                    finet_icons.theme_icon("forward", theme, size=15),
                    T("t2t_forward_msg"),
                    lambda: self.on_forward_to_t2t(txt, "Fi.BayEvery"),
                )
        menu.exec(self.chat.mapToGlobal(pos))

    def eventFilter(self, obj, event) -> bool:
        if obj is self.input and event.type() == QEvent.Type.KeyPress and event.matches(QKeySequence.StandardKey.Paste):
            cb = QApplication.clipboard()
            mime = cb.mimeData() if cb is not None else None
            files = extract_clipboard_files(mime)
            if files:
                self.attach_bar.add_paths([files[0]])
                return True
            if mime is not None and mime.hasText():
                record_clipboard_text(mime.text(), source="paste")
        return super().eventFilter(obj, event)

    def dragEnterEvent(self, event) -> None:
        if has_droppable_content(event.mimeData()):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:
        data = event.mimeData()
        files = [Path(u.toLocalFile()) for u in data.urls() if u.isLocalFile()] if data.hasUrls() else []
        valid = [p for p in files if p.is_file()]
        if valid:
            event.acceptProposedAction()
            self.attach_bar.add_paths([valid[0]])
            return
        if data.hasText():
            event.acceptProposedAction()
            self.input.insert(data.text())
            self.input.setFocus()

    def refresh_settings(self) -> None:
        theme = getattr(self.account, "theme", "")
        self.scroll_down_btn.set_theme(theme)
        self.scroll_down_btn.set_feature_enabled(bool(getattr(self.account, "show_scroll_down_btn", True)))
        self.attach_bar.set_theme(theme)

    def _stage_file_path(self, file_path: Path, is_photo: bool | None = None) -> bool:
        try:
            if file_path.stat().st_size > BAYEVERY_MAX_ATTACHMENT_BYTES:
                QMessageBox.warning(self, T("msg_err"), T("bay_attach_limit"))
                return False
            data = file_path.read_bytes()
        except OSError as exc:
            QMessageBox.warning(self, T("msg_err"), str(exc))
            return False
        if is_photo is None:
            is_photo = file_path.suffix.lower() in PHOTO_SUFFIXES
        self._pending_attach = {
            "name": file_path.name,
            "size": len(data),
            "data_b64": base64.b64encode(data).decode("ascii"),
            "is_photo": bool(is_photo),
        }
        return True

    def _send_staged_attach(self) -> None:
        paths = self.attach_bar.take_all()
        if paths and self._stage_file_path(paths[0]):
            self._send()

    def _maybe_append_date_separator(self, ts: float | None = None) -> None:
        stamp = float(ts or time.time())
        key = date_key_for_ts(stamp)
        if self._last_date_key == key:
            return
        self._last_date_key = key
        self.chat.append(date_separator_html(format_date_separator(stamp)))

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
        self.scroll_down_btn.setToolTip(T("scroll_down_tip"))
        self.scroll_down_btn.set_theme(getattr(self.account, "theme", ""))
        self.attach_bar.set_theme(getattr(self.account, "theme", ""))
        self.refresh_network_label()

    def refresh_network_label(self) -> None:
        """Show which network(s) BayEvery currently travels over."""
        badge = network_badge(self.account)
        self.network_label.setText(T("net_via", network=badge) if badge else "")
        self.network_label.setVisible(bool(badge))

    def _render_attachment(self, att: dict) -> None:
        self.chat.append(render_attachment_html(att, self._attachments))

    def _attach(self) -> None:
        if bool(getattr(self.account, "ghost_mode", False)):
            self.chat.append(system_html(T("ghost_send_blocked")))
            return
        path, _ = QFileDialog.getOpenFileName(self, T("attach"))
        if not path:
            return
        file_path = Path(path)
        try:
            if file_path.stat().st_size > BAYEVERY_MAX_ATTACHMENT_BYTES:
                QMessageBox.warning(self, T("msg_err"), T("bay_attach_limit"))
                return
            if self.isVisible():
                self._pending_attach = None
                self._show_pending("")
                self.attach_bar.add_paths([file_path])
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
        if bool(getattr(self.account, "ghost_mode", False)):
            self.chat.append(system_html(T("ghost_send_blocked")))
            return
        path, _ = QFileDialog.getOpenFileName(self, T("photo"), "", "Images (*.png *.jpg *.jpeg *.bmp *.gif)")
        if not path:
            return
        file_path = Path(path)
        try:
            if file_path.stat().st_size > BAYEVERY_MAX_ATTACHMENT_BYTES:
                QMessageBox.warning(self, T("msg_err"), T("bay_attach_limit"))
                return
            if self.isVisible():
                self._pending_attach = None
                self._show_pending("")
                self.attach_bar.add_paths([file_path])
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

    def _format_bay_text(self, text: str, msg_id: str) -> str:
        return format_chat_markup(
            linkify_html(emoji_pack.render_for(self.account, text)),
            enabled=bool(getattr(self.account, "t2t_formatting_enabled", True)),
            revealed_spoilers=self._revealed_spoilers,
            msg_id=msg_id,
        )

    def _render_feed_entry(self, entry: dict) -> None:
        self._maybe_append_date_separator(entry.get("ts"))
        mid = str(entry.get("msg_id") or "")
        body = str(entry.get("text") or "")
        if mid:
            self._lines[mid] = {
                "name": str(entry.get("name") or "?"),
                "text": body or str((entry.get("attachment") or {}).get("name") or ""),
            }
        anchor = f'<a name="{html.escape(mid, quote=True)}"></a>' if mid else ""
        quote = quote_html(clean_reply_dict(entry.get("reply_to")))
        rendered = self._format_bay_text(body, mid)
        self.chat.append(
            anchor
            + quote
            + nick_html(
                entry.get("name", "?"),
                entry.get("color", "#fff"),
                entry.get("n_font", "Verdana"),
                entry.get("snpid", ""),
                nid=str(entry.get("nid") or ""),
            )
            + f": {rendered}"
        )
        if entry.get("attachment"):
            self._render_attachment(entry["attachment"])

    def _rerender_feed(self) -> None:
        sb = self.chat.verticalScrollBar()
        pos_val = sb.value()
        self.chat.clear()
        self._last_date_key = ""
        self.chat.append(system_html(T("welcome")))
        for entry in self._feed_entries:
            self._render_feed_entry(entry)
        sb.setValue(pos_val)

    def _send(self) -> None:
        if bool(getattr(self.account, "ghost_mode", False)):
            self.chat.append(system_html(T("ghost_send_blocked")))
            return
        if not self._pending_attach and self.attach_bar.has_items():
            paths = self.attach_bar.take_all()
            if paths and not self._stage_file_path(paths[0]):
                return
        text = str(self.input.text() or "").strip()
        if not text and not self._pending_attach:
            return
        pending_attach = self._pending_attach
        reply_to = clean_reply_dict(self._reply)
        ok, reason = self.svc.send(text, pending_attach, reply_to=reply_to)
        if not ok:
            if pending_attach:
                self._show_pending(str(pending_attach.get("name") or ""))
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
        self._clear_reply()
        self._pending_attach = None
        self._show_pending("")
        entry = {
            "msg_id": f"bay-{int(time.time() * 1000)}",
            "name": self.account.name,
            "color": self.account.color,
            "n_font": self.account.n_font,
            "snpid": self.account.snpid,
            "nid": self.account.nid,
            "text": text,
            "reply_to": reply_to,
            "attachment": pending_attach,
            "ts": time.time(),
        }
        self._feed_entries.append(entry)
        self._feed_entries = self._feed_entries[-300:]
        self._render_feed_entry(entry)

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
            if p.get("sender_nid") == self.account.nid:
                return
            entry = {
                "msg_id": str(p.get("msg_id") or f"bay-{int(time.time() * 1000)}"),
                "name": p.get("display", "?"),
                "color": p.get("color", "#fff"),
                "n_font": p.get("n_font", "Verdana"),
                "snpid": p.get("sender_snpid", ""),
                "nid": str(p.get("sender_nid") or ""),
                "text": str(p.get("text") or ""),
                "reply_to": clean_reply_dict(p.get("reply_to")),
                "attachment": p.get("attachment"),
                "ts": p.get("ts") or time.time(),
            }
            self._feed_entries.append(entry)
            self._feed_entries = self._feed_entries[-300:]
            self._render_feed_entry(entry)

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
        """Handle profile, Drop codes, spoilers, lightbox, video, and file clicks in chat."""
        url_str = url.toString()
        if url_str.startswith("finet-spoiler:"):
            token = url_str[len("finet-spoiler:") :]
            if token:
                self._revealed_spoilers.add(token)
                self._rerender_feed()
            return
        if url_str.startswith(IMG_HREF):
            att = attachment_by_id(self._attachments, url_str[len(IMG_HREF) :])
            if att:
                local = str(att.get("local_path") or "")
                try:
                    source = Path(local) if local and Path(local).is_file() else decode_attachment(att)
                except Exception as exc:
                    QMessageBox.warning(self, T("error_title"), T("file_save_failed", error=T(str(exc))))
                    return
                if source:
                    ImageLightboxDialog(source, name=str(att.get("name") or "image.png"), parent=self).exec()
            return
        if url_str.startswith(VIDEO_HREF):
            att = attachment_by_id(self._attachments, url_str[len(VIDEO_HREF) :])
            if att and MULTIMEDIA_AVAILABLE:
                local = str(att.get("local_path") or "")
                if local and Path(local).is_file():
                    VideoPlayerDialog(name=str(att.get("name") or "video"), path=Path(local), parent=self).exec()
                else:
                    try:
                        data = decode_attachment(att)
                    except Exception as exc:
                        QMessageBox.warning(self, T("error_title"), T("file_save_failed", error=T(str(exc))))
                        return
                    VideoPlayerDialog(data, name=str(att.get("name") or "video"), parent=self).exec()
            return
        drop_code = extract_drop_code(url_str)
        if drop_code is not None:
            self.drop_link_clicked.emit(drop_code)
            return
        if url_str.startswith(PROFILE_HREF_PREFIX):
            self._open_profile_link(url_str)
            return
        if url.scheme() in ("http", "https"):
            QDesktopServices.openUrl(url)
            return
        if url_str.startswith(("finet-file:", "file:")):
            try:
                file_data, filename = attachment_from_url(self._attachments, url_str)
                if can_preview_file(Path(filename)):
                    FilePreviewDialog(
                        Path(filename),
                        theme=getattr(self.account, "theme", ""),
                        parent=self,
                        title=filename,
                        raw_bytes=file_data,
                    ).exec()
                    return
                save_path, _ = QFileDialog.getSaveFileName(self, T("dlg_save_file"), filename, "All Files (*)")
                if save_path:
                    Path(save_path).write_bytes(file_data)
                    QMessageBox.information(self, T("file_saved"), T("file_saved_to", path=save_path))
            except Exception as e:
                QMessageBox.warning(self, T("error_title"), T("file_save_failed", error=T(str(e))))
