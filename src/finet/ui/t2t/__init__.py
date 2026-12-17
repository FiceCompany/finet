"""Fi.t2t UI — e-net and locals tabs."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import time
import uuid
from pathlib import Path
from urllib.parse import unquote

from PyQt6.QtCore import QDate, QDateTime, QEvent, QSize, Qt, QTime, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QIcon, QImage, QKeySequence, QTextCursor
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDateEdit,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSlider,
    QSplitter,
    QTabBar,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from finet.core.account import (
    EMPTY_CLEARS_PROFILE_FIELDS,
    account_downloads_dir,
    is_contact_muted,
    notification_allowed,
    save_account,
)
from finet.core.e2ee import public_key_b64
from finet.core.audio import DEFAULT_CALL_SOUND, DEFAULT_NOTIFY_SOUND
from finet.core.config import (
    DATA_DIR,
    SOUNDS_DIR,
    TEMP_DIR,
    T2T_ENET_MAX_FILE,
    T2T_ENET_MAX_PHOTO,
    T2T_LOCAL_MAX_FILE,
    T2T_LOCAL_MAX_PHOTO,
)
from finet.core.games import clean_games
from finet.network.protocols import t2t as t2t_proto
from finet.services.t2t_service import MissingKeyError
from finet.storage.db import account_storage_dir
from finet.network.webrtc.session import VoiceSession, AIORTC_AVAILABLE, AUDIO_IO_AVAILABLE
from finet.ui import dsstyle, emoji_pack, icons as finet_icons, motion
from finet.ui.attach_preview import AttachPreviewBar, has_droppable_content
from finet.ui.chat_helpers import (
    ScrollDownButton,
    attach_format_context_menu,
    date_key_for_ts,
    date_separator_html,
    extract_drop_code,
    format_chat_markup,
    format_date_separator,
    linkify_html,
)
from finet.ui.chat_menu import block_text_at, show_copy_menu
from finet.ui.clipboard_history import record_clipboard_text
from finet.ui.composer import Composer
from finet.ui.file_viewer import FilePreviewDialog, can_preview_file
from finet.ui.i18n import T
from finet.ui.lightbox import ImageLightboxDialog
from finet.ui.media import (
    AUDIO_SUFFIXES,
    AudioMiniPlayer,
    MULTIMEDIA_AVAILABLE,
    VIDEO_DIALOG_FILTER,
    VIDEO_SUFFIXES,
    VideoPlayerDialog,
    VoiceNoteRecorder,
    format_time,
    is_audio_name,
    is_video_name,
    poster_display_width,
    probe_audio_duration,
    video_poster,
)
from finet.ui.safety_dialog import SafetyNumberDialog
from finet.ui.widgets.audio import RingbackTone, play_audio_file, stop_all_audio, stop_channel
from finet.ui.widgets import (
    PROFILE_HREF_PREFIX,
    ProfileDialog,
    nick_html,
    system_html,
)
from finet.ui.t2t.outbox import OutboxDialog

logger = logging.getLogger("finet.ui.t2t")

PHOTO_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"})

STATUS_GLYPHS = {
    "queued": ("\u23f3", "#ffab00"),
    "sent": ("\u2713", "#9aa0a6"),
    "delivered": ("\u2713\u2713", "#5fd38d"),
    "read": ("\u2713\u2713", "#4aa8ff"),
    "failed": ("\u26a0", "#d93025"),
}

# One-to-one chats need exactly the three answers the user asked for; keeping
# the set closed also means a peer cannot stuff a paragraph into a reaction.
REACTION_CHOICES = (
    ("👍", "t2t_react_like"),
    ("❤️", "t2t_react_love"),
    ("👎", "t2t_react_dislike"),
)
REACTION_EMOJIS = frozenset(emoji for emoji, _key in REACTION_CHOICES)


def save_clipboard_image(mime) -> str:
    """Write a pasted picture to the temp cache and return its path ("" if none).

    The image is staged as a real file because the send path is the file path:
    a picture taken from the clipboard is sent exactly like one picked from
    disk, and the history can show it again after a restart.
    """
    if mime is None or not mime.hasImage():
        return ""
    data = mime.imageData()
    if data is None or data.isNull():
        return ""
    image = QImage(data)
    if image.isNull():
        return ""
    try:
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        out = TEMP_DIR / f"paste-{uuid.uuid4().hex[:12]}.png"
        if not image.save(str(out)):
            return ""
    except OSError:
        return ""
    return str(out)


def quote_html(reply: dict) -> str:
    """The one line drawn above a message to show what it answers."""
    if not isinstance(reply, dict) or not reply.get("id"):
        return ""
    return (
        f'<span style="color:#808080">&#8618; {html.escape(str(reply.get("name") or T("member_unknown")))}: '
        f'{html.escape(str(reply.get("text") or ""))}</span><br>'
    )


class ChatInput(QLineEdit):
    """The message line.

    A pasted picture is not text: it is something the user means to send, so it
    is handed to the view as an attachment instead of vanishing into a line
    edit that cannot show it.
    """

    image_pasted = pyqtSignal(str)
    files_pasted = pyqtSignal(list)

    def paste_mime(self, mime) -> bool:
        """Stage a clipboard picture or local file URLs; True if handled as media."""
        if mime is None:
            return False
        if mime.hasUrls() and not mime.hasText():
            files = [u.toLocalFile() for u in mime.urls() if u.isLocalFile() and Path(u.toLocalFile()).is_file()]
            if files:
                self.files_pasted.emit(files)
                return True
        if not mime.hasImage() or mime.hasText():
            return False
        path = save_clipboard_image(mime)
        if not path:
            return False
        self.image_pasted.emit(path)
        return True

    def keyPressEvent(self, event) -> None:
        if event.matches(QKeySequence.StandardKey.Paste):
            cb = QApplication.clipboard()
            mime = cb.mimeData() if cb is not None else None
            if self.paste_mime(mime):
                return
            if mime is not None and mime.hasText():
                record_clipboard_text(mime.text(), source="paste")
        super().keyPressEvent(event)

    def contextMenuEvent(self, event) -> None:  # noqa: N802 - Qt naming
        menu = self.createStandardContextMenu()
        mime = QApplication.clipboard().mimeData()
        if mime is not None and mime.hasImage() and not mime.hasText():
            menu.addSeparator()
            menu.addAction(T("t2t_paste_photo"), lambda: self.paste_mime(mime))
        attach_format_context_menu(self, menu)
        menu.exec(event.globalPos())


class CallDialog(QDialog):
    """Compact floating call mini-widget without platform emoji chrome.

    Incoming: "<Name> is calling" with Answer / Decline.
    In-call: peer name, status + duration, Mute me / Mute sound and me too,
    Hang up.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("CallMiniWidget")
        self.setModal(False)
        self.setMinimumWidth(340)
        self.on_answer = None
        self.on_reject = None
        self.on_hangup = None
        self.on_mute = None
        self.on_deafen = None
        self.on_reconnect = None
        self.on_record = None
        self.on_noise_gate = None

        self._host_parent = parent
        self._dock_container = None
        self._dock_layout = None
        self._detached = parent is None
        self._pinned_top = parent is None
        self._reparenting = False
        if self._detached:
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self._pinned_top)

        self._state = "idle"
        self._peer_name = ""
        self._remote_flags = None
        self._local_recording = False
        self._remote_recording = False
        self._secs = 0
        self._closing = False
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 10, 12, 10)
        lay.setSpacing(8)

        header = QFrame()
        header.setStyleSheet(
            "QFrame { background: rgba(255, 255, 255, 0.04); "
            "border: 1px solid rgba(255, 255, 255, 0.08); border-radius: 10px; }"
        )
        head_row = QHBoxLayout(header)
        head_row.setContentsMargins(12, 10, 12, 10)
        head_row.setSpacing(12)

        self.avatar = QLabel()
        self.avatar.setFixedSize(40, 40)
        self.avatar.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.avatar.setStyleSheet(
            "border-radius: 20px; background: rgba(34, 211, 238, 0.14); "
            "border: 1px solid rgba(34, 211, 238, 0.35);"
        )
        self.avatar.setPixmap(finet_icons.pixmap("phone", finet_icons.ACCENT, 20))

        info_col = QVBoxLayout()
        info_col.setContentsMargins(0, 0, 0, 0)
        info_col.setSpacing(2)
        self.name_label = QLabel(T("call_peer"))
        self.name_label.setStyleSheet("font-size:15px; font-weight:600; border:none; background:transparent;")
        self.status_label = QLabel("")
        self.status_label.setStyleSheet("font-size:12px; color:#9aa0a6; border:none; background:transparent;")
        self.remote_state_label = QLabel("")
        self.remote_state_label.setWordWrap(True)
        self.remote_state_label.setStyleSheet("font-size:11px; color:#f2a33c; border:none; background:transparent;")
        self.remote_state_label.setVisible(False)
        self.quality_label = QLabel("")
        self.quality_label.setStyleSheet("font-size:11px; color:#7dd3fc; border:none; background:transparent;")
        self.quality_label.setVisible(False)
        self.recording_label = QLabel("")
        self.recording_label.setStyleSheet("font-size:11px; color:#f87171; font-weight:600; border:none; background:transparent;")
        self.recording_label.setVisible(False)
        info_col.addWidget(self.name_label)
        info_col.addWidget(self.status_label)
        info_col.addWidget(self.quality_label)
        info_col.addWidget(self.remote_state_label)
        info_col.addWidget(self.recording_label)

        win_ctrl = QVBoxLayout()
        win_ctrl.setContentsMargins(0, 0, 0, 0)
        win_ctrl.setSpacing(4)
        self.btn_detach = QPushButton(T("call_detach"))
        self.btn_detach.setAutoDefault(False)
        self.btn_detach.setDefault(False)
        self.btn_detach.setVisible(False)
        self.btn_detach.clicked.connect(self.toggle_detached)
        self.btn_pin_top = QPushButton(T("call_pin_top"))
        self.btn_pin_top.setCheckable(True)
        self.btn_pin_top.setChecked(self._pinned_top)
        self.btn_pin_top.setAutoDefault(False)
        self.btn_pin_top.setDefault(False)
        self.btn_pin_top.toggled.connect(self.set_pinned_top)
        win_ctrl.addWidget(self.btn_detach)
        win_ctrl.addWidget(self.btn_pin_top)

        head_row.addWidget(self.avatar, 0, Qt.AlignmentFlag.AlignTop)
        head_row.addLayout(info_col, 1)
        head_row.addLayout(win_ctrl, 0)

        btns = QHBoxLayout()
        btns.setSpacing(8)
        self.btn_answer = QPushButton(T("call_answer"))
        self.btn_answer.setIcon(finet_icons.icon("phone", "#ffffff", 15))
        self.btn_answer.setStyleSheet(
            "background:#1e8e3e; color:white; font-weight:600; padding:7px 14px; border-radius:8px;"
        )
        self.btn_reject = QPushButton(T("call_decline"))
        self.btn_reject.setIcon(finet_icons.icon("phone_off", "#ffffff", 15))
        self.btn_reject.setStyleSheet(
            "background:#d93025; color:white; font-weight:600; padding:7px 14px; border-radius:8px;"
        )
        self.btn_mute = QPushButton(T("call_mute_me"))
        self.btn_mute.setCheckable(True)
        self.btn_mute.setIcon(finet_icons.icon("mic", finet_icons.NEUTRAL, 15))
        self.btn_mute.setToolTip(T("call_mute_me_hint"))
        self.btn_deafen = QPushButton(T("call_mute_all"))
        self.btn_deafen.setCheckable(True)
        self.btn_deafen.setIcon(finet_icons.icon("headset_off", finet_icons.NEUTRAL, 15))
        self.btn_deafen.setToolTip(T("call_mute_all_hint"))
        self.btn_reconnect = QPushButton(T("call_reconnect"))
        self.btn_reconnect.setToolTip(T("call_reconnect"))
        self.btn_record = QPushButton(T("call_record_btn"))
        self.btn_record.setCheckable(True)
        self.btn_hangup = QPushButton(T("hangup"))
        self.btn_hangup.setIcon(finet_icons.icon("phone_off", "#ffffff", 15))
        self.btn_hangup.setStyleSheet(
            "background:#d93025; color:white; font-weight:600; padding:7px 14px; border-radius:8px;"
        )
        for b in (
            self.btn_answer,
            self.btn_reject,
            self.btn_mute,
            self.btn_deafen,
            self.btn_record,
            self.btn_reconnect,
            self.btn_hangup,
        ):
            b.setIconSize(QSize(15, 15))
            b.setAutoDefault(False)
            b.setDefault(False)
            btns.addWidget(b)
        self.btn_answer.clicked.connect(lambda: self.on_answer and self.on_answer())
        self.btn_reject.clicked.connect(lambda: self.on_reject and self.on_reject())
        self.btn_reconnect.clicked.connect(lambda: self.on_reconnect and self.on_reconnect())
        self.btn_record.toggled.connect(self._on_record_toggled)
        self.btn_hangup.clicked.connect(lambda: self.on_hangup and self.on_hangup())
        self.btn_mute.toggled.connect(self._on_mute_toggled)
        self.btn_deafen.toggled.connect(self._on_deafen_toggled)

        self.gate_row_widget = QWidget()
        gate_row = QHBoxLayout(self.gate_row_widget)
        gate_row.setContentsMargins(0, 0, 0, 0)
        gate_row.setSpacing(6)
        self.lbl_noise_gate = QLabel(T("call_noise_gate_short"))
        self.noise_gate_slider = QSlider(Qt.Orientation.Horizontal)
        self.noise_gate_slider.setRange(0, 100)
        self.noise_gate_val = QLabel("0%")
        self.noise_gate_slider.valueChanged.connect(self._on_noise_gate_changed)
        gate_row.addWidget(self.lbl_noise_gate)
        gate_row.addWidget(self.noise_gate_slider, 1)
        gate_row.addWidget(self.noise_gate_val)

        lay.addWidget(header)
        lay.addLayout(btns)
        lay.addWidget(self.gate_row_widget)
        self.set_state("idle")

    def _on_mute_toggled(self, checked: bool) -> None:
        if not checked and self.btn_deafen.isChecked():
            self.btn_deafen.blockSignals(True)
            self.btn_deafen.setChecked(False)
            self.btn_deafen.blockSignals(False)
            self.btn_deafen.setText(T("call_mute_all"))
            if self.on_deafen:
                self.on_deafen(False)
        self.btn_mute.setText(T("call_mute_me_on") if checked else T("call_mute_me"))
        self.btn_mute.setIcon(
            finet_icons.icon("mic_off" if checked else "mic", "#f87171" if checked else finet_icons.NEUTRAL, 15)
        )
        if self.on_mute:
            self.on_mute(checked)

    def _on_deafen_toggled(self, checked: bool) -> None:
        if checked != self.btn_mute.isChecked():
            self.btn_mute.blockSignals(True)
            self.btn_mute.setChecked(checked)
            self.btn_mute.blockSignals(False)
            self.btn_mute.setText(T("call_mute_me_on") if checked else T("call_mute_me"))
            self.btn_mute.setIcon(
                finet_icons.icon("mic_off" if checked else "mic", "#f87171" if checked else finet_icons.NEUTRAL, 15)
            )
            if self.on_mute:
                self.on_mute(checked)
        self.btn_deafen.setText(T("call_mute_all_on") if checked else T("call_mute_all"))
        self.btn_deafen.setIcon(
            finet_icons.icon("headset_off", "#f87171" if checked else finet_icons.NEUTRAL, 15)
        )
        if self.on_deafen:
            self.on_deafen(checked)

    def _on_record_toggled(self, checked: bool) -> None:
        self._local_recording = bool(checked)
        self.btn_record.setText(T("call_record_stop_btn") if checked else T("call_record_btn"))
        self._refresh_recording_banner()
        if self.on_record:
            self.on_record(bool(checked))

    def _on_noise_gate_changed(self, value: int) -> None:
        v = max(0, min(100, int(value)))
        self.noise_gate_val.setText(f"{v}%")
        if self.on_noise_gate:
            self.on_noise_gate(v)

    def set_noise_gate_value(self, value: int) -> None:
        v = max(0, min(100, int(value or 0)))
        self.noise_gate_slider.blockSignals(True)
        self.noise_gate_slider.setValue(v)
        self.noise_gate_slider.blockSignals(False)
        self.noise_gate_val.setText(f"{v}%")

    def _refresh_recording_banner(self) -> None:
        parts = []
        if self._local_recording:
            parts.append(T("call_recording_local"))
        if self._remote_recording:
            parts.append(T("call_recording_remote"))
        txt = " · ".join(parts)
        self.recording_label.setText(txt)
        self.recording_label.setVisible(bool(txt))

    def set_local_flags(self, muted: bool, deafened: bool, recording: bool = False) -> None:
        """Reflect the session's actual flags without re-emitting signals."""
        for button, checked in ((self.btn_mute, muted), (self.btn_deafen, deafened), (self.btn_record, recording)):
            button.blockSignals(True)
            button.setChecked(bool(checked))
            button.blockSignals(False)
        self._local_recording = bool(recording)
        self.btn_record.setText(T("call_record_stop_btn") if recording else T("call_record_btn"))
        self._refresh_recording_banner()
        self.btn_mute.setText(T("call_mute_me_on") if muted else T("call_mute_me"))
        self.btn_mute.setIcon(
            finet_icons.icon("mic_off" if muted else "mic", "#f87171" if muted else finet_icons.NEUTRAL, 15)
        )
        self.btn_deafen.setText(T("call_mute_all_on") if deafened else T("call_mute_all"))
        self.btn_deafen.setIcon(
            finet_icons.icon("headset_off", "#f87171" if deafened else finet_icons.NEUTRAL, 15)
        )

    def set_remote_flags(self, muted: bool, deafened: bool, recording: bool = False) -> None:
        self._remote_flags = (bool(muted), bool(deafened), bool(recording))
        self._remote_recording = bool(recording)
        parts: list[str] = []
        who = self._peer_display()
        if deafened:
            parts.append(T("call_remote_sound_off", name=who))
        if muted or deafened:
            parts.append(T("call_remote_mic_off", name=who))
        text = " · ".join(parts)
        self.remote_state_label.setText(text)
        self.remote_state_label.setVisible(bool(text))
        self._refresh_recording_banner()

    def _peer_display(self) -> str:
        return self._peer_name or T("call_peer")

    def _render_captions(self) -> None:
        """Draw the language-dependent lines for the state we are already in.

        set_state() does more than this: it resets the local mute flags and
        restarts the duration timer.  A language switch must touch captions
        only, so it calls this half.
        """
        display = self._peer_display()
        state = self._state
        if state in ("incoming", "ringing"):
            self.status_label.setText(T("call_incoming_from", name=display))
        elif state == "outgoing":
            self.status_label.setText(T("call_calling"))
        elif state == "connecting":
            self.status_label.setText(T("connecting"))
        elif state == "active":
            self._update_duration()
        else:
            self.status_label.setText("")
        self.btn_hangup.setText(
            T("cancel") if state in ("outgoing", "connecting") else T("hangup")
        )
        self.setWindowTitle(T("call_window_title", name=display))

    def retranslate(self) -> None:
        """Redraw the call window without disturbing the live session."""
        if not self._peer_name:
            self.name_label.setText(T("call_peer"))
        self._render_captions()
        if self._remote_flags is not None:
            self.set_remote_flags(*self._remote_flags)
        self.btn_answer.setText(T("call_answer"))
        self.btn_reject.setText(T("call_decline"))
        self.btn_mute.setToolTip(T("call_mute_me_hint"))
        self.btn_deafen.setToolTip(T("call_mute_all_hint"))
        self.btn_mute.setText(T("call_mute_me_on") if self.btn_mute.isChecked() else T("call_mute_me"))
        self.btn_deafen.setText(T("call_mute_all_on") if self.btn_deafen.isChecked() else T("call_mute_all"))
        self.btn_detach.setText(T("call_dock") if self._detached else T("call_detach"))
        self.btn_pin_top.setText(T("call_pin_top"))
        self.btn_reconnect.setText(T("call_reconnect"))
        self.btn_reconnect.setToolTip(T("call_reconnect"))
        self.btn_record.setText(T("call_record_stop_btn") if self.btn_record.isChecked() else T("call_record_btn"))
        self.lbl_noise_gate.setText(T("call_noise_gate_short"))
        self._refresh_recording_banner()

    def bind_dock(self, container: QWidget, layout: QVBoxLayout, host_parent: QWidget) -> None:
        self._dock_container = container
        self._dock_layout = layout
        self._host_parent = host_parent
        self.btn_detach.setVisible(True)
        self.dock()

    def toggle_detached(self) -> None:
        if self._detached:
            self.dock()
        else:
            self.detach()

    def dock(self) -> None:
        if self._dock_layout is None or self._dock_container is None:
            return
        self._reparenting = True
        try:
            self._detached = False
            self._pinned_top = False
            self.btn_pin_top.blockSignals(True)
            self.btn_pin_top.setChecked(False)
            self.btn_pin_top.blockSignals(False)
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, False)
            self.setParent(self._dock_container, Qt.WindowType.Widget)
            self._dock_layout.addWidget(self)
            self.btn_detach.setText(T("call_detach"))
            active = self._state != "idle"
            self._dock_container.setVisible(active)
            self.setVisible(active)
        finally:
            self._reparenting = False

    def detach(self) -> None:
        self._reparenting = True
        try:
            if self._dock_layout is not None:
                self._dock_layout.removeWidget(self)
            if self._dock_container is not None:
                self._dock_container.setVisible(False)
            self._detached = True
            self.setParent(self._host_parent, Qt.WindowType.Window)
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self._pinned_top)
            self.btn_detach.setText(T("call_dock"))
            if self._state != "idle":
                self.show()
                self.raise_()
                self.activateWindow()
        finally:
            self._reparenting = False

    def set_pinned_top(self, checked: bool) -> None:
        self._pinned_top = bool(checked)
        if self._pinned_top and not self._detached:
            self.detach()
            return
        self._reparenting = True
        try:
            was_visible = self.isVisible()
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, self._pinned_top)
            if was_visible and self._detached:
                self.show()
                self.raise_()
        finally:
            self._reparenting = False

    def set_state(self, state: str, name: str | None = None) -> None:
        if state != "idle":
            self._closing = False
        self._state = state
        if name:
            self._peer_name = name
            self.name_label.setText(name)
        incoming = state in ("incoming", "ringing")
        dialing = state in ("outgoing", "connecting")
        active = state == "active"
        if not active:
            self.remote_state_label.clear()
            self.remote_state_label.setVisible(False)
            self.quality_label.clear()
            self.quality_label.setVisible(False)
            self.recording_label.clear()
            self.recording_label.setVisible(False)
            self._remote_flags = None
            self._local_recording = False
            self._remote_recording = False
        if state in ("idle", "incoming", "ringing", "outgoing"):
            self.set_local_flags(False, False, False)
        self.btn_answer.setVisible(incoming)
        self.btn_reject.setVisible(incoming)
        self.btn_mute.setVisible(active)
        self.btn_deafen.setVisible(active)
        self.btn_record.setVisible(active)
        self.btn_reconnect.setVisible(active)
        self.gate_row_widget.setVisible(active)
        self.btn_hangup.setVisible(active or dialing)
        if incoming:
            self._stop_timer()
            self.avatar.setStyleSheet(
                "border-radius: 20px; background: rgba(34, 211, 238, 0.14); "
                "border: 1px solid rgba(34, 211, 238, 0.35);"
            )
            self.avatar.setPixmap(finet_icons.pixmap("phone", finet_icons.ACCENT, 20))
        elif active:
            self.avatar.setStyleSheet(
                "border-radius: 20px; background: rgba(74, 222, 128, 0.16); "
                "border: 1px solid rgba(74, 222, 128, 0.40);"
            )
            self.avatar.setPixmap(finet_icons.pixmap("voice", "#4ade80", 20))
            self._start_timer()
        else:
            self._stop_timer()
            self.avatar.setStyleSheet(
                "border-radius: 20px; background: rgba(34, 211, 238, 0.14); "
                "border: 1px solid rgba(34, 211, 238, 0.35);"
            )
            self.avatar.setPixmap(finet_icons.pixmap("phone", finet_icons.ACCENT, 20))
        self._render_captions()

    def set_quality(self, stats: dict) -> None:
        if self._state != "active" or not isinstance(stats, dict):
            self.quality_label.setVisible(False)
            return
        route = str(stats.get("route") or "—")
        rtt = f"{stats['rtt_ms']} ms" if stats.get("rtt_ms") is not None else "—"
        loss = f"{stats['loss_pct']}%" if stats.get("loss_pct") is not None else "0%"
        self.quality_label.setText(T("call_quality_line", route=route, rtt=rtt, loss=loss))
        self.quality_label.setVisible(True)

    def _start_timer(self) -> None:
        if not self._timer.isActive():
            self._secs = 0
            self._update_duration()
            self._timer.start()

    def _stop_timer(self) -> None:
        self._timer.stop()
        self._secs = 0

    def _tick(self) -> None:
        self._secs += 1
        self._update_duration()

    def _update_duration(self) -> None:
        m, s = divmod(self._secs, 60)
        self.status_label.setText(T("call_in_call", time=f"{m:02d}:{s:02d}"))

    def closeEvent(self, event) -> None:
        if self._reparenting:
            event.accept()
            return
        self._stop_timer()
        if not self._closing:
            self._closing = True
            state = self._state
            self._state = "idle"
            cb = None
            if state in ("incoming", "ringing"):
                cb = self.on_reject
            elif state != "idle":
                cb = self.on_hangup
            if cb:
                cb()
        event.accept()


class DetachedT2TChatWindow(QDialog):
    """Standalone floating window synced live with one T2T conversation."""

    def __init__(self, cid: str, title: str, on_send, on_closed=None, parent=None) -> None:
        super().__init__(parent)
        self.cid = str(cid or "")
        self._on_send = on_send
        self._on_closed = on_closed
        self.setWindowTitle(title or "Fi.t2t")
        self.resize(520, 480)
        lay = QVBoxLayout(self)
        self.chat = QTextBrowser()
        self.chat.setOpenExternalLinks(False)
        self.chat.setOpenLinks(False)
        self.chat.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.chat.customContextMenuRequested.connect(self._chat_menu)
        lay.addWidget(self.chat, 1)
        row = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setPlaceholderText(T("t2t_input_hint"))
        self.input.returnPressed.connect(self._send_now)
        self.btn_send = QPushButton(T("send"))
        self.btn_send.clicked.connect(self._send_now)
        row.addWidget(self.input, 1)
        row.addWidget(self.btn_send)
        lay.addLayout(row)

    def _chat_menu(self, pos) -> None:
        show_copy_menu(self.chat, pos, self)

    def _send_now(self) -> None:
        txt = str(self.input.text() or "").strip()
        if txt and callable(self._on_send):
            self.input.clear()
            self._on_send(self.cid, txt)

    def append_html(self, line_html: str) -> None:
        self.chat.append(line_html)

    def closeEvent(self, event) -> None:
        if callable(self._on_closed):
            self._on_closed(self.cid)
        super().closeEvent(event)


class T2TView(QWidget):
    _call_state_sig = pyqtSignal(str)
    _call_stats_sig = pyqtSignal(dict)
    message_notice = pyqtSignal(str, str)
    call_notice = pyqtSignal(str, str)
    call_activity_changed = pyqtSignal(dict)
    drop_link_clicked = pyqtSignal(str)

    MAX_QUOTED_LINES = 2000
    # How long a peer that answered a handshake or a LAN announce is still
    # treated as present when no TCP link is visible (a UDP punch, for one).
    ONLINE_PRESENCE_TTL = 120.0

    def __init__(self, account, network, t2t_service, parent=None, password: str = ""):
        super().__init__(parent)
        self.account = account
        self.network = network
        self.svc = t2t_service
        self._password = password
        self._on_blocked_changed = None
        self.current_mode = "enet"
        self.current_target = ""
        self.current_contact_id = ""
        self._call: VoiceSession | None = None
        self._call_dialog: CallDialog | None = None
        self._call_peer_display = ""
        self._call_ui_state = "idle"
        self._loop_ref = None
        self._call_target_mode = ""
        self._call_target_value = ""
        self._pending_call_payload: dict | None = None
        self._pending_call_ice: dict[str, list[object]] = {}
        self._pending_call: tuple[str, str, float] | None = None
        self._title_recipe = None
        self._call_status_key = "call_idle"
        self._presence_echoed: dict[tuple[str, str], float] = {}
        self._chat_cache: dict[str, str] = {}
        self._applied_emoji_pack = str(getattr(account, "emoji_pack", "") or "")
        self._rendered_ids: dict[str, set[str]] = {}
        self._seen_incoming: dict[str, set[str]] = {}
        self._revealed_spoilers: set[str] = set()
        self._pending_receipts: dict[str, dict[str, tuple[str, str]]] = {}
        self._outbox_rows: list[dict] | None = None
        self._outbox_dialog: OutboxDialog | None = None
        self._recent_resends: dict[str, float] = {}
        self._pins: set[str] = set()
        self._pins_path = account_storage_dir(account) / "t2t_pins.json"
        self._load_pins()
        self._call_timeout = QTimer(self)
        self._call_timeout.setSingleShot(True)
        self._call_timeout.timeout.connect(self._call_timed_out)
        self._ringback = RingbackTone(self)
        self._call_state_sig.connect(self._on_call_state)
        self._call_stats_sig.connect(self._on_call_stats)
        self._call_stats_timer = QTimer(self)
        self._call_stats_timer.setInterval(2000)
        self._call_stats_timer.timeout.connect(self._poll_call_stats)
        self._outbox_timer = QTimer(self)
        self._outbox_timer.setInterval(15_000)
        self._outbox_timer.timeout.connect(self._retry_outbox)
        self._outbox_timer.start()

        root = QHBoxLayout(self)
        splitter = QSplitter()

        left = QWidget()
        left_l = QVBoxLayout(left)
        self.list_enet = QListWidget()
        dsstyle.apply_ds_list(self.list_enet)
        self.list_enet.itemClicked.connect(lambda it: self._select_contact(it, "enet"))
        self.list_enet.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list_enet.customContextMenuRequested.connect(
            lambda pos, w=self.list_enet: self._contact_menu(w, pos)
        )

        search_row = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText(T("search_nid"))
        self.btn_find = QPushButton("")
        self.btn_find.setIcon(finet_icons.theme_icon("search", getattr(account, "theme", ""), size=16))
        self.btn_find.setFixedWidth(32)
        self.btn_find.clicked.connect(self._find)
        search_row.addWidget(self.search)
        search_row.addWidget(self.btn_find)

        self.btn_saved_messages = QPushButton(T("t2t_saved_messages"))
        self.btn_saved_messages.setIcon(
            finet_icons.theme_icon("saved", getattr(account, "theme", ""), size=16)
        )
        self.btn_saved_messages.clicked.connect(self._open_saved_messages)

        self.status_tabs = QTabBar()
        self.status_tabs.addTab(T("t2t_tab_all"))
        self.status_tabs.setTabData(0, "all")
        self.status_tabs.addTab(T("t2t_tab_online"))
        self.status_tabs.setTabData(1, "online")
        self.status_tabs.addTab(T("t2t_tab_offline"))
        self.status_tabs.setTabData(2, "offline")
        self.status_tabs.setVisible(bool(getattr(account, "t2t_status_tabs", True)))
        self.status_tabs.currentChanged.connect(lambda _i: self._apply_contact_filter())

        folder_row = QHBoxLayout()
        folder_row.setSpacing(4)
        self.folder_tabs = QTabBar()
        self.folder_tabs.setExpanding(False)
        self.folder_tabs.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.folder_tabs.customContextMenuRequested.connect(self._folder_tab_menu)
        self.folder_tabs.currentChanged.connect(lambda _i: self._apply_contact_filter())
        self.btn_add_folder = QPushButton(T("folder_add_btn"))
        self.btn_add_folder.setIcon(
            finet_icons.theme_icon("folder", getattr(account, "theme", ""), size=14)
        )
        self.btn_add_folder.setFixedHeight(26)
        self.btn_add_folder.clicked.connect(self._create_folder)
        folder_row.addWidget(self.folder_tabs, 1)
        folder_row.addWidget(self.btn_add_folder)

        self.btn_archive_toggle = QPushButton(T("archive_header").format(n=0))
        self.btn_archive_toggle.setIcon(
            finet_icons.theme_icon("archive", getattr(account, "theme", ""), size=14)
        )
        self.btn_archive_toggle.setCheckable(True)
        self.btn_archive_toggle.toggled.connect(self._toggle_archive_drawer)
        self.btn_archive_toggle.setVisible(False)
        self.list_archived = QListWidget()
        dsstyle.apply_ds_list(self.list_archived)
        self.list_archived.setMaximumHeight(160)
        self.list_archived.setVisible(False)
        self.list_archived.itemClicked.connect(lambda it: self._select_contact(it, "enet"))
        self.list_archived.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.list_archived.customContextMenuRequested.connect(
            lambda pos, w=self.list_archived: self._contact_menu(w, pos)
        )

        left_l.addLayout(search_row)
        left_l.addWidget(self.btn_saved_messages)
        left_l.addWidget(self.status_tabs)
        left_l.addLayout(folder_row)
        left_l.addWidget(self.list_enet)
        left_l.addWidget(self.btn_archive_toggle)
        left_l.addWidget(self.list_archived)
        self._rebuild_folder_tabs()

        right = QWidget()
        right_l = QVBoxLayout(right)
        title_row = QHBoxLayout()
        self.chat_title = QLabel(T("no_chat"))
        self.chat_title.setTextFormat(Qt.TextFormat.RichText)
        self.chat_title.linkActivated.connect(self._open_profile_link)
        self.btn_clear_saved = QPushButton(T("t2t_saved_clear"))
        self.btn_clear_saved.setIcon(
            finet_icons.theme_icon("clear", getattr(account, "theme", ""), size=14)
        )
        self.btn_clear_saved.setVisible(False)
        self.btn_clear_saved.clicked.connect(self.clear_saved_messages)
        title_row.addWidget(self.chat_title, 1)
        title_row.addWidget(self.btn_clear_saved)
        self.typing_label = QLabel("")
        self.typing_label.setStyleSheet("color:#22d3ee;font-style:italic;font-size:12px;")
        self.typing_label.setVisible(False)
        self.crypto_status = QLabel(T("e2ee_select"))
        self.call_status = QLabel(T("call_idle"))
        self.delivery_status = QLabel("")
        self.delivery_status.setStyleSheet("color:#808080;")
        self._delivery_recipe: tuple[str, dict] | None = None
        self.pin_banner = QFrame()
        self.pin_banner.setStyleSheet(
            "QFrame { background: rgba(34, 211, 238, 0.10); border: 1px solid rgba(34, 211, 238, 0.30); border-radius: 6px; }"
        )
        pin_lay = QHBoxLayout(self.pin_banner)
        pin_lay.setContentsMargins(8, 3, 6, 3)
        self.pin_banner_label = QLabel("")
        self.pin_banner_label.setTextFormat(Qt.TextFormat.RichText)
        self.pin_banner_label.linkActivated.connect(lambda href: self.chat.scrollToAnchor(href.lstrip("#")))
        self.btn_unpin_banner = QPushButton("")
        self.btn_unpin_banner.setIcon(
            finet_icons.theme_icon("cancel", getattr(account, "theme", ""), size=14)
        )
        self.btn_unpin_banner.setFixedWidth(26)
        self.btn_unpin_banner.clicked.connect(self._unpin_current_chat)
        pin_lay.addWidget(self.pin_banner_label, 1)
        pin_lay.addWidget(self.btn_unpin_banner)
        self.pin_banner.setVisible(False)
        self._call_dock = QWidget()
        self._call_dock_layout = QVBoxLayout(self._call_dock)
        self._call_dock_layout.setContentsMargins(0, 0, 0, 0)
        self._call_dock.setVisible(False)
        self.chat = QTextBrowser()
        self.chat.setOpenExternalLinks(False)
        self.chat.setOpenLinks(False)
        self.chat.anchorClicked.connect(self._handle_chat_link)
        self.chat.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.chat.customContextMenuRequested.connect(self._chat_context_menu)
        self.chat.setToolTip(T("t2t_chat_hint"))
        self.scroll_down_btn = ScrollDownButton(self.chat, getattr(account, "theme", ""))
        self.scroll_down_btn.set_feature_enabled(bool(getattr(account, "show_scroll_down_btn", True)))
        self.setAcceptDrops(True)
        hist_row_q = QHBoxLayout()
        self.hist_query = QLineEdit()
        self.hist_query.setPlaceholderText(T("t2t_history_search"))
        self.hist_query.returnPressed.connect(self._search_history)
        self.btn_hist_find = QPushButton(T("t2t_history_find"))
        self.btn_hist_find.clicked.connect(self._search_history)
        hist_row_q.addWidget(self.hist_query, 1)
        hist_row_q.addWidget(self.btn_hist_find)
        hist_date_q = QHBoxLayout()
        self.hist_by_date = QCheckBox(T("t2t_history_by_date"))
        self.hist_by_date.setToolTip(T("t2t_history_date_hint"))
        self.hist_date_from = QDateEdit(QDate.currentDate().addMonths(-1))
        self.hist_date_to = QDateEdit(QDate.currentDate())
        for edit in (self.hist_date_from, self.hist_date_to):
            edit.setCalendarPopup(True)
            edit.setDisplayFormat("dd.MM.yyyy")
            edit.setEnabled(False)
        self.hist_by_date.toggled.connect(
            lambda on: [edit.setEnabled(bool(on)) for edit in (self.hist_date_from, self.hist_date_to)]
        )
        hist_date_q.addWidget(self.hist_by_date)
        hist_date_q.addWidget(self.hist_date_from)
        hist_date_q.addWidget(QLabel("—"))
        hist_date_q.addWidget(self.hist_date_to)
        hist_date_q.addStretch(1)
        self.hist_results = QListWidget()
        self.hist_results.setMaximumHeight(140)
        self.hist_results.setToolTip(T("t2t_history_hint"))
        self.hist_results.setVisible(False)
        self.hist_results.itemDoubleClicked.connect(self._jump_to_result)
        self.input = ChatInput()
        self.input.setPlaceholderText(T("t2t_input_hint"))
        self.input.returnPressed.connect(lambda: self._send(False))
        self.input.image_pasted.connect(self._on_pasted_image)
        self.input.files_pasted.connect(self._on_pasted_files)
        self.attach_bar = AttachPreviewBar(getattr(account, "theme", ""))
        self.attach_bar.send_requested.connect(self._send_staged_attachments)
        self.composer = Composer(
            self.input, actions=("attach", "photo", "video", "emoji", "voice", "call")
        )
        emoji_pack.install_picker(self.composer, self.account, self.input)
        self.btn_emoji = self.composer.action("emoji")
        self.btn_send = self.composer.btn_send
        self.btn_send.clicked.connect(lambda: self._send(False))
        self.btn_send.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.btn_send.customContextMenuRequested.connect(self._open_send_options_menu)
        self.btn_send_opts = QPushButton(T("t2t_send_opts"))
        self.btn_send_opts.setFixedWidth(34)
        self.btn_send_opts.setToolTip(T("t2t_send_opts_hint"))
        self.btn_send_opts.clicked.connect(self._open_send_options_menu)
        # The voice note lives with the other composer glyphs in Modern-like and
        # becomes a plain "ГС" word-button in the classic themes; no emoji in
        # either case, because the round button draws its own microphone.
        self.btn_voice_note = self.composer.action("voice")
        self.btn_voice_note.setToolTip(T("t2t_voice_hint", hotkey=self._voice_key_name()))
        self.btn_voice_note.pressed.connect(self._start_voice_rec)
        self.btn_voice_note.released.connect(self._stop_and_send_voice_rec)
        comp_row = QHBoxLayout()
        comp_row.setContentsMargins(0, 0, 0, 0)
        comp_row.setSpacing(6)
        comp_row.addWidget(self.composer, 1)
        comp_row.addWidget(self.btn_send_opts)
        self.btn_photo = self.composer.action("photo")
        self.btn_photo.clicked.connect(lambda: self._send_file(True))
        self.btn_video = self.composer.action("video")
        self.btn_video.clicked.connect(self._send_video)
        self.btn_file = self.composer.action("attach")
        self.btn_file.clicked.connect(lambda: self._send_file(False))
        self.btn_call = self.composer.action("call")
        self.btn_call.clicked.connect(self._start_call)
        for btn, key in ((self.btn_send, "send"), (self.btn_photo, "photo"),
                         (self.btn_video, "video"), (self.btn_file, "attach"),
                         (self.btn_emoji, "emoji"), (self.btn_call, "call")):
            btn.setText(T(key))
        self.btn_voice_note.setText(T("t2t_voice_note"))
        self.reply_label = QLabel("")
        self.reply_label.setTextFormat(Qt.TextFormat.RichText)
        self.reply_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.btn_reply_clear = QPushButton("")
        self.btn_reply_clear.setIcon(
            finet_icons.theme_icon("cancel", getattr(account, "theme", ""), size=14)
        )
        self.btn_reply_clear.setFixedWidth(28)
        self.btn_reply_clear.setToolTip(T("t2t_reply_clear_hint"))
        self.btn_reply_clear.clicked.connect(self._clear_reply)
        reply_row = QHBoxLayout()
        reply_row.addWidget(self.reply_label, 1)
        reply_row.addWidget(self.btn_reply_clear)
        self.reply_bar = QWidget()
        self.reply_bar.setLayout(reply_row)
        self.reply_bar.setVisible(False)
        self.transfer_row = QFrame()
        self.transfer_row.setStyleSheet(
            "QFrame { background: rgba(34, 211, 238, 0.12); border-radius: 6px; }"
        )
        t_lay = QHBoxLayout(self.transfer_row)
        t_lay.setContentsMargins(8, 3, 6, 3)
        self.transfer_banner = QLabel("")
        self.transfer_banner.setWordWrap(True)
        self.transfer_banner.setStyleSheet("color: #7dd3fc; font-size: 12px;")
        self.btn_pause_upload = QPushButton(T("t2t_pause_btn"))
        self.btn_pause_upload.clicked.connect(self._pause_active_upload)
        self.btn_pause_upload.setVisible(False)
        self.btn_resume_upload = QPushButton(T("t2t_resume_btn"))
        self.btn_resume_upload.clicked.connect(self._resume_active_chat_transfer)
        self.btn_resume_upload.setVisible(False)
        self.btn_cancel_upload = QPushButton(T("t2t_cancel_upload"))
        self.btn_cancel_upload.setIcon(
            finet_icons.theme_icon("cancel", getattr(account, "theme", ""), size=14)
        )
        self.btn_cancel_upload.clicked.connect(self._cancel_active_upload)
        self.btn_cancel_upload.setVisible(False)
        t_lay.addWidget(self.transfer_banner, 1)
        t_lay.addWidget(self.btn_pause_upload)
        t_lay.addWidget(self.btn_resume_upload)
        t_lay.addWidget(self.btn_cancel_upload)
        self.transfer_row.setVisible(False)
        self._active_upload: dict | None = None
        self._resumable_uploads: dict[str, dict] = {}
        hist_row = QHBoxLayout()
        self.btn_pin = QPushButton(T("t2t_pin"))
        self.btn_pin.setIcon(finet_icons.theme_icon("pin", getattr(account, "theme", ""), size=14))
        self.btn_pin.clicked.connect(self._toggle_pin)
        self.btn_save_hist = QPushButton(T("t2t_save_history"))
        self.btn_save_hist.setIcon(finet_icons.theme_icon("backup", getattr(account, "theme", ""), size=14))
        self.btn_save_hist.clicked.connect(self._save_history)
        self.btn_export_json = QPushButton(T("t2t_export_json_btn"))
        self.btn_export_json.setIcon(finet_icons.theme_icon("backup", getattr(account, "theme", ""), size=14))
        self.btn_export_json.clicked.connect(lambda: self._export_history_json())
        self.btn_outbox = QPushButton(T("t2t_outbox"))
        self.btn_outbox.setIcon(finet_icons.theme_icon("history", getattr(account, "theme", ""), size=14))
        self.btn_outbox.clicked.connect(lambda: self.open_outbox(only_current=bool(self.current_contact_id)))
        for w in (self.btn_pin, self.btn_save_hist, self.btn_export_json, self.btn_outbox):
            hist_row.addWidget(w)
        hist_row.addStretch(1)
        right_l.addLayout(title_row)
        right_l.addWidget(self.typing_label)
        right_l.addWidget(self.crypto_status)
        right_l.addWidget(self.call_status)
        right_l.addWidget(self.delivery_status)
        right_l.addWidget(self.pin_banner)
        right_l.addWidget(self._call_dock)
        right_l.addLayout(hist_row_q)
        right_l.addLayout(hist_date_q)
        right_l.addWidget(self.hist_results)
        right_l.addWidget(self.chat, 1)
        self.audio_player = AudioMiniPlayer(self)
        right_l.addWidget(self.audio_player)
        right_l.addWidget(self.transfer_row)
        right_l.addWidget(self.reply_bar)
        right_l.addWidget(self.attach_bar)
        right_l.addLayout(comp_row)
        right_l.addLayout(hist_row)
        for watched in (self, self.input, self.chat, self.list_enet):
            watched.installEventFilter(self)

        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setStretchFactor(1, 3)
        root.addWidget(splitter)

        self._contacts = {"enet": {}, "locals": {}}
        self._set_call_ui("idle")
        self._load_contacts_tries = 0
        self._unread: dict[str, int] = {}
        self._drafts: dict[str, str] = {}
        self._lines: dict[str, dict] = {}
        self._replies: dict[str, dict] = {}
        self._draft_loading = False
        self._draft_timer = QTimer(self)
        self._draft_timer.setSingleShot(True)
        self._draft_timer.setInterval(400)
        self._draft_timer.timeout.connect(self._save_draft)
        self.input.textChanged.connect(self._on_input_changed)
        self._typing_clear_timer = QTimer(self)
        self._typing_clear_timer.setSingleShot(True)
        self._typing_clear_timer.setInterval(4000)
        self._typing_clear_timer.timeout.connect(self._clear_typing_indicator)
        self._last_date_by_chat: dict[str, str] = {}
        self._sent_file_paths: set[Path] = set()
        self._pending_files: dict[tuple[str, str], list[tuple[Path, bool, bool]]] = {}
        self._audio_meta: dict[str, tuple[str, float]] = {}
        self._pinned_msgs: dict[str, dict] = {}
        self._online_nids: set[str] = set()
        self._online_seen: dict[str, float] = {}
        self._online_link_seen: dict[str, float] = {}
        self._peer_online: dict[str, tuple[str, str]] = {}
        # One offline hint per conversation and per offline period: sending
        # three lines to somebody who is away must not print the same notice
        # three times.  An incoming packet or a fresh handshake clears it.
        self._offline_notified: set[str] = set()
        self._detached_chats: dict[str, DetachedT2TChatWindow] = {}
        self._voice_recorder: VoiceNoteRecorder | None = None
        self._voice_recording = False
        self._voice_hold_timer = QTimer(self)
        self._voice_hold_timer.setSingleShot(True)
        self._voice_hold_timer.setInterval(1000)
        self._voice_hold_timer.timeout.connect(self._on_voice_hold_elapsed)
        try:
            self.network.chat_states_ready.connect(self.on_chat_states)
            self.network.chat_unread_changed.connect(self.on_chat_unread)
            self.network.history_searched.connect(self.on_history_results)
            self.network.history_loaded.connect(self.on_history_loaded)
            self.network.contacts_loaded.connect(self.on_contacts_loaded)
            self.network.contact_history.connect(self.on_contact_history)
            self.network.outbox_changed.connect(self.on_outbox_changed)
            self.network.outbox_retry.connect(self.on_outbox_retry)
            self.network.t2t_file_progress.connect(self._on_t2t_file_progress)
            self.network.t2t_pin_changed.connect(self._on_t2t_pin_loaded)
            self.network.t2t_reaction_changed.connect(self.on_reaction_changed)
            self.network.t2t_msg_edited.connect(self._on_t2t_msg_edited)
            if hasattr(self.network, "t2t_msg_deleted"):
                self.network.t2t_msg_deleted.connect(self._on_t2t_msg_deleted)
            if hasattr(self.network, "t2t_chat_cleared"):
                self.network.t2t_chat_cleared.connect(self._on_t2t_chat_cleared)
            if hasattr(self.network, "transfers_changed"):
                self.network.transfers_changed.connect(self._on_transfers_changed)
        except Exception:
            pass
        self._jump_target: tuple[str, str] = ("", "")
        self._loading_all = False
        self._reaction_reload_scroll: int | None = None
        self._reaction_reload_pending = False
        self._last_search_from: float | None = None
        self._last_search_to: float | None = None
        QTimer.singleShot(0, self.load_contacts)

    def retranslate(self) -> None:
        self.search.setPlaceholderText(T("search_nid"))
        self.status_tabs.setTabText(0, T("t2t_tab_all"))
        self.status_tabs.setTabText(1, T("t2t_tab_online"))
        self.status_tabs.setTabText(2, T("t2t_tab_offline"))
        self.btn_send.setText(T("send"))
        self.btn_send_opts.setText(T("t2t_send_opts"))
        self.btn_send_opts.setToolTip(T("t2t_send_opts_hint"))
        self.btn_voice_note.setText(T("t2t_voice_note"))
        self.btn_voice_note.setToolTip(T("t2t_voice_hint", hotkey=self._voice_key_name()))
        self.audio_player.retranslate()
        self.btn_photo.setText(T("photo"))
        self.btn_video.setText(T("video"))
        self.btn_file.setText(T("attach"))
        self.btn_emoji.setText(T("emoji"))
        self.btn_call.setText(T("call"))
        self._refresh_pin_button()
        self.btn_pin.setIcon(finet_icons.theme_icon("pin", getattr(self.account, "theme", ""), size=14))
        self.btn_save_hist.setText(T("t2t_save_history"))
        self.btn_save_hist.setIcon(finet_icons.theme_icon("backup", getattr(self.account, "theme", ""), size=14))
        self.btn_export_json.setText(T("t2t_export_json_btn"))
        self.btn_export_json.setIcon(finet_icons.theme_icon("backup", getattr(self.account, "theme", ""), size=14))
        self.btn_pause_upload.setText(T("t2t_pause_btn"))
        self.btn_resume_upload.setText(T("t2t_resume_btn"))
        self.btn_saved_messages.setText(T("t2t_saved_messages"))
        self.btn_saved_messages.setIcon(finet_icons.theme_icon("saved", getattr(self.account, "theme", ""), size=14))
        self.btn_clear_saved.setText(T("t2t_saved_clear"))
        self.btn_cancel_upload.setText(T("t2t_cancel_upload"))
        self.btn_find.setIcon(finet_icons.theme_icon("search", getattr(self.account, "theme", ""), size=16))
        self.btn_add_folder.setText(T("folder_add_btn"))
        self.btn_add_folder.setIcon(finet_icons.theme_icon("folder", getattr(self.account, "theme", ""), size=14))
        self.btn_archive_toggle.setIcon(finet_icons.theme_icon("archive", getattr(self.account, "theme", ""), size=14))
        self._rebuild_folder_tabs()
        self._refresh_archive_section()
        self.btn_unpin_banner.setIcon(finet_icons.theme_icon("cancel", getattr(self.account, "theme", ""), size=14))
        self.btn_reply_clear.setIcon(finet_icons.theme_icon("cancel", getattr(self.account, "theme", ""), size=14))
        self.scroll_down_btn.set_theme(getattr(self.account, "theme", ""))
        self.scroll_down_btn.setToolTip(T("scroll_down_tip"))
        self.attach_bar.set_theme(getattr(self.account, "theme", ""))
        self._update_outbox_button()
        self._refresh_delivery_status()
        if self._outbox_dialog is not None:
            self._outbox_dialog.retranslate()
        self.hist_query.setPlaceholderText(T("t2t_history_search"))
        self.btn_hist_find.setText(T("t2t_history_find"))
        self.hist_by_date.setText(T("t2t_history_by_date"))
        self.hist_by_date.setToolTip(T("t2t_history_date_hint"))
        self.hist_results.setToolTip(T("t2t_history_hint"))
        self.input.setPlaceholderText(T("t2t_input_hint"))
        self.chat.setToolTip(T("t2t_chat_hint"))
        self.btn_reply_clear.setToolTip(T("t2t_reply_clear_hint"))
        self._show_reply_bar()
        self._update_crypto_status()
        self.call_status.setText(T(self._call_status_key))
        if self._title_recipe is not None:
            self.chat_title.setText(self._title_recipe())
        elif not self.current_contact_id:
            self.chat_title.setText(T("no_chat"))
        if self._call_dialog is not None:
            self._call_dialog.retranslate()

    def _set_call_status(self, key: str) -> None:
        """Show the compact call badge and remember its key for a retranslation."""
        self._call_status_key = key
        self.call_status.setText(T(key))

    def _emit_call_activity(self) -> None:
        self.call_activity_changed.emit(
            {
                "active": self._call_ui_state != "idle",
                "state": self._call_ui_state,
                "peer": self._call_peer_display,
                "muted": bool(getattr(self._call, "muted", False)),
                "deafened": bool(getattr(self._call, "deafened", False)),
            }
        )

    def focus_call(self) -> None:
        if self._call_dialog is not None:
            if not self._call_dialog._detached:
                self._call_dock.setVisible(True)
                self._call_dialog.show()
            else:
                self._call_dialog.show()
                self._call_dialog.raise_()
                self._call_dialog.activateWindow()

    def toggle_call_mute(self) -> None:
        if self._call_dialog is not None and self._call_dialog.btn_mute.isVisible():
            self._call_dialog.btn_mute.toggle()
        elif self._call is not None:
            self._call.set_muted(not bool(getattr(self._call, "muted", False)))
            self._emit_call_activity()

    def hangup_call(self) -> None:
        if self._call_ui_state in ("ringing", "incoming") and self._pending_call_payload:
            self._reject_pending_call()
        else:
            self._hangup()

    def _set_call_ui(self, state: str, name: str | None = None) -> None:
        self._call_ui_state = state
        self._set_call_status("call_idle" if state == "idle" else f"call_{state}")
        self.btn_call.setEnabled(state == "idle")
        if state == "idle":
            self._call_stats_timer.stop()
            self._call_peer_display = ""
            self._close_call_dialog()
            self._emit_call_activity()
            return
        display = name or self._call_peer_display or self._display_name_for(
            self._call_target_mode or self.current_mode,
            self._call_target_value or self.current_target,
        )
        self._call_peer_display = display
        dlg = self._ensure_call_dialog()
        dlg.set_state(state, display)
        if state == "active":
            self._call_stats_timer.start()
        else:
            self._call_stats_timer.stop()
        if not dlg._detached:
            self._call_dock.setVisible(True)
            dlg.show()
        else:
            if not dlg.isVisible():
                dlg.show()
            dlg.raise_()
            dlg.activateWindow()
        self._emit_call_activity()

    def _ensure_call_dialog(self) -> "CallDialog":
        if self._call_dialog is None:
            dlg = CallDialog(self)
            dlg.bind_dock(self._call_dock, self._call_dock_layout, self)
            dlg.on_answer = self._accept_pending_call
            dlg.on_reject = self._reject_pending_call
            dlg.on_hangup = self._hangup
            dlg.on_mute = self._on_call_mute
            dlg.on_deafen = self._on_call_deafen
            dlg.on_reconnect = self._reconnect_call
            dlg.on_record = self._on_call_record
            dlg.on_noise_gate = self._on_call_noise_gate
            dlg.set_noise_gate_value(int(getattr(self.account, "mic_noise_gate", 0) or 0))
            self._call_dialog = dlg
        return self._call_dialog

    def _on_call_record(self, checked: bool) -> None:
        if self._call is None:
            return
        if checked:
            rec_dir = account_downloads_dir(self.account) / "CallRecordings"
            stamp = time.strftime("%Y%m%d-%H%M%S")
            peer = safe_filename(self._call_peer_display or "peer")
            target = rec_dir / f"call-{peer}-{stamp}.wav"
            try:
                self._call.start_recording(target)
            except Exception:
                logger.debug("call recording start failed", exc_info=True)
        else:
            saved = self._call.stop_recording()
            if saved is not None:
                self.chat.append(system_html(T("call_recording_saved", path=str(saved))))
        self._send_call_state(
            bool(getattr(self._call, "muted", False)),
            bool(getattr(self._call, "deafened", False)),
            bool(getattr(self._call, "recording", False)),
        )

    def _on_call_noise_gate(self, value: int) -> None:
        self.account.mic_noise_gate = max(0, min(100, int(value or 0)))
        if self._call is not None and hasattr(self._call, "set_noise_gate"):
            self._call.set_noise_gate(self.account.mic_noise_gate)

    def _poll_call_stats(self) -> None:
        if self._call is None or self._call_ui_state != "active":
            self._call_stats_timer.stop()
            return
        fut = self._post_coroutine(self._call.collect_stats())
        if fut is not None:
            fut.add_done_callback(
                lambda f: (
                    not f.cancelled()
                    and f.exception() is None
                    and self._call_stats_sig.emit(f.result())
                )
            )

    def _on_call_stats(self, stats: dict) -> None:
        if self._call_dialog is not None and self._call_ui_state == "active":
            self._call_dialog.set_quality(stats)

    def _reconnect_call(self) -> None:
        if self._call is not None:
            self._post_coroutine(self._call.reconnect_ice())

    def _close_call_dialog(self) -> None:
        dlg = self._call_dialog
        self._call_dialog = None
        self._call_dock.setVisible(False)
        if dlg is not None:
            dlg._reparenting = True
            dlg.set_state("idle")
            dlg.close()
            dlg.deleteLater()

    def _display_name_for(self, mode: str, target: str) -> str:
        if not target:
            return T("member_unknown")
        for prof in self._contacts.get(mode, {}).values():
            key = prof.get("linklocal") if mode == "locals" else prof.get("nid")
            if key == target and prof.get("name"):
                return str(prof["name"])
        try:
            prof = self.svc._remote_profile(mode, target) or {}
        except Exception:
            prof = {}
        if isinstance(prof, dict) and prof.get("name"):
            return str(prof["name"])
        return str(target)[:16]

    def _on_call_mute(self, checked: bool) -> None:
        if self._call:
            self._call.set_muted(checked)
        self._emit_call_activity()

    def _on_call_deafen(self, checked: bool) -> None:
        if self._call:
            self._call.set_deafened(checked)
        self._emit_call_activity()

    def _on_call_flags(self, flags: dict) -> None:
        """Session flags changed: mirror them locally and tell the peer."""
        muted = bool((flags or {}).get("muted"))
        deafened = bool((flags or {}).get("deafened"))
        recording = bool((flags or {}).get("recording"))
        if self._call_dialog is not None:
            self._call_dialog.set_local_flags(muted, deafened, recording=recording)
        self._send_call_state(muted=muted, deafened=deafened, recording=recording)
        self._emit_call_activity()

    def _submit_signal(self, pkt: dict, mode: str, target: str) -> None:
        """Send call signalling, sealed end-to-end under the peer's E2EE key."""
        if not target or self.network is None:
            return
        seal = getattr(self.svc, "seal_call_signal", None)
        if seal is not None:
            try:
                pkt = seal(pkt, mode, target)
            except MissingKeyError:
                logger.debug("Dropped %s signal to %s: recipient E2EE key missing", pkt.get("action"), target[:16])
                return
        if mode == "locals":
            self.network.submit({"op": "send_linklocal", "linklocal": target, "packet": pkt})
        else:
            self.network.submit({"op": "send_nid", "nid": target, "packet": pkt})

    def _send_call_state(self, muted: bool, deafened: bool, recording: Optional[bool] = None) -> None:
        if not self._call_target_value:
            return
        if recording is None and self._call is not None:
            recording = bool(getattr(self._call, "recording", False))
        mode = self._call_target_mode or self.current_mode
        pkt = t2t_proto.make_call_signal(
            "call_state",
            call_id=getattr(self._call, "call_id", ""),
            sender_profile=self.account.public_profile(),
            transport=mode,
            muted=bool(muted),
            deafened=bool(deafened),
            recording=recording,
        )
        self._submit_signal(pkt, mode, self._call_target_value)

    def _on_call_state(self, state: str) -> None:
        if state in ("connected", "receiving-audio"):
            self._ringback.stop()
            self._stop_ringtone()
            if self._call is not None:
                self._call_timeout.stop()
                self._set_call_ui("active")
        elif state in ("failed", "closed"):
            self._call_timeout.stop()
            self._ringback.stop()
            self._stop_ringtone()
            if self._call is not None:
                self.chat.append(f"<i>{T('call_ended_lost')}</i>")
                self._hangup(announce=False)
        elif state == "disconnected":
            if self._call is not None:
                self._call_timeout.start(30_000)
            self._set_call_status("call_reconnecting")
        elif isinstance(state, str) and state.startswith("error:audio:"):
            self._set_call_status("call_audio_error")

    def _call_timed_out(self) -> None:
        if self._pending_call_payload:
            call_id = str(self._pending_call_payload.get("call_id") or "")
            self._pending_call_payload = None
            if call_id:
                self._pending_call_ice.pop(call_id, None)
            self._call_target_mode = ""
            self._call_target_value = ""
            self._stop_ringtone()
            self._call_timeout.stop()
            self.chat.append(f"<i>{T('call_timed_out')}</i>")
            self._set_call_ui("idle")
            return
        if self._call:
            self.chat.append(f"<i>{T('call_timed_out')}</i>")
            self._hangup(announce=False)

    def _update_crypto_status(self) -> None:
        if self.current_mode == "saved":
            self.crypto_status.setText(T("e2ee_encrypted"))
            self.crypto_status.setStyleSheet("color:#00c853")
            return
        remote = self.svc._remote_profile(self.current_mode, self.current_target) if self.current_target else {}
        if remote.get("ecdh_pub") and self.account.ecdh_pub:
            self.crypto_status.setText(T("e2ee_encrypted"))
            self.crypto_status.setStyleSheet("color:#00c853")
        elif self.current_target:
            self.crypto_status.setText(
                T("e2ee_waiting", name=self._contact_name(self.current_contact_id))
            )
            self.crypto_status.setStyleSheet("color:#ffab00")
        else:
            self.crypto_status.setText(T("e2ee_select"))
            self.crypto_status.setStyleSheet("")

    @staticmethod
    def _row_profile(row: dict) -> dict:
        """A contact row's profile as a dict.

        The column is stored as JSON text, so a row read straight from the
        database carries a string while one built in memory carries a dict.
        """
        profile = (row or {}).get("profile_json")
        if isinstance(profile, str):
            import json
            try:
                profile = json.loads(profile)
            except Exception:
                profile = {}
        return dict(profile) if isinstance(profile, dict) else {}

    @staticmethod
    def _is_discovery_leftover(row: dict, profile: dict) -> bool:
        """A saved chat that only a handshake could have written.

        Older builds turned every LAN announce and every mesh neighbour into a
        contact, so the list filled up with machines nobody added.  Nothing was
        ever written to one of those threads and no key was ever exchanged with
        it, which is what makes them recognisable: a chat the user really opened
        has either a message or the peer's key by the time the list is next read.
        """
        if float(row.get("last_message_ts") or 0) > 0:
            return False
        if float(row.get("created_ts") or 0) > 0:
            return False
        profile = profile if isinstance(profile, dict) else {}
        return not (profile.get("ecdh_pub")
                    or T2TView._row_profile(row).get("ecdh_pub"))

    def load_contacts(self) -> None:
        if not self.network._loop:
            self._load_contacts_tries += 1
            if self._load_contacts_tries <= 40:
                QTimer.singleShot(500, self.load_contacts)
            return
        self.network.submit({"op": "load_contacts"})

    def on_contacts_loaded(self, rows: list) -> None:
        """Fill the chat lists from the stored contacts.

        Older builds saved every peer it met and restored all of them, so the
        lists opened on machines nobody had talked to.  A row only earns its
        place once it has a key or a message.
        """
        for row in rows or []:
            profile = self._row_profile(row)
            if str(row.get("mode") or "") == "saved" or str(row.get("id") or "").startswith("saved:"):
                continue
            profile.setdefault("name", row.get("display_name") or row.get("id"))
            profile.setdefault("nid", row.get("nid") or "")
            profile.setdefault("linklocal", row.get("linklocal") or "")
            profile.setdefault("color", row.get("color") or "#88aaff")
            profile.setdefault("n_font", row.get("n_font") or "Verdana")
            if self._is_own_profile(profile):
                self.network.submit(
                    {"op": "delete_contact", "contact_id": row.get("id") or ""}
                )
                continue
            if self._is_discovery_leftover(row, profile):
                self.network.submit(
                    {"op": "delete_contact", "contact_id": row.get("id") or ""}
                )
                continue
            self._add_contact_ui(
                row.get("mode") or "enet",
                profile,
                row.get("peer_id") or "",
                persist=False,
            )

    def _select_contact(self, item: QListWidgetItem, mode: str) -> None:
        data = item.data(Qt.ItemDataRole.UserRole) or {}
        cid = data.get("id", "")
        if self._jump_target[0] and self._jump_target[0] != cid:
            self._jump_target = ("", "")
            self._loading_all = False
        if cid and cid == self.current_contact_id:
            self._update_crypto_status()
            self._show_reply_bar()
            self.mark_current_read()
            return
        if self.current_contact_id:
            self._chat_cache[self.current_contact_id] = self.chat.toHtml()
            self._drafts[self.current_contact_id] = str(self.input.text() or "")
        self.current_mode = mode
        self.current_target = data.get("nid") if mode == "enet" else data.get("linklocal")
        self.current_contact_id = cid
        self.btn_clear_saved.setVisible(mode == "saved")
        self._clear_typing_indicator()
        self.svc.remember_profile(data)
        name = str(data.get("display_name") or data.get("name") or self.current_target or T("member_unknown"))
        self._title_recipe = None
        self.chat_title.setText(
            nick_html(
                name,
                data.get("color", "#fff"),
                data.get("n_font", "Verdana"),
                (data.get("nid") or "")[:6],
                nid=str(data.get("nid") or ""),
            )
        )
        self._update_crypto_status()
        self._refresh_pin_button()
        self._show_reply_bar()
        self._refresh_pin_banner(cid)
        self._sync_resume_banner()
        self._clear_typing_indicator()
        if self.network._loop and cid:
            self.network.submit({"op": "t2t_pin_get", "contact_id": cid})
        self._load_history()
        self._restore_draft(cid)
        self.mark_current_read()
        self._request_key_if_missing(mode, self.current_target)

    def _adopt_chat(self, mode: str, cid: str, target: str, profile: dict) -> None:
        """Show a live message in a conversation nobody had open.

        The header, pin state and reply bar have to follow the new target, or
        the line appears under the previous chat's title.  Stored history is
        deliberately not requested here: the live line is already on the pane,
        and a page arriving later would append older messages below it.
        """
        self.current_mode = mode
        self.current_target = target
        self.current_contact_id = cid
        self.svc.remember_profile(profile)
        name = str(profile.get("name") or target or T("member_unknown"))
        self._title_recipe = None
        self.chat_title.setText(
            nick_html(
                name,
                profile.get("color", "#fff"),
                profile.get("n_font", "Verdana"),
                str(profile.get("nid") or "")[:6],
                nid=str(profile.get("nid") or ""),
            )
        )
        self._update_crypto_status()
        self._refresh_pin_button()
        self._show_reply_bar()
        self.mark_current_read()

    def _request_key_if_missing(self, mode: str, target: str) -> None:
        """Ask for the peer's key as soon as their chat is opened.

        By the time the user has typed the first line the answer is usually
        back, so the message goes out encrypted straight away.
        """
        if target and not self.svc.has_key(mode, target):
            self.svc.request_key(mode, target)

    def announce_profile(self) -> None:
        """Send the edited profile to the conversation currently on screen.

        The presence exchange is both a key exchange and a profile update; the
        regular presence beats are not re-sent when a profile field changes, so
        without this the other side kept the old status until it asked again.
        """
        if not self.current_target:
            return
        try:
            self.svc.request_key(self.current_mode, self.current_target)
        except Exception:
            pass

    def open_chat_with(self, nid: str) -> None:
        """Open (or create) a private conversation with a Fi.nID.

        Used by Fi.Connections: a member there is already a known person, so
        the user should land in their chat instead of typing the nID again.
        """
        nid = (nid or "").strip()
        if not nid or self._is_own_profile({"nid": nid}):
            return
        self.current_mode = "enet"
        peer = None
        if self.network.node:
            peer = self.network.node.find_peer_by_nid(nid)
        profile = dict((peer or {}).get("profile") or {})
        profile.setdefault("name", nid[:8])
        profile.setdefault("color", "#88aaff")
        profile.setdefault("n_font", "Verdana")
        profile.setdefault("m_font", "Consolas")
        profile.setdefault("linklocal", "")
        profile["nid"] = nid
        self._add_contact_ui("enet", profile, (peer or {}).get("peer_id", ""))
        cid = self.svc.contact_id("enet", nid=nid)
        if self.current_contact_id and self.current_contact_id != cid:
            self._chat_cache[self.current_contact_id] = self.chat.toHtml()
            self._drafts[self.current_contact_id] = str(self.input.text() or "")
        self.current_target = nid
        self.current_contact_id = cid
        name = str(profile.get("name") or nid[:8])
        self._title_recipe = None
        self.chat_title.setText(
            nick_html(
                name,
                profile.get("color", "#fff"),
                profile.get("n_font", "Verdana"),
                nid[:6],
                nid=nid,
            )
        )
        self._update_crypto_status()
        self._refresh_pin_button()
        self._show_reply_bar()
        self._refresh_pin_banner(cid)
        self._sync_resume_banner()
        self.btn_clear_saved.setVisible(False)
        self._clear_typing_indicator()
        if self.network._loop and cid:
            self.network.submit({"op": "t2t_pin_get", "contact_id": cid})
        self._load_history()
        self._restore_draft(cid)
        self.mark_current_read()
        self._request_key_if_missing("enet", nid)
        self.input.setFocus()

    def _find(self) -> None:
        q = self.search.text().strip()
        if not q or self._is_own_profile({"nid": q, "linklocal": q}):
            return
        self.current_mode = "enet"
        self.network.submit({"op": "lookup_nid", "nid": q})
        self.open_chat_with(q)

    def _is_own_profile(self, profile: dict) -> bool:
        """Whether an announcement, message or search result is this account.

        Every node sees its own LAN announcement, and older builds saved it as
        a contact named after the account itself.  A chat with oneself is never
        useful, so it is rejected before a row or a list item exists.
        """
        profile = profile or {}
        nid = str(profile.get("nid") or "")
        linklocal = str(profile.get("linklocal") or "")
        own_nid = str(getattr(self.account, "nid", "") or "")
        own_linklocal = str(getattr(self.account, "linklocal", "") or "")
        return bool(
            (own_nid and nid == own_nid)
            or (own_linklocal and linklocal == own_linklocal)
        )

    def _add_contact_ui(self, mode: str, profile: dict, peer_id: str, persist: bool = True) -> None:
        if self._is_own_profile(profile):
            return
        if mode != "enet":
            self.svc.remember_profile(profile)
            return
        cid = self.svc.contact_id(mode, profile.get("nid", ""), profile.get("linklocal", ""))
        self.svc.remember_profile(profile)
        target = profile.get("nid", "")
        merged = dict(self._contacts[mode].get(cid) or {})
        incoming = dict(profile)
        for field in ("avatar", "banner", *EMPTY_CLEARS_PROFILE_FIELDS):
            if field in incoming:
                value = incoming[field]
                if field == "favorite_games":
                    merged[field] = clean_games(value)
                else:
                    merged[field] = value or ""
        merged.update({
            k: v for k, v in incoming.items()
            if k not in ("avatar", "banner", *EMPTY_CLEARS_PROFILE_FIELDS)
            and v not in (None, "")
        })
        known = self.svc.known_profile(mode, target) if target else {}
        if known.get("ecdh_pub"):
            merged["ecdh_pub"] = known["ecdh_pub"]
        merged["id"] = cid
        if peer_id:
            merged["peer_id"] = peer_id
        profile = merged
        self._contacts[mode][cid] = profile
        archived_set = set(str(x) for x in (getattr(self.account, "archived_chats", None) or []))
        target_lw = self.list_archived if cid in archived_set else self.list_enet
        other_lw = self.list_enet if target_lw is self.list_archived else self.list_archived
        for i in range(other_lw.count()):
            old_it = other_lw.item(i)
            if old_it and (old_it.data(Qt.ItemDataRole.UserRole) or {}).get("id") == cid:
                other_lw.takeItem(i)
                break
        existing_item = None
        for i in range(target_lw.count()):
            item = target_lw.item(i)
            if item and (item.data(Qt.ItemDataRole.UserRole) or {}).get("id") == cid:
                existing_item = item
                break
        if existing_item is not None:
            existing_item.setData(Qt.ItemDataRole.UserRole, profile)
            existing_item.setIcon(self._contact_icon(profile))
            self._apply_pin_markers()
        else:
            item = QListWidgetItem(profile.get("name") or cid)
            item.setData(Qt.ItemDataRole.UserRole, profile)
            item.setIcon(self._contact_icon(profile))
            if target_lw is self.list_enet:
                target_lw.insertItem(0, item)
            else:
                target_lw.addItem(item)
            self._apply_pin_markers()
        self._refresh_archive_section()
        self._update_crypto_status()
        if target:
            self._flush_outbox(mode, target)
        if not persist:
            return
        self.network.submit(
            {
                "op": "save_contact",
                "contact": {
                    "id": cid,
                    "mode": mode,
                    "display_name": profile.get("name") or cid,
                    "color": profile.get("color", "#88aaff"),
                    "n_font": profile.get("n_font", "Verdana"),
                    "m_font": profile.get("m_font", "Consolas"),
                    "nid": profile.get("nid", ""),
                    "linklocal": profile.get("linklocal", ""),
                    "peer_id": peer_id,
                    "profile_json": profile,
                },
            }
        )

    def _persist_contact(self, cid: str) -> None:
        """Make the chat on screen a saved one.

        Fi.Locals lists machines seen on the network without writing them down,
        so the first line typed into one of them has to create the contact: the
        messages are stored under its id, and an id no list will ever show again
        is a thread the user cannot open.
        """
        profile = dict(self._contacts.get(self.current_mode, {}).get(cid) or {})
        if not profile:
            return
        self._add_contact_ui(
            self.current_mode, profile, str(profile.get("peer_id") or ""), persist=True
        )

    def _load_history(self) -> None:
        """Show a conversation without ever blanking one that is on screen.

        A cached rendering is restored instantly; the database is then consulted
        only for messages that have not been rendered yet, so switching back and
        forth neither duplicates the thread nor flashes an empty pane.
        """
        cid = self.current_contact_id
        cached = self._chat_cache.get(cid)
        if cached is not None:
            self.chat.setHtml(cached)
        elif not self._rendered_ids.get(cid):
            self._last_date_by_chat.pop(cid, None)
            self.chat.clear()
        if not cid or not self.network._loop:
            return
        self.network.submit({"op": "load_history", "chat_id": cid})

    def on_contact_history(self, cid: str, msgs: list) -> None:
        """Draw the stored page of one conversation.

        Everything about the pane is re-read here rather than captured at the
        request: the user may have switched chats, and a live message may have
        arrived while the query ran.
        """
        if not cid or cid != self.current_contact_id:
            return
        seen = self._rendered_ids.setdefault(cid, set())
        fresh = [m for m in (msgs or []) if str(m.get("msg_id") or "") not in seen]
        if not fresh:
            return
        if cid not in self._chat_cache and not seen:
            self.chat.clear()
        for m in fresh:
            self._append_msg(m)
            mid = str(m.get("msg_id") or "")
            if mid:
                seen.add(mid)
        self._chat_cache[cid] = self.chat.toHtml()

    # -- pinned chats & history export ------------------------------------
    def _load_pins(self) -> None:
        try:
            if self._pins_path.exists():
                data = json.loads(self._pins_path.read_text(encoding="utf-8"))
                self._pins = {str(x) for x in (data or [])}
        except Exception as exc:  # noqa: BLE001 - pins are a convenience
            logger.debug("could not read pinned chats: %s", exc)
            self._pins = set()

    def _save_pins(self) -> None:
        try:
            self._pins_path.parent.mkdir(parents=True, exist_ok=True)
            self._pins_path.write_text(
                json.dumps(sorted(self._pins), ensure_ascii=False), encoding="utf-8"
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("could not persist pinned chats: %s", exc)

    def _refresh_pin_button(self) -> None:
        pinned = bool(self.current_contact_id) and self.current_contact_id in self._pins
        self.btn_pin.setText(T("t2t_pin_on") if pinned else T("t2t_pin"))

    def _toggle_pin(self) -> None:
        """Keep the current conversation flagged as pinned (закреп)."""
        cid = self.current_contact_id
        if not cid:
            return
        if cid in self._pins:
            self._pins.discard(cid)
        else:
            self._pins.add(cid)
        self._save_pins()
        self._refresh_pin_button()
        self._apply_pin_markers()

    def _contact_icon(self, profile: dict) -> QIcon:
        """The sidebar row's avatar — the icon-led themes draw a picture tile.

        Modern-like uses a circle, Dark10's a square and Chinatown a lacquer
        plaque; the classic themes show no tiles at all.  The profile card
        behind a click keeps its picture in every theme.
        """
        return dsstyle.member_icon(
            profile.get("avatar", ""),
            str(profile.get("name") or profile.get("id") or ""),
            32,
        )

    def _apply_pin_markers(self) -> None:
        """Show which contacts are pinned, without disturbing the selection."""
        for lw in (self.list_enet, self.list_archived):
            for i in range(lw.count()):
                item = lw.item(i)
                if item is None:
                    continue
                data = item.data(Qt.ItemDataRole.UserRole) or {}
                cid = str(data.get("id") or "")
                base = str(data.get("name") or data.get("display_name") or cid)
                pinned = cid in self._pins
                unread = int(self._unread.get(cid) or 0)
                muted = bool(is_contact_muted(self.account, cid))
                item.setText(
                    ("\U0001F4CC " if pinned else "")
                    + base
                    + (" [mute]" if muted else "")
                    + (f"  \u25cf{unread}" if unread > 0 else "")
                )
                font = item.font()
                font.setBold(pinned)
                item.setFont(font)
        self._apply_contact_filter()
        self._refresh_archive_section()

    def _voice_key_name(self) -> str:
        return str(getattr(self.account, "voice_note_key", "V") or "V").strip().upper() or "V"

    def refresh_settings(self) -> None:
        self.status_tabs.setVisible(bool(getattr(self.account, "t2t_status_tabs", True)))
        self.btn_voice_note.setToolTip(T("t2t_voice_hint", hotkey=self._voice_key_name()))
        self.scroll_down_btn.set_feature_enabled(bool(getattr(self.account, "show_scroll_down_btn", True)))
        self._apply_contact_filter()
        self._refresh_emoji_pack()

    def _on_input_changed(self, text: str) -> None:
        self._draft_timer.start()
        if (
            self._draft_loading
            or bool(getattr(self.account, "ghost_mode", False))
            or not str(text or "").strip()
            or not self.current_target
            or self.current_mode not in ("enet", "locals")
        ):
            return
        try:
            self.svc.send_typing(self.current_mode, self.current_target, active=True)
        except Exception:
            pass

    def _show_typing_indicator(self, name: str, active: bool) -> None:
        if active:
            self.typing_label.setText(T("t2t_typing", name=name))
            self.typing_label.setVisible(True)
            self._typing_clear_timer.start()
        else:
            self._clear_typing_indicator()

    def _clear_typing_indicator(self) -> None:
        self._typing_clear_timer.stop()
        self.typing_label.clear()
        self.typing_label.setVisible(False)

    def saved_contact_id(self) -> str:
        return f"saved:{getattr(self.account, 'nid', '') or 'local'}"

    def _open_saved_messages(self) -> None:
        cid = self.saved_contact_id()
        if self.current_contact_id and self.current_contact_id != cid:
            self._chat_cache[self.current_contact_id] = self.chat.toHtml()
            self._drafts[self.current_contact_id] = str(self.input.text() or "")
        self.list_enet.clearSelection()
        self.current_mode = "saved"
        self.current_target = str(getattr(self.account, "nid", "") or "saved")
        self.current_contact_id = cid
        self._title_recipe = lambda: f"<b>{html.escape(T('t2t_saved_messages'))}</b>"
        self.chat_title.setText(self._title_recipe())
        self.btn_clear_saved.setVisible(True)
        self._clear_typing_indicator()
        self._update_crypto_status()
        self._refresh_pin_button()
        self._show_reply_bar()
        self._refresh_pin_banner(cid)
        if self.network._loop:
            self.network.submit(
                {
                    "op": "save_contact",
                    "contact": {
                        "id": cid,
                        "mode": "saved",
                        "display_name": T("t2t_saved_messages"),
                        "color": getattr(self.account, "color", "#22d3ee"),
                        "n_font": getattr(self.account, "n_font", "Verdana"),
                        "m_font": getattr(self.account, "m_font", "Consolas"),
                        "nid": str(getattr(self.account, "nid", "") or ""),
                        "linklocal": "",
                        "peer_id": "",
                        "profile_json": {"id": cid, "name": T("t2t_saved_messages")},
                    },
                }
            )
        self._load_history()
        self._restore_draft(cid)
        self.input.setFocus()

    def clear_saved_messages(self) -> None:
        cid = self.saved_contact_id()
        ans = QMessageBox.question(
            self,
            T("t2t_saved_messages"),
            T("t2t_saved_clear_confirm"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        self._chat_cache.pop(cid, None)
        self._rendered_ids.pop(cid, None)
        self._last_date_by_chat.pop(cid, None)
        if self.current_contact_id == cid:
            self.chat.clear()
        if self.network._loop:
            self.network.submit({"op": "clear_t2t_chat", "contact_id": cid})

    def _refresh_emoji_pack(self) -> None:
        """Redraw the open conversation after the user switches emoji packs."""
        pack_id = str(getattr(self.account, "emoji_pack", "") or "")
        if pack_id == getattr(self, "_applied_emoji_pack", None):
            return
        self._applied_emoji_pack = pack_id
        cid = self.current_contact_id
        if not cid or not self.network._loop or self._loading_all:
            return
        self._reaction_reload_scroll = self.chat.verticalScrollBar().value()
        self._loading_all = True
        self.network.submit({"op": "load_all_history", "chat_id": cid})

    @staticmethod
    def _peer_profile(item) -> dict:
        """Normalise a connection object or a peer record to a plain profile."""
        if isinstance(item, dict):
            profile = item.get("profile")
        else:
            profile = getattr(item, "profile", None)
        merged = dict(profile) if isinstance(profile, dict) else {}
        for key in ("nid", "linklocal", "name", "peer_id"):
            if merged.get(key):
                continue
            if isinstance(item, dict):
                merged[key] = str(item.get(key) or "")
            else:
                merged[key] = str(getattr(item, key, "") or "")
        return merged if (merged.get("nid") or merged.get("linklocal")) else {}

    def _live_peer_profiles(self) -> list[dict]:
        """Profiles of peers the transport can reach right now.

        ``node.peers`` stores connection objects, not dictionaries, so reading
        it directly here used to raise as soon as the online/offline tabs were
        switched on.  The node's list helpers already return plain records;
        the raw table stays as a fallback for lightweight test doubles.
        """
        node = getattr(self.network, "node", None)
        if node is None:
            return []
        profiles: list[dict] = []
        helper_ok = False
        for getter_name in ("list_connected", "list_lan_peers"):
            getter = getattr(node, getter_name, None)
            if not callable(getter):
                continue
            try:
                items = getter() or []
            except Exception:
                logger.debug("reading live peers failed", exc_info=True)
                continue
            helper_ok = True
            for item in items:
                profile = self._peer_profile(item)
                if profile:
                    profiles.append(profile)
        if helper_ok:
            return profiles
        try:
            for item in list((getattr(node, "peers", {}) or {}).values()):
                profile = self._peer_profile(item)
                if profile:
                    profiles.append(profile)
        except Exception:
            logger.debug("reading raw peers failed", exc_info=True)
        return profiles

    def _remember_online(self, nid: str, linklocal: str) -> None:
        now = time.monotonic()
        if nid:
            self._online_seen[nid] = now
        if linklocal:
            self._online_link_seen[linklocal] = now

    def _refresh_online_cache(self) -> set[str]:
        now = time.monotonic()
        for profile in self._live_peer_profiles():
            self._remember_online(
                str(profile.get("nid") or ""), str(profile.get("linklocal") or "")
            )
        cutoff = now - self.ONLINE_PRESENCE_TTL
        for store in (self._online_seen, self._online_link_seen):
            for key, seen_at in list(store.items()):
                if seen_at < cutoff:
                    store.pop(key, None)
        self._online_nids = set(self._online_seen)
        return self._online_nids

    def _peer_is_online(self, mode: str, target: str) -> bool:
        """Whether this contact answered recently or holds a live link now.

        Presence is deliberately time-limited: a peer met once must not stay
        "online" forever, or the offline hint would never be shown again.
        """
        target = str(target or "")
        if not target:
            return False
        now = time.monotonic()
        for profile in self._live_peer_profiles():
            nid = str(profile.get("nid") or "")
            linklocal = str(profile.get("linklocal") or "")
            self._remember_online(nid, linklocal)
            if mode == "locals":
                if linklocal and linklocal == target:
                    return True
            elif nid and nid == target:
                return True
        if mode == "locals":
            seen_at = self._online_link_seen.get(target, 0.0)
        else:
            seen_at = self._online_seen.get(target, 0.0)
        return bool(seen_at) and now - seen_at <= self.ONLINE_PRESENCE_TTL

    def _note_offline_once(self, cid: str, mode: str, target: str) -> None:
        """Tell the user once that the peer is away, not on every message."""
        if not cid:
            return
        if self._peer_is_online(mode, target):
            self._offline_notified.discard(cid)
            return
        if cid in self._offline_notified:
            return
        self._offline_notified.add(cid)
        notice = system_html(T("t2t_offline_notice", name=self._contact_name(cid)))
        self.chat.append(notice)
        if cid in self._detached_chats:
            self._detached_chats[cid].append_html(notice)

    def _save_account_quietly(self) -> None:
        if self._password:
            try:
                save_account(self.account, self._password)
            except Exception:
                logger.debug("save_account failed", exc_info=True)

    def _rebuild_folder_tabs(self) -> None:
        cur_data = (
            str(self.folder_tabs.tabData(self.folder_tabs.currentIndex()) or "")
            if self.folder_tabs.count() > 0
            else ""
        )
        self.folder_tabs.blockSignals(True)
        try:
            while self.folder_tabs.count() > 0:
                self.folder_tabs.removeTab(0)
            self.folder_tabs.addTab(T("folder_all"))
            self.folder_tabs.setTabData(0, "")
            folders = dict(getattr(self.account, "t2t_folders", None) or {})
            target_idx = 0
            for fname in sorted(folders):
                idx = self.folder_tabs.addTab(str(fname))
                self.folder_tabs.setTabData(idx, str(fname))
                if str(fname) == cur_data:
                    target_idx = idx
            self.folder_tabs.setCurrentIndex(target_idx)
        finally:
            self.folder_tabs.blockSignals(False)

    def _create_folder(self) -> None:
        name, ok = QInputDialog.getText(self, T("folder_add_title"), T("folder_add_prompt"))
        clean = str(name or "").strip()[:32]
        if not ok or not clean:
            return
        folders = dict(getattr(self.account, "t2t_folders", None) or {})
        folders.setdefault(clean, [])
        self.account.t2t_folders = folders
        self._save_account_quietly()
        self._rebuild_folder_tabs()
        self._apply_contact_filter()

    def _folder_tab_menu(self, pos) -> None:
        idx = self.folder_tabs.tabAt(pos)
        if idx <= 0:
            return
        fname = str(self.folder_tabs.tabData(idx) or "")
        if not fname:
            return
        menu = QMenu(self)
        menu.addAction(T("folder_delete_title"), lambda: self._delete_folder(fname))
        menu.exec(self.folder_tabs.mapToGlobal(pos))

    def _delete_folder(self, fname: str) -> None:
        folders = dict(getattr(self.account, "t2t_folders", None) or {})
        if fname in folders:
            folders.pop(fname, None)
            self.account.t2t_folders = folders
            self._save_account_quietly()
            self._rebuild_folder_tabs()
            self._apply_contact_filter()

    def _set_contact_folder(self, cid: str, folder_name: str) -> None:
        folders = dict(getattr(self.account, "t2t_folders", None) or {})
        cleaned: dict[str, list[str]] = {}
        for k, members in folders.items():
            cleaned[k] = [str(m) for m in (members or []) if str(m) != cid]
        if folder_name:
            cleaned.setdefault(folder_name, []).append(cid)
        self.account.t2t_folders = cleaned
        self._save_account_quietly()
        self._apply_contact_filter()

    def _refresh_archive_section(self) -> None:
        cnt = self.list_archived.count()
        self.btn_archive_toggle.setText(T("archive_header").format(n=cnt))
        self.btn_archive_toggle.setVisible(cnt > 0)
        if cnt == 0:
            self.btn_archive_toggle.setChecked(False)
            self.list_archived.setVisible(False)

    def _toggle_archive_drawer(self, checked: bool) -> None:
        self.list_archived.setVisible(bool(checked) and self.list_archived.count() > 0)

    def _toggle_archive_contact(self, cid: str) -> None:
        archived = [str(x) for x in (getattr(self.account, "archived_chats", None) or []) if str(x)]
        if cid in archived:
            archived = [x for x in archived if x != cid]
        else:
            archived.append(cid)
        self.account.archived_chats = archived
        self._save_account_quietly()
        profile = self._contacts.get("enet", {}).get(cid)
        if profile:
            self._add_contact_ui("enet", profile, str(profile.get("peer_id") or ""), persist=False)
        else:
            self._refresh_archive_section()

    def _apply_contact_filter(self) -> None:
        show_tabs = bool(getattr(self.account, "t2t_status_tabs", True))
        mode = "all"
        if show_tabs and self.status_tabs.count() > 0:
            mode = str(self.status_tabs.tabData(self.status_tabs.currentIndex()) or "all")
        active_folder = ""
        if hasattr(self, "folder_tabs") and self.folder_tabs.count() > 0:
            active_folder = str(self.folder_tabs.tabData(self.folder_tabs.currentIndex()) or "")
        folder_members = None
        if active_folder:
            folder_members = set(
                str(x)
                for x in ((getattr(self.account, "t2t_folders", None) or {}).get(active_folder) or [])
            )
        online_nids = self._refresh_online_cache() if mode != "all" else set()
        lw = self.list_enet
        for i in range(lw.count()):
            item = lw.item(i)
            if item is None:
                continue
            data = item.data(Qt.ItemDataRole.UserRole) or {}
            cid = str(data.get("id") or "")
            if folder_members is not None and cid not in folder_members:
                item.setHidden(True)
                continue
            if mode == "all":
                item.setHidden(False)
                continue
            nid = str(data.get("nid") or "")
            is_on = bool(nid) and nid in online_nids
            item.setHidden((not is_on) if mode == "online" else is_on)

    def _refresh_pin_banner(self, cid: str = "") -> None:
        cid = cid or self.current_contact_id
        pin = self._pinned_msgs.get(cid) if cid else None
        if not pin or not pin.get("msg_id"):
            self.pin_banner.setVisible(False)
            return
        mid = html.escape(str(pin.get("msg_id") or ""), quote=True)
        who = html.escape(str(pin.get("sender_name") or T("member_unknown")))
        snippet = html.escape(str(pin.get("text") or "")[:90])
        self.pin_banner_label.setText(
            f"<b>{html.escape(T('t2t_pinned_prefix'))}</b> <a href='#{mid}'>{who}: {snippet}</a>"
        )
        self.pin_banner.setVisible(True)

    def _on_t2t_pin_loaded(self, cid: str, pin: object) -> None:
        cid = str(cid or "")
        if isinstance(pin, dict) and pin.get("msg_id"):
            self._pinned_msgs[cid] = dict(pin)
        else:
            self._pinned_msgs.pop(cid, None)
        if cid == self.current_contact_id:
            self._refresh_pin_banner(cid)

    def _pin_message_for_both(self, mid: str) -> None:
        cid = self.current_contact_id
        line = self._lines.get(str(mid)) or {}
        if not cid or not mid or not line:
            return
        text = str(line.get("text") or "")[:200]
        who = str(line.get("name") or self.account.name)
        pin = {"msg_id": mid, "text": text, "sender_name": who, "ts": time.time()}
        self._pinned_msgs[cid] = pin
        self._refresh_pin_banner(cid)
        if self.network._loop:
            self.network.submit({"op": "t2t_pin_set", "contact_id": cid, **pin})
        if self.current_target:
            self.svc.send_pin(self.current_mode, self.current_target, mid, text, who, pinned=True)

    def _unpin_current_chat(self) -> None:
        cid = self.current_contact_id
        if not cid:
            return
        self._pinned_msgs.pop(cid, None)
        self._refresh_pin_banner(cid)
        if self.network._loop:
            self.network.submit({"op": "t2t_pin_clear", "contact_id": cid})
        if self.current_target:
            self.svc.send_pin(self.current_mode, self.current_target, "", "", "", pinned=False)

    def eventFilter(self, obj, event) -> bool:
        if not self._voice_key_matches(event):
            return super().eventFilter(obj, event)
        if event.type() == QEvent.Type.KeyPress and not event.isAutoRepeat():
            if not self._voice_recording and not self._voice_hold_timer.isActive():
                self._voice_hold_timer.start(1000)
        elif event.type() == QEvent.Type.KeyRelease and not event.isAutoRepeat():
            self._voice_hold_timer.stop()
            if self._voice_recording:
                self._stop_and_send_voice_rec()
                return True
        return super().eventFilter(obj, event)

    def _voice_key_matches(self, event) -> bool:
        if event.type() not in (QEvent.Type.KeyPress, QEvent.Type.KeyRelease):
            return False
        want = self._voice_key_name()
        key_code = event.key()
        try:
            key_text = QKeySequence(key_code).toString().upper()
        except Exception:
            key_text = ""
        return bool(want) and (key_text == want or str(event.text() or "").strip().upper() == want)

    def _on_voice_hold_elapsed(self) -> None:
        if self.current_target and not self._voice_recording:
            self._start_voice_rec()

    def _start_voice_rec(self) -> None:
        if self._voice_recording or not self.current_target:
            return
        rec = VoiceNoteRecorder(device=getattr(self.account, "input_device", None))
        try:
            rec.start()
        except Exception as exc:
            QMessageBox.warning(self, T("msg_err"), f"{T('voice_mic_unavailable')}: {exc}")
            return
        self._voice_recorder = rec
        self._voice_recording = True
        self.btn_voice_note.setText(T("t2t_voice_recording"))

    def _stop_and_send_voice_rec(self) -> None:
        self._voice_hold_timer.stop()
        if not self._voice_recording or self._voice_recorder is None:
            return
        self._voice_recording = False
        self.btn_voice_note.setText(T("t2t_voice_note"))
        out_path, dur = self._voice_recorder.stop()
        self._voice_recorder = None
        if out_path is None or not self.current_target:
            return
        try:
            size = out_path.stat().st_size
        except OSError:
            return
        self._dispatch_file(
            self.current_mode,
            self.current_target,
            out_path,
            size,
            is_photo=False,
            is_video=False,
            is_audio=True,
            audio_title=T("t2t_voice_title"),
            duration=dur,
            is_voice=True,
        )

    # -- unread badges and drafts -------------------------------------------
    def on_chat_states(self, rows: list) -> None:
        """Apply the unread counts and drafts stored by earlier sessions."""
        for row in rows or []:
            cid = str((row or {}).get("chat_id") or "")
            if not cid:
                continue
            self._unread[cid] = max(0, int((row or {}).get("unread") or 0))
            self._drafts[cid] = str((row or {}).get("draft") or "")
        self._apply_pin_markers()
        if self.current_contact_id:
            self._restore_draft(self.current_contact_id)

    def on_chat_unread(self, cid: str, count: int) -> None:
        cid = str(cid or "")
        if not cid:
            return
        if int(count) > 0:
            self._unread[cid] = int(count)
        else:
            self._unread.pop(cid, None)
        self._apply_pin_markers()

    def _reader_present(self, cid: str) -> bool:
        """Whether this conversation is on screen in a window the user sees.

        An open chat in a background or hidden window is still unread — the
        point of the badge is the message nobody has looked at yet.
        """
        return bool(cid) and cid == self.current_contact_id and bool(self.isVisible()) and bool(
            self.window().isActiveWindow()
        )

    def _mark_read(self, cid: str) -> None:
        if cid and self.network._loop:
            self.network.submit({"op": "mark_read", "chat_id": cid})

    def mark_current_read(self) -> None:
        """The user is looking at this chat: drop its badge and store the read."""
        cid = self.current_contact_id
        if not cid or not self.isVisible():
            return
        self._unread.pop(cid, None)
        self._apply_pin_markers()
        self._mark_read(cid)
        self._flush_pending_receipts(cid)

    def _save_draft(self) -> None:
        cid = self.current_contact_id
        if not cid or self._draft_loading or not self.network._loop:
            return
        text = str(self.input.text() or "")
        self._drafts[cid] = text
        self.network.submit({"op": "save_chat_state", "chat_id": cid, "draft": text})

    def _restore_draft(self, cid: str) -> None:
        self._draft_timer.stop()
        self._draft_loading = True
        try:
            self.input.setText(self._drafts.get(cid, ""))
        finally:
            self._draft_loading = False

    def _save_history(self) -> None:
        """Write the current conversation out as styled HTML, Markdown, or plain text."""
        cid = self.current_contact_id
        if not cid:
            return
        path, selected_filter = QFileDialog.getSaveFileName(
            self, T("t2t_save_history"), f"t2t-{cid}.html", T("export_filter")
        )
        if not path:
            return
        try:
            low = path.lower()
            title = self._contact_name(cid)
            if low.endswith(".txt"):
                Path(path).write_text(self.chat.toPlainText(), encoding="utf-8")
            elif low.endswith(".md") or "Markdown" in str(selected_filter or ""):
                lines = [f"# Fi.t2t — {title}", ""]
                for raw_line in self.chat.toPlainText().splitlines():
                    s = raw_line.strip()
                    if not s:
                        lines.append("")
                    elif ":" in s and not s.startswith("["):
                        who, rest = s.split(":", 1)
                        lines.append(f"**{who}:** {rest.strip()}")
                    else:
                        lines.append(f"> {s}")
                Path(path).write_text("\n".join(lines), encoding="utf-8")
            else:
                body_html = self.chat.toHtml()
                styled = (
                    "<!doctype html><html><head><meta charset='utf-8'>"
                    f"<title>Fi.t2t - {html.escape(title)}</title>"
                    "<style>body{font-family:Segoe UI,Arial,sans-serif;max-width:860px;margin:24px auto;"
                    "padding:18px;background:#111827;color:#f3f4f6;line-height:1.45;}"
                    "a{color:#38bdf8;}</style></head><body>"
                    f"<h2>{html.escape(title)}</h2>\n{body_html}\n</body></html>"
                )
                Path(path).write_text(styled, encoding="utf-8")
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            QMessageBox.warning(self, T("msg_err"), str(exc))

    def _export_history_json(self, cid: str = "") -> Optional[Path]:
        """Export full T2T conversation history as UTF-8 JSON."""
        cid = str(cid or self.current_contact_id or "")
        if not cid:
            return None
        path, _ = QFileDialog.getSaveFileName(
            self,
            T("t2t_export_json_btn"),
            f"t2t-{cid}.json",
            T("t2t_export_json_filter"),
        )
        if not path:
            return None
        return self.write_history_json(cid, Path(path))

    def write_history_json(self, cid: str, out_path: Path) -> Optional[Path]:
        messages: list[dict] = []
        db = getattr(self.network, "db", None)
        loop = getattr(self.network, "_loop", None)
        if db is not None and loop is not None and not loop.is_closed():
            try:
                rows = asyncio.run_coroutine_threadsafe(
                    db.get_messages(cid, limit=100_000), loop
                ).result(timeout=5.0)
                messages = list(rows or [])
            except Exception:
                messages = []
        if not messages:
            for mid, row in self._lines.items():
                messages.append(
                    {
                        "id": mid,
                        "contact_id": cid,
                        "direction": row.get("direction", "out"),
                        "kind": row.get("kind", "text"),
                        "body": row.get("text", ""),
                        "sender": row.get("name", ""),
                    }
                )
        payload = {
            "app": "Fi.Net Kennet",
            "version": "1.4.0",
            "exported_at": time.time(),
            "contact": {
                "id": cid,
                "name": self._contact_name(cid),
            },
            "messages": messages,
        }
        try:
            Path(out_path).write_text(
                json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            self.chat.append(system_html(T("t2t_export_json_done", path=str(out_path))))
            return Path(out_path)
        except Exception as exc:
            QMessageBox.warning(self, T("msg_err"), str(exc))
            return None

    # -- stored-history search ----------------------------------------------
    def _search_history(self) -> None:
        """Ask the storage thread for stored messages containing the query.

        It cannot be answered here: the bodies are sealed in the database, and
        decrypting a history is work for the storage thread, not the GUI.
        """
        q = str(self.hist_query.text() or "").strip()
        by_date = bool(self.hist_by_date.isChecked())
        if not self.network._loop or (not q and not by_date):
            return
        date_from = date_to = None
        if by_date:
            first, last = self.hist_date_from.date(), self.hist_date_to.date()
            if first > last:
                first, last = last, first
            date_from = float(first.startOfDay().toSecsSinceEpoch())
            # The end day is included, so the upper bound is the next midnight.
            date_to = float(last.addDays(1).startOfDay().toSecsSinceEpoch())
        self._last_search_from = date_from
        self._last_search_to = date_to
        self.network.submit(
            {
                "op": "search_history",
                "query": q,
                "date_from": date_from,
                "date_to": date_to,
            }
        )

    def on_history_results(self, query: str, rows: list) -> None:
        """Show the stored matches, newest first, across every conversation.

        A reply to a query the user has since re-typed is dropped — the list
        must show what the box currently asks for, not whichever decrypting
        operation happened to finish last.
        """
        if str(query or "").strip() != str(self.hist_query.text() or "").strip():
            return
        self.hist_results.clear()
        for row in rows or []:
            row = row or {}
            stamp_ts = float(row.get("ts") or 0)
            if self._last_search_from is not None and stamp_ts < self._last_search_from:
                continue
            if self._last_search_to is not None and stamp_ts >= self._last_search_to:
                continue
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp_ts))
            snippet = " ".join(str(row.get("body") or "").split())[:120]
            item = QListWidgetItem(
                f"{stamp} · {self._contact_name(str(row.get('contact_id') or ''))}: {snippet}"
            )
            item.setData(
                Qt.ItemDataRole.UserRole,
                {"chat_id": str(row.get("contact_id") or ""), "msg_id": str(row.get("msg_id") or "")},
            )
            self.hist_results.addItem(item)
        if not self.hist_results.count():
            self.hist_results.addItem(QListWidgetItem(T("t2t_history_empty")))
        self.hist_results.setVisible(True)

    def _contact_name(self, cid: str) -> str:
        for mode in ("enet", "locals"):
            name = str((self._contacts.get(mode, {}).get(cid) or {}).get("name") or "")
            if name:
                return name
        return cid or "?"

    def _jump_to_result(self, item) -> None:
        data = item.data(Qt.ItemDataRole.UserRole) or {}
        cid, mid = str(data.get("chat_id") or ""), str(data.get("msg_id") or "")
        if not cid or not mid:
            return
        if cid != self.current_contact_id and not self._open_chat_by_id(cid):
            return
        self._jump_target = (cid, mid)
        self._try_jump()

    def _open_chat_by_id(self, cid: str) -> bool:
        """Select a stored conversation from the list, if it is in it."""
        if cid == self.saved_contact_id():
            self._open_saved_messages()
            return True
        for lw, mode in ((self.list_enet, "enet"), (self.list_archived, "enet")):
            for i in range(lw.count()):
                it = lw.item(i)
                if it and (it.data(Qt.ItemDataRole.UserRole) or {}).get("id") == cid:
                    if lw is self.list_archived and not self.btn_archive_toggle.isChecked():
                        self.btn_archive_toggle.setChecked(True)
                    lw.setCurrentItem(it)
                    self._select_contact(it, mode)
                    return True
        return False

    def select_contact_by_id(self, cid: str) -> bool:
        return self._open_chat_by_id(str(cid or ""))

    def _try_jump(self, allow_load: bool = True) -> None:
        """Scroll to the wanted message, or load the rest of the chat for it."""
        cid, mid = self._jump_target
        if not cid or not mid or cid != self.current_contact_id or not self.network._loop:
            return
        if mid in self._rendered_ids.get(cid, set()):
            self._jump_target = ("", "")
            bar = self.chat.verticalScrollBar()
            before = bar.value()
            self.chat.scrollToAnchor(mid)
            motion.glide_scroll(bar, before, bar.value())
            return
        if not allow_load:
            self._jump_target = ("", "")
            return
        if not self._loading_all:
            self._loading_all = True
            self.network.submit({"op": "load_all_history", "chat_id": cid})

    def on_history_loaded(self, cid: str, rows: list) -> None:
        """Rebuild the pane from every stored message and retry the jump."""
        if cid != self.current_contact_id:
            # The user changed chats while the rebuild was in flight.  The
            # answer belongs to the old pane, but the flag still has to be
            # cleared or the next reload for the new chat never starts.
            self._loading_all = False
            self._reaction_reload_scroll = None
            self._reaction_reload_pending = False
            return
        self._loading_all = False
        self._rendered_ids[cid] = set()
        self._last_date_by_chat.pop(cid, None)
        self.chat.clear()
        for row in rows or []:
            self._append_msg(row or {})
        self._chat_cache[cid] = self.chat.toHtml()
        self._try_jump(allow_load=False)
        if self._reaction_reload_scroll is not None:
            bar = self.chat.verticalScrollBar()
            bar.setValue(min(int(self._reaction_reload_scroll), bar.maximum()))
            self._reaction_reload_scroll = None
        if self._reaction_reload_pending:
            # A reaction arrived while this rebuild was in flight; it is not
            # part of ``rows``, so ask once more for the pane to include it.
            self._reaction_reload_pending = False
            if self.network._loop:
                self._reaction_reload_scroll = self.chat.verticalScrollBar().value()
                self._loading_all = True
                self.network.submit({"op": "load_all_history", "chat_id": cid})

    def _maybe_append_date_separator(self, cid: str, ts: object) -> None:
        try:
            stamp = float(ts or 0.0)
        except (TypeError, ValueError):
            stamp = 0.0
        if stamp <= 0.0:
            stamp = time.time()
        key = date_key_for_ts(stamp)
        if cid and self._last_date_by_chat.get(cid) == key:
            return
        if cid:
            self._last_date_by_chat[cid] = key
        sep_html = date_separator_html(format_date_separator(stamp))
        self.chat.append(sep_html)
        if cid in self._detached_chats and not getattr(self, "_loading_all", False):
            self._detached_chats[cid].append_html(sep_html)

    def _append_chat_line(self, cid: str, line_html: str, ts: object = None) -> None:
        self._maybe_append_date_separator(cid, ts)
        at_bottom = self.scroll_down_btn.is_at_bottom()
        self.chat.append(line_html)
        if cid in self._detached_chats:
            self._detached_chats[cid].append_html(line_html)
        if at_bottom:
            self.scroll_down_btn.scroll_to_bottom()
        else:
            self.scroll_down_btn.bump_unread()

    def _format_text(self, text: str, msg_id: str = "") -> str:
        return format_chat_markup(
            linkify_html(emoji_pack.render_for(self.account, text)),
            enabled=bool(getattr(self.account, "t2t_formatting_enabled", True)),
            revealed_spoilers=self._revealed_spoilers,
            msg_id=msg_id,
        )

    def _expand_snippets(self, text: str) -> str:
        snippets = dict(getattr(self.account, "t2t_snippets", None) or {})
        if not snippets:
            return text
        vars_map = {
            "{name}": str(getattr(self.account, "name", "") or ""),
            "{nid}": str(getattr(self.account, "nid", "") or ""),
            "{snpid}": str(getattr(self.account, "snpid", "") or ""),
        }

        def _render_tmpl(tmpl: str) -> str:
            out = str(tmpl or "")
            for k, v in vars_map.items():
                out = out.replace(k, v)
            return out

        stripped = text.strip()
        if stripped in snippets:
            return _render_tmpl(snippets[stripped])
        parts = text.split(" ")
        replaced = [
            _render_tmpl(snippets[tok]) if tok in snippets else tok for tok in parts
        ]
        return " ".join(replaced)

    def _media_html(
        self,
        url: str,
        raw_name: str,
        fid: str = "",
        *,
        is_photo: bool = False,
        is_video: bool = False,
        is_audio: bool = False,
        audio_title: str = "",
        duration: float = 0.0,
        is_voice: bool = False,
        local: str = "",
    ) -> tuple[str, str]:
        name = html.escape(raw_name or T("attach_kind_file"))
        if is_photo and url:
            return (
                f"<a href='finet-img:{url}'><img src='{url}' width='260'></a><br><i>{name}</i>",
                "break",
            )
        if is_video and url:
            poster = None
            if local:
                try:
                    poster = video_poster(str(fid or url), b"", path=local)
                except Exception:
                    poster = None
            if poster is not None:
                p_url = html.escape(QUrl.fromLocalFile(str(poster)).toString(), quote=True)
                pw = poster_display_width(poster)
                return (
                    f"<a href='{url}'><img src='{p_url}' width='{pw}'></a><br>"
                    f"<a href='{url}'>{name}</a> <i>({html.escape(T('video_preview_badge'))})</i>",
                    "break",
                )
            return f"<a href='{url}'>{name}</a>", "inline"
        if is_audio and url:
            lbl = html.escape(audio_title or raw_name)
            dur_s = f" ({format_time(int(duration * 1000))})" if duration and duration > 0 else ""
            return f"<a href='{url}'>{lbl}</a>{dur_s}", ("voice" if is_voice else "audio")
        if url:
            return f"<a href='{url}'>{name}</a>", "inline"
        return name, "inline"

    def _append_msg(self, m: dict) -> None:
        mid = str(m.get("msg_id") or "")
        if mid and self.current_contact_id:
            self._rendered_ids.setdefault(self.current_contact_id, set()).add(mid)
        anchor = f'<a name="{html.escape(mid, quote=True)}"></a>' if mid else ""
        direction = m.get("direction", "in")
        kind = str(m.get("kind") or "text")
        raw_body = str(m.get("body") or "")
        body = T(raw_body) if kind == "system" else raw_body
        meta = m.get("meta") if isinstance(m.get("meta"), dict) else {}
        quote = quote_html(self.svc.clean_reply(meta.get("reply_to")))
        sender_name = (
            str(self.account.name or T("label_you"))
            if direction == "out"
            else self._contact_name(self.current_contact_id)
        )
        if mid and kind != "system":
            self._note_line(
                mid,
                sender_name,
                body or str(meta.get("name") or ""),
                direction=direction,
                kind=kind,
            )
        if kind == "system":
            self._maybe_append_date_separator(self.current_contact_id, m.get("ts"))
            self.chat.append(
                anchor
                + f'<div style="background:rgba(128,128,128,0.25);color:#808080;padding:4px;">'
                f"{html.escape(body)}</div>"
            )
            return
        self._maybe_append_date_separator(self.current_contact_id, m.get("ts"))
        who = html.escape(sender_name)
        reactions = self._reaction_html(meta)
        edited_tag = (
            f" <span style='color:#94a3b8;font-size:11px;'>{html.escape(T('msg_edited_tag'))}</span>"
            if meta.get("edited")
            else ""
        )
        if kind == "text":
            rendered = self._format_text(body, mid)
            self.chat.append(f"{anchor}{quote}<b>{who}:</b> {rendered}{edited_tag}{reactions}")
        elif kind in ("photo", "video", "file", "audio"):
            raw_name = str(meta.get("name") or T("attach_kind_file"))
            local = str(meta.get("local_path") or "")
            url = QUrl.fromLocalFile(local).toString() if local else ""
            safe_url = html.escape(url, quote=True) if url else ""
            if direction == "out" and local:
                try:
                    self._sent_file_paths.add(Path(local).resolve())
                except (OSError, ValueError):
                    pass
            if kind == "audio" and url:
                self._audio_meta[url] = (
                    str(meta.get("audio_title") or raw_name),
                    float(meta.get("duration") or 0.0),
                )
            inner_html, layout_mode = self._media_html(
                safe_url,
                raw_name,
                mid,
                is_photo=(kind == "photo"),
                is_video=(kind == "video" or is_video_name(raw_name)),
                is_audio=(kind == "audio"),
                audio_title=str(meta.get("audio_title") or ""),
                duration=float(meta.get("duration") or 0.0),
                is_voice=bool(meta.get("is_voice")),
                local=local,
            )
            if layout_mode == "break":
                self.chat.append(f"{anchor}{quote}<b>{who}:</b><br>{inner_html}{reactions}")
            elif layout_mode in ("voice", "audio"):
                prefix = html.escape(T("t2t_voice_title") if layout_mode == "voice" else T("t2t_audio_label"))
                self.chat.append(f"{anchor}{quote}<b>{prefix}:</b> {inner_html}{reactions}")
            else:
                self.chat.append(f"{anchor}{quote}<b>{who}:</b> {inner_html}{reactions}")
        else:
            self.chat.append(
                f"{anchor}{quote}<b>{who}:</b> [{html.escape(kind)}] "
                f"{self._format_text(body, mid)}{reactions}"
            )

    def _reaction_html(self, meta: dict) -> str:
        """The little row of reactions stored beside one message."""
        reactions = meta.get("reactions")
        if not isinstance(reactions, dict):
            return ""
        values = []
        for emoji, _key in REACTION_CHOICES:
            if emoji in reactions.values():
                values.append(emoji)
        values.extend(
            str(value) for value in reactions.values()
            if value and str(value) not in values and str(value) in REACTION_EMOJIS
        )
        if not values:
            return ""
        drawn = " ".join(emoji_pack.render_for(self.account, emoji) for emoji in values)
        return f" <span style='color:#808080;font-size:13px;'>{drawn}</span>"

    # -- convenient input: quoting, dropping, pasting ----------------------
    def _note_line(
        self,
        mid: str,
        name: str,
        text: str,
        *,
        direction: str = "in",
        kind: str = "text",
    ) -> None:
        """Remember a drawn line so right-clicking it can copy, quote, delete or forward it."""
        self._lines[str(mid)] = {
            "name": str(name or T("member_unknown")),
            "text": str(text or ""),
            "direction": str(direction or "in"),
            "kind": str(kind or "text"),
        }
        while len(self._lines) > self.MAX_QUOTED_LINES:
            self._lines.pop(next(iter(self._lines)))

    def _message_at(self, pos) -> str:
        """The message id drawn at a point of the pane, or "" for none.

        Every message line begins with a named anchor of its own id, and Qt
        keeps that anchor as a character format of the block, so the line under
        the cursor gives up its id without a second copy of the transcript.
        """
        block = self.chat.cursorForPosition(pos).block()
        scan = QTextCursor(block)
        guard = 0
        while not scan.atBlockEnd() and guard < 400:
            guard += 1
            fmt = scan.charFormat()
            if fmt.isAnchor():
                for name in fmt.anchorNames():
                    if str(name) in self._lines:
                        return str(name)
            if not scan.movePosition(QTextCursor.MoveOperation.NextCharacter):
                break
        return ""

    def _chat_context_menu(self, pos) -> None:
        mid = self._message_at(pos)
        line = self._lines.get(mid) or {}
        selected = self.chat.textCursor().selectedText().replace("\u2029", "\n").strip()
        block = block_text_at(self.chat, pos)
        message_text = str(line.get("text") or block)
        menu = QMenu(self.chat)
        theme = getattr(self.account, "theme", "")
        if message_text:
            def _copy_msg(text=message_text):
                QApplication.clipboard().setText(text)
                record_clipboard_text(text, source="copy")

            menu.addAction(
                finet_icons.theme_icon("copy", theme, size=15),
                T("t2t_copy_message"),
                _copy_msg,
            )
        if selected:
            def _copy_sel(text=selected):
                QApplication.clipboard().setText(text)
                record_clipboard_text(text, source="copy")

            menu.addAction(
                finet_icons.theme_icon("copy", theme, size=15),
                T("t2t_copy"),
                _copy_sel,
            )
        if message_text:
            menu.addAction(
                finet_icons.theme_icon("forward", theme, size=15),
                T("t2t_forward_msg"),
                lambda text=message_text: self.forward_text_to_contact(text, source_label="Fi.t2t"),
            )
        if line and self.current_contact_id:
            menu.addSeparator()
            menu.addAction(T("t2t_reply"), lambda: self._start_reply(mid))
            menu.addAction(
                finet_icons.theme_icon("pin", theme, size=15),
                T("t2t_pin_msg"),
                lambda: self._pin_message_for_both(mid),
            )
            if line.get("direction") == "out" and line.get("kind") == "text":
                menu.addAction(
                    finet_icons.theme_icon("edit", theme, size=15),
                    T("edit_msg_action"),
                    lambda: self._edit_own_text_message(mid),
                )
                menu.addAction(
                    finet_icons.theme_icon("delete", theme, size=15),
                    T("t2t_delete_msg"),
                    lambda: self._delete_own_text_message(mid),
                )
            react = menu.addMenu(T("t2t_react"))
            for emoji, label_key in REACTION_CHOICES:
                react.addAction(
                    f"{emoji}  {T(label_key)}",
                    lambda emoji=emoji: self._react_to(mid, emoji),
                )
        if menu.actions():
            menu.exec(self.chat.mapToGlobal(pos))

    def _reload_current_chat(self) -> None:
        cid = self.current_contact_id
        if not cid:
            return
        self._chat_cache.pop(cid, None)
        self._rendered_ids.pop(cid, None)
        self._last_date_by_chat.pop(cid, None)
        if self.network._loop:
            self._reaction_reload_scroll = self.chat.verticalScrollBar().value()
            self._loading_all = True
            self.network.submit({"op": "load_all_history", "chat_id": cid})

    def _edit_own_text_message(self, mid: str) -> None:
        cid = self.current_contact_id
        line = self._lines.get(str(mid)) or {}
        if not cid or not mid or line.get("direction") != "out" or line.get("kind") != "text":
            return
        if bool(getattr(self.account, "ghost_mode", False)):
            self.chat.append(system_html(T("ghost_send_blocked")))
            return
        new_text, ok = QInputDialog.getMultiLineText(
            self, T("edit_msg_title"), T("edit_msg_prompt"), str(line.get("text") or "")
        )
        cleaned = str(new_text or "").strip()
        if not ok or not cleaned or cleaned == str(line.get("text") or "").strip():
            return
        line["text"] = cleaned
        if self.current_mode in ("enet", "locals") and self.current_target:
            try:
                self.svc.send_edit_msg(self.current_mode, self.current_target, str(mid), cleaned)
            except Exception:
                logger.debug("send_edit_msg failed", exc_info=True)
        if self.network._loop:
            self.network.submit(
                {"op": "edit_t2t_msg", "contact_id": cid, "msg_id": str(mid), "text": cleaned, "direction": "out"}
            )
        self._reload_current_chat()

    def _on_t2t_msg_edited(self, cid: str, mid: str, new_text: str) -> None:
        if mid in self._lines:
            self._lines[mid]["text"] = str(new_text or "")
        self._chat_cache.pop(str(cid), None)
        if cid == self.current_contact_id:
            self._reload_current_chat()

    def _on_t2t_msg_deleted(self, cid: str, mid: str) -> None:
        cid_str, mid_str = str(cid or ""), str(mid or "")
        self._lines.pop(mid_str, None)
        if cid_str in self._rendered_ids:
            self._rendered_ids[cid_str].discard(mid_str)
        self._chat_cache.pop(cid_str, None)
        if cid_str and cid_str == self.current_contact_id:
            self._reload_current_chat()

    def _on_t2t_chat_cleared(self, cid: str) -> None:
        cid_str = str(cid or "")
        if not cid_str:
            return
        self._chat_cache.pop(cid_str, None)
        self._rendered_ids.pop(cid_str, None)
        self._last_date_by_chat.pop(cid_str, None)
        if cid_str == self.current_contact_id:
            self.chat.clear()
        if cid_str in self._detached_chats:
            self._detached_chats[cid_str].chat.clear()

    def _delete_own_text_message(self, mid: str) -> None:
        cid = self.current_contact_id
        line = self._lines.get(str(mid)) or {}
        if not cid or not mid or line.get("direction") != "out" or line.get("kind") != "text":
            return
        self._lines.pop(str(mid), None)
        if cid in self._rendered_ids:
            self._rendered_ids[cid].discard(str(mid))
        if self.network._loop:
            self.network.submit(
                {"op": "delete_t2t_msg", "contact_id": cid, "msg_id": str(mid), "direction": "out"}
            )
        if self.current_mode in ("enet", "locals") and self.current_target:
            try:
                self.svc.send_delete_msg(self.current_mode, self.current_target, str(mid))
            except Exception:
                logger.debug("send_delete_msg failed", exc_info=True)
        if self.network._loop:
            self._chat_cache.pop(cid, None)
            self._reaction_reload_scroll = self.chat.verticalScrollBar().value()
            self._loading_all = True
            self.network.submit({"op": "load_all_history", "chat_id": cid})

    def forward_text_to_contact(self, text: str, source_label: str = "") -> bool:
        body = str(text or "").strip()
        if not body:
            return False
        choices: list[tuple[str, str, dict]] = []
        for cid, prof in sorted(
            (self._contacts.get("enet") or {}).items(),
            key=lambda kv: str((kv[1] or {}).get("name") or kv[0]).casefold(),
        ):
            name = str((prof or {}).get("name") or cid)
            choices.append((f"{name} ({str((prof or {}).get('nid') or '')[:8]})", cid, dict(prof or {})))
        if not choices:
            QMessageBox.information(self, T("t2t_forward_title"), T("t2t_forward_no_contacts"))
            return False
        labels = [row[0] for row in choices]
        picked, ok = QInputDialog.getItem(
            self, T("t2t_forward_title"), T("t2t_forward_pick"), labels, 0, False
        )
        if not ok or picked not in labels:
            return False
        _, target_cid, prof = choices[labels.index(picked)]
        target_nid = str(prof.get("nid") or "")
        if not target_nid:
            return False
        prefix = T("t2t_forward_prefix", source=source_label) if source_label else ""
        msg_body = f"{prefix}\n{body}".strip() if prefix else body
        self.open_chat_with(target_nid)
        self.input.setText(msg_body)
        self._send(False)
        return True

    def _react_to(self, mid: str, emoji: str) -> None:
        """Store a reaction locally and send it sealed to the peer."""
        cid = self.current_contact_id
        if not cid or not mid or emoji not in REACTION_EMOJIS:
            return
        if self.network._loop:
            self.network.submit(
                {
                    "op": "t2t_reaction_set",
                    "contact_id": cid,
                    "msg_id": str(mid),
                    "emoji": str(emoji),
                    "role": "out",
                }
            )
        if self.current_target:
            try:
                self.svc.send_reaction(self.current_mode, self.current_target, str(mid), str(emoji))
            except Exception:
                logger.debug("sending a reaction failed", exc_info=True)

    def on_reaction_changed(self, cid: str, _msg_id: str) -> None:
        """Redraw the conversation when a reaction lands on either side."""
        cid = str(cid or "")
        if not cid or cid != self.current_contact_id or not self.network._loop:
            return
        if self._loading_all:
            self._reaction_reload_pending = True
            return
        self._reaction_reload_scroll = self.chat.verticalScrollBar().value()
        self._loading_all = True
        self.network.submit({"op": "load_all_history", "chat_id": cid})

    def _contact_menu(self, lw, pos) -> None:
        item = lw.itemAt(pos)
        if item is None:
            return
        data = item.data(Qt.ItemDataRole.UserRole) or {}
        cid = str(data.get("id") or "")
        nid = str(data.get("nid") or "").strip()
        if not cid:
            return
        name = str(data.get("name") or cid)
        mode = "enet"
        theme = getattr(self.account, "theme", "")
        menu = QMenu(self)
        menu.addAction(T("t2t_open_window"), lambda: self._open_detached_chat(cid, mode))
        menu.addAction(T("mark_unread"), lambda: self._mark_contact_unread(cid))

        archived_set = set(str(x) for x in (getattr(self.account, "archived_chats", None) or []))
        is_archived = cid in archived_set
        menu.addAction(
            finet_icons.theme_icon("archive", theme, size=15),
            T("archive_remove") if is_archived else T("archive_add"),
            lambda: self._toggle_archive_contact(cid),
        )

        folders = dict(getattr(self.account, "t2t_folders", None) or {})
        if folders:
            f_menu = menu.addMenu(finet_icons.theme_icon("folder", theme, size=15), T("folder_assign_menu"))
            f_menu.addAction(T("folder_none"), lambda: self._set_contact_folder(cid, ""))
            f_menu.addSeparator()
            for fname in sorted(folders):
                f_menu.addAction(str(fname), lambda fn=str(fname): self._set_contact_folder(cid, fn))

        if nid or data.get("linklocal"):
            menu.addAction(
                finet_icons.theme_icon("shield", theme, size=15),
                T("safety_num_action"),
                lambda: self._show_safety_number(
                    cid, "locals" if data.get("linklocal") and not nid else "enet", nid or str(data.get("linklocal") or ""), name
                ),
            )

        mute_menu = menu.addMenu(finet_icons.theme_icon("mute", theme, size=15), T("mute_contact_menu"))
        mute_menu.addAction(T("mute_1h"), lambda: self._mute_contact(cid, time.time() + 3600))
        mute_menu.addAction(T("mute_8h"), lambda: self._mute_contact(cid, time.time() + 8 * 3600))
        mute_menu.addAction(T("mute_forever"), lambda: self._mute_contact(cid, -1))
        mute_menu.addSeparator()
        mute_menu.addAction(T("mute_off"), lambda: self._mute_contact(cid, None))

        snd_menu = menu.addMenu(finet_icons.theme_icon("bell", theme, size=15), T("contact_sound_menu"))
        snd_menu.addAction(T("contact_sound_pick"), lambda: self._pick_contact_sound(cid))
        snd_menu.addAction(T("contact_sound_default"), lambda: self._set_contact_sound(cid, ""))

        menu.addSeparator()
        menu.addAction(
            finet_icons.theme_icon("clear", theme, size=15),
            T("t2t_clear_chat"),
            lambda: self._clear_chat_local(cid, name),
        )
        menu.addAction(
            finet_icons.theme_icon("backup", theme, size=15),
            T("t2t_export_json_btn"),
            lambda: self._export_history_json(cid),
        )
        if nid:
            blocked = set(str(x).strip() for x in (getattr(self.account, "blocked_nids", None) or []) if str(x).strip())
            is_blocked = nid in blocked
            menu.addAction(
                finet_icons.theme_icon("block", theme, size=15),
                T("t2t_unblock_user") if is_blocked else T("t2t_block_user"),
                lambda: self._toggle_block_contact(cid, nid, name),
            )
        menu.addSeparator()
        menu.addAction(
            finet_icons.theme_icon("delete", theme, size=15),
            T("t2t_delete_contact"),
            lambda: self._delete_contact(lw, item, cid),
        )
        menu.exec(lw.mapToGlobal(pos))

    def _mark_contact_unread(self, cid: str) -> None:
        if not cid:
            return
        self._unread[cid] = max(1, int(self._unread.get(cid) or 0))
        self._apply_pin_markers()
        if self.network._loop:
            self.network.submit({"op": "bump_unread", "chat_id": cid})

    def _mute_contact(self, cid: str, until_ts: float | None) -> None:
        muted = dict(getattr(self.account, "muted_contacts", None) or {})
        if until_ts is None:
            muted.pop(cid, None)
        else:
            muted[cid] = float(until_ts)
        self.account.muted_contacts = muted
        self._save_account_quietly()
        self._apply_pin_markers()

    def _set_contact_sound(self, cid: str, path: str) -> None:
        sounds = dict(getattr(self.account, "contact_sounds", None) or {})
        if path:
            sounds[cid] = str(path)
        else:
            sounds.pop(cid, None)
        self.account.contact_sounds = sounds
        self._save_account_quietly()

    def _pick_contact_sound(self, cid: str) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, T("contact_sound_menu"), "", T("contact_sound_filter")
        )
        if path:
            self._set_contact_sound(cid, path)

    def _show_safety_number(self, cid: str, mode: str, target: str, name: str) -> None:
        peer_pub = self.svc._target_public_key(mode, target)
        if not peer_pub:
            QMessageBox.information(self, T("safety_num_title"), T("safety_num_no_key"))
            return
        own_pub = str(
            getattr(self.account, "ecdh_public", "")
            or self.account.public_profile().get("ecdh_pub")
            or ""
        )
        if not own_pub and self.svc.private_material:
            try:
                own_pub = public_key_b64(self.svc.private_material)
            except Exception:
                own_pub = ""
        digits, hex_fp = self.svc.safety_number(own_pub, peer_pub)
        SafetyNumberDialog(
            name,
            digits,
            hex_fp,
            theme=getattr(self.account, "theme", ""),
            parent=self,
        ).exec()

    def _clear_chat_local(self, cid: str, name: str) -> None:
        ans = QMessageBox.question(
            self,
            T("t2t_clear_chat"),
            T("t2t_clear_chat_confirm", name=name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans != QMessageBox.StandardButton.Yes:
            return
        self._on_t2t_chat_cleared(cid)
        if self.network._loop:
            self.network.submit({"op": "clear_t2t_chat", "contact_id": cid})

    def _toggle_block_contact(self, cid: str, nid: str, name: str) -> None:
        current = [str(x).strip() for x in (getattr(self.account, "blocked_nids", None) or []) if str(x).strip()]
        if nid in current:
            current = [x for x in current if x != nid]
        else:
            current.append(nid)
            if cid == self.current_contact_id:
                self.chat.append(system_html(T("t2t_you_blocked_peer", name=name)))
        self.account.blocked_nids = current
        if self._password:
            try:
                save_account(self.account, self._password)
            except Exception:
                logger.debug("save_account on block failed", exc_info=True)
        if callable(self._on_blocked_changed):
            try:
                self._on_blocked_changed()
            except Exception:
                pass

    def _open_detached_chat(self, cid: str, mode: str) -> None:
        win = self._detached_chats.get(cid)
        if win is not None:
            win.show()
            win.raise_()
            win.activateWindow()
            return
        prof = dict(self._contacts.get(mode, {}).get(cid) or {})
        name = str(prof.get("name") or cid)
        win = DetachedT2TChatWindow(
            cid,
            name,
            on_send=lambda target_cid, txt: self._send_from_detached(target_cid, mode, txt),
            on_closed=lambda closed_cid: self._detached_chats.pop(closed_cid, None),
            parent=None,
        )
        win.chat.anchorClicked.connect(self._handle_chat_link)
        if cid == self.current_contact_id:
            win.chat.setHtml(self.chat.toHtml())
        elif self._chat_cache.get(cid):
            win.chat.setHtml(self._chat_cache[cid])
        self._detached_chats[cid] = win
        win.show()

    def _send_from_detached(self, cid: str, mode: str, text: str) -> None:
        if bool(getattr(self.account, "ghost_mode", False)):
            win = self._detached_chats.get(cid)
            if win is not None:
                win.append_html(system_html(T("ghost_send_blocked")))
            return
        prof = dict(self._contacts.get(mode, {}).get(cid) or {})
        target = str(prof.get("nid") if mode == "enet" else prof.get("linklocal") or "")
        if not target or not self.svc.has_key(mode, target):
            return
        expanded = self._expand_snippets(str(text or "").strip())
        if not expanded:
            return
        pkt = self.svc.send_text(mode, target, expanded)
        payload = pkt["payload"]
        msg_id = str(payload.get("id") or "")
        self._mark_rendered(cid, msg_id)
        self._note_line(
            msg_id,
            str(self.account.name or T("label_you")),
            expanded,
            direction="out",
            kind="text",
        )
        rendered = self._format_text(expanded, msg_id)
        line_html = (
            f'<a name="{html.escape(msg_id, quote=True)}"></a>'
            f"<b>{html.escape(str(self.account.name or T('label_you')))}:</b> {rendered}"
        )
        if cid == self.current_contact_id:
            self._append_chat_line(cid, line_html, payload.get("ts"))
        elif cid in self._detached_chats:
            self._detached_chats[cid].append_html(line_html)
            self._chat_cache.pop(cid, None)
        if self.network._loop:
            self.network.submit(
                {
                    "op": "save_t2t_msg",
                    "msg_id": msg_id,
                    "contact_id": cid,
                    "direction": "out",
                    "body": expanded,
                    "kind": "text",
                    "meta": {},
                    "ts": payload.get("ts"),
                }
            )

    def _delete_contact(self, lw, item, cid: str) -> None:
        """Forget a conversation: the row, its thread and its saved contact.

        This is the way back out of a chat the user never opened, and out of one
        they really want gone.  The history is deleted with it, so the answer is
        asked for rather than assumed.
        """
        mode = "enet" if lw in (self.list_enet, self.list_archived) else "locals"
        name = str((self._contacts[mode].get(cid) or {}).get("name") or cid)
        answer = QMessageBox.question(
            self,
            T("t2t_delete_contact"),
            T("t2t_delete_confirm", name=name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._contacts[mode].pop(cid, None)
        for table in (self._chat_cache, self._rendered_ids, self._drafts,
                      self._replies, self._unread):
            table.pop(cid, None)
        self._pins.discard(cid)
        self._save_pins()
        if cid in (getattr(self.account, "archived_chats", None) or []):
            self.account.archived_chats = [x for x in self.account.archived_chats if x != cid]
        folders = dict(getattr(self.account, "t2t_folders", None) or {})
        if any(cid in (members or []) for members in folders.values()):
            self.account.t2t_folders = {
                k: [m for m in (v or []) if m != cid] for k, v in folders.items()
            }
        self._save_account_quietly()
        detached = self._detached_chats.pop(cid, None)
        if detached is not None:
            try:
                detached.close()
            except Exception:
                pass
        row = lw.row(item)
        if row >= 0:
            lw.takeItem(row)
        if cid == self.current_contact_id:
            self.current_contact_id = ""
            self.current_target = ""
            self.chat.clear()
            self._title_recipe = None
            self.chat_title.setText(T("no_chat"))
            self._show_reply_bar()
        self._update_crypto_status()
        self._apply_pin_markers()
        self.network.submit({"op": "delete_contact", "contact_id": cid})

    def _start_reply(self, mid: str) -> None:
        line = self._lines.get(str(mid))
        cid = self.current_contact_id
        if not line or not cid:
            return
        self._replies[cid] = self.svc.reply_ref(mid, line.get("name", ""), line.get("text", ""))
        self._show_reply_bar()
        self.input.setFocus()

    def _clear_reply(self) -> None:
        self._replies.pop(self.current_contact_id, "")
        self._show_reply_bar()

    def _active_reply(self):
        """The quote waiting for the open conversation, if there is one."""
        return self._replies.get(self.current_contact_id)

    def _show_reply_bar(self) -> None:
        reply = self._active_reply()
        if not reply:
            self.reply_bar.setVisible(False)
            self.reply_label.setText("")
            return
        self.reply_label.setText(
            f"<b>{html.escape(T('t2t_replying_to'))}</b> "
            f"<span style='color:#808080'>{html.escape(str(reply.get('name') or ''))}: "
            f"{html.escape(str(reply.get('text') or ''))}</span>"
        )
        self.reply_bar.setVisible(True)

    def _attach_path(self, path: str, is_photo: bool | None = None, is_video: bool | None = None) -> None:
        """Send a file that is already on disk: picked, dropped, or pasted."""
        if not self.current_target:
            return
        if bool(getattr(self.account, "ghost_mode", False)):
            self.chat.append(system_html(T("ghost_send_blocked")))
            return
        src = Path(str(path))
        if not src.is_file():
            QMessageBox.warning(self, T("msg_err"), T("t2t_not_a_file"))
            return
        suffix = src.suffix.lower()
        if is_video is None:
            is_video = (not bool(is_photo)) and suffix in VIDEO_SUFFIXES
        if is_photo is None:
            is_photo = (not is_video) and suffix in PHOTO_SUFFIXES
        elif is_photo and suffix not in PHOTO_SUFFIXES:
            is_photo = False
        try:
            size = src.stat().st_size
        except OSError:
            return
        is_audio = (not is_photo and not is_video and is_audio_name(src.name))
        audio_title = ""
        duration = 0.0
        if is_audio:
            duration = probe_audio_duration(src)
            if self.isVisible():
                picked_title, ok = QInputDialog.getText(
                    self, T("t2t_audio_title_hdr"), T("t2t_audio_title_prompt"), text=src.stem
                )
                audio_title = str(picked_title or src.stem).strip() if ok else src.stem
            else:
                audio_title = src.stem
        mode, target = self.current_mode, self.current_target
        if mode == "saved":
            self._save_local_attachment(src, size, bool(is_photo), bool(is_video), is_audio, audio_title, duration)
            return
        if not self.svc.has_key(mode, target):
            self.svc.request_key(mode, target)
            q = self._pending_files.setdefault((mode, target), [])
            if len(q) < 4:
                q.append((src, bool(is_photo), bool(is_video)))
            QMessageBox.information(
                self,
                T("msg_err"),
                T(
                    "t2t_file_waiting_key",
                    name=self._contact_name(self.current_contact_id),
                ),
            )
            return
        self._dispatch_file(
            mode, target, src, size, bool(is_photo), bool(is_video),
            is_audio=is_audio, audio_title=audio_title, duration=duration,
        )

    def _dispatch_file(
        self,
        mode: str,
        target: str,
        src: Path,
        size: int,
        is_photo: bool,
        is_video: bool,
        is_audio: bool = False,
        audio_title: str = "",
        duration: float = 0.0,
        is_voice: bool = False,
        file_id: str = "",
    ) -> None:
        cid = self.svc.contact_id(
            mode,
            target if mode != "locals" else "",
            target if mode == "locals" else "",
        )
        kind_name = "photo" if is_photo else ("video" if is_video else ("audio" if is_audio else "file"))
        offline_queued = bool(
            self.network._loop
            and getattr(self.network, "node", None) is not None
            and mode != "saved"
            and not self._peer_is_online(mode, target)
        )
        if offline_queued:
            max_photo = T2T_LOCAL_MAX_PHOTO if mode == "locals" else T2T_ENET_MAX_PHOTO
            max_file = T2T_LOCAL_MAX_FILE if mode == "locals" else T2T_ENET_MAX_FILE
            if (is_photo and size > max_photo) or (not is_photo and size > max_file):
                QMessageBox.warning(self, T("msg_err"), T("attach_limit"))
                return
            file_id = str(file_id or uuid.uuid4())
            self.network.submit(
                {
                    "op": "outbox_enqueue",
                    "msg_id": file_id,
                    "contact_id": cid,
                    "mode": mode,
                    "target": target,
                    "body": src.name,
                    "kind": kind_name,
                    "meta": {
                        "name": src.name,
                        "size": size,
                        "local_path": str(src),
                        "is_photo": bool(is_photo),
                        "is_video": bool(is_video),
                        "is_audio": bool(is_audio),
                        "audio_title": audio_title,
                        "duration": duration,
                        "is_voice": bool(is_voice),
                    },
                    "ts": time.time(),
                    "next_try_ts": time.time() + 5.0,
                }
            )
        else:
            try:
                file_id = self.svc.send_file(
                    mode, target, src, is_photo, is_video=is_video,
                    is_audio=is_audio, audio_title=audio_title,
                    duration=duration, is_voice=is_voice,
                    file_id=file_id or None,
                )
            except Exception as e:
                QMessageBox.warning(self, T("msg_err"), T(str(e)))
                return
        try:
            self._sent_file_paths.add(src.resolve())
        except (OSError, ValueError):
            pass
        url_str = QUrl.fromLocalFile(str(src)).toString()
        if is_audio:
            self._audio_meta[url_str] = (audio_title or src.name, float(duration or 0.0))
        url = html.escape(url_str, quote=True)
        name = html.escape(src.name)
        anchor = f'<a name="{html.escape(str(file_id or ""), quote=True)}"></a>' if file_id else ""
        who = html.escape(str(self.account.name or T("label_you")))
        inner_html, layout_mode = self._media_html(
            url,
            src.name,
            str(file_id or ""),
            is_photo=bool(is_photo),
            is_video=bool(is_video),
            is_audio=bool(is_audio),
            audio_title=audio_title,
            duration=float(duration or 0.0),
            is_voice=bool(is_voice),
            local=str(src),
        )
        if layout_mode == "break":
            line = f"{anchor}<b>{who}:</b><br>{inner_html}"
        elif layout_mode in ("voice", "audio"):
            prefix = html.escape(T("t2t_voice_title") if is_voice else T("t2t_audio_label"))
            line = f"{anchor}<b>{prefix}:</b> {inner_html}"
        else:
            line = f"{anchor}<b>{who}:</b> {inner_html}"
        cid = self.svc.contact_id(
            mode,
            target if mode != "locals" else "",
            target if mode == "locals" else "",
        )
        if cid == self.current_contact_id:
            self.chat.append(line)
        if cid in self._detached_chats:
            self._detached_chats[cid].append_html(line)
        self._persist_contact(cid)
        if file_id and not offline_queued:
            self._active_upload = {"file_id": file_id, "mode": mode, "target": target, "cid": cid}
            self.btn_cancel_upload.setVisible(True)
        if offline_queued and cid == self.current_contact_id:
            self.chat.append(system_html(T("t2t_file_queued_offline", name=src.name)))
        if file_id:
            self._mark_rendered(cid, file_id)
            self._note_line(
                file_id,
                str(self.account.name or T("label_you")),
                audio_title or src.name,
                direction="out",
                kind=("photo" if is_photo else ("video" if is_video else ("audio" if is_audio else "file"))),
            )
        kind_name = "photo" if is_photo else ("video" if is_video else ("audio" if is_audio else "file"))
        if self.network._loop and cid and file_id:
            self.network.submit(
                {
                    "op": "save_t2t_msg",
                    "msg_id": file_id,
                    "contact_id": cid,
                    "direction": "out",
                    "body": "",
                    "kind": kind_name,
                    "meta": {
                        "name": src.name,
                        "size": size,
                        "local_path": str(src),
                        "is_photo": bool(is_photo),
                        "is_video": bool(is_video),
                        "is_audio": bool(is_audio),
                        "audio_title": audio_title,
                        "duration": duration,
                        "is_voice": bool(is_voice),
                    },
                    "ts": time.time(),
                }
            )
            self.network.submit(
                {
                    "op": "media_history_add",
                    "entry_id": file_id,
                    "direction": "out",
                    "name": audio_title or src.name,
                    "size": size,
                    "peer": self._display_name_for(mode, target),
                    "location": "Fi.t2t",
                    "local_path": str(src),
                    "kind": kind_name,
                    "ts": time.time(),
                }
            )

    def _pause_active_upload(self) -> None:
        info = self._active_upload
        if not info:
            return
        fid = str(info.get("file_id") or "")
        if fid:
            self.svc.pause_upload(fid)
        self._active_upload = None
        self.btn_pause_upload.setVisible(False)
        self.btn_cancel_upload.setVisible(False)

    def _on_transfers_changed(self, rows: list) -> None:
        self._resumable_uploads.clear()
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            if row.get("kind") == "t2t" and row.get("state") in ("paused", "queued"):
                cid = str(row.get("contact_id") or "")
                if cid:
                    self._resumable_uploads[cid] = dict(row)
        self._sync_resume_banner()

    def _sync_resume_banner(self) -> None:
        cid = self.current_contact_id
        pending = self._resumable_uploads.get(cid) if cid else None
        if pending and not self._active_upload:
            name = str(pending.get("name") or "")
            got = int(pending.get("offset") or 0)
            tot = int(pending.get("total_size") or 0)
            got_s = f"{got / (1024 * 1024):.1f} MB" if got >= 1024 * 1024 else f"{max(0, got // 1024)} KB"
            tot_s = f"{tot / (1024 * 1024):.1f} MB" if tot >= 1024 * 1024 else f"{max(1, tot // 1024)} KB"
            self.transfer_banner.setText(T("t2t_file_paused", name=name, done=got_s, total=tot_s))
            self.btn_resume_upload.setVisible(True)
            self.btn_pause_upload.setVisible(False)
            self.btn_cancel_upload.setVisible(False)
            self.transfer_row.setVisible(True)
        elif not self._active_upload:
            self.btn_resume_upload.setVisible(False)

    def _resume_active_chat_transfer(self) -> None:
        cid = self.current_contact_id
        row = self._resumable_uploads.get(cid) if cid else None
        if not row:
            return
        fid = str(row.get("id") or "")
        mode = str(row.get("mode") or self.current_mode or "enet")
        target = str(row.get("peer_nid") or self.current_target or "")
        fpath = Path(str(row.get("local_path") or ""))
        if not fid or not target or not fpath.is_file():
            return
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        offset = int(row.get("offset") or 0)
        sha = str(row.get("sha256") or "")
        try:
            self.svc.resume_upload(fid)
            started = self.svc.send_file(
                mode,
                target,
                fpath,
                is_photo=bool(meta.get("is_photo")),
                is_video=bool(meta.get("is_video")),
                is_audio=bool(meta.get("is_audio")),
                audio_title=str(meta.get("audio_title") or ""),
                duration=float(meta.get("duration") or 0.0),
                is_voice=bool(meta.get("is_voice")),
                file_id=fid,
                start_offset=offset,
                file_sha256=sha,
            )
            if started:
                self._active_upload = {"file_id": started, "mode": mode, "target": target, "cid": cid}
                self.btn_resume_upload.setVisible(False)
                self.btn_pause_upload.setVisible(True)
                self.btn_cancel_upload.setVisible(True)
        except Exception as exc:
            QMessageBox.warning(self, T("msg_err"), T(str(exc)))

    def _cancel_active_upload(self) -> None:
        info = self._active_upload
        self._active_upload = None
        self.btn_pause_upload.setVisible(False)
        self.btn_resume_upload.setVisible(False)
        self.btn_cancel_upload.setVisible(False)
        self.transfer_row.setVisible(False)
        self._refresh_delivery_status()
        if not info:
            return
        try:
            self.svc.cancel_file_upload(info["mode"], info["target"], info["file_id"])
            if self.network._loop:
                self.network.submit({"op": "transfer_delete", "id": info["file_id"]})
        except Exception:
            logger.debug("cancel_file_upload failed", exc_info=True)
        if info.get("cid") == self.current_contact_id:
            self.chat.append(system_html(T("t2t_upload_cancelled")))

    def _save_local_attachment(
        self,
        src: Path,
        size: int,
        is_photo: bool,
        is_video: bool,
        is_audio: bool,
        audio_title: str,
        duration: float,
    ) -> None:
        cid = self.saved_contact_id()
        fid = str(uuid.uuid4())
        try:
            self._sent_file_paths.add(src.resolve())
        except (OSError, ValueError):
            pass
        url_str = QUrl.fromLocalFile(str(src)).toString()
        if is_audio:
            self._audio_meta[url_str] = (audio_title or src.name, float(duration or 0.0))
        url = html.escape(url_str, quote=True)
        name = html.escape(src.name)
        anchor = f'<a name="{html.escape(fid, quote=True)}"></a>'
        who = html.escape(str(self.account.name or T("label_you")))
        if is_photo:
            line = f"{anchor}<b>{who}:</b><br><img src='{url}' width='400'><br><i>{name}</i>"
        elif is_audio:
            lbl = html.escape(audio_title or src.name)
            dur_s = f" ({format_time(int(duration * 1000))})" if duration and duration > 0 else ""
            line = f"{anchor}<b>{T('t2t_audio_label')}:</b> <a href='{url}'>{lbl}</a>{dur_s}"
        else:
            line = f"{anchor}<b>{who}:</b> <a href='{url}'>{name}</a>"
        kind_name = "photo" if is_photo else ("video" if is_video else ("audio" if is_audio else "file"))
        self._mark_rendered(cid, fid)
        self._note_line(fid, str(self.account.name or T("label_you")), audio_title or src.name, direction="out", kind=kind_name)
        if cid == self.current_contact_id:
            self._append_chat_line(cid, line)
        if self.network._loop:
            self.network.submit(
                {
                    "op": "save_t2t_msg",
                    "msg_id": fid,
                    "contact_id": cid,
                    "direction": "out",
                    "body": "",
                    "kind": kind_name,
                    "meta": {
                        "name": src.name,
                        "size": size,
                        "local_path": str(src),
                        "is_photo": bool(is_photo),
                        "is_video": bool(is_video),
                        "is_audio": bool(is_audio),
                        "audio_title": audio_title,
                        "duration": duration,
                    },
                    "ts": time.time(),
                }
            )

    def dragEnterEvent(self, event) -> None:
        if has_droppable_content(event.mimeData()):
            event.acceptProposedAction()

    def _on_pasted_image(self, path: str) -> None:
        if self.isVisible():
            self.stage_attachments([path])
        else:
            self._attach_path(path, is_photo=True)

    def _on_pasted_files(self, paths: list) -> None:
        self.stage_attachments(paths)

    def stage_attachments(self, paths: list) -> None:
        valid: list[Path] = []
        for raw in paths or []:
            p = Path(str(raw))
            if not p.is_file():
                QMessageBox.warning(self, T("msg_err"), T("t2t_not_a_file"))
            else:
                valid.append(p)
        if valid:
            self.attach_bar.add_paths(valid)

    def _send_staged_attachments(self) -> None:
        staged = self.attach_bar.take_all()
        for p in staged:
            self._attach_path(str(p))
        if str(self.input.text() or "").strip():
            self._send(False)

    def dropEvent(self, event) -> None:
        """A dropped file is staged in preview (when visible) or sent directly; dropped text lands in input."""
        data = event.mimeData()
        files = [u.toLocalFile() for u in data.urls() if u.isLocalFile()] if data.hasUrls() else []
        if files:
            event.acceptProposedAction()
            if self.isVisible():
                self.stage_attachments(files)
            else:
                for path in files:
                    self._attach_path(path)
            return
        if data.hasText():
            event.acceptProposedAction()
            self.input.insert(data.text())
            self.input.setFocus()

    def _open_send_options_menu(self, _pos=None) -> None:
        menu = QMenu(self)
        menu.addAction(T("t2t_send_silent"), lambda: self._send(silent=True))
        menu.addSeparator()
        menu.addAction(T("t2t_schedule_5m"), lambda: self._schedule_send(5 * 60))
        menu.addAction(T("t2t_schedule_15m"), lambda: self._schedule_send(15 * 60))
        menu.addAction(T("t2t_schedule_1h"), lambda: self._schedule_send(60 * 60))
        menu.addAction(T("t2t_schedule_custom"), self._prompt_custom_schedule)
        menu.exec(self.btn_send_opts.mapToGlobal(self.btn_send_opts.rect().bottomLeft()))

    def _prompt_custom_schedule(self) -> None:
        mins, ok = QInputDialog.getInt(
            self, T("t2t_schedule_title"), T("t2t_schedule_minutes_prompt"), 10, 1, 10080, 1
        )
        if ok and mins > 0:
            self._schedule_send(int(mins) * 60)

    def _schedule_send(self, delay_seconds: int, silent: bool = False) -> None:
        text = str(self.input.text() or "").strip()
        if not text or not self.current_target or not self.network._loop:
            return
        if not self.svc.can_encrypt():
            QMessageBox.warning(self, T("msg_err"), T("t2t_no_own_key"))
            return
        mode, target, cid = self.current_mode, self.current_target, self.current_contact_id
        reply = self._active_reply()
        msg_id = str(uuid.uuid4())
        send_at = time.time() + max(10, int(delay_seconds))
        meta: dict = {"scheduled_at": send_at}
        if reply:
            meta["reply_to"] = reply
        if silent:
            meta["silent"] = True
        self.network.submit(
            {
                "op": "outbox_enqueue",
                "msg_id": msg_id,
                "contact_id": cid,
                "mode": mode,
                "target": target,
                "body": text,
                "kind": "text",
                "meta": meta,
                "ts": send_at,
                "next_try_ts": send_at,
            }
        )
        self.input.clear()
        self._persist_contact(cid)
        self._replies.pop(cid, None)
        self._show_reply_bar()
        hhmm = time.strftime("%H:%M", time.localtime(send_at))
        self.chat.append(system_html(T("t2t_scheduled_notice", time=hhmm)))

    def _send(self, silent: bool = False) -> None:
        if bool(getattr(self.account, "ghost_mode", False)):
            self.chat.append(system_html(T("ghost_send_blocked")))
            return
        silent = bool(silent)
        staged = self.attach_bar.take_all() if hasattr(self, "attach_bar") and self.attach_bar.has_items() else []
        for p in staged:
            self._attach_path(str(p))
        raw_text = str(self.input.text() or "").strip()
        if not raw_text or not self.current_target:
            return
        text = self._expand_snippets(raw_text)
        mode, target, cid = self.current_mode, self.current_target, self.current_contact_id
        if mode == "saved":
            msg_id = str(uuid.uuid4())
            reply = self._active_reply()
            self.input.clear()
            self._mark_rendered(cid, msg_id)
            self._note_line(msg_id, str(self.account.name or T("label_you")), text, direction="out", kind="text")
            rendered = self._format_text(text, msg_id)
            out_html = (
                f'<a name="{html.escape(msg_id, quote=True)}"></a>'
                + quote_html(reply)
                + f"<b>{html.escape(str(self.account.name or T('label_you')))}:</b> {rendered}"
            )
            self._append_chat_line(cid, out_html, time.time())
            if self.network._loop:
                self.network.submit(
                    {
                        "op": "save_t2t_msg",
                        "msg_id": msg_id,
                        "contact_id": cid,
                        "direction": "out",
                        "body": text,
                        "kind": "text",
                        "meta": {"reply_to": reply} if reply else {},
                        "ts": time.time(),
                    }
                )
            self._replies.pop(cid, None)
            self._show_reply_bar()
            return
        if not self.svc.can_encrypt():
            QMessageBox.warning(self, T("msg_err"), T("t2t_no_own_key"))
            return
        reply = self._active_reply()
        if not self.svc.has_key(mode, target):
            first = self.svc.pending_count(mode, target) == 0
            msg_id = self.svc.queue_text(mode, target, text, reply_to=reply)
            if self.network._loop and cid:
                meta: dict = {}
                if reply:
                    meta["reply_to"] = reply
                if silent:
                    meta["silent"] = True
                self.network.submit(
                    {
                        "op": "outbox_enqueue",
                        "msg_id": msg_id,
                        "contact_id": cid,
                        "mode": mode,
                        "target": target,
                        "body": text,
                        "kind": "text",
                        "meta": meta,
                        "ts": time.time(),
                    }
                )
                self.network.submit(
                    {
                        "op": "save_t2t_msg",
                        "msg_id": msg_id,
                        "contact_id": cid,
                        "direction": "out",
                        "body": text,
                        "kind": "text",
                        "meta": meta,
                        "ts": time.time(),
                    }
                )
            self.input.clear()
            self._mark_rendered(cid, msg_id)
            self._note_line(msg_id, str(self.account.name or T("label_you")), text, direction="out", kind="text")
            silent_hint = f" <span style='color:#94a3b8'>{html.escape(T('t2t_silent_tag'))}</span>" if silent else ""
            rendered = self._format_text(text, str(msg_id))
            self._append_chat_line(
                cid,
                f'<a name="{html.escape(str(msg_id), quote=True)}"></a>'
                + quote_html(reply)
                + f"<b>{html.escape(str(self.account.name or T('label_you')))}:</b> {rendered}{silent_hint}",
                time.time(),
            )
            if first:
                if self._peer_is_online(mode, target):
                    self.chat.append(system_html(
                        T("t2t_waiting_key", name=self._contact_name(cid))
                    ))
                else:
                    self._note_offline_once(cid, mode, target)
            self.svc.request_key(mode, target)
            self._persist_contact(cid)
            self._replies.pop(cid, None)
            self._show_reply_bar()
            return
        try:
            pkt = self.svc.send_text(mode, target, text, reply_to=reply, silent=silent)
        except Exception as e:
            QMessageBox.warning(self, T("msg_err"), T("send_failed", error=str(e)))
            return
        self.input.clear()
        payload = pkt["payload"]
        self._persist_contact(cid)
        self._mark_rendered(cid, payload.get("id"))
        self._note_line(
            str(payload.get("id") or ""),
            str(self.account.name or T("label_you")),
            text,
            direction="out",
            kind="text",
        )
        silent_hint = f" <span style='color:#94a3b8'>{html.escape(T('t2t_silent_tag'))}</span>" if silent else ""
        rendered = self._format_text(text, str(payload.get("id") or ""))
        out_html = (
            f'<a name="{html.escape(str(payload.get("id") or ""), quote=True)}"></a>'
            + quote_html(reply)
            + f"<b>{html.escape(str(self.account.name or T('label_you')))}:</b> {rendered}{silent_hint}"
        )
        self._append_chat_line(cid, out_html, payload.get("ts"))
        self._note_offline_once(cid, mode, target)
        if self.network._loop and cid:
            save_meta: dict = {}
            if reply:
                save_meta["reply_to"] = reply
            if silent:
                save_meta["silent"] = True
            self.network.submit(
                {
                    "op": "save_t2t_msg",
                    "msg_id": payload["id"],
                    "contact_id": cid,
                    "direction": "out",
                    "body": text,
                    "kind": "text",
                    "meta": save_meta,
                    "ts": payload.get("ts"),
                }
            )
        self._replies.pop(cid, None)
        self._show_reply_bar()

    def _mark_rendered(self, cid: str, msg_id) -> None:
        """Record a message drawn live, so a history reload does not repeat it."""
        if cid and msg_id:
            self._rendered_ids.setdefault(cid, set()).add(str(msg_id))

    def _flush_outbox(self, mode: str, target: str) -> None:
        """Send what was waiting for this person, now that their key is known."""
        sent = self.svc.flush(mode, target)
        nid = target if mode != "locals" else ""
        linklocal = target if mode == "locals" else ""
        cid = self.svc.contact_id(mode, nid, linklocal)
        sent_ids = {str(entry.get("id") or "") for entry, _pkt in sent}
        for entry, _pkt in sent:
            if self.network._loop and cid:
                reply = entry.get("reply_to")
                self.network.submit(
                    {
                        "op": "save_t2t_msg",
                        "msg_id": entry["id"],
                        "contact_id": cid,
                        "direction": "out",
                        "body": entry["text"],
                        "kind": "text",
                        "meta": {"reply_to": reply} if reply else {},
                        "ts": time.time(),
                    }
                )
        now = time.time()
        for row in self._outbox_rows or []:
            if str(row.get("status") or "") != "queued":
                continue
            if str(row.get("contact_id") or "") != cid:
                continue
            if str(row.get("id") or "") in sent_ids:
                continue
            meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
            if float(meta.get("scheduled_at") or 0.0) > now:
                continue
            if str(row.get("kind") or "text") == "text" and float(row.get("next_try_ts") or 0.0) > now:
                continue
            self._resend_outbox_row(row)
        if sent and cid == self.current_contact_id:
            self.chat.append(system_html(T("t2t_queued_sent", count=len(sent))))
            self._update_crypto_status()
        self._flush_pending_receipts(cid)
        pending = getattr(self, "_pending_call", None)
        if pending and pending[:2] == (mode, target) and self._call is None and self.svc.has_key(mode, target):
            self._pending_call = None
            if time.monotonic() <= pending[2] and self.current_mode == mode and self.current_target == target:
                self._start_call()

    def _retry_outbox(self) -> None:
        """Keep asking for the keys that queued messages are waiting on."""
        for mode, target in self.svc.pending_targets():
            self.svc.request_key(mode, target)

    # -- delivery queue ------------------------------------------------------
    def _set_delivery(self, key: str, **kw) -> None:
        self._delivery_recipe = (key, dict(kw)) if key else None
        self.delivery_status.setText(T(key, **kw) if key else "")

    def _refresh_delivery_status(self) -> None:
        if self._delivery_recipe is not None:
            key, kw = self._delivery_recipe
            self.delivery_status.setText(T(key, **kw))

    @staticmethod
    def _outbox_pending_rows(rows: list) -> list:
        return [r for r in (rows or []) if str(r.get("status") or "") in ("queued", "sent")]

    def _update_outbox_button(self) -> None:
        pending = len(self._outbox_pending_rows(self._outbox_rows or []))
        self.btn_outbox.setText(
            T("t2t_outbox_count", count=pending) if pending else T("t2t_outbox")
        )

    def open_outbox(self, only_current: bool = False) -> None:
        """Show every message still on its way, with its live status."""
        if self._outbox_dialog is None:
            self._outbox_dialog = OutboxDialog(self, self.window())
            self._outbox_dialog.retry_requested.connect(self._resend_outbox_row)
            self._outbox_dialog.drop_requested.connect(
                lambda mid: self.network.submit({"op": "outbox_drop", "msg_id": mid})
                if self.network._loop
                else None
            )
        self._outbox_dialog.set_chat_filter(self.current_contact_id, bool(only_current))
        self._outbox_dialog.set_rows(self._outbox_rows or [])
        self._outbox_dialog.show()
        self._outbox_dialog.raise_()
        self._outbox_dialog.activateWindow()
        if self.network._loop:
            self.network.submit({"op": "outbox_list"})

    def on_outbox_changed(self, rows: list) -> None:
        """The storage thread reported the queue: repaint what depends on it."""
        self._outbox_rows = list(rows or [])
        self._update_outbox_button()
        pending = len(self._outbox_pending_rows(self._outbox_rows))
        failed = sum(1 for r in self._outbox_rows if str(r.get("status") or "") == "failed")
        if pending:
            self._set_delivery("t2t_queue_pending", count=pending)
        elif failed:
            self._set_delivery("t2t_queue_failed", count=failed)
        if self._outbox_dialog is not None:
            self._outbox_dialog.set_rows(self._outbox_rows)

    def on_outbox_retry(self, rows: list) -> None:
        """Due rows are handed back here because sealing lives in the service."""
        for row in rows or []:
            self._resend_outbox_row(row)

    def _resend_outbox_row(self, row: dict) -> None:
        """Send one queued message or attachment again, keeping its id and its quote."""
        row = row or {}
        msg_id = str(row.get("id") or "")
        mode = str(row.get("mode") or "enet")
        target = str(row.get("target") or "")
        cid = str(row.get("contact_id") or "")
        if not msg_id or not target:
            return
        meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
        scheduled_at = float(meta.get("scheduled_at") or 0.0)
        if scheduled_at > time.time():
            return
        now = time.monotonic()
        if now - self._recent_resends.get(msg_id, 0.0) < 15.0:
            return
        self._recent_resends[msg_id] = now
        if len(self._recent_resends) > 500:
            for stale, _stamp in sorted(self._recent_resends.items(), key=lambda kv: kv[1])[:200]:
                self._recent_resends.pop(stale, None)
        if not self.svc.has_key(mode, target):
            self.svc.request_key(mode, target)
            return
        kind = str(row.get("kind") or "text")
        if kind in ("file", "photo", "video", "audio"):
            if not self._peer_is_online(mode, target):
                return
            if self._active_upload:
                return
            fpath = Path(str(meta.get("local_path") or ""))
            if not fpath.is_file():
                if self.network._loop:
                    self.network.submit({"op": "outbox_drop", "msg_id": msg_id})
                return
            try:
                fid = self.svc.send_file(
                    mode,
                    target,
                    fpath,
                    is_photo=bool(meta.get("is_photo")),
                    is_video=bool(meta.get("is_video")),
                    is_audio=bool(meta.get("is_audio")),
                    audio_title=str(meta.get("audio_title") or ""),
                    duration=float(meta.get("duration") or 0.0),
                    is_voice=bool(meta.get("is_voice")),
                    file_id=msg_id,
                    start_offset=int(meta.get("offset") or 0),
                    file_sha256=str(meta.get("sha256") or ""),
                )
                if fid:
                    self._active_upload = {"file_id": fid, "mode": mode, "target": target, "cid": cid}
                    if cid == self.current_contact_id:
                        self.btn_pause_upload.setVisible(True)
                        self.btn_cancel_upload.setVisible(True)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Outbox file resend failed for %s: %s", msg_id[:8], exc)
            return
        body = str(row.get("body") or "")
        try:
            reply_to = self.svc.clean_reply(meta.get("reply_to"))
            silent = bool(meta.get("silent"))
            pkt = self.svc.send_text(
                mode,
                target,
                body,
                msg_id=msg_id,
                reply_to=reply_to,
                silent=silent,
            )
            if scheduled_at > 0 and pkt and cid:
                ts_val = float((pkt.get("payload") or {}).get("ts") or time.time())
                if self.network._loop:
                    save_meta: dict = {}
                    if reply_to:
                        save_meta["reply_to"] = reply_to
                    if silent:
                        save_meta["silent"] = True
                    self.network.submit(
                        {
                            "op": "save_t2t_msg",
                            "msg_id": msg_id,
                            "contact_id": cid,
                            "direction": "out",
                            "body": body,
                            "kind": "text",
                            "meta": save_meta,
                            "ts": ts_val,
                        }
                    )
                if cid == self.current_contact_id and msg_id not in self._rendered_ids.get(cid, set()):
                    self._mark_rendered(cid, msg_id)
                    self._note_line(msg_id, str(self.account.name or T("label_you")), body, direction="out", kind="text")
                    silent_hint = f" <span style='color:#94a3b8'>{html.escape(T('t2t_silent_tag'))}</span>" if silent else ""
                    rendered = self._format_text(body, msg_id)
                    out_html = (
                        f'<a name="{html.escape(msg_id, quote=True)}"></a>'
                        + quote_html(reply_to)
                        + f"<b>{html.escape(str(self.account.name or T('label_you')))}:</b> {rendered}{silent_hint}"
                    )
                    self._append_chat_line(cid, out_html, ts_val)
                else:
                    self._chat_cache.pop(cid, None)
        except Exception as exc:  # noqa: BLE001 - one row must not stop the rest
            logger.warning("Outbox resend failed for %s: %s", msg_id[:8], exc)

    def _flush_pending_receipts(self, cid: str) -> None:
        """Send the read receipts for messages already delivered to this chat."""
        pending = self._pending_receipts.get(cid)
        if not pending:
            return
        reading = self._reader_present(cid)
        for msg_id, (mode, target) in list(pending.items()):
            state = "read" if reading else "delivered"
            if self.svc.send_receipt(mode, target, msg_id, state) is not None and reading:
                pending.pop(msg_id, None)
        if not pending and cid in self._pending_receipts:
            self._pending_receipts.pop(cid, None)

    def _queue_receipt(self, cid: str, msg_id: str, mode: str, target: str) -> None:
        """Acknowledge an incoming message now and remember it until read."""
        if not cid or not msg_id:
            return
        if self._reader_present(cid):
            self.svc.send_receipt(mode, target, msg_id, "read")
            return
        self.svc.send_receipt(mode, target, msg_id, "delivered")
        pending = self._pending_receipts.setdefault(cid, {})
        if len(pending) > 2000 and msg_id not in pending:
            pending.pop(next(iter(pending)))
        pending[msg_id] = (mode, target)

    def _send_file(self, is_photo: bool) -> None:
        if not self.current_target:
            return
        if bool(getattr(self.account, "ghost_mode", False)):
            self.chat.append(system_html(T("ghost_send_blocked")))
            return
        if is_photo:
            filt = "Images (*.png *.jpg *.jpeg *.gif *.bmp *.webp);;All files (*)"
            path, _ = QFileDialog.getOpenFileName(self, T("photo"), "", filt)
        else:
            path, _ = QFileDialog.getOpenFileName(self, T("attach"))
        if not path:
            return
        if self.isVisible():
            self.stage_attachments([path])
        else:
            self._attach_path(path, is_photo=is_photo, is_video=False)

    def _send_video(self) -> None:
        if not self.current_target:
            return
        if bool(getattr(self.account, "ghost_mode", False)):
            self.chat.append(system_html(T("ghost_send_blocked")))
            return
        path, _ = QFileDialog.getOpenFileName(self, T("video"), "", VIDEO_DIALOG_FILTER)
        if not path:
            return
        if self.isVisible():
            self.stage_attachments([path])
        else:
            self._attach_path(path, is_photo=False, is_video=True)

    def _resolve_mode_and_target(self, sender: dict, transport: str = "") -> tuple[str, str]:
        sender_nid = sender.get("nid", "")
        sender_linklocal = sender.get("linklocal", "")
        if transport == "locals" and sender_linklocal:
            return "locals", sender_linklocal
        if transport == "enet" and sender_nid:
            return "enet", sender_nid
        if self.current_mode == "locals" and self.current_target and self.current_target == sender_linklocal:
            return "locals", sender_linklocal
        if self.current_mode == "enet" and self.current_target and self.current_target == sender_nid:
            return "enet", sender_nid
        if sender_linklocal and not sender_nid:
            return "locals", sender_linklocal
        if sender_nid:
            return "enet", sender_nid
        return "locals", sender_linklocal

    def _maybe_send_presence(self, mode: str, sender: dict, payload: dict | None = None) -> None:
        """Answer a key-exchange hello with our own profile (including our key).

        Without this the initiator of a chat never learns our key.  An answer
        is marked as a reply and replies are never answered, which is what
        rules out a ping-pong; the short cooldown only absorbs a burst.
        """
        if (payload or {}).get("reply"):
            return
        nid = sender.get("nid", "") or ""
        linklocal = sender.get("linklocal", "") or ""
        ident = nid if mode != "locals" else (linklocal or nid)
        if not ident:
            return
        key = (mode, ident)
        now = time.monotonic()
        if now - self._presence_echoed.get(key, 0.0) < 5.0:
            return
        self._presence_echoed[key] = now
        self.svc.answer_presence(mode, sender)

    def on_peer(self, peer: dict) -> None:
        """A node the transport has just met is not a conversation.

        This fires for every handshake and every LAN announce: a machine on the
        same network, a mesh peer dialled through the DHT, a bootstrap node, a
        relay neighbour.  Turning those into chats buried the people the user
        actually added under routing noise — and made every Fi.Net instance on
        the LAN, including somebody else's test run, look like an account the
        user had met.

        So an announce may only *enrich* a chat that already exists (the user
        searched this linklocal, or the person wrote to us); it never creates a
        row.  Fi.Connections shows who is nearby; a private chat is started by
        the user or by a message.
        """
        profile = peer.get("profile") or {}
        nid = str(profile.get("nid") or peer.get("nid") or "")
        linklocal = str(profile.get("linklocal") or peer.get("linklocal") or "")
        peer_id = str(peer.get("peer_id") or "")
        if peer_id and (nid or linklocal):
            self._peer_online[peer_id] = (nid, linklocal)
        if nid or linklocal:
            self._remember_online(nid, linklocal)
            if nid:
                self._offline_notified.discard(self.svc.contact_id("enet", nid=nid))
            if linklocal:
                self._offline_notified.discard(
                    self.svc.contact_id("locals", linklocal=linklocal)
                )
            self._apply_contact_filter()
        if peer.get("mode") != "locals" and not peer.get("linklocal"):
            return
        profile = peer.get("profile") or {
            "name": peer.get("name"),
            "nid": peer.get("nid"),
            "linklocal": peer.get("linklocal"),
            "color": "#88aaff",
            "n_font": "Verdana",
            "m_font": "Consolas",
        }
        cid = self.svc.contact_id(
            "locals", profile.get("nid", ""), profile.get("linklocal", "")
        )
        if cid not in self._contacts.get("locals", {}):
            self.svc.remember_profile(profile)
            return
        self._add_contact_ui("locals", profile, peer.get("peer_id", ""), persist=False)

    def on_peer_lost(self, peer_id: str) -> None:
        """A closed link stops counting as presence immediately."""
        nid, linklocal = self._peer_online.pop(str(peer_id or ""), ("", ""))
        if not nid and not linklocal:
            return
        live = self._live_peer_profiles()
        if nid and not any(str(p.get("nid") or "") == nid for p in live):
            self._online_seen.pop(nid, None)
            self._online_nids.discard(nid)
        if linklocal and not any(
            str(p.get("linklocal") or "") == linklocal for p in live
        ):
            self._online_link_seen.pop(linklocal, None)
        self._apply_contact_filter()

    def on_packet(self, peer_id: str, packet: dict) -> None:
        handled = self.svc.handle_packet(peer_id, packet)
        if not handled:
            return
        kind = handled["kind"]
        sender = handled.get("sender") or {}
        if sender and self._is_own_profile(sender):
            return
        if sender:
            # Anything arriving from the peer proves they are back: the next
            # message to them may show the offline hint again after a new gap.
            sender_mode, _sender_target = self._resolve_mode_and_target(
                sender, handled.get("transport", "")
            )
            self._offline_notified.discard(
                self.svc.contact_id(
                    sender_mode, sender.get("nid", ""), sender.get("linklocal", "")
                )
            )
        if kind == "msg":
            payload = handled["payload"]
            sender = handled.get("sender") or {}
            text = str(payload.get("text") or "")
            mode, target = self._resolve_mode_and_target(sender, handled.get("transport", payload.get("transport", "")))
            self._add_contact_ui(mode, sender, peer_id)
            cid = self.svc.contact_id(mode, sender.get("nid", ""), sender.get("linklocal", ""))
            msg_id = str(payload.get("id") or uuid.uuid4())
            seen = self._seen_incoming.setdefault(cid, set()) if cid else set()
            duplicate = msg_id in seen
            if not duplicate:
                if cid:
                    seen.add(msg_id)
                silent = bool(handled.get("silent") or payload.get("silent"))
                if not silent:
                    self._play_notify(cid)
                reply = self.svc.clean_reply(payload.get("reply_to"))
                silent_hint = f" <span style='color:#94a3b8'>{html.escape(T('t2t_silent_tag'))}</span>" if silent else ""
                rendered_in = self._format_text(text, msg_id)
                line = (
                    f'<a name="{html.escape(msg_id, quote=True)}"></a>'
                    + quote_html(reply)
                    + nick_html(
                        sender.get("name") or T("member_unknown"),
                        sender.get("color", "#fff"),
                        sender.get("n_font", "Verdana"),
                        nid=str(sender.get("nid") or ""),
                    )
                    + f": {rendered_in}{silent_hint}"
                )
                live = cid == self.current_contact_id
                auto_open = not self.current_contact_id
                if live:
                    self._clear_typing_indicator()
                    self._mark_rendered(cid, msg_id)
                    self._note_line(
                        msg_id,
                        str(sender.get("name") or T("member_unknown")),
                        text,
                        direction="in",
                        kind="text",
                    )
                    self._append_chat_line(cid, line, payload.get("ts"))
                elif cid in self._detached_chats:
                    self._detached_chats[cid].append_html(line)
                if auto_open and not live:
                    self._note_line(
                        msg_id,
                        str(sender.get("name") or T("member_unknown")),
                        text,
                        direction="in",
                        kind="text",
                    )
                if self.network._loop:
                    self.network.submit(
                        {
                            "op": "save_t2t_msg",
                            "msg_id": msg_id,
                            "contact_id": cid,
                            "direction": "in",
                            "body": text,
                            "kind": "text",
                            "meta": {"reply_to": reply} if reply else {},
                            "ts": payload.get("ts"),
                        }
                    )
                if auto_open:
                    self._adopt_chat(mode, cid, target, sender)
                    self._mark_rendered(cid, msg_id)
                    self._append_chat_line(cid, line, payload.get("ts"))
                if not self._reader_present(cid):
                    if self.network._loop:
                        self.network.submit({"op": "bump_unread", "chat_id": cid})
                    self.message_notice.emit(str(sender.get("name") or T("member_unknown")), text)
            self._queue_receipt(cid, msg_id, mode, target)
        elif kind == "file_progress":
            sender = handled.get("sender") or {}
            if sender:
                mode, _target = self._resolve_mode_and_target(sender, handled.get("transport", ""))
                cid = self.svc.contact_id(mode, sender.get("nid", ""), sender.get("linklocal", ""))
                got = int(handled.get("got") or 0)
                total = max(1, int(handled.get("total") or 1))
                pct = min(99, got * 100 // total)
                fname = str(handled.get("name") or T("attach_kind_file"))
                who = str(sender.get("name") or T("member_unknown"))
                size_str = f"{total / (1024 * 1024):.1f} MB" if total >= 1024 * 1024 else f"{max(1, total // 1024)} KB"
                if cid and cid == self.current_contact_id:
                    self.delivery_status.setText(f"{fname}: {pct}%")
                    self.transfer_banner.setText(
                        T("t2t_incoming_file", sender=who, name=fname, size=size_str, pct=pct)
                    )
                    self.btn_cancel_upload.setVisible(False)
                    self.transfer_row.setVisible(True)
        elif kind == "typing":
            sender = handled.get("sender") or {}
            mode, _target = self._resolve_mode_and_target(sender, handled.get("transport", ""))
            cid = self.svc.contact_id(mode, sender.get("nid", ""), sender.get("linklocal", ""))
            if cid and cid == self.current_contact_id:
                who = str(sender.get("name") or self._contact_name(cid))
                self._show_typing_indicator(who, bool(handled.get("active", True)))
        elif kind == "delete_msg":
            sender = handled.get("sender") or {}
            mid = str(handled.get("msg_id") or "")
            mode, _target = self._resolve_mode_and_target(sender, handled.get("transport", ""))
            cid = self.svc.contact_id(mode, sender.get("nid", ""), sender.get("linklocal", ""))
            if cid and mid:
                self._lines.pop(mid, None)
                if cid in self._rendered_ids:
                    self._rendered_ids[cid].discard(mid)
                self._chat_cache.pop(cid, None)
                if self.network._loop:
                    self.network.submit(
                        {"op": "delete_t2t_msg", "contact_id": cid, "msg_id": mid, "direction": "in"}
                    )
                if cid == self.current_contact_id and self.network._loop:
                    self._reaction_reload_scroll = self.chat.verticalScrollBar().value()
                    self._loading_all = True
                    self.network.submit({"op": "load_all_history", "chat_id": cid})
        elif kind == "edit_msg":
            sender = handled.get("sender") or {}
            mid = str(handled.get("msg_id") or "")
            new_text = str(handled.get("text") or "")
            mode, _target = self._resolve_mode_and_target(sender, handled.get("transport", ""))
            cid = self.svc.contact_id(mode, sender.get("nid", ""), sender.get("linklocal", ""))
            if cid and mid and new_text:
                if mid in self._lines:
                    self._lines[mid]["text"] = new_text
                self._chat_cache.pop(cid, None)
                if self.network._loop:
                    self.network.submit(
                        {
                            "op": "edit_t2t_msg",
                            "contact_id": cid,
                            "msg_id": mid,
                            "text": new_text,
                            "direction": "in",
                        }
                    )
                if cid == self.current_contact_id:
                    self._reload_current_chat()
        elif kind == "file_cancel":
            sender = handled.get("sender") or {}
            mode, _target = self._resolve_mode_and_target(sender, handled.get("transport", ""))
            cid = self.svc.contact_id(mode, sender.get("nid", ""), sender.get("linklocal", ""))
            if cid and cid == self.current_contact_id:
                self.btn_cancel_upload.setVisible(False)
                self.transfer_row.setVisible(False)
                self.chat.append(system_html(T("t2t_upload_cancelled")))
        elif kind == "blocked_notice":
            sender = handled.get("sender") or {}
            mode, _target = self._resolve_mode_and_target(sender, handled.get("transport", ""))
            cid = self.svc.contact_id(mode, sender.get("nid", ""), sender.get("linklocal", ""))
            if cid and cid == self.current_contact_id:
                self.chat.append(system_html(T("t2t_blocked_by_peer")))
        elif kind == "reaction":
            payload = handled["payload"]
            mid = str(payload.get("msg_id") or "")
            reaction = str(payload.get("emoji") or "")
            mode, _target = self._resolve_mode_and_target(
                sender, handled.get("transport", "")
            )
            cid = self.svc.contact_id(
                mode, sender.get("nid", ""), sender.get("linklocal", "")
            )
            if cid and mid and reaction in REACTION_EMOJIS and self.network._loop:
                self.network.submit(
                    {
                        "op": "t2t_reaction_apply",
                        "contact_id": cid,
                        "msg_id": mid,
                        "emoji": reaction,
                        "role": "in",
                    }
                )
        elif kind == "pin_msg":
            payload = handled["payload"]
            mode, _target = self._resolve_mode_and_target(sender, handled.get("transport", ""))
            cid = self.svc.contact_id(mode, sender.get("nid", ""), sender.get("linklocal", ""))
            if payload.get("pinned"):
                pin = {
                    "msg_id": str(payload.get("msg_id") or ""),
                    "text": str(payload.get("text") or ""),
                    "sender_name": str(payload.get("sender_name") or sender.get("name") or ""),
                    "ts": float(payload.get("ts") or time.time()),
                }
                self._pinned_msgs[cid] = pin
                if self.network._loop and cid:
                    self.network.submit({"op": "t2t_pin_set", "contact_id": cid, **pin})
            else:
                self._pinned_msgs.pop(cid, None)
                if self.network._loop and cid:
                    self.network.submit({"op": "t2t_pin_clear", "contact_id": cid})
            if cid == self.current_contact_id:
                self._refresh_pin_banner(cid)
        elif kind == "file_done":
            if self.transfer_row.isVisible():
                self.btn_cancel_upload.setVisible(False)
                self.transfer_row.setVisible(False)
            sender = handled.get("sender") or {}
            mode, target = self._resolve_mode_and_target(sender, handled.get("transport", ""))
            cid = ""
            if sender:
                self._add_contact_ui(mode, sender, peer_id)
                cid = self.svc.contact_id(mode, sender.get("nid", ""), sender.get("linklocal", ""))
            path = handled.get("path", "")
            raw_url = QUrl.fromLocalFile(path).toString() if path else ""
            url = html.escape(raw_url, quote=True) if raw_url else ""
            raw_name = str(handled.get("name") or Path(path).name or T("attach_kind_file"))
            name = html.escape(raw_name)
            fid = str(handled.get("file_id") or "")
            anchor = f'<a name="{html.escape(fid, quote=True)}"></a>' if fid else ""
            is_photo = bool(handled.get("is_photo"))
            is_video = bool(handled.get("is_video")) or (not is_photo and is_video_name(raw_name))
            is_audio = bool(handled.get("is_audio")) or (not is_photo and not is_video and is_audio_name(raw_name))
            audio_title = str(handled.get("audio_title") or "")
            duration = float(handled.get("duration") or 0.0)
            is_voice = bool(handled.get("is_voice"))
            if is_audio and raw_url:
                if duration <= 0 and path:
                    duration = probe_audio_duration(path)
                self._audio_meta[raw_url] = (audio_title or raw_name, duration)
            sender_name = html.escape(str(sender.get("name") or T("member_unknown")))
            inner_html, layout_mode = self._media_html(
                url,
                raw_name,
                fid,
                is_photo=is_photo,
                is_video=is_video,
                is_audio=is_audio,
                audio_title=audio_title,
                duration=duration,
                is_voice=is_voice,
                local=path,
            )
            if not url:
                line = ""
            elif layout_mode == "break":
                line = f"{anchor}<b>{sender_name}:</b><br>{inner_html}"
            elif layout_mode in ("voice", "audio"):
                prefix = html.escape(T("t2t_voice_title") if layout_mode == "voice" else T("t2t_audio_label"))
                line = f"{anchor}<b>{prefix}:</b> {inner_html}"
            else:
                line = f"{anchor}<b>{sender_name}:</b> {inner_html}"
            file_sha = str(handled.get("sha256") or "")
            if line and bool(getattr(self.account, "verify_file_sha256", False)) and file_sha:
                badge = html.escape(T("t2t_sha256_ok"))
                line += f" <a href='finet-sha256:{html.escape(file_sha, quote=True)}' style='color:#22c55e'>{badge}</a>"
            live = bool(cid) and cid == self.current_contact_id
            auto_open = bool(cid) and not self.current_contact_id
            if (live or auto_open) and line:
                self._note_line(fid, str(sender.get("name") or T("member_unknown")), audio_title or raw_name)
            if live and line:
                if fid:
                    self._mark_rendered(cid, fid)
                self.chat.append(line)
                self._refresh_delivery_status()
            if line and cid in self._detached_chats:
                self._detached_chats[cid].append_html(line)
            kind_name = "photo" if is_photo else ("video" if is_video else ("audio" if is_audio else "file"))
            if self.network._loop and cid and fid:
                self.network.submit(
                    {
                        "op": "save_t2t_msg",
                        "msg_id": fid,
                        "contact_id": cid,
                        "direction": "in",
                        "body": "",
                        "kind": kind_name,
                        "meta": {
                            "name": raw_name,
                            "size": int(handled.get("size") or 0),
                            "local_path": path,
                            "is_photo": is_photo,
                            "is_video": is_video,
                            "is_audio": is_audio,
                            "audio_title": audio_title,
                            "duration": duration,
                            "is_voice": is_voice,
                        },
                        "ts": time.time(),
                    }
                )
                self.network.submit(
                    {
                        "op": "media_history_add",
                        "entry_id": fid,
                        "direction": "in",
                        "name": audio_title or raw_name,
                        "size": int(handled.get("size") or 0),
                        "peer": str(sender.get("name") or target or cid),
                        "location": "Fi.t2t",
                        "local_path": path,
                        "kind": kind_name,
                        "ts": time.time(),
                    }
                )
            if auto_open:
                self._adopt_chat(mode, cid, target, sender)
                if line:
                    if fid:
                        self._mark_rendered(cid, fid)
                    self.chat.append(line)
            if cid and not self._reader_present(cid):
                if self.network._loop:
                    self.network.submit({"op": "bump_unread", "chat_id": cid})
                self.message_notice.emit(
                    str(sender.get("name") or T("member_unknown")),
                    str(handled.get("name") or Path(path).name or T("attach_kind_file")),
                )
            self._play_notify(cid)
        elif kind == "file_error":
            sender = handled.get("sender") or {}
            if not sender:
                return
            mode, _target = self._resolve_mode_and_target(sender, handled.get("transport", ""))
            cid = self.svc.contact_id(mode, sender.get("nid", ""), sender.get("linklocal", ""))
            notice = T("t2t_file_failed", reason=str(handled.get("reason") or ""))
            if cid and cid == self.current_contact_id:
                self.chat.append(system_html(notice))
            elif cid:
                self.message_notice.emit(str(sender.get("name") or T("member_unknown")), notice)
        elif kind == "receipt":
            payload = handled.get("payload") or {}
            msg_id = str(payload.get("id") or "")
            if not msg_id:
                return
            state = "read" if payload.get("state") == "read" else "delivered"
            if self.network._loop:
                self.network.submit(
                    {"op": "outbox_status", "msg_id": msg_id, "status": state}
                )
            sender = handled.get("sender") or {}
            mode, _target = self._resolve_mode_and_target(sender, handled.get("transport", ""))
            cid = self.svc.contact_id(
                mode, sender.get("nid", ""), sender.get("linklocal", "")
            )
            if cid and cid == self.current_contact_id:
                name = str(sender.get("name") or self._contact_name(cid))
                self._set_delivery(
                    "t2t_receipt_read" if state == "read" else "t2t_receipt_delivered",
                    name=name,
                )
        elif kind == "presence":
            sender = handled.get("sender") or {}
            if not sender:
                return
            transport = handled["payload"].get("transport", "")
            mode, _target = self._resolve_mode_and_target(sender, transport)
            self.svc.remember_profile(sender)
            cid = self.svc.contact_id(mode, sender.get("nid", ""), sender.get("linklocal", ""))
            if cid in self._contacts[mode]:
                self._add_contact_ui(mode, sender, peer_id)
            ident = sender.get("linklocal", "") if mode == "locals" else sender.get("nid", "")
            queued_files = self._pending_files.pop((mode, str(ident or "")), [])
            if queued_files and self.svc.has_key(mode, str(ident or "")):
                for fpath, fp_photo, fp_video in queued_files:
                    try:
                        if fpath.is_file():
                            self._dispatch_file(mode, str(ident), fpath, fpath.stat().st_size, fp_photo, fp_video)
                    except OSError:
                        pass
            self._maybe_send_presence(mode, sender, handled["payload"])
            self._update_crypto_status()
        elif kind == "call_offer":
            if not AIORTC_AVAILABLE:
                self.chat.append("<i>Incoming call (aiortc not available - voice disabled)</i>")
                payload = handled["payload"]
                sender = handled.get("sender") or payload.get("sender") or {}
                transport = payload.get("transport", "enet")
                target = sender.get("linklocal") if transport == "locals" else sender.get("nid", "")
                pkt = t2t_proto.make_call_signal(
                    "call_hangup",
                    sdp="",
                    call_id=payload.get("call_id", ""),
                    sender_profile=self.account.public_profile(),
                    transport=transport,
                )
                self._submit_signal(pkt, transport, target)
                return
            sender = handled.get("sender") or handled["payload"].get("sender") or {}
            transport = handled["payload"].get("transport", "enet")
            target = sender.get("linklocal") if transport == "locals" else sender.get("nid", "")
            if self._call is not None or self._pending_call_payload is not None:
                pkt = t2t_proto.make_call_signal(
                    "call_hangup",
                    sdp="",
                    call_id=handled["payload"].get("call_id", ""),
                    sender_profile=self.account.public_profile(),
                    transport=transport,
                )
                self._submit_signal(pkt, transport, target)
                return
            self._call_target_mode = transport
            self._call_target_value = target
            self._pending_call_payload = handled["payload"]
            self._call_peer_display = str(
                sender.get("name")
                or self._display_name_for(self._call_target_mode, self._call_target_value)
            )
            self._play_ringtone()
            self.chat.append("<i>Incoming call…</i>")
            self._set_call_ui("ringing", self._call_peer_display)
            self._call_timeout.start(30_000)
            self.call_notice.emit(
                self._call_peer_display,
                T("call_incoming_from", name=self._call_peer_display),
            )
        elif kind == "call_answer":
            if self._call and handled["payload"].get("call_id") == self._call.call_id:
                self._ringback.stop()
                self._post_coroutine(
                    self._call.handle_answer(handled["payload"].get("sdp", ""))
                )
                self._set_call_ui("connecting")
        elif kind == "call_ice":
            call_id = handled["payload"].get("call_id", "")
            if self._call and call_id == self._call.call_id:
                self._post_coroutine(
                    self._call.add_ice(handled["payload"].get("candidate"))
                )
            elif call_id:
                # A trickled candidate can arrive before its offer.
                if (
                    call_id not in self._pending_call_ice
                    and len(self._pending_call_ice) >= 8
                ):
                    oldest = next(iter(self._pending_call_ice))
                    self._pending_call_ice.pop(oldest, None)
                candidates = self._pending_call_ice.setdefault(call_id, [])
                if len(candidates) < 128:
                    candidates.append(handled["payload"].get("candidate"))
        elif kind == "call_state":
            call_id = handled["payload"].get("call_id", "")
            if self._call is None or (call_id and call_id != self._call.call_id):
                return
            if self._call_dialog is not None:
                self._call_dialog.set_remote_flags(
                    bool(handled["payload"].get("muted")),
                    bool(handled["payload"].get("deafened")),
                    bool(handled["payload"].get("recording")),
                )
        elif kind == "call_hangup":
            hung_id = str(handled["payload"].get("call_id") or "")
            if self._call and hung_id not in ("", self._call.call_id):
                return
            pending_id = str((self._pending_call_payload or {}).get("call_id") or "")
            if not self._call and pending_id and hung_id not in ("", pending_id):
                return
            self._ringback.stop()
            self._stop_ringtone()
            self.chat.append("<i>Call ended</i>")
            if self._call:
                try:
                    saved_rec = self._call.stop_recording()
                    if saved_rec is not None:
                        self.chat.append(system_html(T("call_recording_saved", path=str(saved_rec))))
                except Exception:
                    pass
                self._post_coroutine(self._call.close(send_signal=False))
            self._call = None
            self._call_target_mode = ""
            self._call_target_value = ""
            self._pending_call_payload = None
            self._pending_call_ice.pop(handled["payload"].get("call_id", ""), None)
            self._call_timeout.stop()
            self._set_call_ui("idle")

    def _post_coroutine(self, coro):
        """Run a coroutine on the network loop, tolerating a finished loop.

        A signalling packet or a closing call can be handled in the window
        between the network thread dropping its loop and Qt destroying this
        window; ``run_coroutine_threadsafe`` then raises *on the GUI thread*
        inside a Qt slot, and PyQt turns that into a process abort with no
        traceback.  Same guard as the room window uses.
        """
        loop = getattr(self.network, "_loop", None)
        if loop is None or loop.is_closed():
            try:
                coro.close()
            except Exception:
                pass
            return None
        try:
            return asyncio.run_coroutine_threadsafe(coro, loop)
        except RuntimeError:
            try:
                coro.close()
            except Exception:
                pass
            return None

    def _profile_for(self, nid: str) -> dict:
        nid = (nid or "").strip()
        if not nid:
            return {}
        if nid == str(self.account.nid):
            return self.account.public_profile(include_media=True)
        for contacts in self._contacts.values():
            for profile in contacts.values():
                if str(profile.get("nid") or "") == nid:
                    return dict(profile)
        known = self.svc.known_profile("enet", nid) or {}
        if known:
            return dict(known)
        if self.network.node:
            peer = self.network.node.find_peer_by_nid(nid)
            profile = dict((peer or {}).get("profile") or {})
            if profile:
                return profile
        return {"nid": nid, "name": nid[:8]}

    def _open_profile_link(self, link: str) -> None:
        link = str(link or "")
        if not link.startswith(PROFILE_HREF_PREFIX):
            return
        nid = unquote(link[len(PROFILE_HREF_PREFIX):])
        ProfileDialog(self._profile_for(nid), self).exec()

    def _on_t2t_file_progress(self, event: dict) -> None:
        ev = dict(event or {})
        cid = str(ev.get("contact_id") or "")
        state = str(ev.get("state") or "")
        name = str(ev.get("name") or T("attach_kind_file"))
        if state == "sending":
            if cid == self.current_contact_id:
                got = int(ev.get("got") or 0)
                total = max(1, int(ev.get("total") or 1))
                pct = min(99, got * 100 // total)
                size_str = f"{total / (1024 * 1024):.1f} MB" if total >= 1024 * 1024 else f"{max(1, total // 1024)} KB"
                self.delivery_status.setText(f"{name}: {pct}%")
                self.transfer_banner.setText(
                    T("t2t_outgoing_file", name=name, size=size_str, pct=pct)
                )
                self.btn_pause_upload.setVisible(bool(self._active_upload))
                self.btn_resume_upload.setVisible(False)
                self.btn_cancel_upload.setVisible(bool(self._active_upload))
                self.transfer_row.setVisible(True)
        elif state == "paused":
            if self._active_upload and self._active_upload.get("file_id") == ev.get("file_id"):
                self._active_upload = None
            got = int(ev.get("got") or 0)
            total = max(1, int(ev.get("total") or 1))
            got_s = f"{got / (1024 * 1024):.1f} MB" if got >= 1024 * 1024 else f"{max(0, got // 1024)} KB"
            tot_s = f"{total / (1024 * 1024):.1f} MB" if total >= 1024 * 1024 else f"{max(1, total // 1024)} KB"
            if cid == self.current_contact_id:
                self.btn_pause_upload.setVisible(False)
                self.btn_cancel_upload.setVisible(False)
                self.btn_resume_upload.setVisible(True)
                self.transfer_banner.setText(T("t2t_file_paused", name=name, done=got_s, total=tot_s))
                self.transfer_row.setVisible(True)
        elif state == "done":
            if self._active_upload and self._active_upload.get("file_id") == ev.get("file_id"):
                self._active_upload = None
            self._resumable_uploads.pop(cid, None)
            if cid == self.current_contact_id:
                self.btn_pause_upload.setVisible(False)
                self.btn_resume_upload.setVisible(False)
                self.btn_cancel_upload.setVisible(False)
                self.transfer_row.setVisible(False)
                self._refresh_delivery_status()
        elif state == "cancelled":
            if self._active_upload and self._active_upload.get("file_id") == ev.get("file_id"):
                self._active_upload = None
            self._resumable_uploads.pop(cid, None)
            if cid == self.current_contact_id:
                self.btn_pause_upload.setVisible(False)
                self.btn_resume_upload.setVisible(False)
                self.btn_cancel_upload.setVisible(False)
                self.transfer_row.setVisible(False)
                self._refresh_delivery_status()
        elif state == "queued":
            if self._active_upload and self._active_upload.get("file_id") == ev.get("file_id"):
                self._active_upload = None
            if cid == self.current_contact_id:
                self.btn_pause_upload.setVisible(False)
                self.btn_cancel_upload.setVisible(False)
                self.transfer_row.setVisible(False)
                self.chat.append(system_html(T("t2t_file_queued_offline", name=name)))
                self._refresh_delivery_status()
        elif state == "failed":
            reason = str(ev.get("error") or "failed")
            if self._active_upload and self._active_upload.get("file_id") == ev.get("file_id"):
                self._active_upload = None
            if cid == self.current_contact_id:
                self.btn_cancel_upload.setVisible(False)
                self.transfer_row.setVisible(False)
                self.chat.append(system_html(T("t2t_file_failed", reason=reason)))
                self._refresh_delivery_status()

    def _handle_chat_link(self, url: QUrl) -> None:
        """Open a chat link, restricted to safe schemes and known folders.

        A ``file:`` anchor is only honoured inside the temp cache, the
        downloads folder, or files the user themselves just sent.
        """
        raw_link = url.toString()
        if raw_link.startswith("finet-sha256:"):
            digest = raw_link[len("finet-sha256:") :].strip()
            if digest:
                QApplication.clipboard().setText(digest)
                self.delivery_status.setText(T("t2t_sha256_copied", hash=digest[:16] + "..."))
            return
        if raw_link.startswith("finet-spoiler:"):
            token = raw_link[len("finet-spoiler:") :]
            if token:
                self._revealed_spoilers.add(token)
                self._reload_current_chat()
            return
        if raw_link.startswith("finet-img:"):
            inner_url = QUrl(raw_link[len("finet-img:") :])
            if inner_url.isLocalFile():
                try:
                    target = Path(inner_url.toLocalFile()).resolve()
                except (OSError, ValueError):
                    return
                roots = [TEMP_DIR.resolve(), account_downloads_dir(self.account).resolve()]
                allowed = target in self._sent_file_paths or any(target.is_relative_to(root) for root in roots)
                if allowed and target.is_file():
                    ImageLightboxDialog(target, name=target.name, parent=self).exec()
            return
        drop_code = extract_drop_code(raw_link)
        if drop_code is not None:
            self.drop_link_clicked.emit(drop_code)
            return
        if raw_link.startswith(PROFILE_HREF_PREFIX):
            self._open_profile_link(raw_link)
            return
        if url.isLocalFile():
            try:
                target = Path(url.toLocalFile()).resolve()
            except (OSError, ValueError):
                return
            roots = [TEMP_DIR.resolve(), account_downloads_dir(self.account).resolve()]
            allowed = target in self._sent_file_paths or any(target.is_relative_to(root) for root in roots)
            if not allowed:
                return
            if is_audio_name(target.name) and target.is_file():
                title, dur = self._audio_meta.get(url.toString(), (target.stem, probe_audio_duration(target)))
                self.audio_player.play_file(target, title=title, duration_sec=dur)
                return
            if is_video_name(target.name) and MULTIMEDIA_AVAILABLE and target.is_file():
                try:
                    VideoPlayerDialog(name=target.name, path=target, parent=self).exec()
                    return
                except Exception:
                    logger.debug("video player dialog failed; falling back to shell open", exc_info=True)
            if target.is_file() and can_preview_file(target):
                FilePreviewDialog(target, theme=getattr(self.account, "theme", ""), parent=self).exec()
                return
            QDesktopServices.openUrl(url)
            return
        if url.scheme() in ("http", "https"):
            QDesktopServices.openUrl(url)

    def _sound_path(self, name: str, default: str):
        path = SOUNDS_DIR / (name or default)
        return path if path.is_file() else SOUNDS_DIR / default

    def _play_notify(self, cid: str = "") -> None:
        if not notification_allowed(self.account, "t2t"):
            return
        if cid and is_contact_muted(self.account, cid):
            return
        custom = (getattr(self.account, "contact_sounds", None) or {}).get(cid) if cid else ""
        if custom and Path(str(custom)).is_file():
            path = Path(str(custom))
        else:
            path = self._sound_path(getattr(self.account, "notify_sound", ""), DEFAULT_NOTIFY_SOUND)
        play_audio_file(path, volume=0.5, parent=self, channel="notify")

    def _play_ringtone(self) -> None:
        if not notification_allowed(self.account, "calls"):
            return
        path = self._sound_path(getattr(self.account, "call_sound", ""), DEFAULT_CALL_SOUND)
        play_audio_file(path, volume=0.7, parent=self, channel="ringtone")

    def _stop_ringtone(self) -> None:
        stop_channel("ringtone")

    def _start_call(self) -> None:
        if not self.current_target or not self.network._loop:
            return
        if bool(getattr(self.account, "ghost_mode", False)):
            self.chat.append(system_html(T("ghost_send_blocked")))
            return
        
        if not AIORTC_AVAILABLE:
            QMessageBox.warning(self, T("call_error"), T("call_need_aiortc"))
            return
        if not AUDIO_IO_AVAILABLE:
            QMessageBox.warning(self, T("call_error"), T("call_need_sounddevice"))
            return
            
        call_mode = self.current_mode
        call_target = self.current_target
        if not self.svc.has_key(call_mode, call_target):
            self._pending_call = (call_mode, call_target, time.monotonic() + 15.0)
            if hasattr(self.svc, "request_key"):
                self.svc.request_key(call_mode, call_target)
            if call_mode != "locals":
                self.network.submit({"op": "lookup_nid", "nid": call_target})
            self.chat.append(system_html(T("e2ee_no_recipient_key")))
            return
        call_id = str(uuid.uuid4())

        def on_signal(sig: dict):
            action = sig.get("kind", "call_offer")
            pkt = t2t_proto.make_call_signal(
                action,
                sdp=sig.get("sdp", ""),
                candidate=sig.get("candidate", ""),
                call_id=sig.get("call_id", call_id),
                sender_profile=self.account.public_profile(),
                transport=call_mode,
            )
            self._submit_signal(pkt, call_mode, call_target)

        try:
            self._call_target_mode = call_mode
            self._call_target_value = call_target
            self._call_peer_display = self._display_name_for(call_mode, call_target)
            self._call = VoiceSession(
                call_id,
                on_signal,
                is_initiator=True,
                on_state=self._call_state_sig.emit,
                on_flags=self._on_call_flags,
                input_device=getattr(self.account, "input_device", None),
                output_device=getattr(self.account, "output_device", None),
                noise_gate=int(getattr(self.account, "mic_noise_gate", 0) or 0),
            )
            self._send_call_state(False, False)
            self._post_coroutine(self._call.create_offer())
            self.chat.append("<i>Calling…</i>")
            self._ringback.start()
            self._set_call_ui("outgoing", self._call_peer_display)
            self._call_timeout.start(30_000)
        except Exception as e:
            self._ringback.stop()
            QMessageBox.warning(self, T("call_error"), T("call_start_failed", error=str(e)))
            self._call = None

    def _accept_call(self, payload: dict) -> None:
        if not self.network._loop:
            return
        self._stop_ringtone()
        
        if not AIORTC_AVAILABLE:
            QMessageBox.warning(self, T("call_error"), T("call_need_aiortc"))
            return
        if not AUDIO_IO_AVAILABLE:
            QMessageBox.warning(self, T("call_error"), T("call_need_sounddevice"))
            return
            
        call_id = payload.get("call_id", str(uuid.uuid4()))

        def on_signal(sig: dict):
            action = sig.get("kind", "call_answer")
            mode = payload.get("transport", "enet")
            pkt = t2t_proto.make_call_signal(
                action,
                sdp=sig.get("sdp", ""),
                candidate=sig.get("candidate", ""),
                call_id=sig.get("call_id", call_id),
                sender_profile=self.account.public_profile(),
                transport=mode,
            )
            sender = payload.get("sender") or {}
            target = sender.get("linklocal") if mode == "locals" else sender.get("nid", "")
            self._submit_signal(pkt, mode, target)

        try:
            self._call_target_mode = payload.get("transport", "enet")
            sender = payload.get("sender") or {}
            self._call_target_value = sender.get("linklocal") if self._call_target_mode == "locals" else sender.get("nid", "")
            self._call_peer_display = str(
                sender.get("name")
                or self._display_name_for(self._call_target_mode, self._call_target_value)
            )
            self._call = VoiceSession(
                call_id,
                on_signal,
                is_initiator=False,
                on_state=self._call_state_sig.emit,
                on_flags=self._on_call_flags,
                input_device=getattr(self.account, "input_device", None),
                output_device=getattr(self.account, "output_device", None),
                noise_gate=int(getattr(self.account, "mic_noise_gate", 0) or 0),
            )
            self._send_call_state(False, False)
            call = self._call
            buffered_ice = list(self._pending_call_ice.pop(call_id, []))

            async def set_offer_and_ice() -> None:
                await call.handle_offer(payload.get("sdp", ""))
                for candidate in buffered_ice:
                    await call.add_ice(candidate)

            self._post_coroutine(set_offer_and_ice())
            self._set_call_ui("connecting", self._call_peer_display)
            self._call_timeout.start(30_000)
        except Exception as e:
            QMessageBox.warning(self, T("call_error"), T("call_accept_failed", error=str(e)))
            self._call = None

    def _accept_pending_call(self) -> None:
        self._stop_ringtone()
        payload = self._pending_call_payload
        if not payload:
            self._set_call_ui("idle")
            return
        self._pending_call_payload = None
        self._call_timeout.stop()
        self._accept_call(payload)
        if self._call is None:
            call_id = str(payload.get("call_id") or "")
            if call_id:
                self._pending_call_ice.pop(call_id, None)
            self._call_target_mode = ""
            self._call_target_value = ""
            self._set_call_ui("idle")

    def _reject_pending_call(self) -> None:
        self._stop_ringtone()
        payload = self._pending_call_payload
        self._pending_call_payload = None
        self._call_timeout.stop()
        if not payload:
            self._set_call_ui("idle")
            return
        call_id = str(payload.get("call_id") or "")
        if call_id:
            self._pending_call_ice.pop(call_id, None)
        if getattr(self.network, "_loop", None):
            sender = payload.get("sender") or {}
            transport = payload.get("transport", "enet")
            target = sender.get("linklocal") if transport == "locals" else sender.get("nid", "")
            pkt = t2t_proto.make_call_signal(
                "call_hangup",
                sdp="",
                call_id=call_id,
                sender_profile=self.account.public_profile(),
                transport=transport,
            )
            self._submit_signal(pkt, transport, target)
        self._call_target_mode = ""
        self._call_target_value = ""
        self._set_call_ui("idle")
        self.chat.append("<i>Call rejected</i>")

    def _hangup(self, announce: bool = True) -> None:
        self._call_stats_timer.stop()
        self._call_timeout.stop()
        self._ringback.stop()
        self._stop_ringtone()
        pending = self._pending_call_payload
        pending_id = str((pending or {}).get("call_id") or "")
        self._pending_call_payload = None
        if pending_id:
            self._pending_call_ice.pop(pending_id, None)
        if self._call:
            self._pending_call_ice.pop(self._call.call_id, None)
        if self._call:
            try:
                saved_rec = self._call.stop_recording()
                if saved_rec is not None:
                    self.chat.append(system_html(T("call_recording_saved", path=str(saved_rec))))
            except Exception:
                pass
            self._post_coroutine(self._call.close(send_signal=False))
        if self._call_target_value:
            mode = self._call_target_mode or self.current_mode
            pkt = t2t_proto.make_call_signal(
                "call_hangup",
                call_id=getattr(self._call, "call_id", "") or pending_id,
                sender_profile=self.account.public_profile(),
                transport=mode,
            )
            self._submit_signal(pkt, mode, self._call_target_value)
        self._call = None
        self._call_target_mode = ""
        self._call_target_value = ""
        self._set_call_ui("idle")
        if announce:
            self.chat.append("<i>Hung up</i>")

    def closeEvent(self, event) -> None:
        self.flush_draft()
        for win in list(self._detached_chats.values()):
            try:
                win.close()
            except Exception:
                pass
        self._detached_chats.clear()
        self._hangup()
        self._ringback.stop()
        stop_all_audio()
        event.accept()

    def flush_draft(self) -> None:
        """Save the line being typed right now, without waiting for the pause.

        Called before the network thread stops: a queued command cannot survive
        the shutdown, and a half-typed message must not disappear.
        """
        self._draft_timer.stop()
        self._save_draft()

    def on_device_sync(self, event: dict) -> None:
        """Apply a live state sync event coming from another device of our account."""
        action = str((event or {}).get("action") or "")
        payload = (event or {}).get("payload") or {}
        if not isinstance(payload, dict):
            return
        if action == "mark_read":
            cid = str(payload.get("chat_id") or "")
            if cid:
                self._unread[cid] = 0
                self._apply_pin_markers()
        elif action == "save_contact":
            c = payload.get("contact")
            if isinstance(c, dict) and c.get("nid"):
                prof = c.get("profile_json")
                if isinstance(prof, str):
                    try:
                        prof = json.loads(prof)
                    except Exception:
                        prof = c
                self._add_contact_ui(str(c.get("mode") or "enet"), prof if isinstance(prof, dict) else c, str(c.get("peer_id") or ""), persist=False)
        elif action == "save_t2t_msg":
            cid = str(payload.get("contact_id") or "")
            mid = str(payload.get("msg_id") or "")
            if cid:
                self._chat_cache.pop(cid, None)
            if cid and cid == self.current_contact_id and mid and mid not in self._rendered_ids.get(cid, set()):
                self._load_history()
        elif action in ("delete_t2t_msg", "edit_t2t_msg", "clear_t2t_chat"):
            cid = str(payload.get("contact_id") or "")
            if cid:
                self._chat_cache.pop(cid, None)
                if cid == self.current_contact_id:
                    self._reload_current_chat()
        elif action == "delete_contact":
            cid = str(payload.get("contact_id") or "")
            if cid:
                self._chat_cache.pop(cid, None)
                self._contacts.get("enet", {}).pop(cid, None)
                for lw in (self.list_enet, self.list_archived):
                    for i in range(lw.count()):
                        it = lw.item(i)
                        if it and (it.data(Qt.ItemDataRole.UserRole) or {}).get("id") == cid:
                            lw.takeItem(i)
                            break
                if cid == self.current_contact_id:
                    self.current_contact_id = ""
                    self.current_target = ""
                    self.chat.clear()
        elif action in ("t2t_pin_set", "t2t_pin_clear"):
            cid = str(payload.get("contact_id") or "")
            if action == "t2t_pin_clear":
                self._pinned_msgs.pop(cid, None)
            elif cid and payload.get("msg_id"):
                self._pinned_msgs[cid] = dict(payload)
            if cid == self.current_contact_id:
                self._refresh_pin_banner(cid)
        elif action == "sync_bundle":
            for c in payload.get("contacts") or []:
                if isinstance(c, dict) and c.get("nid"):
                    prof = c.get("profile_json")
                    if isinstance(prof, str):
                        try:
                            prof = json.loads(prof)
                        except Exception:
                            prof = c
                    self._add_contact_ui(str(c.get("mode") or "enet"), prof if isinstance(prof, dict) else c, str(c.get("peer_id") or ""), persist=False)
            self._chat_cache.clear()
            if self.current_contact_id:
                self._reload_current_chat()
