"""Fi.Servers UI."""
from __future__ import annotations

import asyncio
import base64
import html
import ipaddress
import logging
import time
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import unquote

from PyQt6 import sip
from PyQt6.QtCore import QEvent, Qt, QSize, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QKeyEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMenu,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from finet.core.account import EMPTY_CLEARS_PROFILE_FIELDS
from finet.core import chat_export
from finet.core.games import clean_games
from finet.core.config import (
    DEFAULT_TCP_PORT,
    SERVER_CHUNK_MAX_BYTES,
    SERVER_INLINE_ATTACHMENT_BYTES,
    SERVER_MAX_VIDEO_MB,
    SERVER_MAX_VIDEO_SECONDS,
)
from finet.network.protocols import server as srv_proto
from finet.network.webrtc import screen as screen_mod
from finet.network.webrtc.loopback import make_system_audio_track, system_audio_available
from finet.network.webrtc.voice_room import AUDIO_AVAILABLE, VOICE_ROOM_WEBRTC_AVAILABLE
from finet.network.webrtc.session import SharedMicrophone, VoiceSession
from finet.services import screen_service as screen_svc
from finet.services.server_service import DuplicateServerError
from finet.ui.screen_share import (
    DEFAULT_FPS,
    CameraGrabber,
    ScreenGrabber,
    ScreenPickerDialog,
    ScreenThumbnail,
    ScreenViewerWindow,
    rgb_to_pixmap,
)
from finet.ui.animated import GifObjectHandler
from finet.ui.attachments import (
    VIDEO_HREF,
    attachment_by_id,
    attachment_from_url,
    attachment_kind,
    cache_media,
    decode_attachment,
    remember_attachment,
    render_attachment_html,
)
from finet.ui.boards import BoardsHubDialog
from finet.ui.devices import (
    DeviceProbe,
    camera_probing_combo,
    fill_audio_combo,
    fill_camera_combo,
    save_default_device,
    selected_device,
)
from finet.ui.export_viewer import open_fijson_viewer
from finet.ui.gif_picker import GifFetcher, GifPickerDialog
from finet.ui import dsstyle
from finet.ui.composer import Composer
from finet.ui import icons as finet_icons
from finet.ui.i18n import T
from finet.ui.network_scope import network_badge
from finet.ui.media import (
    MULTIMEDIA_AVAILABLE,
    VIDEO_DIALOG_FILTER,
    VideoPlayerDialog,
    probe_video,
)
from finet.ui.unsaved import UnsavedBar, confirm_unsaved
from finet.ui.widgets import (
    PROFILE_HREF_PREFIX,
    ProfileDialog,
    nick_html,
    system_html,
)

logger = logging.getLogger("finet.servers")


def _member_label(profile: dict, is_self: bool = False) -> str:
    name = profile.get("name") or profile.get("display") or T("member_unknown")
    snpid = profile.get("snpid", "")
    text = f"{name} {snpid}".strip()
    if is_self:
        text += f" ({T('member_self')})"
    return text


def notice_text(item: Any) -> str:
    """Render one room notice in the language of the person reading it.

    A notice is a key plus arguments rather than a sentence, because it is
    broadcast to every member and written into the room's history: prose baked
    by the host would still be English in a Russian client a week later.  An
    argument whose name ends in ``_key`` is itself an i18n key, which is how the
    feature labels get reused from the admin panel.
    """
    if isinstance(item, str):
        # History written before notices were keys.
        return item
    if not isinstance(item, dict):
        return ""
    notice = item.get("notice") if isinstance(item.get("notice"), dict) else item
    key = str(notice.get("key") or "")
    if not key:
        return str(item.get("body") or "")
    args: Dict[str, Any] = {}
    for name, value in (notice.get("args") or {}).items():
        name = str(name)
        if name.endswith("_key"):
            args[name[:-4]] = T(str(value))
        else:
            args[name] = value
    return T(key, **args)


def _history_payload(server_id: str, row: Dict) -> Dict:
    """Turn a stored room message back into the payload the window renders."""
    meta = row.get("meta") if isinstance(row.get("meta"), dict) else {}
    payload = {
        "server_id": server_id,
        "kind": row.get("kind") or "text",
        "chan": meta.get("chan") or "",
        "body": row.get("body") or "",
        "sender": row.get("sender") or meta.get("sender") or "peer",
        "sender_nid": meta.get("nid") or "",
        "sender_snpid": meta.get("snpid") or "",
        "color": meta.get("color") or "",
        "n_font": meta.get("n_font") or "",
        "m_font": meta.get("m_font") or "",
        "status": meta.get("status") or "",
        "description": meta.get("description") or "",
        "gender": meta.get("gender") or "",
        "mood_color": meta.get("mood_color") or "",
        "mood_label": meta.get("mood_label") or "",
        "id": row.get("msg_id") or row.get("id") or "",
        "ts": row.get("ts") or 0,
    }
    attachment = meta.get("attachment")
    if isinstance(attachment, dict) and attachment:
        payload["attachment"] = dict(attachment)
    notice = meta.get("notice")
    if isinstance(notice, dict) and notice:
        payload["notice"] = dict(notice)
    return payload


def _export_room_chats(parent, svc, server_id: str) -> None:
    """Save the locally known transcript as plain JSON or sealed .fijson."""
    room = (getattr(svc, "active", {}) or {}).get(server_id) or {}
    history = room.get("history") or []
    if not history:
        QMessageBox.information(parent, T("export_chats"), T("export_chats_empty"))
        return
    suggested = str(Path.home() / chat_export.default_export_name(room))
    path, selected = QFileDialog.getSaveFileName(
        parent,
        T("export_chats_title"),
        suggested,
        f"{T('export_chats_json')} (*.json);;{T('export_chats_fijson')} (*.fijson)",
    )
    if not path:
        return
    suffix = Path(path).suffix.lower()
    if suffix not in (".json", ".fijson"):
        suffix = ".fijson" if "fijson" in str(selected).lower() else ".json"
        path = str(path) + suffix
    payload = chat_export.build_export(room, history)
    try:
        if suffix == ".fijson":
            password, ok = QInputDialog.getText(
                parent,
                T("export_chats_password_title"),
                T("export_chats_password"),
                QLineEdit.EchoMode.Password,
            )
            if not ok or not password:
                return
            repeat, ok = QInputDialog.getText(
                parent,
                T("export_chats_password_title"),
                T("export_chats_password_repeat"),
                QLineEdit.EchoMode.Password,
            )
            if not ok:
                return
            if password != repeat:
                QMessageBox.warning(
                    parent, T("msg_err"), T("export_chats_password_mismatch")
                )
                return
            chat_export.write_fijson(path, payload, password)
        else:
            chat_export.write_json(path, payload)
    except Exception as exc:
        logger.warning("chat export failed", exc_info=True)
        QMessageBox.warning(
            parent, T("msg_err"), T("export_chats_failed", error=str(exc))
        )
        return
    QMessageBox.information(
        parent,
        T("export_chats"),
        T("export_chats_saved", path=path, count=payload["message_count"]),
    )



def _parse_host_port(text: str, fallback_port: int = DEFAULT_TCP_PORT) -> tuple[str, int]:
    text = (text or "").strip()
    if not text:
        return "", fallback_port
    if text.startswith("[") and "]:" in text:
        host, port = text[1:].split("]:", 1)
        return host.strip(), int(port)
    if text.count(":") == 1:
        host, port = text.rsplit(":", 1)
        if port.isdigit():
            return host.strip(), int(port)
    if text.count(":") > 1:
        host, port = text.rsplit(":", 1)
        if port.isdigit():
            try:
                ipaddress.IPv6Address(host)
                return host, int(port)
            except ValueError:
                pass
    return text, fallback_port


def _split_join_input(text: str) -> tuple[str, str]:
    """Accept plain FMS or combined FMS/[IPv6]:port / FMS/host:port."""
    text = (text or "").strip()
    if not text:
        return "", ""
    for sep in (" / ", " @ ", " "):
        if sep in text:
            left, right = text.split(sep, 1)
            return left.strip(), right.strip()
    if text.startswith("FMS"):
        # FMS payload uses urlsafe base64, so '/' is a safe separator here.
        slash = text.find("/")
        if slash > 3:
            return text[:slash].strip(), text[slash + 1 :].strip()
        at = text.find("@")
        if at > 3:
            return text[:at].strip(), text[at + 1 :].strip()
    return text, ""


def _human_bytes(n: int) -> str:
    """Render a byte count for humans — uploads can now be gigabytes."""
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        return "0 B"
    if n < 0:
        return "0 B"
    step = 1024.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < step or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n = n / step
    return f"{n:.1f} TB"


class SafeLineEdit(QLineEdit):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._send_callback: Optional[Callable[[], None]] = None

    def set_send_callback(self, callback: Callable[[], None]) -> None:
        self._send_callback = callback

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        if a0 and a0.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self._send_callback:
                self._send_callback()
            a0.accept()
            return
        super().keyPressEvent(a0)


class VoiceDialog(QDialog):
    speaking_changed = pyqtSignal(bool)
    audio_captured = pyqtSignal(bytes)
    voice_ready = pyqtSignal(object, str)
    voice_signal = pyqtSignal(dict)
    joined_changed = pyqtSignal(bool)
    mic_level_changed = pyqtSignal(float, bool)
    session_state_changed = pyqtSignal(str, str)
    _voice_stats_sig = pyqtSignal(dict)

    #: Preview ticks (100 ms each) a camera is allowed to stay silent before the
    #: dialog calls it broken and turns the button back off.
    CAMERA_FRAME_GRACE_TICKS = 40

    def __init__(
        self,
        account,
        server_data,
        send_voice_event: Callable[[Dict], None],
        network,
        parent=None,
        password: str = "",
        start_camera: Optional[Callable[[int], Dict]] = None,
        stop_camera: Optional[Callable[[], None]] = None,
        watch_share: Optional[Callable[[str], None]] = None,
        channel: str = "",
    ):
        super().__init__(parent)
        self.account = account
        self.server_data = server_data
        self.send_voice_event = send_voice_event
        self.network = network
        #: The voice channel this dialog is sitting in; empty for a plain room.
        self.channel = str(channel or "")
        # The camera rides on the room's existing broadcast transport, which the
        # window owns.  The dialog only asks for it and draws what it gets back.
        self._start_camera = start_camera
        self._stop_camera = stop_camera
        self._watch_share = watch_share
        # Needed to persist the "use this device by default" choice; without it
        # the save would raise and the choice would silently not stick.
        self.password = password
        self._sessions: Dict[str, VoiceSession] = {}
        self._microphone: Optional[SharedMicrophone] = None
        self._pending_ice: Dict[str, list[object]] = {}
        self._creating_peers: set[str] = set()
        self._speaking = False
        self._participants: Dict[str, dict] = {}
        self._known_members: Dict[str, dict] = {}
        self._joined = False
        #: widget -> recipe that rebuilds its current caption from T().
        self._captions: Dict[object, Callable[[], str]] = {}
        self.speaking_changed.connect(self._on_speaking_changed)
        self.voice_ready.connect(self._on_voice_ready)
        self.voice_signal.connect(self._emit_voice_signal)
        self.mic_level_changed.connect(self._on_mic_level)
        self.session_state_changed.connect(self._on_session_state)
        self._voice_stats_sig.connect(self._on_voice_stats)
        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(2000)
        self._stats_timer.timeout.connect(self._poll_voice_stats)

        self.setWindowTitle(T("voice_window_title"))
        self.resize(540, 420)
        layout = QVBoxLayout(self)

        self.status_label = QLabel(T("connecting"))
        self.info_label = QLabel("")
        self.input_device = QComboBox()
        self.output_device = QComboBox()
        # The camera is configured here exactly like the two audio devices: it
        # is the device the screen share and the room camera will capture, so
        # picking it while sitting in the voice window is where it belongs.
        # Its list cannot be read synchronously (see DeviceProbe), so it starts
        # with a placeholder and fills in when the probe answers.
        self.camera_device = QComboBox()
        camera_probing_combo(self.camera_device)
        self._cameras: List[int] = []
        self._cameras_ready = False
        # What each picker was set to when it was filled, not what the account
        # says: a camera the user unplugged shows as "system camera" while the
        # account still pins it, and saving must not treat that as an edit.
        self._device_shown: Dict[str, Optional[int]] = {}
        self._load_audio_devices()
        self.participants = QListWidget()
        dsstyle.apply_ds_list(self.participants, 24)
        dsstyle.style_list(self.participants)
        self.btn_mute = QPushButton(T("voice_mute_mic"))
        self.btn_mute.setCheckable(True)
        self.btn_mute.clicked.connect(self._toggle_mute)
        self.btn_deafen = QPushButton(T("voice_mute_output"))
        self.btn_deafen.setCheckable(True)
        self.btn_deafen.clicked.connect(self._toggle_deafen)
        self.btn_join = QPushButton()
        self._set_join("voice_join")
        self.btn_join.clicked.connect(self._join_voice)
        self.btn_leave = QPushButton(T("voice_leave"))
        # Until this button existed, the only way out of a voice chat was to
        # close the window — and once joined, "Подключено" did nothing at all.
        self.btn_leave.setEnabled(False)
        self.btn_leave.clicked.connect(self._leave_voice)
        self.btn_reconnect = QPushButton(T("call_reconnect"))
        self.btn_reconnect.setEnabled(False)
        self.btn_reconnect.clicked.connect(self._reconnect_voice)
        self.btn_camera = QPushButton(T("voice_camera"))
        self.btn_camera.setCheckable(True)
        self.btn_camera.setToolTip(T("voice_camera_hint"))
        # A camera without a voice connection has nowhere to travel: the room's
        # broadcast rides on the same transport the voice session set up.
        self.btn_camera.setEnabled(False)
        self.btn_camera.clicked.connect(self._toggle_camera)
        #: Frames of the camera this window asked for, read — never captured —
        #: here, so opening a webcam in the room costs one device handle.
        self._camera_source = None
        self._camera_on = False
        self._preview_waited = 0
        self.cam_preview = QLabel("")
        self.cam_preview.setFixedSize(214, 120)
        self.cam_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.cam_preview.setStyleSheet(
            "background:#10151a;color:#9aa7b2;border:1px solid #2a3540;"
        )
        self.cam_preview.setVisible(False)
        self.cam_status = QLabel("")
        self.cam_status.setStyleSheet("color:#ff9100")
        self._preview_timer = QTimer(self)
        self._preview_timer.setInterval(100)
        self._preview_timer.timeout.connect(self._draw_camera_preview)
        self.participants.itemDoubleClicked.connect(self._on_participant_activated)
        # "Modif.Golosa" — a joke checkbox that turns your own microphone into a
        # giant radioactive monster for everybody in the room.
        self.btn_fx = QPushButton(T("voice_fx"))
        self.btn_fx.setCheckable(True)
        self.btn_fx.setToolTip(T("voice_fx_hint"))
        self.btn_fx.clicked.connect(self._toggle_voice_fx)

        controls = QHBoxLayout()
        controls.addWidget(self.btn_mute)
        controls.addWidget(self.btn_deafen)
        controls.addWidget(self.btn_fx)
        controls.addWidget(self.btn_camera)
        controls.addWidget(self.btn_join)
        controls.addWidget(self.btn_leave)
        controls.addWidget(self.btn_reconnect)
        controls.addStretch()

        self.lbl_voice_status = QLabel(T("voice_status_title"))
        self.quality_label = QLabel("")
        self.quality_label.setStyleSheet("font-size:11px; color:#7dd3fc;")
        self.quality_label.setVisible(False)
        self.lbl_device_in = QLabel(T("device_microphone"))
        self.lbl_device_out = QLabel(T("device_output"))
        self.lbl_device_cam = QLabel(T("device_camera"))
        self.lbl_participants = QLabel(T("voice_participants"))
        layout.addWidget(self.lbl_voice_status)
        layout.addWidget(self.status_label)
        layout.addWidget(self.quality_label)
        # "Use as default" saves the pick on the account, so the same device is
        # used by every later session — and by the screen share, which opens a
        # microphone of its own.
        self.btn_default_in = QPushButton(T("device_use_default"))
        self.btn_default_in.setToolTip(T("device_use_default_hint"))
        self.btn_default_in.clicked.connect(lambda: self._save_device("input"))
        self.btn_default_out = QPushButton(T("device_use_default"))
        self.btn_default_out.setToolTip(T("device_use_default_hint"))
        self.btn_default_out.clicked.connect(lambda: self._save_device("output"))
        self.btn_default_cam = QPushButton(T("device_use_default"))
        self.btn_default_cam.setToolTip(T("device_use_default_hint"))
        self.btn_default_cam.clicked.connect(lambda: self._save_device("camera"))
        # Pressing it before the probe answers would store the placeholder and
        # erase a camera the account already has pinned.
        self.btn_default_cam.setEnabled(False)

        device_row = QHBoxLayout()
        device_row.addWidget(self.lbl_device_in)
        device_row.addWidget(self.input_device, 1)
        device_row.addWidget(self.btn_default_in)
        device_row.addWidget(self.lbl_device_out)
        device_row.addWidget(self.output_device, 1)
        device_row.addWidget(self.btn_default_out)
        layout.addLayout(device_row)
        camera_row = QHBoxLayout()
        camera_row.addWidget(self.lbl_device_cam)
        camera_row.addWidget(self.camera_device, 1)
        camera_row.addWidget(self.btn_default_cam)
        layout.addLayout(camera_row)
        # A device moved here is only used by this session until it is saved to
        # the account; the banner says so, and its button saves every picker the
        # user actually moved (a picker the probe has not filled yet is not one
        # of them).
        self.devices_unsaved = UnsavedBar(self._save_all_devices)
        self.devices_unsaved.watch(
            self.input_device, self.output_device, self.camera_device
        )
        layout.addWidget(self.devices_unsaved)
        # What the room sees, shown to its own owner: an unlabelled checkbox
        # state is not an answer to "is my camera on right now?".
        layout.addWidget(self.cam_status)
        layout.addWidget(self.cam_preview)
        layout.addWidget(self.lbl_participants)
        layout.addWidget(self.participants, 1)
        # The ГЧ's demonstrations, right where they belong: walking into the
        # voice channel lists the running demos, and a double-click watches
        # one — the viewer opens over this window.  Nobody outside the ГЧ
        # even learns that a demonstration is running.
        self.lbl_shares = QLabel(T("voice_shares_label"))
        self.lbl_shares.setObjectName("dsCategory")
        self.share_list = QListWidget()
        dsstyle.apply_ds_list(self.share_list, 24)
        dsstyle.style_list(self.share_list)
        self.share_list.setMaximumHeight(108)
        self.share_list.itemDoubleClicked.connect(self._on_share_activated)
        self.share_list.setVisible(False)
        self.lbl_shares.setVisible(False)
        self._last_shares: dict = {}
        layout.addWidget(self.lbl_shares)
        layout.addWidget(self.share_list)
        layout.addLayout(controls)
        layout.addWidget(self.info_label)

        self._device_probe = DeviceProbe(self)
        self._device_probe.cameras_ready.connect(self._on_cameras_ready)
        self._device_probe.start()

        self._init_voice()

    # -- captions that survive a language switch ---------------------------
    @staticmethod
    def _caption(key, kwargs):
        """Build a recipe for a caption from its i18n key, or from a callable.

        A few lines compose several translations; passing a lambda keeps those
        re-renderable too instead of freezing the sentence that was drawn.
        """
        if callable(key):
            return key
        return lambda: T(key, **kwargs)

    def _remember(self, widget, render) -> None:
        self._captions[widget] = render
        widget.setText(render())

    def _set_status(self, key, **kwargs) -> None:
        self._remember(self.status_label, self._caption(key, kwargs))

    def _set_info(self, key, **kwargs) -> None:
        self._remember(self.info_label, self._caption(key, kwargs))

    def _set_join(self, key, **kwargs) -> None:
        self._remember(self.btn_join, self._caption(key, kwargs))

    def _refresh_captions(self) -> None:
        for widget, render in self._captions.items():
            widget.setText(render())

    def _on_share_activated(self, item) -> None:
        nid = str(item.data(Qt.ItemDataRole.UserRole) or "") if item else ""
        if not nid or nid == self.account.nid or self._watch_share is None:
            return
        self._watch_share(nid)

    def update_shares(self, shares: dict) -> None:
        """Fill the ГЧ's demonstration list from the room's share roster."""
        self._last_shares = dict(shares or {})
        self.share_list.clear()
        for nid, share in self._last_shares.items():
            share = share or {}
            label = "%s — %s" % (
                str(share.get("name") or T("member_unknown")),
                T("screen_pick_kind_camera")
                if str(share.get("kind") or "") == screen_svc.SHARE_CAMERA
                else T("screen_share"),
            )
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, str(nid))
            self.share_list.addItem(item)
        live = self.share_list.count() > 0
        self.share_list.setVisible(live)
        self.lbl_shares.setVisible(live)

    def retranslate(self) -> None:
        """Redraw the voice window in the newly chosen language."""
        self.setWindowTitle(T("voice_window_title"))
        for label, key in (
            (self.lbl_voice_status, "voice_status_title"),
            (self.lbl_device_in, "device_microphone"),
            (self.lbl_device_out, "device_output"),
            (self.lbl_device_cam, "device_camera"),
            (self.lbl_participants, "voice_participants"),
            (self.lbl_shares, "voice_shares_label"),
        ):
            label.setText(T(key))
        for button, key in (
            (self.btn_default_in, "device_use_default"),
            (self.btn_default_out, "device_use_default"),
            (self.btn_default_cam, "device_use_default"),
        ):
            button.setText(T(key))
            button.setToolTip(T("device_use_default_hint"))
        self.btn_fx.setText(T("voice_fx_on") if self.btn_fx.isChecked() else T("voice_fx"))
        self.btn_fx.setToolTip(T("voice_fx_hint"))
        self.btn_leave.setText(T("voice_leave"))
        self.btn_reconnect.setText(T("call_reconnect"))
        self.btn_camera.setToolTip(T("voice_camera_hint"))
        # Mute, join and camera read differently depending on their state.
        self.btn_mute.setText(
            T("voice_unmute_mic") if self.btn_mute.isChecked() else T("voice_mute_mic")
        )
        self.btn_deafen.setText(
            T("voice_enable_output") if self.btn_deafen.isChecked() else T("voice_mute_output")
        )
        self._set_camera_ui(self._camera_on)
        self._refill_device_pickers()
        self.update_shares(self._last_shares)
        # The status and info lines follow the session, not a static key, so
        # each one is redrawn from the recipe that produced it.
        self._refresh_captions()
        self._refresh_participants()
        self.devices_unsaved.retranslate()

    def _refill_device_pickers(self) -> None:
        """Rebuild the pickers because their captions are translated.

        Only the "System default (N)" row is language-dependent, and refilling
        also picks up devices plugged in since the window opened.  ``fill``
        keeps a refill from being read as an unsaved edit.
        """
        for combo, kind in ((self.input_device, "input"), (self.output_device, "output")):
            self.devices_unsaved.fill(
                combo,
                lambda c=combo, k=kind: fill_audio_combo(
                    c, k, getattr(self.account, f"{k}_device", None)
                ),
            )
            self._device_shown[kind] = selected_device(combo)
        if self._cameras_ready:
            self.devices_unsaved.fill(
                self.camera_device,
                lambda: fill_camera_combo(
                    self.camera_device, self._cameras,
                    getattr(self.account, "camera_device", None),
                ),
            )
            self._device_shown["camera"] = selected_device(self.camera_device)
        else:
            self.devices_unsaved.fill(
                self.camera_device, lambda: camera_probing_combo(self.camera_device)
            )

    def _on_cameras_ready(self, cameras: list) -> None:
        """Replace the placeholder with the cameras the probe actually found."""
        self._cameras = [int(c) for c in (cameras or [])]
        self._cameras_ready = True
        try:
            self.devices_unsaved.fill(
                self.camera_device,
                lambda: fill_camera_combo(
                    self.camera_device, self._cameras,
                    getattr(self.account, "camera_device", None),
                ),
            )
            self._device_shown["camera"] = selected_device(self.camera_device)
            self.btn_default_cam.setEnabled(True)
        except RuntimeError:
            pass  # the window was closed while the probe was running

    def _load_audio_devices(self) -> None:
        """Fill the pickers and preselect the device saved on this account."""
        for combo, kind in ((self.input_device, "input"), (self.output_device, "output")):
            current = getattr(self.account, f"{kind}_device", None)
            fill_audio_combo(combo, kind, current)
            self._device_shown[kind] = selected_device(combo)

    def _save_device(self, kind: str) -> bool:
        """Remember the picked device on the account for every future session."""
        combo = {
            "input": self.input_device,
            "output": self.output_device,
            "camera": self.camera_device,
        }[kind]
        index = selected_device(combo)
        try:
            save_default_device(self.account, self.password, kind, index)
            self._device_shown[kind] = index
            # The row's own button really did save: without this the banner
            # keeps accusing a screen whose pending change is already gone.
            self.devices_unsaved.rebaseline(combo)
        except Exception as exc:  # noqa: BLE001 - keep the choice live regardless
            logger.warning("could not persist the %s device: %s", kind, exc)
            self._set_info("device_save_failed", error=str(exc))
            return False
        label = combo.currentText()
        self._set_info("device_saved", device=label)
        for button in (self.btn_default_in, self.btn_default_out, self.btn_default_cam):
            button.setEnabled(False)
            QTimer.singleShot(
                1200,
                lambda b=button, is_cam=(button is self.btn_default_cam): (
                    b.setEnabled(True)
                    if (not sip.isdeleted(b) and (not is_cam or self._cameras_ready))
                    else None
                ),
            )
        return True

    def _save_all_devices(self) -> bool:
        """Persist the pickers the user moved: one account write each.

        The comparison is against what the picker was filled with, not against
        the account.  A camera that has been unplugged shows as "system camera"
        while the account still pins it, and the placeholder before the probe
        answers shows nothing at all — saving either of those would erase a pin
        nobody touched.
        """
        saved = True
        for kind, combo in (
            ("input", self.input_device),
            ("output", self.output_device),
            ("camera", self.camera_device),
        ):
            if kind not in self._device_shown:
                continue
            if selected_device(combo) != self._device_shown[kind]:
                saved = self._save_device(kind) and saved
        return saved

    @staticmethod
    def _device_id(combo: QComboBox):
        value = combo.currentData()
        return int(value) if isinstance(value, int) and value >= 0 else None

    def _init_voice(self) -> None:
        if not self.server_data.get("config", {}).get("voice_enabled", True):
            self._set_status("voice_disabled")
            self._set_info("voice_disabled_hint")
            self.btn_join.setEnabled(False)
            self.btn_mute.setEnabled(False)
            self.btn_deafen.setEnabled(False)
            return

        if not VOICE_ROOM_WEBRTC_AVAILABLE:
            # Degraded mode: the room UI (participants, mute, deafen, VAD
            # indicator) stays visible so the user can see the feature, but
            # audio cannot be captured/transported until the voice stack is
            # installed. Joining is blocked with a clear, actionable message.
            self._set_status("voice_missing")
            self._set_info("voice_missing_hint")
            self.btn_join.setEnabled(False)
            self._set_join("voice_join_unavailable")
            return

        self._set_status("voice_press_join")
        self._set_info("voice_hint_participants")

    def _run_async(self, coro):
        """Run a coroutine on the network loop from the GUI thread.

        Returns ``None`` when there is no live loop.  ``_loop`` stays set after
        the network thread closes it, so a plain truth check is not enough:
        ``run_coroutine_threadsafe`` then raises on the GUI thread inside a Qt
        slot, and PyQt turns that into a process abort with no traceback.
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

    def _call_soon(self, callback, *args) -> bool:
        """``call_soon_threadsafe`` that tolerates a closed loop."""
        loop = getattr(self.network, "_loop", None)
        if loop is None or loop.is_closed():
            return False
        try:
            loop.call_soon_threadsafe(callback, *args)
            return True
        except RuntimeError:
            return False

    def _join_voice(self) -> None:
        if self._joined or not self.network._loop:
            return
        self._joined = True
        self.btn_join.setEnabled(False)
        self._set_join("connecting")
        self.input_device.setEnabled(False)
        self.output_device.setEnabled(False)
        input_device = self._device_id(self.input_device)
        self._participants[self.account.nid] = {
            "nid": self.account.nid, "name": self.account.name, "snpid": self.account.snpid,
            "speaking": False, "muted": False, "deafened": False,
            "voice_fx": self.btn_fx.isChecked(), "camera": False,
        }
        self._refresh_participants()

        async def create_microphone():
            return SharedMicrophone(
                self.speaking_changed.emit,
                on_level=self.mic_level_changed.emit,
                device=input_device,
            )
        future = self._run_async(create_microphone())
        if future is None:
            self.voice_ready.emit(None, "")
            return
        def complete(f):
            try:
                self.voice_ready.emit(f.result(), "")
            except Exception as exc:
                self.voice_ready.emit(None, str(exc))
        future.add_done_callback(complete)

    def _on_voice_ready(self, microphone, error: str) -> None:
        if error or microphone is None:
            self._set_status("voice_mic_unavailable")
            # ``error`` is a device-stack message we cannot translate; keep it,
            # but remember how to redraw the fallback once a language changes.
            self._set_info(lambda: error or T("sys_could_not_open_mic"))
            self._joined = False
            self._participants.pop(self.account.nid, None)
            self._refresh_participants()
            self.btn_join.setEnabled(True)
            self._set_join("voice_join")
            self.input_device.setEnabled(True)
            self.output_device.setEnabled(True)
            return
        self._microphone = microphone
        # The checkbox may have been ticked before joining; make sure the fresh
        # capture track already carries the effect.
        if self.btn_fx.isChecked():
            self._call_soon(microphone.set_voice_effect, True)
        self.joined_changed.emit(True)
        self._set_join("voice_connected")
        self.btn_leave.setEnabled(True)
        self.btn_reconnect.setEnabled(True)
        self._stats_timer.start()
        # The camera rides on the broadcast transport this room window owns, so
        # it becomes available exactly when the voice session does.
        self.btn_camera.setEnabled(True)
        self._set_status("voice_joined_waiting")
        self._set_info("voice_mic_opened")

        self.send_voice_event(self._state_payload(speaking=False))
        for nid in self._participants:
            self._connect_peer(nid)

    def _on_mic_level(self, level: float, active: bool) -> None:
        if active:
            self._set_info("voice_detected", level=f"{level:.0f}")
        elif level < 20:
            self._set_info("voice_mic_no_signal")
        else:
            self._set_info("voice_signal_wait", level=f"{level:.0f}")

    def _on_session_state(self, peer_nid: str, state: str) -> None:
        name = self._participants.get(peer_nid, {}).get("name", peer_nid[:8])
        if state == "connected":
            self._set_status("voice_session_active", name=name)
        elif state == "receiving-audio":
            self._set_status("voice_receiving", name=name)
        elif state == "disconnected":
            self._set_status("voice_session_reconnecting", name=name)
        elif state in ("failed", "closed") or state.startswith("error:"):
            self._set_status("voice_session_failed", name=name, state=state)
            self._set_info("voice_check_devices")
            self._sessions.pop(peer_nid, None)

    def sync_members(self, members: dict) -> None:
        self._known_members = {}
        for profile in members.values():
            nid = profile.get("nid", "")
            if not nid:
                continue
            self._known_members[nid] = profile
        for nid in list(self._participants):
            if nid != self.account.nid and nid not in self._known_members:
                self._participants.pop(nid, None)
        self._refresh_participants()

    def apply_voice_event(self, payload: dict) -> None:
        sub = payload.get("sub", "state")
        nid = payload.get("nid", "")
        if not nid:
            return
        if sub == "audio":
            return
        if sub == "signal":
            if payload.get("to_nid") == self.account.nid:
                self._handle_signal(payload)
            return
        if sub == "leave":
            self._participants.pop(nid, None)
            self._refresh_participants()
            return
        if not self._joined:
            return
        if str(payload.get("chan") or "") != self.channel:
            if nid != self.account.nid and self._participants.pop(nid, None) is not None:
                self._refresh_participants()
            return
        state = self._participants.setdefault(
            nid,
            {
                "nid": nid,
                "name": payload.get("name", ""),
                "snpid": payload.get("snpid", ""),
                "speaking": False,
                "muted": False,
                "deafened": False,
                "voice_fx": False,
                "camera": False,
            },
        )
        state.update(
            {
                "name": payload.get("name", state.get("name", "")),
                "snpid": payload.get("snpid", state.get("snpid", "")),
                "speaking": bool(payload.get("speaking", False)),
                "muted": bool(payload.get("muted", False)),
                "deafened": bool(payload.get("deafened", False)),
                "voice_fx": bool(payload.get("voice_fx", state.get("voice_fx", False))),
                "camera": bool(payload.get("camera", state.get("camera", False))),
            }
        )
        self._refresh_participants()
        if nid != self.account.nid and sub == "state":
            self._connect_peer(nid)

    def _refresh_participants(self) -> None:
        self.participants.clear()
        for nid, profile in self._participants.items():
            label = _member_label(profile, is_self=nid == self.account.nid)
            label = ("🟢 " if profile.get("speaking") else "⚪ ") + label
            markers = []
            if profile.get("muted"):
                markers.append(T("voice_marker_mic_off"))
            if profile.get("deafened"):
                markers.append(T("voice_marker_sound_off"))
            if profile.get("voice_fx"):
                markers.append(T("voice_marker_fx"))
            if profile.get("camera"):
                markers.append(T("voice_marker_camera"))
            if profile.get("speaking"):
                markers.append(T("voice_marker_speaking"))
            if markers:
                label += " [" + ", ".join(markers) + "]"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, nid)
            item.setIcon(dsstyle.member_icon(
                profile.get("avatar", ""), str(profile.get("name") or nid), 24
            ))
            if profile.get("speaking"):
                item.setForeground(QColor(dsstyle.DS_GREEN))
            self.participants.addItem(item)

    def _on_speaking_changed(self, active: bool) -> None:
        self._speaking = active
        self._publish_state()

    def _on_audio_chunk(self, pcm16: bytes) -> None:
        # Deliberately no PCM/base64 server relay.  Voice media belongs on
        # WebRTC/RTP; a room is not joined until that transport is available.
        return

    def _signal_sender(self, peer_nid: str, call_id: str):
        def send(signal: dict) -> None:
            self.voice_signal.emit({
                "sub": "signal", "nid": self.account.nid, "to_nid": peer_nid,
                "call_id": call_id, "kind": signal.get("kind"),
                "sdp": signal.get("sdp", ""), "candidate": signal.get("candidate"),
            })
        return send

    def _emit_voice_signal(self, payload: dict) -> None:
        """Runs on the Qt GUI thread even when aiortc emits from asyncio."""
        self.send_voice_event(payload)

    def _connect_peer(self, peer_nid: str) -> None:
        if not self._microphone or peer_nid in self._sessions or peer_nid in self._creating_peers or peer_nid == self.account.nid or not self.network._loop:
            return
        # One deterministic offerer avoids glare when two members join together.
        if self.account.nid > peer_nid:
            return
        call_id = f"room:{self.server_data.get('id')}:{self.account.nid}:{peer_nid}"
        self._creating_peers.add(peer_nid)
        # Read the QComboBox on the Qt thread; the coroutine runs on asyncio.
        out_dev = self._device_id(self.output_device)
        async def create_offer():
            session = VoiceSession(call_id, self._signal_sender(peer_nid, call_id), True, local_track_factory=self._microphone.subscribe, output_device=out_dev, on_state=lambda s, p=peer_nid: self.session_state_changed.emit(p, s))
            self._sessions[peer_nid] = session
            await session.create_offer()
        future = self._run_async(create_offer())
        if future is None:
            self._creating_peers.discard(peer_nid)
            return
        def offer_done(f) -> None:
            self._creating_peers.discard(peer_nid)
            try:
                f.result()
            except Exception as exc:
                self._sessions.pop(peer_nid, None)
                logger.warning("WebRTC voice offer to %s failed: %s", peer_nid, exc)
        future.add_done_callback(offer_done)
        self._set_status("voice_connecting")

    def _handle_signal(self, payload: dict) -> None:
        peer_nid = payload.get("nid", "")
        kind = payload.get("kind", "")
        call_id = payload.get("call_id", "")
        if not self._microphone or not peer_nid or not call_id or not self.network._loop:
            return
        session = self._sessions.get(peer_nid)
        if kind == "call_offer":
            # Read the QComboBox on the Qt thread; the coroutine runs on asyncio.
            out_dev = self._device_id(self.output_device)
            async def offer_then_ice() -> None:
                nonlocal session
                if session is None:
                    session = VoiceSession(call_id, self._signal_sender(peer_nid, call_id), False, local_track_factory=self._microphone.subscribe, output_device=out_dev, on_state=lambda s, p=peer_nid: self.session_state_changed.emit(p, s))
                    self._sessions[peer_nid] = session
                await session.handle_offer(payload.get("sdp", ""))
                for candidate in self._pending_ice.pop(peer_nid, []):
                    await session.add_ice(candidate)
            self._run_async(offer_then_ice())
        elif session and kind == "call_answer":
            self._run_async(session.handle_answer(payload.get("sdp", "")))
        elif kind == "call_ice":
            if session:
                self._run_async(session.add_ice(payload.get("candidate")))
            else:
                waiting = self._pending_ice.setdefault(peer_nid, [])
                if len(waiting) < 128:
                    waiting.append(payload.get("candidate"))
        elif session and kind == "call_hangup":
            self._run_async(session.close(send_signal=False))
            self._sessions.pop(peer_nid, None)

    def _state_payload(self, speaking: Optional[bool] = None) -> dict:
        """One place builds the roster broadcast, so no flag is ever forgotten."""
        return {
            "sub": "state",
            "nid": self.account.nid,
            "name": self.account.name,
            "snpid": self.account.snpid,
            "chan": self.channel,
            "speaking": self._speaking if speaking is None else bool(speaking),
            "muted": self.btn_mute.isChecked(),
            "deafened": self.btn_deafen.isChecked(),
            "voice_fx": self.btn_fx.isChecked(),
            "camera": self._camera_on,
        }

    def _publish_state(self, speaking: Optional[bool] = None) -> None:
        payload = self._state_payload(speaking)
        self.apply_voice_event(payload)
        self.send_voice_event(payload)

    def _toggle_mute(self, checked: bool) -> None:
        if self._microphone:
            self._call_soon(self._microphone.set_muted, checked)
        self.btn_mute.setText(T("voice_unmute_mic") if checked else T("voice_mute_mic"))
        self._publish_state(speaking=False if checked else None)

    def _toggle_deafen(self, checked: bool) -> None:
        self._call_soon(
            lambda: [session.set_deafened(checked) for session in self._sessions.values()]
        )
        self.btn_deafen.setText(T("voice_enable_output") if checked else T("voice_mute_output"))
        self._publish_state(speaking=False if checked else None)

    def _toggle_voice_fx(self, checked: bool) -> None:
        """Flip the giant/nuclear voice modifier on the shared microphone."""
        if self._microphone:
            self._call_soon(self._microphone.set_voice_effect, checked)
        self.btn_fx.setText(T("voice_fx_on") if checked else T("voice_fx"))
        if checked:
            self._set_info(lambda: T("voice_fx_on") + " — " + T("voice_fx_hint"))
        else:
            self._set_info("voice_fx_off")
        self._publish_state()

    def set_channel(self, channel: str) -> None:
        """Move to another voice channel without leaving the voice chat."""
        channel = str(channel or "")
        if channel == self.channel:
            return
        for peer_nid, session in list(self._sessions.items()):
            self._run_async(session.close(send_signal=False))
            self.send_voice_event({"sub": "signal", "nid": self.account.nid, "to_nid": peer_nid, "call_id": session.call_id, "kind": "call_hangup"})
        self._sessions.clear()
        self._pending_ice.clear()
        self._creating_peers.clear()
        self.channel = channel
        self._participants = {
            nid: profile for nid, profile in self._participants.items() if nid == self.account.nid
        }
        self._refresh_participants()
        if self._joined:
            self._publish_state()

    def _poll_voice_stats(self) -> None:
        if not self._joined or not self._sessions:
            self.quality_label.setVisible(False)
            return
        sessions = [s for s in self._sessions.values() if s and not getattr(s, "_closed", False)]
        if not sessions:
            return

        async def gather() -> dict:
            best: dict = {"route": "—", "rtt_ms": None, "loss_pct": None}
            rtts: list[int] = []
            losses: list[float] = []
            for sess in sessions:
                st = await sess.collect_stats()
                if st.get("route") == "Relay":
                    best["route"] = "Relay"
                elif st.get("route") == "P2P" and best["route"] == "—":
                    best["route"] = "P2P"
                if st.get("rtt_ms") is not None:
                    rtts.append(int(st["rtt_ms"]))
                if st.get("loss_pct") is not None:
                    losses.append(float(st["loss_pct"]))
            if rtts:
                best["rtt_ms"] = max(rtts)
            if losses:
                best["loss_pct"] = round(max(losses), 1)
            return best

        fut = self._run_async(gather())
        if fut is not None:
            fut.add_done_callback(
                lambda f: (
                    not f.cancelled()
                    and f.exception() is None
                    and self._voice_stats_sig.emit(f.result())
                )
            )

    def _on_voice_stats(self, stats: dict) -> None:
        if not self._joined or not isinstance(stats, dict):
            self.quality_label.setVisible(False)
            return
        route = str(stats.get("route") or "—")
        rtt = f"{stats['rtt_ms']} ms" if stats.get("rtt_ms") is not None else "—"
        loss = f"{stats['loss_pct']}%" if stats.get("loss_pct") is not None else "0%"
        self.quality_label.setText(T("call_quality_line", route=route, rtt=rtt, loss=loss))
        self.quality_label.setVisible(True)

    def _reconnect_voice(self) -> None:
        if not self._joined:
            return
        self._set_status("connecting")
        for sess in list(self._sessions.values()):
            if sess and not getattr(sess, "_closed", False):
                self._run_async(sess.reconnect_ice())

    def _leave_voice(self) -> None:
        """Hang up the voice chat and leave the window usable.

        Closing the dialog was the only way out, which also threw away the room
        the user had been reading; leaving tears the mesh down and puts the Join
        button back in its place.
        """
        self._stats_timer.stop()
        self.quality_label.setVisible(False)
        self.btn_reconnect.setEnabled(False)
        self._shut_camera()
        if not self._joined:
            return
        for peer_nid, session in list(self._sessions.items()):
            self._run_async(session.close(send_signal=False))
            self.send_voice_event({"sub": "signal", "nid": self.account.nid, "to_nid": peer_nid, "call_id": session.call_id, "kind": "call_hangup"})
        self._sessions.clear()
        self._pending_ice.clear()
        microphone, self._microphone = self._microphone, None
        if microphone:
            self._call_soon(microphone.close)
        self.send_voice_event({"sub": "leave", "nid": self.account.nid})
        self._participants.pop(self.account.nid, None)
        self._joined = False
        self._speaking = False
        self.joined_changed.emit(False)
        self.btn_join.setEnabled(True)
        self._set_join("voice_join")
        self.btn_leave.setEnabled(False)
        self.btn_camera.setEnabled(False)
        self.input_device.setEnabled(True)
        self.output_device.setEnabled(True)
        self._set_status("voice_left")
        self._set_info("voice_press_join")
        self._refresh_participants()

    @property
    def camera_running(self) -> bool:
        """Whether this window believes it is broadcasting a camera."""
        return bool(self._camera_on)

    def camera_stopped(self) -> None:
        """The room ended our broadcast: make this dialog agree with it.

        Called by :class:`ServerWindow`, not by the user — the host can refuse
        the stream, and starting a demonstration takes the slot the camera held.
        Without this the button would stay lit over a black preview.
        """
        self._camera_source = None
        self._camera_on = False
        self._set_camera_ui(False)
        self.btn_camera.setChecked(False)
        self._set_info("voice_camera_off_info")
        self._publish_state()

    def _toggle_camera(self, checked: bool) -> None:
        if checked:
            self._open_camera()
        else:
            self._shut_camera(notify=True)
            self._set_info("voice_camera_off_info")

    def _open_camera(self) -> None:
        """Ask the room window to broadcast this window's camera.

        The capture and the transport are owned by :class:`ServerWindow`; this
        dialog only holds on to the frame source it gets back, so opening a
        webcam costs exactly one device handle.
        """
        if not self._joined:
            self.btn_camera.setChecked(False)
            self._set_info("voice_camera_needs_voice")
            return
        if self._start_camera is None:
            self.btn_camera.setChecked(False)
            self.btn_camera.setEnabled(False)
            self._set_info("voice_camera_failed")
            return
        index = self._device_id(self.camera_device)
        if index is None:
            index = self._cameras[0] if self._cameras else 0
        try:
            result = self._start_camera(int(index)) or {}
        except Exception as exc:  # noqa: BLE001 - a raising slot kills the process
            logger.warning("room camera could not start: %s", exc)
            result = {"ok": False, "reason": str(exc)}
        if not result.get("ok"):
            self.btn_camera.setChecked(False)
            reason = str(result.get("reason") or "")
            if reason == "busy":
                self._set_info("voice_camera_conflict")
            elif reason == "disabled":
                self._set_info("voice_camera_denied")
            else:
                self._set_info(
                    lambda: T("voice_camera_failed") + (f": {reason}" if reason else "")
                )
            return
        self._camera_source = result.get("source")
        self._camera_on = True
        self._set_camera_ui(True)
        self._set_info("voice_camera_preview")
        self._publish_state()

    def _shut_camera(self, *, notify: bool = False) -> None:
        """Stop this window's camera broadcast, if it holds one."""
        was_on = self._camera_on or self._camera_source is not None
        self._camera_source = None
        self._camera_on = False
        if was_on and self._stop_camera is not None:
            try:
                self._stop_camera()
            except Exception:  # noqa: BLE001 - the window still has to close
                logger.warning("room camera could not stop", exc_info=True)
        self._set_camera_ui(False)
        self.btn_camera.setChecked(False)
        if notify and was_on:
            self._publish_state()

    def _set_camera_ui(self, on: bool) -> None:
        """Say, in three places at once, whether the camera is running."""
        self.btn_camera.setText(T("voice_camera_on") if on else T("voice_camera"))
        self.btn_camera.setToolTip(
            T("voice_camera_on_hint") if on else T("voice_camera_hint")
        )
        self.cam_status.setText(T("voice_camera_preview") if on else "")
        self.cam_preview.setVisible(on)
        if on:
            self._preview_waited = 0
            self.cam_preview.setText(T("voice_camera_preview"))
            self._preview_timer.start()
        else:
            self._preview_timer.stop()
            self.cam_preview.clear()

    def _draw_camera_preview(self) -> None:
        """Paint the newest camera frame into the dialog, mirrored.

        Reading rather than capturing is what keeps this cheap: the grabber
        thread already fills the one-slot source.
        """
        source = self._camera_source
        if source is None:
            return
        try:
            frame = source.latest()
        except Exception:
            return
        if frame is None:
            # The grabber owns the device and reports a failed open by simply
            # never producing a frame, so a silent camera has to be given up on
            # instead of previewing a black box for the whole session.
            self._preview_waited += 1
            if self._preview_waited >= self.CAMERA_FRAME_GRACE_TICKS:
                self.btn_camera.setChecked(False)
                self._shut_camera(notify=True)
                self._set_info("voice_camera_failed")
            return
        self._preview_waited = 0
        try:
            import numpy as np

            # Self-view flips left/right because that is how a mirror works:
            # raising the right hand should look like raising the right hand.
            # The room is fed by the grabber, so it keeps receiving the unflipped
            # picture either way.
            pixmap = rgb_to_pixmap(np.asarray(frame)[:, ::-1])
        except Exception:
            self._preview_timer.stop()
            return
        if pixmap is None:
            return
        self.cam_preview.setPixmap(
            pixmap.scaled(
                self.cam_preview.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def _on_participant_activated(self, item) -> None:
        """Double-click a member to open the picture they are sending."""
        nid = str(item.data(Qt.ItemDataRole.UserRole) or "") if item else ""
        if not nid or nid == self.account.nid or self._watch_share is None:
            return
        self._watch_share(nid)

    def closeEvent(self, a0) -> None:
        if not confirm_unsaved(getattr(self, "devices_unsaved", None)):
            a0.ignore()
            return
        try:
            self._device_probe.cancel()
        except Exception:  # noqa: BLE001 - closing the window must not fail here
            pass
        self._leave_voice()
        super().closeEvent(a0)


class ServerWindow(QDialog):
    #: Emitted when the host of this room has gone away for good.  The host
    #: *is* the room, so the owner view closes it instead of leaving the member
    #: in a window that will never receive anything again.
    host_gone = pyqtSignal(str)

    #: The room the user is looking at, or "" when this window stopped having
    #: the focus.  Messages in the room in front of the user are read as they
    #: arrive, so only the others should raise an unread badge.
    foreground_changed = pyqtSignal(str)

    #: Screen-session callbacks arrive on the asyncio thread (the WebRTC
    #: session reports there).  Qt widgets may only be touched on the GUI
    #: thread, so the payloads hop through these signals instead.
    screen_state_ready = pyqtSignal(str)
    screen_pump_closed = pyqtSignal()
    media_activity_changed = pyqtSignal()

    #: Rejoin attempts (one every 10 s of silence) before the host is declared
    #: gone.  A process that dies drops the TCP link at once and is reported
    #: through ``peer_lost``; this cap covers a host whose machine simply lost
    #: power, where the socket may take minutes to notice.
    HOST_GONE_AFTER_ATTEMPTS = 6

    def __init__(self, server_data, account, network, server_service, board_service, parent=None, password: str = ""):
        super().__init__(parent)
        self.server_data = server_data
        self.account = account
        self.network = network
        self.svc = server_service
        self.boards = board_service
        # Persisting a device or GIF-key choice needs the account password.
        self.password = password
        self._host_gone = False
        self._rejoin_attempts = 0
        self._voice_dialog: Optional[VoiceDialog] = None
        self._voice_joined = False
        self._boards_hub = None
        self._pending_attach = None
        self._attachments: Dict[str, dict] = {}
        #: Stable ids of messages already in the transcript.  A rejoin replays
        #: the host's history, which used to draw the whole conversation again.
        self._rendered_msg_ids: set[str] = set()
        self._gif_picker: Optional[GifPickerDialog] = None
        self._gif_fetcher: Optional[GifFetcher] = None
        self._gif_handler: Optional[GifObjectHandler] = None
        #: Open video players.  Any number of clips can play at once, and each
        #: is a live window that must follow a language switch in place.
        self._players: list = []
        #: nid -> last known full profile.  Room snapshots are point-in-time;
        #: this keeps the card current when someone edits their status mid-room.
        self._member_profiles: Dict[str, dict] = {}
        #: A Field is a list of chats and voice channels its creator shapes; a
        #: plain Fi.Server stays one room.
        self._is_field = bool(server_data.get("field"))
        self._channel = ""
        self._voice_channel = ""
        self._chan_sig: Optional[tuple] = None

        # ── screen sharing ──────────────────────────────────────────────────
        #: Broadcaster nid -> the share record the host told us about.
        self._screen_shares: Dict[str, dict] = {}
        #: Broadcaster nid -> the tile under their nickname in the member list.
        self._share_tiles: Dict[str, ScreenThumbnail] = {}
        #: Broadcaster nid -> the clickable preview tile in the in-chat strip.
        self._strip_tiles: Dict[str, ScreenThumbnail] = {}
        self._viewer: Optional[ScreenViewerWindow] = None
        self._viewer_nid = ""
        self._pump = None
        self._grabber: Optional[Any] = None  # ScreenGrabber or CameraGrabber
        #: What *this* machine is broadcasting right now: a desktop or a webcam.
        #: Both occupy the room's single share slot per member, so one has to
        #: know about the other instead of overwriting the capture stack.
        self._share_kind = screen_svc.SHARE_SCREEN
        #: Own-stream window timer and the marker stroke counter.
        self._self_timer: Optional[QTimer] = None
        self._stroke_seq = 0
        self._screen = screen_svc.ScreenShareClient(
            nid=self.account.nid,
            name=self.account.name,
            snpid=self.account.snpid,
            run_async=self._screen_run_async,
            send_signal=self._screen_send_signal,
            on_video_track=self._on_screen_video_track,
            on_state=self._on_screen_session_state,
        )
        try:
            self.network.screen_track_ready.connect(self._on_local_screen_track)
        except Exception:
            logger.debug("screen_track_ready is unavailable on this network thread")
        # The WebRTC session reports its state and the decoder its end on the
        # asyncio thread; these signals put both on the GUI thread before a
        # QLabel is touched.
        self.screen_state_ready.connect(self._apply_screen_state)
        self.screen_pump_closed.connect(self._apply_pump_closed)

        self.resize(1000, 700)
        layout = QVBoxLayout(self)

        top = QHBoxLayout()
        self.server_info = QLabel("")
        self.server_info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.server_info.setWordWrap(True)
        self.btn_admin = QPushButton(T("admin"))
        self.btn_admin.clicked.connect(self._admin)
        self.btn_admin.setVisible(self.is_admin or self._is_creator())
        self.btn_boards = QPushButton(T("boards"))
        self.btn_boards.clicked.connect(self._open_boards)
        self.btn_voice = QPushButton(T("voice_join"))
        self.btn_voice.clicked.connect(self._toggle_voice)
        self.btn_screen = QPushButton(T("screen_share"))
        self.btn_screen.clicked.connect(self._toggle_screen_share)
        for btn in (self.btn_admin, self.btn_boards, self.btn_voice, self.btn_screen):
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setAutoDefault(False)
            btn.setDefault(False)
        top.addWidget(self.server_info, 1)
        top.addWidget(self.btn_boards)
        if not self._is_field:
            # A plain room has no voice channels, so its voice/demonstration
            # buttons stay in the header where they have always been.
            top.addWidget(self.btn_voice)
            top.addWidget(self.btn_screen)
        top.addWidget(self.btn_admin)
        layout.addLayout(top)

        # ── the ГЧ bar ────────────────────────────────────────────────────
        # Discord-like: voice and demonstration have no separate buttons on a
        # Field's header.  You click into a voice channel and the controls are
        # right there — start or watch a demonstration without leaving the ГЧ.
        self.voice_bar = QFrame()
        self.voice_bar.setObjectName("voiceBar")
        bar = QHBoxLayout(self.voice_bar)
        bar.setContentsMargins(10, 5, 10, 5)
        bar.setSpacing(8)
        self.lbl_voice_chan = QLabel()
        self.lbl_voice_chan.setObjectName("voiceBarLabel")
        bar.addWidget(self.lbl_voice_chan, 1)
        self.voice_bar.setVisible(False)
        if self._is_field:
            # Only a Field has voice channels to join from the bar.  Adding the
            # same widgets to the header first would reparent them here and the
            # buttons would silently disappear from a plain room's header.
            bar.addWidget(self.btn_screen)
            bar.addWidget(self.btn_voice)
            layout.addWidget(self.voice_bar)

        # ── live screen-share preview strip (sits above the chat, in the ГЧ) ──
        # A full-width band of clickable preview squares so anyone in the room
        # can see at a glance who is broadcasting and jump in with one click.
        self.screen_strip = QFrame()
        self.screen_strip.setFrameShape(QFrame.Shape.StyledPanel)
        self.screen_strip.setLineWidth(1)
        self.screen_strip.setVisible(False)
        self._strip_layout = QHBoxLayout(self.screen_strip)
        self._strip_layout.setContentsMargins(8, 4, 8, 4)
        self._strip_layout.setSpacing(8)
        self.lbl_screen_live = QLabel(T("screen_live"))
        strip_label = self.lbl_screen_live
        strip_label.setObjectName("screenStripLabel")
        strip_label.setStyleSheet("font-weight: bold; color: #c0392b;")
        self._strip_layout.addWidget(strip_label)
        # A trailing spacer keeps the tiles left-aligned as they come and go.
        self._strip_layout.addStretch(1)
        layout.insertWidget(1, self.screen_strip)

        body = QHBoxLayout()
        self.chat = QTextBrowser()
        self.chat.setOpenExternalLinks(False)
        self.chat.setOpenLinks(False)
        self.chat.anchorClicked.connect(self._handle_file_click)
        # GIFs are drawn by a custom text object so they actually animate;
        # if that cannot be set up, rendering silently stays static.
        self._gif_handler = GifObjectHandler(self.chat, self)
        if not self._gif_handler.register():
            self._gif_handler = None
        self.members = QListWidget()
        dsstyle.apply_ds_list(self.members, 24)
        dsstyle.style_list(self.members)
        self.members.itemDoubleClicked.connect(self._open_member_profile)
        side = QVBoxLayout()
        self.lbl_members = QLabel(T("members"))
        self.lbl_members.setObjectName("dsCategory")
        side.addWidget(self.lbl_members)
        side.addWidget(self.members, 1)
        if self._is_field:
            chan_side = QVBoxLayout()
            chan_side.setSpacing(4)
            self.lbl_chats = QLabel(T("chan_chats"))
            self.lbl_chats.setObjectName("dsCategory")
            self.btn_add_chat = QPushButton(T("chan_add_chat"))
            self.btn_add_chat.clicked.connect(lambda: self._add_channel("text"))
            chat_edit, self.btn_ren_chat, self.btn_del_chat = self._channel_edit_row(
                "text", lambda: self.chats
            )
            self.chats = QListWidget()
            dsstyle.apply_ds_list(self.chats, 24)
            dsstyle.style_list(self.chats)
            self.chats.itemClicked.connect(self._on_chat_clicked)
            self.chats.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self.chats.customContextMenuRequested.connect(
                lambda pos, widget=self.chats: self._channel_menu(widget, "text", pos)
            )
            self.lbl_voice_chans = QLabel(T("chan_voice_group"))
            self.lbl_voice_chans.setObjectName("dsCategory")
            self.btn_add_voice = QPushButton(T("chan_add_voice"))
            self.btn_add_voice.clicked.connect(lambda: self._add_channel("voice"))
            voice_edit, self.btn_ren_voice, self.btn_del_voice = self._channel_edit_row(
                "voice", lambda: self.voice_chans
            )
            self.voice_chans = QListWidget()
            dsstyle.apply_ds_list(self.voice_chans, 24)
            dsstyle.style_list(self.voice_chans)
            self.voice_chans.itemClicked.connect(self._on_voice_channel_clicked)
            self.voice_chans.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self.voice_chans.customContextMenuRequested.connect(
                lambda pos, widget=self.voice_chans: self._channel_menu(widget, "voice", pos)
            )
            chan_side.addWidget(self.lbl_chats)
            chan_side.addWidget(self.btn_add_chat)
            chan_side.addLayout(chat_edit)
            chan_side.addWidget(self.chats)
            chan_side.addWidget(self.lbl_voice_chans)
            chan_side.addWidget(self.btn_add_voice)
            chan_side.addLayout(voice_edit)
            chan_side.addWidget(self.voice_chans)
            chan_side.setStretch(3, 1)
            chan_side.setStretch(7, 1)
            self.chats.itemSelectionChanged.connect(self._update_channel_buttons)
            self.voice_chans.itemSelectionChanged.connect(self._update_channel_buttons)
            chan_box = QWidget()
            chan_box.setLayout(chan_side)
            chan_box.setFixedWidth(212)
            body.addWidget(chan_box)
        body.addWidget(self.chat, 3)
        body.addLayout(side, 1)
        layout.addLayout(body, 1)

        # One rounded composer with the actions inside it: attach, photo, video
        # and GIF are quiet round glyphs on the field's left edge, and the send
        # arrow sits in it on the right.  The word-buttons that used to occupy a
        # whole row above the input are gone, so the conversation gets that
        # space back.
        self.input = SafeLineEdit()
        self.input.setPlaceholderText(T("chat_placeholder"))
        self.input.setSendMethod = None  # type: ignore[attr-defined]
        self.input.set_send_callback(self._send)
        self.composer = Composer(self.input, actions=("attach", "photo", "video", "gif"))
        self.btn_send = self.composer.btn_send
        self.btn_send.clicked.connect(self._send)
        self.btn_attach = self.composer.action("attach")
        self.btn_attach.clicked.connect(self._attach_file)
        self.btn_photo = self.composer.action("photo")
        self.btn_photo.clicked.connect(self._attach_photo)
        self.btn_video = self.composer.action("video")
        self.btn_video.clicked.connect(self._attach_video)
        self.btn_gif = self.composer.action("gif")
        self.btn_gif.clicked.connect(self._open_gif_picker)
        for btn, key in (
            (self.btn_send, "send"),
            (self.btn_attach, "attach"),
            (self.btn_photo, "photo"),
            (self.btn_video, "video"),
            (self.btn_gif, "gif"),
        ):
            btn.setText(T(key))
        layout.addWidget(self.composer)

        # #Actions is a host-written log, not a chat.  The composer is replaced
        # by this line while that channel is selected, so there is no input to
        # type in and no attach button to press.
        self.actions_readonly = QLabel(T("actions_readonly_hint"))
        self.actions_readonly.setWordWrap(True)
        self.actions_readonly.setStyleSheet("color:#8b8f98; padding:8px 10px;")
        self.actions_readonly.setVisible(False)
        layout.addWidget(self.actions_readonly)

        # ── upload progress ─────────────────────────────────────────────────
        # Files can now be arbitrarily large, so a send can take minutes.  A
        # chat that shows nothing looks frozen, which is indistinguishable from
        # a broken transfer — hence a real progress line.
        self.upload_bar = QProgressBar()
        self.upload_bar.setRange(0, 100)
        self.upload_bar.setValue(0)
        self.upload_bar.setTextVisible(True)
        self.upload_bar.setFormat("%p%")
        self.upload_bar.setVisible(False)
        self.upload_bar.setFixedHeight(16)
        self.incoming_upload_label = QLabel("")
        self.incoming_upload_label.setWordWrap(True)
        self.incoming_upload_label.setStyleSheet(
            "background: rgba(34, 211, 238, 0.12); color: #7dd3fc; "
            "border-radius: 6px; padding: 4px 10px; font-size: 12px;"
        )
        self.incoming_upload_label.setVisible(False)
        self._incoming_upload_timer = QTimer(self)
        self._incoming_upload_timer.setSingleShot(True)
        self._incoming_upload_timer.setInterval(60_000)
        self._incoming_upload_timer.timeout.connect(lambda: self.incoming_upload_label.setVisible(False))
        layout.addWidget(self.incoming_upload_label)
        layout.addWidget(self.upload_bar)
        self._upload_connected = False
        try:
            # Progress now arrives as a queued signal from the network thread
            # (the upload loop no longer runs on the GUI thread).
            self.network.server_upload_progress.connect(self._on_upload_progress)
            self._upload_connected = True
        except Exception:  # noqa: BLE001 - progress is cosmetic, never fatal
            logger.debug("upload progress signal unavailable")

        self.svc.current_id = self.server_data["id"]
        self._refresh_channels()
        self._refresh_server_info()
        for payload in self.server_data.get("history") or []:
            if isinstance(payload, dict):
                self._render_msg(payload)
        self._show_connection_message()
        self._sync_members(self.server_data.get("members") or {})

        # ── connection watchdog ─────────────────────────────────────────────
        # A dropped TCP link used to strand the member in a silent room: the
        # window stayed open, nothing arrived, and the only way out was to
        # close it and enter the FMS code again.  Any packet from the room
        # refreshes ``_last_room_event``; when nothing has arrived for a while,
        # the client quietly re-dials the host and re-sends its join.
        self._last_room_event = time.time()
        self._reconnect_notice_shown = False
        self._conn_timer = QTimer(self)
        self._conn_timer.setInterval(10_000)
        self._conn_timer.timeout.connect(self._on_connection_tick)
        self._conn_timer.start()

        self._info_timer = QTimer(self)
        self._info_timer.setInterval(2000)
        self._info_timer.timeout.connect(self._on_info_tick)
        self._info_timer.start()

        self._roles_connected = False
        if self._is_field:
            try:
                self.network.field_roles_changed.connect(self._on_field_roles)
                self._roles_connected = True
            except Exception:
                logger.debug("field roles signal unavailable")

        #: A half-typed line is per-room state, same as the unread count.
        self._draft_loading = False
        self._draft_timer = QTimer(self)
        self._draft_timer.setSingleShot(True)
        self._draft_timer.setInterval(400)
        self._draft_timer.timeout.connect(self._save_draft)
        self.input.textChanged.connect(lambda _t: self._draft_timer.start())

    def retranslate(self) -> None:
        """Redraw the room chrome in the newly chosen language.

        Already drawn chat lines keep the language they arrived in: re-rendering
        the pane would throw away the scroll position and every animated GIF in
        it, so only the controls, the status line and the member list follow the
        language switch.
        """
        self.lbl_screen_live.setText(T("screen_live"))
        self.lbl_members.setText(T("members"))
        self.btn_admin.setText(T("admin"))
        self.btn_boards.setText(T("boards"))
        self.btn_screen.setText(T("screen_share"))
        self.btn_send.setText(T("send"))
        self.btn_attach.setText(T("attach"))
        self.btn_photo.setText(T("photo"))
        self.btn_video.setText(T("video"))
        self.btn_gif.setText(T("gif"))
        self.composer.retranslate()
        self.input.setPlaceholderText(T("chat_placeholder"))
        self.actions_readonly.setText(T("actions_readonly_hint"))
        # The voice button reads "join" or "leave" depending on the session.
        self.btn_voice.setText(T("voice_leave") if self._voice_joined else T("voice_join"))
        self._update_voice_bar()
        if self._is_field:
            self.lbl_chats.setText(T("chan_chats"))
            self.lbl_voice_chans.setText(T("chan_voice_group"))
            self.btn_add_chat.setText(T("chan_add_chat"))
            self.btn_add_voice.setText(T("chan_add_voice"))
            for btn, key in (
                (getattr(self, "btn_ren_chat", None), "chan_rename"),
                (getattr(self, "btn_del_chat", None), "chan_delete"),
                (getattr(self, "btn_ren_voice", None), "chan_rename"),
                (getattr(self, "btn_del_voice", None), "chan_delete"),
            ):
                if btn is not None:
                    btn.setText(T(key))
            self._chan_sig = None
            self._refresh_channels()
        self._refresh_server_info()
        self._sync_members(self.server_data.get("members") or {})
        if self._boards_hub is not None:
            self._boards_hub.retranslate()
        if self._voice_dialog is not None:
            self._voice_dialog.retranslate()
        if self._viewer is not None:
            self._viewer.retranslate()
        if self._gif_picker is not None:
            self._gif_picker.retranslate()
        for player in list(self._players):
            player.retranslate()
        # Share tiles carry a translated placeholder, tooltip and viewer count.
        for tile in list(self._share_tiles.values()) + list(self._strip_tiles.values()):
            tile.retranslate()

    @property
    def is_admin(self) -> bool:
        return bool(self.server_data.get("is_host", False))

    @is_admin.setter
    def is_admin(self, value: bool) -> None:
        self.server_data["is_host"] = bool(value)

    @property
    def sid(self) -> str:
        return str(self.server_data.get("id") or "")

    def _save_draft(self) -> None:
        """Persist the input line after a pause in typing."""
        self._draft_timer.stop()
        if self._draft_loading or not self.sid:
            return
        if getattr(self.network, "_loop", None) is None:
            return
        self.network.submit(
            {
                "op": "save_chat_state",
                "chat_id": self.svc.room_chat_id(self.sid),
                "draft": str(self.input.text() or ""),
            }
        )

    def load_draft(self, text: str) -> None:
        """Put back what the user was typing in this room.

        The guard matters: ``setText`` fires ``textChanged``, and without it the
        window would immediately re-save its own restored draft and, worse,
        report the room as having unsaved input every time it opened.
        """
        if not text:
            return
        self._draft_timer.stop()
        self._draft_loading = True
        try:
            self.input.setText(text)
        finally:
            self._draft_loading = False

    def _report_foreground(self) -> None:
        """Tell the room list whether this room is the one being looked at."""
        active = bool(self.sid) and self.isVisible() and self.isActiveWindow()
        self.foreground_changed.emit(self.sid if active else "")

    def showEvent(self, a0) -> None:
        super().showEvent(a0)
        if not self._upload_connected:
            try:
                self.network.server_upload_progress.connect(self._on_upload_progress)
                self._upload_connected = True
            except Exception:
                pass
        if not self._conn_timer.isActive():
            self._conn_timer.start()
        if not self._info_timer.isActive():
            self._info_timer.start()
        self._report_foreground()

    def changeEvent(self, a0) -> None:
        if a0 is not None and a0.type() == QEvent.Type.ActivationChange:
            self._report_foreground()
        super().changeEvent(a0)

    def closeEvent(self, a0) -> None:
        """Release the screen and the viewer when the room window closes.

        A capture that outlives its window keeps grabbing the user's screen and
        keeps the "you are sharing" indicator on, which is exactly the kind of
        thing that makes people distrust the feature.
        """
        try:
            timer, self._self_timer = self._self_timer, None
            if timer is not None:
                timer.stop()
                timer.deleteLater()
            if self._screen.broadcasting or self._grabber is not None:
                self._stop_screen_share()
            self._close_viewer()
            for tile in self._strip_tiles.values():
                tile.setParent(None)
                tile.deleteLater()
            self._strip_tiles.clear()
        except Exception:
            logger.debug("Screen teardown on close failed", exc_info=True)
        try:
            if self._voice_dialog is not None and not sip.isdeleted(self._voice_dialog):
                self._voice_dialog.close()
        except Exception:
            logger.debug("Voice dialog teardown on close failed", exc_info=True)
        self.media_activity_changed.emit()
        for dlg_attr in ("_boards_hub", "_gif_picker"):
            dlg = getattr(self, dlg_attr, None)
            if dlg is not None and not sip.isdeleted(dlg):
                try:
                    dlg.close()
                except Exception:
                    pass
        if self._upload_connected:
            try:
                self.network.server_upload_progress.disconnect(self._on_upload_progress)
            except Exception:  # noqa: BLE001 - never block closing the window
                logger.debug("progress signal disconnect failed", exc_info=True)
            self._upload_connected = False
        if self._roles_connected:
            try:
                self.network.field_roles_changed.disconnect(self._on_field_roles)
            except Exception:
                logger.debug("field roles signal disconnect failed", exc_info=True)
            self._roles_connected = False
        for tmr_attr in ("_conn_timer", "_info_timer"):
            try:
                getattr(self, tmr_attr).stop()
            except Exception:
                pass
        # Stop every animated GIF movie this window started; a QMovie left
        # running after the window closed kept decoding and repainting into a
        # destroyed viewport.
        try:
            if self._gif_handler is not None:
                self._gif_handler.clear()
        except Exception:
            logger.debug("GIF handler teardown failed", exc_info=True)
        try:
            self._save_draft()
        except Exception:
            logger.debug("room draft save failed", exc_info=True)
        self.foreground_changed.emit("")
        super().closeEvent(a0)

    # ── upload progress ─────────────────────────────────────────────────────
    def _on_upload_progress(self, info: Dict[str, Any]) -> None:
        """Show how far a chunked upload has got.

        Listeners are global to the service, so ignore transfers belonging to
        another room that happens to be open at the same time.
        """
        try:
            if str(info.get("server_id") or "") != str(self.server_data.get("id") or ""):
                return
            total = max(1, int(info.get("total") or 1))
            index = min(total, max(0, int(info.get("index") or 0)))
            self.upload_bar.setVisible(True)
            self.upload_bar.setRange(0, total)
            self.upload_bar.setValue(index)
            name = str(info.get("name") or "file")
            if info.get("done"):
                if info.get("truncated"):
                    self.upload_bar.setFormat(
                        f"{name} — {_human_bytes(int(info.get('sent') or 0))} / "
                        f"{_human_bytes(int(info.get('size') or 0))} ({T('upload_truncated')})"
                    )
                else:
                    self.upload_bar.setFormat(f"{name} — {T('upload_done')}")
                # Let the finished state be read before it disappears.
                QTimer.singleShot(2500, self._hide_upload_bar)
            else:
                self.upload_bar.setFormat(
                    f"{name} — {_human_bytes(int(info.get('sent') or 0))} / "
                    f"{_human_bytes(int(info.get('size') or 0))}  (%p%)"
                )
        except Exception:  # noqa: BLE001 - progress must never break a send
            logger.debug("upload progress update failed", exc_info=True)

    def _hide_upload_bar(self) -> None:
        try:
            self.upload_bar.setVisible(False)
            self.upload_bar.setValue(0)
            self.upload_bar.setFormat("%p%")
        except Exception:  # noqa: BLE001 - the window may already be gone
            pass

    def _participant_count(self) -> int:
        """How many people are in this room, counted the same way on both sides.

        The roster arrives from the host and already contains the host, so the
        member's copy is a complete count; ``node.server_members`` would only
        exist for the host.
        """
        return len(self.server_data.get("members") or {})

    def _connection_state_text(self) -> str:
        """One word for "is this room's link alive right now?"."""
        if self._host_gone:
            return T("state_host_gone")
        if self.is_admin:
            return T("state_hosting")
        if self._reconnect_notice_shown:
            return T("state_reconnecting")
        if time.time() - float(self._last_room_event or 0.0) > 45.0:
            # Silence is what the rejoin loop reacts to; say so here too, rather
            # than promising "connected" while it is being retried.
            return T("state_reconnecting")
        return T("state_connected")

    def _field_creator(self) -> str:
        creator = (self.server_data.get("field") or {}).get("creator") or {}
        return str(creator.get("nid") or "")

    def _is_creator(self) -> bool:
        return self._is_field and self._field_creator() == str(self.account.nid)

    def _is_room_admin(self, cfg: Optional[dict] = None) -> bool:
        """Host, Field creator or a moderator — the same rule the service uses.

        ``#Actions`` hidden to non-administrators must stay visible to a
        moderator, otherwise the sidebar would hide a channel they may post in.
        """
        cfg = cfg if isinstance(cfg, dict) else (self.server_data.get("config") or {})
        if self.is_admin or self._is_creator():
            return True
        snpid = str(getattr(self.account, "snpid", "") or "")
        return bool(snpid) and snpid in (cfg.get("moderators") or {})

    def _select_room(self) -> str:
        sid = str(self.server_data.get("id") or "")
        if sid and sid in getattr(self.svc, "active", {}):
            self.svc.current_id = sid
        return sid

    def _caretaker_name(self) -> str:
        """Who is looking after the room while its creator is away."""
        members = self.server_data.get("members") or {}
        profile = members.get(str(self.server_data.get("host_peer") or "")) or {}
        name = str(profile.get("name") or "")
        if not name:
            cached = self._member_profiles.get(str(profile.get("nid") or "")) or {}
            name = str(cached.get("name") or "")
        if not name:
            name = str((self.server_data.get("field") or {}).get("caretaker_name") or "")
        return name or T("info_unknown")

    def _on_field_roles(self, roles: dict) -> None:
        if not self._is_field or not isinstance(roles, dict):
            return
        sid = str(self.server_data.get("id") or "")
        info = roles.get(sid)
        if not isinstance(info, dict):
            return
        cname = str(info.get("caretaker_name") or "")
        if cname:
            (self.server_data.setdefault("field", {}))["caretaker_name"] = cname
        self._refresh_server_info()

    def _field_role_text(self) -> str:
        if self._is_creator():
            return T("fields_creator_you")
        if self.server_data.get("is_host"):
            return T("fields_caretaker_you")
        return f"{T('fields_role_caretaker')}: {self._caretaker_name()}"

    def _channel_label(self, chan: dict) -> str:
        name = str(chan.get("name") or "")
        if name:
            return name
        return T("chan_voice") if chan.get("kind") == "voice" else T("chan_general")

    def _refresh_channels(self) -> None:
        """Redraw the two channel lists from the host's config.

        The list is host-authoritative, so a caretaker handover or a channel the
        creator added elsewhere arrives as an ``admin`` config and lands here.
        """
        if not self._is_field:
            return
        cfg = self.server_data.get("config") or {}
        room_admin = self._is_room_admin(cfg)
        channels = srv_proto.visible_channels(cfg, is_admin=room_admin)
        creator = self._is_creator()
        sig = (room_admin, creator, tuple((c["id"], c["kind"], c["name"]) for c in channels),
               self._channel, self._voice_channel)
        if sig == self._chan_sig:
            return
        self._chan_sig = sig
        # The buttons stay visible for everyone in the room: the service is
        # what refuses a non-creator, and hiding the tools hid them from the
        # creator too (a window whose role bookkeeping is behind would show an
        # empty sidebar with no way back).
        self.btn_add_chat.setVisible(True)
        self.btn_add_voice.setVisible(True)
        texts = [c for c in channels if c["kind"] == "text"]
        voices = [c for c in channels if c["kind"] == "voice"]
        text_ids = [c["id"] for c in texts]
        voice_ids = [c["id"] for c in voices]
        was_open = self._channel
        if self._channel not in text_ids:
            self._channel = text_ids[0] if text_ids else ""
        if self._voice_channel not in voice_ids:
            self._voice_channel = voice_ids[0] if voice_ids else ""
        if self._channel != was_open:
            self._rerender_chat()
        for widget, rows, current in (
            (self.chats, texts, self._channel),
            (self.voice_chans, voices, self._voice_channel),
        ):
            widget.blockSignals(True)
            widget.clear()
            for chan in rows:
                item = QListWidgetItem(self._channel_label(chan))
                item.setData(Qt.ItemDataRole.UserRole, chan["id"])
                widget.addItem(item)
                if chan["id"] == current:
                    widget.setCurrentItem(item)
            widget.blockSignals(False)
        # After the fill: the lists set their current item with signals
        # blocked, so the edit buttons are armed here rather than by a signal.
        self._update_channel_buttons()
        # The voice bar names the selected voice channel and carries the join
        # button.  A Field starts with a voice channel selected, so the bar must
        # be on screen from the first paint — hiding it until the user has
        # already joined made the ГЧ look absent from the room.
        self._update_voice_bar()
        self._sync_actions_mode()

    def _msg_channel(self, payload: dict) -> str:
        if not self._is_field:
            return ""
        return str(payload.get("chan") or "") or srv_proto.default_text_channel(
            self.server_data.get("config") or {}
        )

    def _rerender_chat(self) -> None:
        """Draw the current channel's transcript from the room history."""
        if self._gif_handler is not None:
            self._gif_handler.clear()
        self.chat.clear()
        self._rendered_msg_ids.clear()
        self._attachments.clear()
        for payload in self.server_data.get("history") or []:
            if isinstance(payload, dict):
                self._render_msg(payload)

    def _on_chat_clicked(self, item: QListWidgetItem) -> None:
        self._switch_chat(str(item.data(Qt.ItemDataRole.UserRole) or ""))

    def _switch_chat(self, cid: str) -> None:
        if not cid or cid == self._channel:
            return
        self._channel = cid
        self._chan_sig = None
        self._rerender_chat()
        self._refresh_channels()

    def _actions_open(self) -> bool:
        return bool(self._is_field and self._channel == srv_proto.ACTIONS_CHANNEL)

    def _sync_actions_mode(self) -> None:
        """Swap the composer for the read-only note on the #Actions channel."""
        readonly = self._actions_open()
        self.composer.setVisible(not readonly)
        self.actions_readonly.setVisible(readonly)
        if readonly:
            self.input.clear()
            if self._pending_attach:
                self._pending_attach = None
                self._reset_attach_buttons()

    def _on_voice_channel_clicked(self, item: QListWidgetItem) -> None:
        cid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not cid:
            return
        same = cid == self._voice_channel
        self._voice_channel = cid
        self._chan_sig = None
        self._refresh_channels()
        self._update_voice_bar()
        if self._voice_dialog is not None:
            if not same:
                self._voice_dialog.set_channel(cid)
        elif not same or not self._voice_joined:
            self._toggle_voice()

    def _channel_edit_row(self, kind: str, list_of):
        """The rename/delete pair that acts on the selected channel.

        Two small word buttons under the create button: the creator's channel
        tools must be *visible* — a context menu alone reads as "there are
        none".  Permission stays with the service, so a caretaker who presses
        one gets the same honest refusal as before.
        """
        row = QHBoxLayout()
        row.setSpacing(4)
        ren = QPushButton(T("chan_rename"))
        dele = QPushButton(T("chan_delete"))
        for btn in (ren, dele):
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setAutoDefault(False)
            btn.setDefault(False)
        ren.clicked.connect(lambda: self._edit_channel(kind, list_of(), "rename"))
        dele.clicked.connect(lambda: self._edit_channel(kind, list_of(), "delete"))
        row.addWidget(ren)
        row.addWidget(dele)
        row.setStretch(0, 3)
        row.setStretch(1, 2)
        return row, ren, dele

    def _edit_channel(self, kind: str, widget, op: str) -> None:
        item = widget.currentItem() if widget is not None else None
        cid = str(item.data(Qt.ItemDataRole.UserRole) or "") if item is not None else ""
        if not cid:
            return
        if op == "rename":
            self._rename_channel(kind, cid)
        else:
            self._delete_channel(kind, cid)

    def _update_channel_buttons(self) -> None:
        for name, btn_name, dele_name in (
            ("chats", "btn_ren_chat", "btn_del_chat"),
            ("voice_chans", "btn_ren_voice", "btn_del_voice"),
        ):
            lst = getattr(self, name, None)
            if lst is None:
                continue
            sel = lst.currentItem() is not None
            ren = getattr(self, btn_name, None)
            dele = getattr(self, dele_name, None)
            if ren is not None:
                ren.setEnabled(sel)
            if dele is not None:
                dele.setEnabled(sel)

    def _add_channel(self, kind: str) -> None:
        if not self._is_creator():
            QMessageBox.warning(self, T("msg_err"), T("chan_creator_only"))
            return
        name, ok = QInputDialog.getText(self, T("chan_new_title"), T("chan_name_label"))
        if not ok or not str(name).strip():
            return
        made = self.svc.add_channel(str(name).strip(), kind, server_id=self._select_room())
        if not made:
            QMessageBox.warning(self, T("msg_err"), T("chan_creator_only"))
            return
        self._chan_sig = None
        self._refresh_channels()
        if self.server_data.get("is_host"):
            self._rerender_chat()

    def _channel_menu(self, widget: QListWidget, kind: str, pos) -> None:
        """Right-click on a channel: the creator's tools, Discord-style.

        A member sees the same menu, with the owner-only rows left out — that
        reads better than a greyed-out "Delete" nobody can use.
        """
        if not self._is_field or not self._is_creator():
            return
        item = widget.itemAt(pos)
        if item is None:
            return
        cid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if not cid:
            return
        menu = QMenu(self)
        menu.addAction(T("chan_rename"), lambda: self._rename_channel(kind, cid))
        menu.addAction(T("chan_delete"), lambda: self._delete_channel(kind, cid))
        menu.addSeparator()
        menu.addAction(
            T("chan_add_chat") if kind == "text" else T("chan_add_voice"),
            lambda: self._add_channel(kind),
        )
        menu.exec(widget.mapToGlobal(pos))

    def _rename_channel(self, kind: str, cid: str) -> None:
        chan = srv_proto.channel_by_id(self.server_data.get("config") or {}, cid) or {}
        current = self._channel_label(chan)
        name, ok = QInputDialog.getText(
            self, T("chan_rename_title"), T("chan_name_label"), text=current
        )
        label = str(name or "").strip()
        if not ok or not label or label == current:
            return
        if not self.svc.rename_channel(cid, label, server_id=self._select_room()):
            QMessageBox.warning(self, T("msg_err"), T("chan_creator_only"))
            return
        self._chan_sig = None
        self._refresh_channels()

    def _delete_channel(self, kind: str, cid: str) -> None:
        if cid in srv_proto.CHANNEL_LOCKED:
            QMessageBox.information(self, T("chan_delete"), T("chan_locked"))
            return
        chan = srv_proto.channel_by_id(self.server_data.get("config") or {}, cid) or {}
        answer = QMessageBox.question(
            self,
            T("chan_delete"),
            T("chan_delete_confirm", name=self._channel_label(chan)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if not self.svc.delete_channel(cid, server_id=self._select_room()):
            QMessageBox.warning(self, T("msg_err"), T("chan_creator_only"))
            return
        # The open channel may be the one that just went away; ``_refresh_channels``
        # falls back to the first channel of that kind and re-renders.
        self._chan_sig = None
        self._refresh_channels()

    def _sync_composer(self) -> None:
        """Match the composer's actions to what this room actually allows.

        A host can turn photos, video, GIFs or files off for the room; the
        matching glyph then leaves the field instead of opening a picker whose
        result the host would drop.
        """
        cfg = self.server_data.get("config") or {}
        for name, key in (
            ("attach", "files_enabled"),
            ("photo", "photos_enabled"),
            ("video", "videos_enabled"),
            ("gif", "gifs_enabled"),
        ):
            self.composer.set_action_visible(name, bool(cfg.get(key, True)))

    def _on_info_tick(self) -> None:
        """Two seconds: the role, the channel list and the status line.

        A Field's host is elected from live heartbeats, so the answer changes
        without any packet addressed to this window; recomputing it locally is
        what keeps «создатель / смотритель» honest while the tab is closed.
        """
        if self._is_field:
            self.network.submit({"op": "refresh_fields", "force": False})
            self._refresh_channels()
        self._sync_composer()
        self._refresh_server_info()

    def _refresh_server_info(self) -> None:
        """The room's status line — and who is allowed to read what.

        A guest sees only the FMS code, because the addresses, the port and the
        participant list describe the *host's* machine, not the room the guest
        joined; the host can also switch that last piece off for everyone.
        """
        cfg = self.server_data.get("config") or {}
        code = str(self.server_data.get("join_code") or "")
        is_field = bool(self.server_data.get("field"))
        hosting = bool(self.server_data.get("is_host"))
        parts: List[str] = []
        if is_field:
            parts.append(self._field_role_text())
            if not self._is_creator():
                creator = (self.server_data.get("field") or {}).get("creator") or {}
                if creator.get("name"):
                    parts.append(T("fields_creator", name=creator["name"]))
        if self.is_admin or (is_field and hosting):
            # A Field has no join code and nobody owns it; the useful part of
            # this line is who is online right now.
            if not is_field:
                parts.append(f"FMS: {code or T('info_none')}")
                parts.append(
                    f"{T('info_ipv4')}: {self.server_data.get('ipv4') or T('info_unknown')}"
                )
                parts.append(
                    f"{T('info_ipv6')}: {self.server_data.get('ipv6') or T('info_none')}"
                )
            parts.append(f"{T('info_state')}: {self._connection_state_text()}")
            parts.append(f"{T('info_members')}: {self._participant_count()}")
        elif code and bool(cfg.get("guests_see_fms", True)):
            parts.append(f"FMS: {code}")
        self.server_info.setText("  |  ".join(parts))
        self.server_info.setVisible(bool(parts))
        self.btn_admin.setVisible(self.is_admin or self._is_creator())
        if self._boards_hub is not None:
            self._boards_hub.set_admin(self.is_admin)
        brand = T("tab_fields") if is_field else "Fi.Server"
        self.setWindowTitle(f"{brand} — {self.server_data.get('name') or T('server_unnamed')}")

    def _show_connection_message(self) -> None:
        if self.is_admin:
            self.chat.append(
                system_html(
                    T("sys_server_created")
                )
            )
        else:
            self.chat.append(system_html(T("sys_server_connected")))
        self._upsert_member(
            {
                "nid": self.account.nid,
                "name": self.account.name,
                "snpid": self.account.snpid,
            }
        )

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        if a0 and a0.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._send()
            a0.accept()
            return
        super().keyPressEvent(a0)

    def _admin(self) -> None:
        sid = self._select_room()
        if self.is_admin:
            dlg = AdminPanel(self.svc, self, server_id=sid)
        elif self._is_creator():
            dlg = FieldAdminPanel(self.svc, sid, self)
        else:
            return
        if dlg.exec():
            self.server_data.update(self.svc.current_data)
            self._refresh_server_info()
            if self._boards_hub:
                self._boards_hub.set_admin(self.is_admin)
                self._boards_hub.set_server_config(self.server_data.get("config", {}))

    def _open_boards(self) -> None:
        if self._boards_hub is not None:
            # The hub shares the live boards dict, so re-showing it is enough.
            # Building a second one would orphan the first: it stayed visible
            # but stopped receiving board updates and retranslations.
            self._boards_hub.set_admin(self.is_admin)
            self._boards_hub.set_server_config(self.server_data.get("config", {}))
            self._boards_hub.show()
            self._boards_hub.raise_()
            self._boards_hub.activateWindow()
            return
        sid = self._select_room()
        boards = self.server_data.setdefault("boards", {})
        self._boards_hub = BoardsHubDialog(sid, boards, self.boards, self.account, self)
        self._boards_hub.set_admin(self.is_admin)
        self._boards_hub.set_server_config(self.server_data.get("config", {}))
        self._boards_hub.show()

    def _send_voice_event(self, payload: Dict) -> None:
        sid = self.server_data["id"]
        packet = srv_proto.make_server_packet("voice", {"server_id": sid, **payload})
        if self.server_data.get("is_host"):
            self.network.submit({"op": "relay_server", "server_id": sid, "packet": packet})
            self._apply_voice_payload(packet["payload"])
        else:
            self.network.submit({"op": "send_peer", "peer_id": self.server_data.get("host_peer", ""), "packet": packet})

    def _toggle_voice(self) -> None:
        if not self.server_data.get("config", {}).get("voice_enabled", True):
            QMessageBox.warning(self, T("msg_err"), T("voice_disabled"))
            return
        if self._voice_dialog is None:
            try:
                self._voice_dialog = VoiceDialog(
                    self.account,
                    self.server_data,
                    self._send_voice_event,
                    self.network,
                    self,
                    password=self.password,
                    start_camera=self._start_room_camera,
                    stop_camera=self._stop_room_camera,
                    watch_share=self._watch_share,
                    channel=self._voice_channel,
                )
            except Exception as exc:
                logger.exception("Voice dialog failed to open")
                QMessageBox.warning(self, T("msg_err"), T("voice_failed_open", error=exc))
                self._voice_dialog = None
                self.btn_voice.setText(T("voice_join"))
                return
            self._voice_dialog.finished.connect(self._on_voice_closed)
            self._voice_dialog.joined_changed.connect(self._on_voice_joined)
            self._voice_dialog.sync_members(self.server_data.get("members") or {})
            self._voice_dialog.update_shares(self._screen_shares)
            self._voice_dialog.show()
            self._voice_joined = False
            self.btn_voice.setText(T("voice_join"))
            if VOICE_ROOM_WEBRTC_AVAILABLE:
                self.chat.append(system_html(T("sys_voice_dialog_open")))
            else:
                self.chat.append(system_html(f"{T('voice_limited_open')} {T('voice_missing_hint')}"))
            self._update_voice_bar()
        else:
            self._voice_dialog.close()

    def _on_voice_joined(self, joined: bool) -> None:
        self._voice_joined = bool(joined)
        self.btn_voice.setText(T("voice_leave") if joined else T("voice_join"))
        self._update_voice_bar()
        self.media_activity_changed.emit()

    def _on_voice_closed(self, *_args) -> None:
        self._voice_dialog = None
        self._voice_joined = False
        self.btn_voice.setText(T("voice_join"))
        self._update_voice_bar()
        self.chat.append(system_html(T("sys_voice_closed")))
        self.media_activity_changed.emit()

    def media_state(self) -> Dict[str, Any]:
        dlg = self._voice_dialog
        muted = False
        if dlg is not None and not sip.isdeleted(dlg):
            muted = bool(getattr(dlg, "_muted", False))
        sharing = bool(self._grabber is not None or getattr(self._screen, "broadcasting", False))
        return {
            "server_id": str(self.server_data.get("id") or ""),
            "room_name": str(self.server_data.get("name") or ""),
            "in_voice": bool(self._voice_joined),
            "sharing": sharing,
            "share_kind": str(self._share_kind),
            "muted": muted,
        }

    def focus_media(self) -> None:
        if not sip.isdeleted(self):
            self.show()
            self.raise_()
            self.activateWindow()
        dlg = self._voice_dialog
        if dlg is not None and not sip.isdeleted(dlg) and dlg.isVisible():
            dlg.raise_()

    def toggle_voice_mute(self) -> None:
        dlg = self._voice_dialog
        if dlg is not None and not sip.isdeleted(dlg):
            btn = getattr(dlg, "btn_mute", None)
            if btn is not None:
                btn.toggle()
                self.media_activity_changed.emit()

    def stop_media_share(self) -> None:
        if self._grabber is not None or getattr(self._screen, "broadcasting", False):
            self._stop_screen_share()

    def leave_voice_room(self) -> None:
        self.stop_media_share()
        dlg = self._voice_dialog
        if dlg is not None and not sip.isdeleted(dlg):
            dlg._leave_voice()
        self._voice_joined = False
        self.media_activity_changed.emit()

    def _update_voice_bar(self) -> None:
        """Show the Field's voice surface: channel name and the join/leave button.

        The bar is visible as soon as the room has a selected voice channel, not
        only after joining.  A Field otherwise looked like it had no ГЧ at all:
        the header buttons live in this bar, and the bar used to stay hidden
        until the user had already found and clicked the voice channel.  The
        demonstration button appears only once the user is actually in voice —
        before that it could only answer with "join the voice channel first".
        """
        bar = getattr(self, "voice_bar", None)
        if bar is None or not self._is_field:
            # Plain rooms keep their header buttons; the bar exists there but
            # never enters a layout, so it must never be shown.
            return
        in_voice = self._voice_dialog is not None or self._voice_joined
        visible = in_voice or bool(self._voice_channel)
        bar.setVisible(visible)
        if not visible:
            return
        self.btn_screen.setVisible(in_voice)
        name = ""
        chans = getattr(self, "voice_chans", None)
        for i in range(chans.count() if chans is not None else 0):
            item = chans.item(i)
            if str(item.data(Qt.ItemDataRole.UserRole) or "") == self._voice_channel:
                name = item.text()
                break
        self.lbl_voice_chan.setText(T("voice_bar_chan", name=name or T("chan_voice")))

    # ── screen sharing ───────────────────────────────────────────────────────
    def _screen_run_async(self, coro):
        """Run a coroutine on the network loop, from the GUI thread.

        Returns a future, or None when there is no loop to run it on — which
        happens during shutdown, and must not raise out of a Qt slot.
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

    def _screen_host_nid(self) -> str:
        """The host's Fi.nID, read from the roster rather than guessed.

        The roster is keyed by peer id and the join code names the host's peer
        id, so the host's nid is whatever profile sits behind that key.
        """
        members = self.server_data.get("members") or {}
        host_peer = str(self.server_data.get("host_peer") or "")
        return str((members.get(host_peer) or {}).get("nid") or "")

    def _screen_send_signal(self, payload: Dict) -> None:
        """Route a WebRTC signal.  The host is the only media peer there is."""
        sid = self.server_data["id"]
        packet = srv_proto.make_server_packet("voice", {"server_id": sid, **payload})
        self.network.submit(
            {
                "op": "send_peer",
                "peer_id": self.server_data.get("host_peer", ""),
                "packet": packet,
            }
        )

    def _screen_send_control(self, op: str, **extra) -> None:
        sid = self.server_data["id"]
        payload = {"server_id": sid, "sub": "screen", "op": op, "nid": self.account.nid, **extra}
        packet = srv_proto.make_server_packet("voice", payload)
        if self.server_data.get("is_host"):
            # The host relays it so members hear about the change; it acts on
            # the local path itself and never needs to process its own packet.
            self.network.submit({"op": "relay_server", "server_id": sid, "packet": packet})
        else:
            self.network.submit(
                {
                    "op": "send_peer",
                    "peer_id": self.server_data.get("host_peer", ""),
                    "packet": packet,
                }
            )

    def _toggle_screen_share(self) -> None:
        # A raising slot aborts the whole PyQt6 process, and this path talks to
        # webcam drivers, WASAPI and aiortc.  Report it instead of dying.
        try:
            if self._screen.broadcasting or self._grabber is not None:
                self._stop_screen_share()
            else:
                self._start_screen_share()
        except Exception as exc:
            logger.exception("screen share toggle failed")
            self._grabber = None
            try:
                self.btn_screen.setText(T("screen_share"))
                QMessageBox.warning(
                    self,
                    T("msg_err"),
                    f"{T('screen_capture_unavailable')}\n\n{exc}",
                )
            except Exception:
                pass

    def _start_screen_share(self) -> None:
        if not screen_mod.screen_capture_available():
            QMessageBox.warning(self, T("msg_err"), T("screen_capture_unavailable"))
            return
        if self._is_field and not (self._voice_joined or self._voice_dialog is not None):
            # The honest local answer to the host's gate: in a Field the
            # demonstration is started from inside the ГЧ.
            QMessageBox.warning(self, T("msg_err"), T("screen_denied_not_in_voice"))
            return
        if self._share_kind == screen_svc.SHARE_CAMERA and (
            self._grabber is not None or self._screen.broadcasting
        ):
            # A camera and a demonstration share the room's one broadcast slot
            # per member.  The button the user just pressed wins, and the voice
            # window must be told its camera went away rather than keep ticking.
            self._stop_screen_share()
        cfg = self.server_data.get("config") or {}
        allowed = screen_svc.can_broadcast(cfg, is_host=self.is_admin, snpid=self.account.snpid)
        reason = "screen_denied_disabled" if not screen_svc.screen_enabled(cfg) else "screen_denied_admins"
        picker = ScreenPickerDialog(
            self,
            allowed=allowed,
            reason=reason,
            default_camera=getattr(self.account, "camera_device", None),
        )
        if picker.exec() != QDialog.DialogCode.Accepted:
            return
        choice = picker.selection()
        self._share_kind = (
            screen_svc.SHARE_CAMERA if choice.get("kind") == "camera" else screen_svc.SHARE_SCREEN
        )
        host_nid = self._screen_host_nid()
        if not self.is_admin and not host_nid:
            QMessageBox.warning(self, T("msg_err"), T("screen_denied_unavailable"))
            return
        fps = int(choice["fps"])
        result = self._screen.build_capture(
            system_audio=bool(choice["system_audio"]),
            microphone=bool(choice["microphone"]),
            fps=fps,
            audio_factory=make_system_audio_track if choice["system_audio"] else None,
            # The device saved on the account (the same one the voice dialog
            # offers as "use as default"), or None for the system default.
            mic_device=getattr(self.account, "input_device", None),
            # Capture happens on this GUI thread; the track must queue frames
            # onto the network loop, the one that actually runs.
            mic_loop=getattr(self.network, "_loop", None),
            on_quality_changed=self._on_screen_quality_changed,
        )
        if not result.get("ok"):
            # ``reason`` says what actually failed (missing codec, track build,
            # device error).  Showing only "components are required" made every
            # broken share look like the same generic one.
            reason = str(result.get("reason") or "")
            logger.warning("screen capture failed: %s", reason or "unknown")
            QMessageBox.warning(
                self,
                T("msg_err"),
                T("screen_capture_unavailable") + (f"\n\n{reason}" if reason else ""),
            )
            return
        # Say plainly what could not be opened.  A share that silently publishes
        # no microphone is indistinguishable from one where nobody can hear you.
        for note in result.get("notes") or []:
            key = {
                "microphone-unavailable": "screen_mic_failed",
                "system-audio-unavailable": "screen_sysaudio_failed",
            }.get(note)
            if key:
                self.chat.append(system_html(T(key)))
        self._grabber = self._build_grabber(result["source"], choice, fps)
        self._grabber.start()
        if self.is_admin:
            # The host is the relay, so its own tracks go straight in: no
            # WebRTC hop to itself, and therefore nothing NAT can break.
            audio_tracks = [t for t in (result["mic_track"], result["system_track"]) if t is not None]
            self.network.submit(
                {
                    "op": "screen_local_start",
                    "server_id": self.server_data["id"],
                    "video_track": result["video_track"],
                    "audio_tracks": audio_tracks,
                    "audio_labels": result["audio"],
                    "fps": fps,
                    "kind": self._share_kind,
                }
            )
            self.btn_screen.setText(T("screen_stop"))
            self.chat.append(system_html(T("screen_started_by", name=self.account.name)))
            # Everybody else gets a window; the broadcaster must see their own
            # stream too, otherwise "am I sharing?" has no visible answer.
            self._open_self_view(self.account.name)
            self.media_activity_changed.emit()
            return
        started = self._screen.start_broadcast(
            server_id=self.server_data["id"],
            host_nid=host_nid,
            fps=fps,
            announce=lambda labels: self._screen_send_control(
                screen_svc.OP_START, audio=list(labels), fps=fps, kind=self._share_kind
            ),
        )
        if not started.get("ok"):
            self._stop_screen_share()
            QMessageBox.warning(self, T("msg_err"), T("screen_denied_unavailable"))
            return
        self.btn_screen.setText(T("screen_stop"))
        self.chat.append(system_html(T("screen_started_by", name=self.account.name)))
        self._open_self_view(self.account.name)
        self.media_activity_changed.emit()

    def _build_grabber(self, source, choice: Dict[str, Any], fps: int):
        """The grabber matching the picker's source kind.

        ``camera`` runs a webcam on its own thread; anything else captures a
        monitor (by index) or a window (by handle) through the GUI timer.
        """
        if choice.get("kind") == "camera":
            grabber = CameraGrabber(
                source, camera_index=int(choice.get("camera_index", 0)), fps=fps, parent=self
            )
            grabber.failed.connect(self._on_camera_grabber_failed)
            return grabber
        return ScreenGrabber(
            source,
            window=int(choice.get("window") or 0),
            fps=fps,
            parent=self,
            screen_index=int(choice.get("screen_index", -1)),
        )

    def _on_camera_grabber_failed(self, reason: str) -> None:
        """A webcam that never delivers a frame must not leave a black tile."""
        if self.sender() is not self._grabber:
            return
        logger.warning("camera stream stopped: %s", reason)
        try:
            self.chat.append(system_html(T("voice_camera_failed")))
        except Exception:
            logger.debug("camera failure message failed", exc_info=True)
        self._stop_screen_share()

    def _stop_screen_share(self) -> None:
        camera = self._share_kind == screen_svc.SHARE_CAMERA
        if self._grabber is not None:
            self._grabber.stop()
            self._grabber = None
        if self.is_admin:
            self.network.submit({"op": "screen_local_stop", "server_id": self.server_data["id"]})
        elif self._screen.broadcasting:
            self._screen_send_control(screen_svc.OP_STOP)
        self._screen.stop_broadcast()
        if self._viewer is not None and self._viewer_nid == str(self.account.nid):
            self._close_viewer()
        self.btn_screen.setText(T("screen_share"))
        self._share_kind = screen_svc.SHARE_SCREEN
        if camera:
            dialog = self._voice_dialog
            if dialog is not None and not sip.isdeleted(dialog) and dialog.camera_running:
                # The host may have refused the stream or the user may have
                # pressed the demonstration button; either way the voice window
                # has to stop claiming it is broadcasting a face.
                dialog.camera_stopped()
        self.media_activity_changed.emit()

    # ── room camera ─────────────────────────────────────────────────────────
    #: Webcams do not need a demonstration's frame rate; ten frames a second is
    #: a face in motion and costs a fraction of the encode a desktop does.
    CAMERA_FPS = 12

    def _start_room_camera(self, camera_index: int) -> Dict[str, Any]:
        """Broadcast a webcam into the room, for the voice window's button.

        Deliberately the same transport as a demonstration — one publisher, the
        host relays to every viewer — because the relay, the roster and the
        drawing already work; a second video path would only be a second way to
        get it wrong.  No picker and no audio: the microphone is already live in
        the voice chat, and duplicating it would echo.
        """
        if self._grabber is not None or self._screen.broadcasting:
            return {"ok": False, "reason": "busy"}
        if not screen_mod.screen_capture_available():
            return {"ok": False, "reason": "no-capture-stack"}
        cfg = self.server_data.get("config") or {}
        if not screen_svc.can_broadcast(
            cfg, is_host=self.is_admin, snpid=self.account.snpid, kind=screen_svc.SHARE_CAMERA
        ):
            return {"ok": False, "reason": "disabled"}
        host_nid = self._screen_host_nid()
        if not self.is_admin and not host_nid:
            return {"ok": False, "reason": "no-host"}
        fps = self.CAMERA_FPS
        result = self._screen.build_capture(
            system_audio=False,
            microphone=False,
            fps=fps,
            mic_loop=getattr(self.network, "_loop", None),
        )
        if not result.get("ok"):
            reason = str(result.get("reason") or "")
            logger.warning("room camera capture failed: %s", reason or "unknown")
            return {"ok": False, "reason": reason}
        self._share_kind = screen_svc.SHARE_CAMERA
        try:
            self._grabber = CameraGrabber(
                result["source"], camera_index=int(camera_index), fps=fps, parent=self
            )
            self._grabber.failed.connect(self._on_camera_grabber_failed)
            self._grabber.start()
        except Exception as exc:  # noqa: BLE001 — the button must report, not die
            self._stop_screen_share()
            return {"ok": False, "reason": str(exc)}
        if self.is_admin:
            self.network.submit(
                {
                    "op": "screen_local_start",
                    "server_id": self.server_data["id"],
                    "video_track": result["video_track"],
                    "audio_tracks": [],
                    "audio_labels": result["audio"],
                    "fps": fps,
                    "kind": screen_svc.SHARE_CAMERA,
                }
            )
            self.chat.append(system_html(T("voice_camera_started", name=self.account.name)))
            return {"ok": True, "source": result["source"]}
        started = self._screen.start_broadcast(
            server_id=self.server_data["id"],
            host_nid=host_nid,
            fps=fps,
            announce=lambda labels: self._screen_send_control(
                screen_svc.OP_START,
                audio=list(labels),
                fps=fps,
                kind=screen_svc.SHARE_CAMERA,
            ),
        )
        if not started.get("ok"):
            self._stop_screen_share()
            return {"ok": False, "reason": str(started.get("reason") or "unavailable")}
        self.chat.append(system_html(T("voice_camera_started", name=self.account.name)))
        return {"ok": True, "source": result["source"]}

    def _stop_room_camera(self) -> None:
        """The voice window turned its camera off."""
        if self._share_kind != screen_svc.SHARE_CAMERA:
            return
        self._stop_screen_share()

    # ── watching ─────────────────────────────────────────────────────────────
    def _watch_share(self, nid: str) -> None:
        """A tile was clicked: start watching that broadcaster."""
        try:
            self._watch_share_impl(nid)
        except Exception:
            logger.exception("opening the stream viewer failed for %s", nid)

    def _watch_share_impl(self, nid: str) -> None:
        nid = str(nid or "")
        if not nid:
            return
        if self._viewer is not None and self._viewer_nid == nid:
            self._viewer.raise_()
            self._viewer.activateWindow()
            return
        self._close_viewer()
        share = self._screen_shares.get(nid) or {}
        if nid == str(self.account.nid):
            self._open_self_view(str(share.get("name") or self.account.name))
            return
        self._viewer_nid = nid
        self._viewer = ScreenViewerWindow(
            str(share.get("name") or T("member_unknown")), self._voice_dialog or self
        )
        if str(share.get("kind") or "") == screen_svc.SHARE_CAMERA:
            self._viewer.set_title_key("screen_camera_title")
        self._viewer.on_frame_hook = lambda rgb, n=nid: self._push_tile_frame(n, rgb)
        self._viewer.finished.connect(lambda _result, n=nid: self._on_viewer_closed(n))
        self._viewer.draw_toggled.connect(lambda on, n=nid: self._set_drawing(n, on))
        self._viewer.clear_requested.connect(lambda n=nid: self._clear_own_drawing(n))
        self._viewer.stroke_ready.connect(lambda pts, done, sid, n=nid: self._send_stroke(n, pts, done, sid))
        self._viewer.cursor_moved.connect(lambda pos, n=nid: self._send_cursor(n, pos))
        self._viewer.set_blocked_self(
            str(self.account.nid) in self._screen_blocked_for(nid)
        )
        self._viewer.show()
        if self.is_admin:
            # The host already holds the relayed track, so it can display it
            # without opening a second connection to itself.
            self.network.submit(
                {
                    "op": "screen_local_track",
                    "server_id": self.server_data["id"],
                    "owner_nid": nid,
                }
            )
            return
        # Only an offer for this broadcaster is answered from now on: a late
        # offer for a stream we already switched away from would otherwise put
        # the wrong picture in this window.
        self._screen.request_watch(nid)
        self._screen_send_control(screen_svc.OP_WATCH, target=nid)

    # ── annotation ──────────────────────────────────────────────────────────
    def _open_self_view(self, name: str) -> None:
        """Show the broadcaster their own stream, marks included.

        Fed from the local capture rather than through WebRTC: the broadcaster
        already holds the frames, and opening a session to itself would waste a
        full encode/decode round trip to show the same pixels.
        """
        self._viewer_nid = str(self.account.nid)
        if self._viewer is not None:
            # Already showing our own stream: bring it forward rather than
            # leaking a second window and a second frame-pump timer.
            self._viewer.set_title_key("screen_self_view_title")
            self._viewer.raise_()
            self._viewer.activateWindow()
            return
        viewer = ScreenViewerWindow(name, self)
        self._viewer = viewer
        viewer.set_title_key("screen_self_view_title")
        viewer.set_broadcaster(True)
        viewer.finished.connect(lambda _result, n=self._viewer_nid: self._on_viewer_closed(n))
        viewer.draw_toggled.connect(lambda on: self._set_drawing(self._viewer_nid, on))
        viewer.clear_requested.connect(lambda: self._clear_own_drawing(self._viewer_nid))
        viewer.stroke_ready.connect(lambda pts, done, sid: self._send_stroke(self._viewer_nid, pts, done, sid))
        viewer.cursor_moved.connect(lambda pos: self._send_cursor(self._viewer_nid, pos))
        viewer.block_changed.connect(lambda blocked: self._send_block(self._viewer_nid, blocked))
        viewer.set_annotators(self._screen_annotators(), self._screen_blocked_for(self._viewer_nid))
        viewer.btn_repick.setVisible(True)
        viewer.repick_requested.connect(self._repick_source)
        viewer.show()
        # Local frames, at the same cadence the capture runs.
        self._self_timer = QTimer(self)
        self._self_timer.setInterval(100)
        self._self_timer.timeout.connect(self._pump_self_frame)
        self._self_timer.start()

    def _repick_source(self) -> None:
        """Switch which window (or screen) is being shared, without a new offer.

        Only the grabber changes.  The capture source and the WebRTC track stay
        exactly as they are, so the stream never renegotiates and the viewers
        keep watching through the switch — restarting the broadcast would drop
        everybody and make them rejoin.
        """
        if self._grabber is None:
            return
        picker = ScreenPickerDialog(
            self, allowed=True, default_camera=getattr(self.account, "camera_device", None)
        )
        if picker.exec() != QDialog.DialogCode.Accepted:
            return
        choice = picker.selection()
        fps = max(1, int(choice.get("fps") or DEFAULT_FPS))
        self._grabber.stop()
        self._grabber = self._build_grabber(self._screen.source, choice, fps)
        self._grabber.start()
        if self._viewer is not None:
            self._viewer.set_status(T("screen_source_changed"))

    def _pump_self_frame(self) -> None:
        viewer = self._viewer
        if viewer is None or self._grabber is None:
            return
        try:
            frame = self._screen.source.latest() if self._screen.source else None
        except Exception:  # noqa: BLE001 - a missing frame is not fatal
            frame = None
        if frame is not None:
            viewer.show_frame(frame)

    def _emit_annotation(self, target: str, **fields) -> None:
        """Send a mark, and show it locally on the stream we are watching.

        The kind of mark travels in ``mark``, **not** ``sub``: ``sub`` is what
        routes a packet to the screen control plane in the first place, and
        overwriting it would send the packet somewhere else entirely.

        The relay never echoes a mark back to its author, so a member drawing
        while watching somebody else's share would otherwise never see their
        own line.  The local copy is applied here instead.  Strokes are always
        in the drawer's nickname colour, and that colour is validated before it
        can reach a ``QColor``.
        """
        color = screen_svc.clean_color(self.account.color) or "#ff2d2d"
        payload = {
            "target": target,
            "name": self.account.name,
            "snpid": self.account.snpid,
            "color": color,
            **fields,
        }
        self._screen_send_control(screen_svc.OP_ANNOTATE, **payload)
        if self._viewer is None or self._viewer_nid != str(target):
            return
        if str(payload.get("mark") or "stroke") not in ("stroke", "clear"):
            return
        self._viewer.apply_annotation({"nid": self.account.nid, **payload})

    def _set_drawing(self, target: str, enabled: bool) -> None:
        """Tell everybody whether we are marking on this stream.

        Turning the pen off only retires our cursor; the strokes stay until
        their author clears them or their TTL runs out.  It used to send a
        ``clear``, which wiped the whole drawing for every participant just
        because one person switched their marker off.
        """
        self._emit_annotation(
            target, mark="cursor", seq=0, done=True, x=None, y=None,
        )

    def _send_stroke(self, target: str, points: list, done: bool, sid: int = 0) -> None:
        if not points:
            return
        self._stroke_seq += 1
        self._emit_annotation(
            target, mark="stroke", seq=self._stroke_seq, sid=int(sid), done=bool(done),
            points=[[round(float(x), 4), round(float(y), 4)] for x, y in points],
        )

    def _send_cursor(self, target: str, position) -> None:
        if position is None:
            # The pointer left the picture: retract the marker rather than
            # leaving a stale circle with our name on everybody's screen.
            self._emit_annotation(
                target, mark="cursor", seq=self._stroke_seq, done=True, x=None, y=None,
            )
            return
        try:
            x, y = float(position[0]), float(position[1])
        except (TypeError, ValueError, IndexError):
            return
        self._emit_annotation(
            target, mark="cursor", seq=self._stroke_seq, done=False,
            x=round(x, 4), y=round(y, 4),
        )

    def _clear_own_drawing(self, target: str) -> None:
        """Erase every mark this user made on the stream, for everybody.

        A clear is keyed by the author's Fi.nID on the host, so it can only
        ever remove the caller's own strokes — never somebody else's.
        """
        self._emit_annotation(target, mark="clear", seq=0, done=True, x=None, y=None)

    def _send_block(self, target: str, blocked: list) -> None:
        """The broadcaster changed who may draw on their stream."""
        clean = [
            str(nid) for nid in (blocked or [])[:256]
            if str(nid) and str(nid) != str(self.account.nid)
        ]
        if self.server_data.get("is_host") and str(target) == str(self.account.nid):
            # The broadcast is local, so there is no control packet to relay.
            self.network.submit(
                {
                    "op": "screen_set_blocked",
                    "server_id": self.server_data["id"],
                    "blocked": clean,
                }
            )
            return
        self._screen_send_control(screen_svc.OP_BLOCK, target=target, blocked=clean)

    def _screen_annotators(self) -> list:
        """Everyone who could draw on our stream, except ourselves."""
        members = []
        for i in range(self.members.count()):
            item = self.members.item(i)
            if item is None:
                continue
            nid = str(item.data(Qt.ItemDataRole.UserRole) or "")
            if not nid or nid == str(self.account.nid):
                continue
            members.append({
                "nid": nid,
                "name": str(item.data(Qt.ItemDataRole.UserRole + 1) or item.text()),
            })
        return members

    def _screen_blocked_for(self, target: str) -> list:
        share = self._screen_shares.get(str(target)) or {}
        return [str(nid) for nid in (share.get("blocked") or []) if str(nid)]

    def _on_local_screen_track(self, server_id: str, owner_nid: str, track) -> None:
        """The node resolved a relayed track for us to display locally."""
        if server_id != self.server_data.get("id") or owner_nid != self._viewer_nid:
            return
        if track is None:
            if self._viewer is not None:
                self._viewer.set_status(T("screen_waiting"))
            return
        self._start_pump(track)

    def _on_screen_video_track(self, track) -> None:
        """A viewer session delivered the remote video track."""
        self._start_pump(track)

    def _on_screen_session_state(self, state: str) -> None:
        """Session callback: may run on the asyncio thread, so only emit."""
        self.screen_state_ready.emit(str(state or ""))

    def _apply_screen_state(self, state: str) -> None:
        """GUI thread: show what happened to the incoming screen session."""
        if self._viewer is None:
            return
        if state == "failed" or state.startswith("error"):
            self._viewer.set_status(T("screen_denied_unavailable"))
        elif state == "ended":
            self._viewer.set_status(T("screen_ended"))

    def _start_pump(self, track) -> None:
        from finet.network.webrtc.screen import MAX_CAPTURE_WIDTH, VideoFramePump

        self._stop_pump()
        pump = VideoFramePump(
            track, self._on_pump_frame, on_closed=self._on_pump_closed, max_width=MAX_CAPTURE_WIDTH
        )
        self._pump = pump
        loop = getattr(self.network, "_loop", None)
        if loop is None or loop.is_closed():
            self._pump = None
            return
        pump.start(loop)

    def _stop_pump(self) -> None:
        pump, self._pump = self._pump, None
        if pump is None:
            return
        loop = getattr(self.network, "_loop", None)
        try:
            pump.close(loop if loop is not None and not loop.is_closed() else None)
        except Exception:
            pass

    def _on_pump_frame(self, rgb) -> None:
        # Called from the asyncio thread; the viewer marshals it onto the GUI
        # thread itself, which is the only place Qt may be touched.
        viewer = self._viewer
        if viewer is not None:
            viewer.show_frame(rgb)

    def _on_pump_closed(self) -> None:
        """Pump callback: runs on the asyncio thread, so only emit."""
        self.screen_pump_closed.emit()

    def _apply_pump_closed(self) -> None:
        if self._viewer is not None:
            self._viewer.set_status(T("screen_ended"))

    def _push_tile_frame(self, nid: str, rgb) -> None:
        """Feed the tile from the decoder that is already running for the viewer.

        A live preview on the tile is otherwise a second decode per share; this
        reuses the frames the viewer window is displaying anyway.
        """
        tile = self._share_tiles.get(str(nid))
        if tile is not None:
            tile.set_live_frame(rgb)

    def _on_viewer_closed(self, nid: str) -> None:
        if self._viewer is None or (nid and nid != self._viewer_nid):
            return
        # The window is already closing; what is left is telling the host.  Not
        # doing so kept the host encoding a stream for nobody, and — since the
        # host then still counted us as a viewer — reopening the same share
        # showed a black window for good.
        self._close_viewer(keep_window=True)

    def _close_viewer(self, keep_window: bool = False, notify_host: bool = True) -> None:
        self._stop_pump()
        timer, self._self_timer = self._self_timer, None
        if timer is not None:
            timer.stop()
            timer.deleteLater()
        # The own-stream window is fed from the local capture, so there is no
        # relay session to unwind — sending UNWATCH for our own share would just
        # tell the host to stop serving a viewer that never existed.
        target = self._viewer_nid
        own_stream = target == str(self.account.nid)
        if notify_host and target and not own_stream and not self.is_admin:
            self._screen_send_control(screen_svc.OP_UNWATCH, target=target)
        self._screen.close_watch()
        self._viewer_nid = ""
        viewer, self._viewer = self._viewer, None
        if viewer is not None and not keep_window:
            try:
                viewer.close()
            except Exception:
                pass

    # ── share state from the host ────────────────────────────────────────────
    def _on_screen_quality_changed(self, degraded: bool) -> None:
        self._screen_send_control(screen_svc.OP_QUALITY, degraded=bool(degraded))

    def _apply_screen_payload(self, payload: Dict) -> None:
        op = payload.get("op")
        if op == screen_svc.OP_QUALITY:
            nid = str(payload.get("nid") or "")
            if self._viewer is not None and self._viewer_nid == nid:
                self._viewer.set_quality_degraded(bool(payload.get("degraded")))
            return
        if op == screen_svc.OP_ANNOTATE:
            # Somebody is marking on a broadcast.  Show it on whichever window
            # has that stream open — the viewer, or the broadcaster's own view.
            target = str(payload.get("target") or "")
            if self._viewer is not None and self._viewer_nid == target:
                if (
                    str(payload.get("nid") or "") == str(self.account.nid)
                    and str(target) == str(self.account.nid)
                ):
                    # Our own stroke relayed back to us by the host.  It was
                    # already applied when it was sent; drawing it twice would
                    # double every line the broadcaster makes.
                    return
                self._viewer.apply_annotation(payload)
            return
        if op == screen_svc.OP_STATE:
            self._set_screen_shares(payload.get("shares") or [])
            return
        if op == screen_svc.OP_DENIED:
            key = {
                "disabled": "screen_denied_disabled",
                "admins-only": "screen_denied_admins",
                "gone": "screen_denied_gone",
                "unavailable": "screen_denied_unavailable",
                "not-in-voice": "screen_denied_not_in_voice",
            }.get(str(payload.get("reason") or ""), "screen_denied_unavailable")
            self.chat.append(system_html(T(key)))
            if self._screen.broadcasting or self._grabber is not None:
                self._stop_screen_share()
            self._close_viewer()

    def _set_screen_shares(self, shares: list) -> None:
        previous = dict(self._screen_shares)
        self._screen_shares = {
            str(s.get("nid") or ""): s for s in shares if isinstance(s, dict) and s.get("nid")
        }
        self._sync_share_tiles()
        dlg = getattr(self, "_voice_dialog", None)
        if dlg is not None:
            dlg.update_shares(self._screen_shares)
        for nid in sorted(self._screen_shares.keys() - previous.keys()):
            if nid == self.account.nid:
                # Our own button press already said it; the host echoing the
                # roster back would print the same line a second time.
                continue
            share = self._screen_shares.get(nid) or {}
            name = str(share.get("name") or T("member_unknown"))
            key = (
                "voice_camera_started"
                if str(share.get("kind") or "") == screen_svc.SHARE_CAMERA
                else "screen_started_by"
            )
            self.chat.append(system_html(T(key, name=name)))
        for nid in sorted(previous.keys() - self._screen_shares.keys()):
            if nid == self.account.nid:
                continue
            # The record is gone by now, so the kind has to come from the copy
            # of the roster it was still in: "turned their camera off" and
            # "stopped sharing their screen" are different pieces of news.
            old = previous.get(nid) or {}
            key = (
                "voice_camera_stopped"
                if str(old.get("kind") or "") == screen_svc.SHARE_CAMERA
                else "screen_stopped_by"
            )
            self.chat.append(system_html(T(key, name=self._screen_name_for(nid))))
        # A stream we were watching just ended: say so rather than leaving a
        # frozen picture on screen that looks like a hang.
        if self._viewer_nid and self._viewer_nid not in self._screen_shares:
            if self._viewer is not None:
                self._viewer.set_status(T("screen_ended"))
            self._close_viewer(keep_window=True, notify_host=False)
            return
        # The open window follows the live counts: a viewer sees who else is
        # there, and the broadcaster sees their own audience in their
        # self-view — "how many and who" straight from the room state.
        if self._viewer is not None and self._viewer_nid in self._screen_shares:
            share = self._screen_shares.get(self._viewer_nid) or {}
            names = [
                str(v.get("name") or "")
                for v in (share.get("viewer_list") or [])
                if isinstance(v, dict) and str(v.get("nid") or "") != self.account.nid
            ]
            try:
                self._viewer.set_viewers(int(share.get("viewers") or 0), names)
            except Exception:
                logger.debug("viewer count update failed", exc_info=True)
            blocked = self._screen_blocked_for(self._viewer_nid)
            try:
                if self._viewer_nid == str(self.account.nid):
                    self._viewer.set_annotators(self._screen_annotators(), blocked)
                else:
                    self._viewer.set_blocked_self(
                        str(self.account.nid) in blocked
                    )
            except Exception:
                logger.debug("drawing permission update failed", exc_info=True)

    def _screen_name_for(self, nid: str) -> str:
        for i in range(self.members.count()):
            item = self.members.item(i)
            if item and str(item.data(Qt.ItemDataRole.UserRole) or "") == str(nid):
                return item.text()
        return "peer"

    def _member_item(self, nid: str):
        for i in range(self.members.count()):
            item = self.members.item(i)
            if item and str(item.data(Qt.ItemDataRole.UserRole) or "") == str(nid):
                return item
        return None

    def _sync_share_tiles(self) -> None:
        """Attach a clickable preview tile under each broadcaster's nickname.

        In a Field the previews are ГЧ business: the tiles appear for the
        participants and for nobody else (the share roster reaches only the
        voice channel, this is the belt to that pair of braces).
        """
        if (
            getattr(self, "_is_field", False)
            and not (
                getattr(self, "_voice_joined", False)
                or getattr(self, "_voice_dialog", None) is not None
            )
        ):
            for nid in list(self._share_tiles):
                self._detach_tile(nid)
            self._sync_strip_tiles()
            return
        for nid in list(self._share_tiles):
            if nid not in self._screen_shares:
                self._detach_tile(nid)
        for nid, share in self._screen_shares.items():
            item = self._member_item(nid)
            if item is None:
                continue
            tile = self._share_tiles.get(nid)
            if tile is None:
                tile = ScreenThumbnail(nid, str(share.get("name") or T("member_unknown")))
                tile.clicked.connect(self._watch_share)
                self._share_tiles[nid] = tile
            tile.set_audio(list(share.get("audio") or []))
            tile.set_kind(str(share.get("kind") or screen_svc.SHARE_SCREEN))
            tile.set_viewers(int(share.get("viewers") or 0))
            if self.members.itemWidget(item) is not tile:
                self.members.setItemWidget(item, tile)
            item.setSizeHint(tile.sizeHint())
        self._sync_strip_tiles()

    def _sync_strip_tiles(self) -> None:
        """Mirror the live previews into the in-chat strip above the chat."""
        for nid in list(self._strip_tiles):
            if nid not in self._screen_shares:
                tile = self._strip_tiles.pop(nid, None)
                if tile is not None:
                    tile.setParent(None)
                    tile.deleteLater()
        for nid, share in self._screen_shares.items():
            tile = self._strip_tiles.get(nid)
            if tile is None:
                tile = ScreenThumbnail(nid, str(share.get("name") or T("member_unknown")))
                tile.setObjectName("screenStripTile")
                tile.clicked.connect(self._watch_share)
                # Insert just after the "LIVE" label (index 1) so tiles stay
                # left of the trailing spacer.
                self._strip_layout.insertWidget(1, tile)
                self._strip_tiles[nid] = tile
            tile.set_audio(list(share.get("audio") or []))
            tile.set_kind(str(share.get("kind") or screen_svc.SHARE_SCREEN))
            tile.set_viewers(int(share.get("viewers") or 0))
        live = bool(self._strip_tiles)
        if getattr(self, "_is_field", False):
            live = live and (
                getattr(self, "_voice_joined", False)
                or getattr(self, "_voice_dialog", None) is not None
            )
        self.screen_strip.setVisible(live)

    def _detach_tile(self, nid: str) -> None:
        tile = self._share_tiles.pop(nid, None)
        item = self._member_item(nid)
        if item is not None:
            self.members.setItemWidget(item, None)
            item.setSizeHint(QSize())
        if tile is not None:
            tile.setParent(None)
            tile.deleteLater()

    def _send(self) -> None:
        if self._actions_open():
            return
        text = self.input.text().strip()
        if not text and not self._pending_attach:
            return
        pending_attach = self._pending_attach
        self.input.clear()
        self.input.setFocus()
        if not self._dispatch(text, pending_attach):
            return
        self._pending_attach = None
        self._reset_attach_buttons()

    def _reset_attach_buttons(self) -> None:
        self.btn_attach.setText(T("attach"))
        self.btn_photo.setText(T("photo"))
        self.btn_video.setText(T("video"))

    def _dispatch(self, text: str, attachment: Optional[dict]) -> bool:
        """Send one chat line; returns False when the server refused it.

        The transport-only keys (``raw_bytes`` / ``file_path``) are taken from a
        *copy*.  Popping them off the caller's dict was a real bug: ``_send``
        keeps ``_pending_attach`` on a refused send so the user can retry, but
        the bytes had already been removed from it — so the retry went out as an
        attachment with a size and no content.
        """
        raw_bytes = None
        file_path = None
        if self._actions_open():
            return False
        if isinstance(attachment, dict):
            attachment = dict(attachment)
            raw_bytes = attachment.pop("raw_bytes", None)
            file_path = attachment.pop("file_path", None)
        payload = self.svc.send_chat(
            text, attachment, raw_bytes=raw_bytes, file_path=file_path,
            channel=self._channel, server_id=self._select_room(),
        )
        if not payload:
            QMessageBox.warning(self, T("msg_err"), T("chat_or_limit"))
            return False
        self._render_msg(payload, is_own=True)
        return True

    def _read_picked_file(self, path: Path, inline: bool) -> Optional[bytes]:
        """Bytes of a picked file, or ``None`` if it cannot be read.

        PyQt6 aborts the whole process on an unhandled exception raised inside a
        slot, so a file that was deleted, locked or made unreadable between the
        file dialog and here must not be allowed to raise.  A big file is not
        read at all — it is streamed from its path instead.
        """
        if not inline:
            return None
        try:
            return path.read_bytes()
        except (OSError, MemoryError) as exc:
            logger.warning("Could not read the picked file: %s", exc)
            QMessageBox.warning(self, T("msg_err"), T("file_unreadable"))
            return None

    def _picked_size(self, path: Path) -> Optional[int]:
        """Size of a picked file, or ``None`` if it is gone or unreadable."""
        try:
            return path.stat().st_size
        except OSError as exc:
            logger.warning("Could not stat the picked file: %s", exc)
            QMessageBox.warning(self, T("msg_err"), T("file_unreadable"))
            return None

    def _attach_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, T("attach"))
        if not path:
            return
        file_path = Path(path)
        cfg = self.server_data.get("config", {})
        max_bytes = int(cfg.get("max_file_bytes", 0) or 0)
        # The administrator's limit is the only ceiling; no hard 25 MB cap.
        effective_max = SERVER_CHUNK_MAX_BYTES if max_bytes <= 0 else max_bytes
        size = self._picked_size(file_path)
        if size is None:
            return
        if size > effective_max:
            QMessageBox.warning(
                self, T("msg_err"), T("file_too_large", mb=effective_max // (1024 ** 2))
            )
            return
        if not cfg.get("files_enabled", True):
            QMessageBox.warning(self, T("msg_err"), T("files_disabled"))
            return
        inline = size <= SERVER_INLINE_ATTACHMENT_BYTES
        raw = self._read_picked_file(file_path, inline)
        if inline and raw is None:
            return
        self._pending_attach = {"name": file_path.name, "size": size, "is_photo": False}
        if inline:
            self._pending_attach["raw_bytes"] = raw
        else:
            # Streamed from disk: a multi-gigabyte file must never be resident.
            self._pending_attach["file_path"] = str(path)
        self.btn_attach.setText(file_path.name[:14])

    def _attach_photo(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, T("photo"), "", "Images (*.png *.jpg *.jpeg *.bmp *.gif)")
        if not path:
            return
        file_path = Path(path)
        cfg = self.server_data.get("config", {})
        max_bytes = int(cfg.get("max_file_bytes", 0) or 0)
        effective_max = SERVER_CHUNK_MAX_BYTES if max_bytes <= 0 else max_bytes
        size = self._picked_size(file_path)
        if size is None:
            return
        if size > effective_max:
            QMessageBox.warning(
                self, T("msg_err"), T("photo_too_large", mb=effective_max // (1024 ** 2))
            )
            return
        if not cfg.get("photos_enabled", True):
            QMessageBox.warning(self, T("msg_err"), T("photos_disabled"))
            return
        inline = size <= SERVER_INLINE_ATTACHMENT_BYTES
        raw = self._read_picked_file(file_path, inline)
        if inline and raw is None:
            return
        is_gif = file_path.suffix.lower() == ".gif"
        if is_gif and not cfg.get("gifs_enabled", True):
            QMessageBox.warning(self, T("msg_err"), T("gif_disabled"))
            return
        att = {"name": file_path.name, "size": size}
        if is_gif:
            # An animated GIF arrives as a still frame when it is labelled as a
            # photo; the picker labels it is_gif, and the Photo button must not
            # be a worse path than the picker.
            att["is_gif"] = True
            att["is_photo"] = False
        else:
            att["is_photo"] = True
        self._pending_attach = att
        if inline:
            self._pending_attach["raw_bytes"] = raw
        else:
            self._pending_attach["file_path"] = str(path)
        self.btn_photo.setText(file_path.name[:14])

    def _video_limit_bytes(self) -> int:
        """Effective video ceiling: the administrator's value, or the unlimited cap."""
        max_bytes = int(self.server_data.get("config", {}).get("max_video_bytes", 0) or 0)
        if max_bytes <= 0:
            return SERVER_CHUNK_MAX_BYTES
        return max_bytes

    def _attach_video(self) -> None:
        cfg = self.server_data.get("config", {})
        if not cfg.get("videos_enabled", True):
            QMessageBox.warning(self, T("msg_err"), T("video_disabled"))
            return
        path, _ = QFileDialog.getOpenFileName(self, T("video_select"), "", VIDEO_DIALOG_FILTER)
        if not path:
            return
        file_path = Path(path)
        effective_max = self._video_limit_bytes()
        size = self._picked_size(file_path)
        if size is None:
            return
        if size > effective_max:
            QMessageBox.warning(
                self, T("msg_err"), T("video_too_large", mb=effective_max // (1024 ** 2))
            )
            return
        att: dict = {"name": file_path.name, "size": size, "is_photo": False, "is_video": True}
        # Probed from disk for every size: only the container headers are read,
        # so the length limit applies to large videos too (it used to be checked
        # for the inline ones only).
        info = probe_video(path=file_path)
        if not info:
            QMessageBox.warning(self, T("msg_err"), T("video_failed"))
            return
        seconds = int(cfg.get("max_video_seconds", 0) or 0)
        if seconds > 0 and float(info.get("duration", 0.0)) > seconds:
            QMessageBox.warning(self, T("msg_err"), T("video_too_long", sec=seconds))
            return
        att["duration"] = round(float(info.get("duration", 0.0)), 2)
        att["width"] = int(info.get("width", 0))
        att["height"] = int(info.get("height", 0))
        if size > SERVER_INLINE_ATTACHMENT_BYTES:
            # Streamed from disk: a large video is never resident in memory.
            att["file_path"] = str(path)
        else:
            data = self._read_picked_file(file_path, True)
            if data is None:
                return
            att["raw_bytes"] = data
        self._pending_attach = att
        self.btn_video.setText(file_path.name[:14])

    # -- GIFs --------------------------------------------------------------
    def _open_gif_picker(self) -> None:
        if not self.server_data.get("config", {}).get("gifs_enabled", True):
            QMessageBox.warning(self, T("msg_err"), T("gif_disabled"))
            return
        # Reopening replaces the previous picker instead of leaking one dialog
        # per click.  The picker is created with WA_DeleteOnClose, so by the
        # time we get here the C++ object may already be gone while the Python
        # attribute still points at it — calling .close() on that raises
        # "wrapped C/C++ object has been deleted", which is what made the
        # second click on the GIF button look like a crash.  ``destroyed``
        # normally clears the reference for us; this guard covers the rest.
        if self._gif_picker is not None:
            try:
                self._gif_picker.close()
                self._gif_picker.deleteLater()
            except RuntimeError:
                logger.debug("GIF picker was already destroyed", exc_info=True)
            self._gif_picker = None
        picker = GifPickerDialog(
            self.account.nid, self, account=self.account, on_key=self._apply_gif_key_live
        )
        picker.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        picker.gif_chosen.connect(self._send_gif)
        # ``destroyed`` is emitted while the C++ object is being torn down, so
        # the reference must be dropped here rather than left dangling.
        picker.destroyed.connect(lambda *_args: self._forget_gif_picker(picker))
        self._gif_picker = picker
        picker.show()

    def _forget_gif_picker(self, picker) -> None:
        """Drop our reference to ``picker`` once Qt has destroyed it."""
        if self._gif_picker is picker:
            self._gif_picker = None

    def _apply_gif_key_live(self, key: str) -> None:
        """Persist a Giphy/KLIPY key entered in the picker to the account.

        The picker already updates the live search session; this only makes the
        key survive a restart by writing it through the normal account path.
        Best-effort: a failure here must not break the chat, and a modal on a
        headless run would hang forever.
        """
        key = str(key or "").strip()
        if not key:
            return
        self.account.gif_api_key = key
        # The picker labels the key with its vendor before emitting; persist
        # both, or a saved Giphy key would be re-attributed to Klipy (the
        # legacy default) after a restart and rejected by the wrong API.
        provider = str(getattr(self.account, "gif_provider", "") or "").strip().lower()
        try:
            from finet.services import gif_service
            from finet.core.account import update_mutable_profile

            gif_service.apply_account_key(self.account)
            try:
                update_mutable_profile(
                    self.account, self.password, gif_api_key=key,
                    **({"gif_provider": provider} if provider else {}),
                )
            except Exception as exc:  # noqa: BLE001 - field still applies live
                logger.warning("could not persist the GIF key: %s", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("could not apply the GIF key: %s", exc)

    def _gif_byte_limit(self) -> int:
        """How large a GIF we may download for this room.

        The administrator's file limit is the only ceiling now.  This used to be
        clamped to the inline attachment cap on the grounds that "the server
        will refuse anything bigger" — which stopped being true once large
        attachments began riding the chunked transfer, so the clamp only made
        the picker refuse GIFs the room would happily have accepted.
        The fetcher's own download ceiling still applies on top.
        """
        from finet.services import gif_service

        ceiling = int(gif_service.MAX_GIF_BYTES)
        max_bytes = int(self.server_data.get("config", {}).get("max_file_bytes", 0) or 0)
        if max_bytes <= 0:
            return ceiling
        return min(max_bytes, ceiling)

    def _send_gif(self, result) -> None:
        """Download the chosen GIF off the GUI thread, then post it."""
        if not self.server_data.get("config", {}).get("gifs_enabled", True):
            QMessageBox.warning(self, T("msg_err"), T("gif_disabled"))
            return
        if self._gif_fetcher is None:
            self._gif_fetcher = GifFetcher(self)
            self._gif_fetcher.finished.connect(self._on_gif_ready)
            self._gif_fetcher.failed.connect(self._on_gif_error)
        self.chat.append(system_html(T("gif_sending")))
        self._gif_fetcher.fetch(result, self._gif_byte_limit())

    def _on_gif_ready(self, result, data: bytes) -> None:
        try:
            name = str(result.title or "gif").strip() or "gif"
            if not name.lower().endswith(".gif"):
                name += ".gif"
            # Hand the bytes over as ``raw_bytes``, not an inline ``data_b64``.
            # base64-encoding a GIF the size the picker allows (up to 20 MB) ran
            # on the GUI thread and froze the window; worse, send_chat decoded
            # it straight back to bytes for the chunked transfer.  Passing the
            # raw buffer lets a big GIF ride the chunk path — encoded per chunk
            # on the network thread — and a small one encode once, off the
            # click slot's critical path.
            attachment = {
                "name": name,
                "size": len(data),
                "is_photo": False,
                "is_gif": True,
                "source": getattr(result, "source", ""),
                "raw_bytes": data,
            }
        except Exception as exc:  # noqa: BLE001
            self.chat.append(system_html(f"{T('gif_failed')}: {exc}"))
            return
        try:
            sent = self._dispatch("", attachment)
        except Exception as exc:  # noqa: BLE001 - a raising slot aborts PyQt6
            logger.exception("GIF dispatch failed")
            self.chat.append(system_html(f"{T('gif_failed')}: {exc}"))
            return
        if not sent:
            self.chat.append(system_html(T("gif_too_big")))

    def _on_gif_error(self, _result, message: str) -> None:
        self.chat.append(system_html(f"{T('gif_failed')}: {message}"))

    def _append_gif(self, att: dict) -> bool:
        """Draw a GIF inline as a live animated object; False = use static HTML."""
        if self._gif_handler is None or not self._gif_handler.available:
            return False
        media = cache_media(att)
        if media is None:
            return False
        aid = remember_attachment(self._attachments, att)
        if self._gif_handler.add(aid, media) is None:
            return False
        if not self._gif_handler.insert(aid):
            self._gif_handler.forget(aid)
            return False
        try:
            size = int(att.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        name = html.escape(str(att.get("name") or "gif"))
        self.chat.append(
            f'<i>{T("attach_kind_gif")}: <a href="finet-file:{aid}">{name}</a> '
            f'({size} {T("unit_bytes")})</i>'
        )
        return True

    # -- video playback ----------------------------------------------------
    def _open_video(self, att: dict) -> None:
        if not MULTIMEDIA_AVAILABLE:
            QMessageBox.warning(self, T("msg_err"), T("video_playback_unavailable"))
            return
        # A file we sent ourselves is on disk and carries no base64 copy, so it
        # is played from its path instead of being materialised in memory.
        local = str(att.get("local_path") or "")
        if local and Path(local).is_file():
            self._show_player(
                VideoPlayerDialog(b"", str(att.get("name") or "video"), self, path=local))
            return
        try:
            data = decode_attachment(att)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, T("msg_err"), f"{T('video_failed')}: {exc}")
            return
        self._show_player(VideoPlayerDialog(data, str(att.get("name") or "video"), self))

    def _show_player(self, player: VideoPlayerDialog) -> None:
        """Show a player and remember it while it is open.

        Players are independent windows, so the room cannot retranslate them
        unless it holds a handle; each one drops itself out on close.
        """
        player.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._players.append(player)
        player.finished.connect(lambda *_a, p=player: self._forget_player(p))
        player.show()

    def _forget_player(self, player: VideoPlayerDialog) -> None:
        if player in self._players:
            self._players.remove(player)

    def _profile_for(self, nid: str) -> dict:
        nid = str(nid or "").strip()
        if not nid:
            return {}
        if nid == str(self.account.nid):
            return self.account.public_profile(include_media=True)
        profile = dict(self._member_profiles.get(nid) or {})
        # The roster snapshot carries the pictures.  Merge it under the
        # message cache: chat packets have the newest status text, while only
        # the snapshot has avatar/banner.
        for candidate in (self.server_data.get("members") or {}).values():
            if str(candidate.get("nid") or "") != nid:
                continue
            for key, value in dict(candidate).items():
                if key in ("avatar", "banner") or value not in (None, ""):
                    profile.setdefault(key, value)
            break
        if not profile:
            return {"nid": nid, "name": nid[:8]}
        profile.setdefault("nid", nid)
        return profile

    def _open_profile(self, nid: str) -> None:
        ProfileDialog(self._profile_for(nid), self).exec()

    def _open_profile_link(self, link: str) -> None:
        link = str(link or "")
        if link.startswith(PROFILE_HREF_PREFIX):
            self._open_profile(unquote(link[len(PROFILE_HREF_PREFIX):]))

    def _open_member_profile(self, item: QListWidgetItem) -> None:
        nid = str(item.data(Qt.ItemDataRole.UserRole) or "") if item else ""
        if nid:
            self._open_profile(nid)

    def _render_msg(self, payload: dict, is_own: bool = False) -> None:
        # Before the id bookkeeping: a line remembered as "already drawn" while
        # another channel was open would never appear in its own channel.
        if self._is_field and self._msg_channel(payload) != self._channel:
            return
        msg_id = str(payload.get("id") or "")
        if msg_id:
            if msg_id in self._rendered_msg_ids:
                return
            self._rendered_msg_ids.add(msg_id)
        sender_nid = str(payload.get("sender_nid") or "")
        # A member's own line comes back through the host's history; rendering
        # it is only wrong when the very same line is already on screen, and
        # the id check above already covers that.
        if sender_nid and sender_nid == str(self.account.nid):
            is_own = True
        if payload.get("kind") == "system" or payload.get("sender") == "system":
            self.chat.append(system_html(notice_text(payload)))
            return
        if sender_nid:
            cached = self._member_profiles.setdefault(sender_nid, {"nid": sender_nid})
            cached.update(
                {
                    "nid": sender_nid,
                    "name": str(payload.get("sender") or cached.get("name") or ""),
                    "snpid": str(payload.get("sender_snpid") or cached.get("snpid") or ""),
                    "color": str(payload.get("color") or cached.get("color") or ""),
                    "n_font": str(payload.get("n_font") or cached.get("n_font") or ""),
                    "status": str(payload.get("status") or cached.get("status") or ""),
                    "description": str(payload.get("description") or cached.get("description") or ""),
                    "gender": str(payload.get("gender") or cached.get("gender") or "none"),
                    "mood_color": str(payload.get("mood_color") or cached.get("mood_color") or ""),
                    "mood_label": str(payload.get("mood_label") or cached.get("mood_label") or ""),
                }
            )
            # Chat packets from a current client name all of these; an explicit
            # empty value is a clear.  An omitted field (an older client) keeps
            # whatever the roster snapshot said.
            for field in ("gender", *EMPTY_CLEARS_PROFILE_FIELDS):
                if field in payload:
                    if field == "favorite_games":
                        cached[field] = clean_games(payload.get(field))
                        continue
                    default = "none" if field == "gender" else ""
                    cached[field] = str(payload.get(field) or default)
        body = str(payload.get("body") or "")
        if body:
            self.chat.append(
                nick_html(
                    payload.get("sender", "?"),
                    payload.get("color", "#fff"),
                    payload.get("n_font", "Verdana"),
                    payload.get("sender_snpid", ""),
                    nid=sender_nid,
                )
                + f": {html.escape(body)}"
            )
        if payload.get("attachment"):
            att = payload["attachment"]
            # GIFs get a live animated object when the renderer is available;
            # everything else (and the fallback) goes through the shared HTML.
            if attachment_kind(att) == "gif" and self._append_gif(att):
                pass
            else:
                self.chat.append(render_attachment_html(att, self._attachments))
        self._upsert_member(
            {
                "nid": payload.get("sender_nid", ""),
                "name": payload.get("sender", ""),
                "snpid": payload.get("sender_snpid", ""),
            }
        )

    def _sync_members(self, members: dict) -> None:
        # The list owns the tiles it holds, so clearing it destroys them; the
        # Python-side references have to go at the same moment or they would
        # point at deleted C++ objects.
        self._share_tiles.clear()
        self.members.clear()
        if not members:
            self._upsert_member({"nid": self.account.nid, "name": self.account.name, "snpid": self.account.snpid})
            self._sync_share_tiles()
            return
        for profile in members.values():
            self._upsert_member(profile)
        if self._voice_dialog:
            self._voice_dialog.sync_members(members)
        self._sync_share_tiles()
        if self._viewer is not None and self._viewer_nid == str(self.account.nid):
            self._viewer.set_annotators(
                self._screen_annotators(), self._screen_blocked_for(self._viewer_nid)
            )

    def _upsert_member(self, profile: dict) -> None:
        nid = profile.get("nid", "")
        if not nid:
            return
        cached = self._member_profiles.setdefault(nid, {"nid": nid})
        incoming = dict(profile)
        # A rich member snapshot always names avatar/banner; an empty value is
        # a removal.  Lean payloads omit the keys and keep what we have.  The
        # same holds for status/description/mood: our snapshots always name
        # them, so an empty string is how a cleared field arrives.
        for field in ("avatar", "banner", *EMPTY_CLEARS_PROFILE_FIELDS):
            if field in incoming:
                value = incoming[field]
                if field == "favorite_games":
                    cached[field] = clean_games(value)
                else:
                    cached[field] = value or ""
        cached.update({
            k: v for k, v in incoming.items()
            if k not in ("avatar", "banner", *EMPTY_CLEARS_PROFILE_FIELDS)
            and v not in (None, "")
        })
        label = _member_label(profile, is_self=nid == self.account.nid)
        bare = _member_label(profile)
        # The icon draws from the *cached* profile: a snapshot that names no
        # avatar keeps the picture we already have instead of dropping to the
        # initial tile.  In Modern-like it is the picture that shows.
        avatar = str(cached.get("avatar") or profile.get("avatar") or "")
        who = str(profile.get("name") or cached.get("name") or nid)
        for i in range(self.members.count()):
            item = self.members.item(i)
            if item and (item.data(Qt.ItemDataRole.UserRole) or "") == nid:
                item.setText(label)
                item.setData(Qt.ItemDataRole.UserRole + 1, bare)
                item.setIcon(dsstyle.member_icon(avatar, who, 24))
                return
        item = QListWidgetItem(label)
        item.setData(Qt.ItemDataRole.UserRole, nid)
        item.setData(Qt.ItemDataRole.UserRole + 1, bare)
        item.setIcon(dsstyle.member_icon(avatar, who, 24))
        self.members.addItem(item)

    def _apply_voice_payload(self, payload: dict) -> None:
        if payload.get("name") and payload.get("nid"):
            self._upsert_member(payload)
        if self._voice_dialog:
            self._voice_dialog.apply_voice_event(payload)

    def on_packet(self, peer_id: str, packet: dict) -> None:
        sid = (packet.get("payload") or {}).get("server_id")
        if sid and sid != self.server_data.get("id"):
            return
        # Any room traffic is proof the link to the host is alive.
        self._last_room_event = time.time()
        self._rejoin_attempts = 0
        if self._reconnect_notice_shown:
            self._reconnect_notice_shown = False
            self.chat.append(system_html(T("server_reconnected")))
        handled = self.svc.handle_packet(peer_id, packet)
        if not handled:
            return
        kind = handled["kind"]
        payload = handled.get("payload") or {}
        if kind == "msg":
            if self.incoming_upload_label.isVisible() and payload.get("attachment"):
                self.incoming_upload_label.setVisible(False)
                self._incoming_upload_timer.stop()
            self._render_msg(payload)
        elif kind == "file_uploading":
            if payload.get("done"):
                self.incoming_upload_label.setVisible(False)
                self._incoming_upload_timer.stop()
            else:
                size = int(payload.get("size") or 0)
                size_str = f"{size / (1024 * 1024):.1f} MB" if size >= 1024 * 1024 else f"{max(1, size // 1024)} KB"
                self.incoming_upload_label.setText(
                    T(
                        "room_uploading_file",
                        sender=str(payload.get("sender") or T("member_unknown")),
                        name=str(payload.get("name") or T("attach_kind_file")),
                        size=size_str,
                    )
                )
                self.incoming_upload_label.setVisible(True)
                self._incoming_upload_timer.start()
        elif kind == "field_sync_resp":
            for m in payload.get("messages") or []:
                self._render_msg(m)
        elif kind == "joined":
            self.server_data["config"] = payload.get("config") or self.server_data.get("config", {})
            self.server_data["name"] = payload.get("name") or self.server_data.get("name", "")
            self.server_data["members"] = payload.get("members") or self.server_data.get("members", {})
            self.server_data["boards"] = payload.get("boards") or self.server_data.get("boards", {})
            self._chan_sig = None
            self._refresh_channels()
            self._sync_composer()
            self._refresh_server_info()
            self.chat.append(system_html(T("sys_joined_server")))
            self._sync_members(self.server_data.get("members") or {})
            for m in payload.get("history") or []:
                self._render_msg(m)
        elif kind == "denied":
            reason = str(payload.get("reason") or "")
            key = {
                "encryption required": "join_denied_encryption",
                "invalid room key": "join_denied_room_key",
                "banned": "join_denied_banned",
            }.get(reason)
            self.chat.append(
                system_html(T("join_denied", reason=T(key) if key else reason))
            )
        elif kind == "admin":
            if payload.get("config"):
                self.server_data["config"] = payload["config"]
            if payload.get("name"):
                self.server_data["name"] = payload["name"]
            self._chan_sig = None
            self._refresh_channels()
            self._refresh_server_info()
            if self._boards_hub:
                self._boards_hub.set_server_config(self.server_data.get("config", {}))
            for notice in payload.get("notices") or []:
                self.chat.append(system_html(notice_text(notice)))
        elif kind == "members":
            self.server_data["members"] = payload.get("members") or {}
            self._refresh_server_info()
            self._sync_members(self.server_data["members"])
        elif kind == "board_op":
            info = self.boards.handle_server_board(payload)
            if info and info["kind"] == "board_op" and self._boards_hub:
                op = info["op"]
                win = self._boards_hub.find_window(op.get("board_id", ""))
                if win:
                    win.apply_op(op)
            elif info and info["kind"] == "board_create" and self._boards_hub:
                board = info["board"]
                self._boards_hub.boards[board["id"]] = board
                self._boards_hub._add_board_item(board)
        elif kind == "screen":
            self._apply_screen_payload(payload)
        elif kind == "voice":
            # Screen signalling rides the voice envelope.  Routing it before
            # the voice handler keeps a screen offer from being mistaken for a
            # call and opening a voice session for a viewer who only wanted to
            # watch.
            if payload.get("sub") == "signal" and self._screen.handle_signal(payload):
                return
            self._apply_voice_payload(payload)

    def _on_connection_tick(self) -> None:
        """Ten seconds of quiet is a state change, and the status line says so."""
        self._check_connection()
        self._refresh_server_info()

    def _check_connection(self) -> None:
        """Re-join the room when the host link has gone quiet.

        The host never closes the window on us — the room, its history and any
        broadcast simply continue once the transport is restored.  Only the
        member side needs this: the host *is* the room.  Retrying forever is
        wrong too: a host that never answers has to end in the member being
        kicked, not in a window that silently rots.
        """
        if self.server_data.get("is_host") or self._host_gone:
            return
        if time.time() - self._last_room_event < 45.0:
            return
        if not self._reconnect_notice_shown:
            self._reconnect_notice_shown = True
            self.chat.append(system_html(T("server_reconnecting")))
        sid = str(self.server_data.get("id") or "")
        try:
            self.svc.rejoin(sid)
        except Exception as exc:  # noqa: BLE001 - retried on the next tick
            logger.debug("Rejoin attempt failed: %s", exc)
        self._rejoin_attempts += 1
        if self._rejoin_attempts >= self.HOST_GONE_AFTER_ATTEMPTS:
            if self.server_data.get("field"):
                # A Field never dies with its caretaker.  Ask for a fresh
                # election and keep the window open for the next host instead
                # of marking the room gone for good.
                self._rejoin_attempts = 0
                try:
                    self.network.submit({"op": "refresh_fields", "force": True})
                except Exception:
                    logger.debug("field refresh while reconnecting failed", exc_info=True)
                return
            self.host_gone_now()

    def host_gone_now(self) -> None:
        """The host is gone: stop everything and let the owner close the room."""
        if self._host_gone:
            return
        self._host_gone = True
        try:
            self._conn_timer.stop()
        except Exception:
            pass
        try:
            if self._screen.broadcasting or self._grabber is not None:
                self._stop_screen_share()
            self._close_viewer()
        except Exception:
            logger.debug("screen teardown after host loss failed", exc_info=True)
        try:
            self.chat.append(system_html(T("server_host_gone")))
        except Exception:
            pass
        self.host_gone.emit(str(self.server_data.get("id") or ""))

    def _handle_file_click(self, url) -> None:
        url_str = url.toString()
        if url_str.startswith(PROFILE_HREF_PREFIX):
            self._open_profile_link(url_str)
            return
        # The video poster opens the player; the file link underneath saves the
        # original bytes.  Keeping them apart means one click never does the
        # wrong thing.
        if url_str.startswith(VIDEO_HREF):
            att = attachment_by_id(self._attachments, url_str[len(VIDEO_HREF) :])
            if att:
                self._open_video(att)
            return
        # Attachments are rendered with a custom "finet-file:<id>" href; older
        # builds used "file:<base64>:<name>". Accept both so clicking a file
        # name actually saves it.
        if not url_str.startswith(("finet-file:", "file:")):
            return
        try:
            file_data, filename = attachment_from_url(self._attachments, url_str)
            save_path, _ = QFileDialog.getSaveFileName(self, T("dlg_save_file"), filename, "All Files (*)")
            if save_path:
                Path(save_path).write_bytes(file_data)
                QMessageBox.information(self, T("file_saved"), T("file_saved_to", path=save_path))
        except Exception as exc:
            QMessageBox.warning(self, T("error_title"), T("file_save_failed", error=T(str(exc))))


class FieldAdminPanel(QDialog):
    """Channel tools for a Field's creator, even while a caretaker hosts.

    Room-wide switches (voice, files, screen sharing) belong to the machine
    that enforces them, so this panel deliberately exposes only the list the
    creator owns and the host re-checks by nID.
    """

    def __init__(self, server_service, server_id: str, parent=None):
        super().__init__(parent)
        self.svc = server_service
        self.sid = str(server_id or "")
        self.window_ref = parent
        self.setWindowTitle(T("admin_title"))
        self.resize(460, 520)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(T("chan_chats")))
        self.channels = QListWidget()
        layout.addWidget(self.channels, 1)
        row = QHBoxLayout()
        self.btn_chat = QPushButton(T("chan_add_chat"))
        self.btn_voice = QPushButton(T("chan_add_voice"))
        self.btn_rename = QPushButton(T("chan_rename"))
        self.btn_delete = QPushButton(T("chan_delete"))
        for btn in (self.btn_chat, self.btn_voice, self.btn_rename, self.btn_delete):
            row.addWidget(btn)
        layout.addLayout(row)
        self.btn_export = QPushButton(T("export_chats"))
        self.btn_export.clicked.connect(
            lambda: _export_room_chats(self, self.svc, self.sid)
        )
        layout.addWidget(self.btn_export)

        self.actions_enabled = QCheckBox(T("actions_enable"))
        self.actions_admin_only = QCheckBox(T("actions_admin_only"))
        self.actions_enabled.setToolTip(T("actions_hint"))
        self.actions_admin_only.setToolTip(T("actions_hint"))
        cfg = self._room().get("config") or {}
        self.actions_enabled.setChecked(bool(cfg.get("actions_enabled", True)))
        self.actions_admin_only.setChecked(bool(cfg.get("actions_admin_only", False)))
        self.actions_admin_only.setEnabled(self.actions_enabled.isChecked())
        self.actions_enabled.toggled.connect(self.actions_admin_only.setEnabled)
        layout.addWidget(self.actions_enabled)
        layout.addWidget(self.actions_admin_only)
        self.btn_settings = QPushButton(T("admin_save"))
        self.btn_settings.clicked.connect(self._save_actions)
        layout.addWidget(self.btn_settings)

        close_btn = QPushButton(T("close"))
        close_btn.clicked.connect(self.accept)
        layout.addWidget(close_btn)
        self.btn_chat.clicked.connect(lambda: self._add("text"))
        self.btn_voice.clicked.connect(lambda: self._add("voice"))
        self.btn_rename.clicked.connect(self._rename)
        self.btn_delete.clicked.connect(self._delete)
        self.channels.itemSelectionChanged.connect(self._sync_buttons)
        self._reload()

    def _room(self) -> dict:
        return getattr(self.svc, "active", {}).get(self.sid) or {}

    def _reload(self) -> None:
        self.channels.clear()
        for chan in srv_proto.channels_of(self._room().get("config") or {}):
            name = str(chan.get("name") or "")
            if chan.get("id") == srv_proto.ACTIONS_CHANNEL:
                label = name or "#Actions"
            elif chan.get("kind") == "text":
                label = "# " + name
            else:
                label = "ГЧ  " + name
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, str(chan.get("id") or ""))
            item.setData(Qt.ItemDataRole.UserRole + 1, name)
            self.channels.addItem(item)
        self._sync_buttons()

    def _sync_buttons(self) -> None:
        item = self.channels.currentItem()
        cid = str(item.data(Qt.ItemDataRole.UserRole) or "") if item else ""
        has = bool(cid)
        # #Actions is fixed: the protocol refuses both edits as well.
        locked = cid == srv_proto.ACTIONS_CHANNEL
        self.btn_rename.setEnabled(has and not locked)
        self.btn_delete.setEnabled(has and not locked)

    def _save_actions(self) -> None:
        ok = self.svc.set_field_actions(
            self.actions_enabled.isChecked(),
            self.actions_admin_only.isChecked(),
            server_id=self.sid,
        )
        if not ok:
            QMessageBox.warning(self, T("msg_err"), T("admin_apply_failed"))
            return
        QTimer.singleShot(300, self._reload)
        self._refresh_window()

    def _add(self, kind: str) -> None:
        name, ok = QInputDialog.getText(self, T("chan_new_title"), T("chan_name_label"))
        if not ok or not str(name).strip():
            return
        self.svc.add_channel(str(name).strip(), kind, server_id=self.sid)
        QTimer.singleShot(300, self._reload)
        self._refresh_window()

    def _rename(self) -> None:
        item = self.channels.currentItem()
        if item is None:
            return
        cid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        current = str(item.data(Qt.ItemDataRole.UserRole + 1) or "") or item.text().split(" ", 1)[-1].lstrip()
        name, ok = QInputDialog.getText(
            self, T("chan_rename_title"), T("chan_name_label"), text=current
        )
        if not ok or not str(name).strip():
            return
        self.svc.rename_channel(cid, str(name).strip(), server_id=self.sid)
        QTimer.singleShot(300, self._reload)
        self._refresh_window()

    def _delete(self) -> None:
        item = self.channels.currentItem()
        if item is None:
            return
        cid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if cid == srv_proto.ACTIONS_CHANNEL:
            QMessageBox.information(self, T("chan_delete"), T("chan_actions_locked"))
            return
        if cid in srv_proto.CHANNEL_LOCKED:
            QMessageBox.information(self, T("chan_delete"), T("chan_locked"))
            return
        self.svc.delete_channel(cid, server_id=self.sid)
        QTimer.singleShot(300, self._reload)
        self._refresh_window()

    def _refresh_window(self) -> None:
        if self.window_ref is not None and hasattr(self.window_ref, "_refresh_channels"):
            self.window_ref._chan_sig = None
            QTimer.singleShot(320, self.window_ref._refresh_channels)


class AdminPanel(QDialog):
    def __init__(self, server_service, parent=None, server_id: str = ""):
        super().__init__(parent)
        self.svc = server_service
        self.sid = str(server_id or getattr(server_service, "current_id", "") or "")
        self.setWindowTitle(T("admin_title"))
        self.resize(580, 520)
        layout = QFormLayout(self)
        current = (self.svc.active.get(self.sid) if self.sid else None) or self.svc.current_data
        config = current.get("config", {})

        self.name_edit = QLineEdit(current.get("name", ""))
        self.msg_limit = QSpinBox()
        self.msg_limit.setRange(1, 10000)
        self.msg_limit.setValue(int(config.get("max_msg_len", 500) or 500))
        self.file_limit = QSpinBox()
        self.file_limit.setRange(0, 100)
        self.file_limit.setValue(int(config.get("max_file_bytes", 0) or 0) // (1024 ** 3))
        self.enable_voice = QCheckBox()
        self.enable_voice.setChecked(config.get("voice_enabled", True))
        self.enable_files = QCheckBox()
        self.enable_files.setChecked(config.get("files_enabled", True))
        self.enable_photos = QCheckBox()
        self.enable_photos.setChecked(config.get("photos_enabled", True))
        self.enable_videos = QCheckBox()
        self.enable_videos.setChecked(config.get("videos_enabled", True))
        self.video_limit = QSpinBox()
        self.video_limit.setRange(0, SERVER_MAX_VIDEO_MB)
        self.video_limit.setSuffix(" MB")
        self.video_limit.setValue(int(config.get("max_video_bytes", 0) or 0) // (1024 ** 2))
        self.video_seconds = QSpinBox()
        self.video_seconds.setRange(0, SERVER_MAX_VIDEO_SECONDS)
        self.video_seconds.setSuffix(" s")
        self.video_seconds.setValue(int(config.get("max_video_seconds", 0) or 0))
        self.enable_gifs = QCheckBox()
        self.enable_gifs.setChecked(config.get("gifs_enabled", True))
        self.enable_boards = QCheckBox()
        self.enable_boards.setChecked(config.get("boards_enabled", True))
        self.boards_admin_only = QCheckBox()
        self.boards_admin_only.setChecked(config.get("boards_admin_only", False))
        self.enable_screen = QCheckBox()
        self.enable_screen.setChecked(config.get("screen_share_enabled", True))
        self.screen_mode = QComboBox()
        self.screen_mode.addItem(T("admin_screen_mode_all"), "all")
        self.screen_mode.addItem(T("admin_screen_mode_admins"), "admins")
        self.screen_mode.setCurrentIndex(
            max(0, self.screen_mode.findData(screen_svc.screen_mode(config)))
        )
        # The mode is meaningless with sharing switched off, so it follows the
        # master switch instead of silently keeping a value nobody can see.
        self.screen_mode.setEnabled(self.enable_screen.isChecked())
        self.enable_screen.toggled.connect(self.screen_mode.setEnabled)
        self.is_public = QCheckBox()
        self.is_public.setChecked(bool(config.get("public", False)))
        self.guests_see_fms = QCheckBox()
        self.guests_see_fms.setChecked(bool(config.get("guests_see_fms", True)))

        save_btn = QPushButton(T("admin_save"))
        save_btn.clicked.connect(self._save)
        export_btn = QPushButton(T("export_chats"))
        export_btn.clicked.connect(
            lambda: _export_room_chats(self, self.svc, self.sid)
        )
        self.btn_export = export_btn
        layout.addRow(T("admin_server_name"), self.name_edit)
        layout.addRow(T("admin_max_msg"), self.msg_limit)
        layout.addRow(T("admin_max_file_gb"), self.file_limit)
        layout.addRow(T("admin_voice"), self.enable_voice)
        layout.addRow(T("admin_screen_share"), self.enable_screen)
        layout.addRow(T("admin_screen_mode"), self.screen_mode)
        layout.addRow(T("admin_files"), self.enable_files)
        layout.addRow(T("admin_photos"), self.enable_photos)
        layout.addRow(T("admin_videos"), self.enable_videos)
        layout.addRow(T("admin_video_max_mb"), self.video_limit)
        layout.addRow(T("admin_video_max_sec"), self.video_seconds)
        layout.addRow(T("admin_gifs"), self.enable_gifs)
        layout.addRow(T("admin_boards"), self.enable_boards)
        layout.addRow(T("admin_boards_admin_only"), self.boards_admin_only)
        layout.addRow(T("admin_public"), self.is_public)
        layout.addRow(T("admin_guests_see_fms"), self.guests_see_fms)
        # The panel writes nothing until "apply" — so say when something is
        # pending instead of letting a moved slider look like it took effect.
        self.unsaved = UnsavedBar(self._save)
        layout.addRow(self.unsaved)
        layout.addRow(export_btn)
        layout.addRow(save_btn)
        self.unsaved.watch(
            self.name_edit, self.msg_limit, self.file_limit, self.enable_voice,
            self.enable_files, self.enable_photos, self.enable_videos,
            self.video_limit, self.video_seconds, self.enable_gifs,
            self.enable_boards, self.boards_admin_only, self.enable_screen,
            self.screen_mode, self.is_public, self.guests_see_fms,
        )

    def closeEvent(self, a0) -> None:
        if not self.unsaved.confirm_close():
            a0.ignore()
            return
        super().closeEvent(a0)

    def _save(self) -> bool:
        updates = {
            "name": self.name_edit.text().strip(),
            "max_msg_len": self.msg_limit.value(),
            "max_file_gb": self.file_limit.value(),
            "voice_enabled": self.enable_voice.isChecked(),
            "screen_share_enabled": self.enable_screen.isChecked(),
            "screen_share_mode": str(self.screen_mode.currentData() or "all"),
            "files_enabled": self.enable_files.isChecked(),
            "photos_enabled": self.enable_photos.isChecked(),
            "videos_enabled": self.enable_videos.isChecked(),
            "max_video_mb": self.video_limit.value(),
            "max_video_seconds": self.video_seconds.value(),
            "gifs_enabled": self.enable_gifs.isChecked(),
            "boards_enabled": self.enable_boards.isChecked(),
            "boards_admin_only": self.boards_admin_only.isChecked(),
            "public": self.is_public.isChecked(),
            "guests_see_fms": self.guests_see_fms.isChecked(),
        }
        notices = self.svc.apply_admin(updates, server_id=self.sid)
        if not notices:
            QMessageBox.warning(self, T("msg_err"), T("admin_apply_failed"))
            return False
        self.unsaved.set_saved()
        self.accept()
        return True


class ServersView(QWidget):
    media_activity_changed = pyqtSignal()

    def __init__(self, account, network, server_service, board_service, parent=None, password: str = ""):
        super().__init__(parent)
        self.account = account
        self.network = network
        self.svc = server_service
        self.board_service = board_service
        # Needed to persist per-account choices made from inside a room (the
        # audio devices, the GIF key).  Without it those saves raise and the
        # setting silently does not stick.
        self.password = password
        self._windows: Dict[str, ServerWindow] = {}
        #: Unread counts per room, keyed by server id.  They come from the same
        #: per-chat state table the private chats use, so a room keeps counting
        #: while its window is closed and survives a restart.
        self._unread: Dict[str, int] = {}
        #: Room id -> the line the user was typing there, restored when the
        #: room is opened again.
        self._drafts: Dict[str, str] = {}
        # Rooms are read on the network thread, which runs asyncio and owns no
        # Qt event loop — a signal is the only way for its answer to reach this
        # thread, so the view connects to it itself.
        try:
            self.network.servers_restored.connect(self.on_restored_servers)
        except Exception:
            pass

        root = QVBoxLayout(self)

        create_row = QHBoxLayout()
        self.create_name = QLineEdit()
        self.create_name.setPlaceholderText(T("server_name_placeholder"))
        self.btn_create = QPushButton(T("create_server"))
        self.btn_create.clicked.connect(self._create_server)
        create_row.addWidget(self.create_name, 1)
        create_row.addWidget(self.btn_create)

        join_row = QHBoxLayout()
        self.join_code = QLineEdit()
        self.join_code.setPlaceholderText(T("fms_code_placeholder"))
        self.join_host = QLineEdit()
        self.join_host.setPlaceholderText(T("fms_host_placeholder"))
        self.btn_join = QPushButton(T("join_server"))
        self.btn_join.clicked.connect(self._join_server)
        join_row.addWidget(self.join_code, 2)
        join_row.addWidget(self.join_host, 2)
        join_row.addWidget(self.btn_join)

        self.servers = QListWidget()
        dsstyle.apply_ds_list(self.servers, 20)
        self.servers.itemDoubleClicked.connect(self._open_selected)
        self.btn_open = QPushButton(T("open_selected"))
        self.btn_open.clicked.connect(self._open_selected)
        self.btn_open_export = QPushButton(T("fijson_open"))
        self.btn_open_export.clicked.connect(lambda: open_fijson_viewer(self))

        self.lbl_servers = QLabel(T("servers_title"))
        self.lbl_servers.setObjectName("dsCategory")
        self.lbl_public = QLabel(T("public_servers_title"))
        self.lbl_public.setObjectName("dsCategory")
        dsstyle.style_list(self)
        root.addLayout(create_row)
        root.addLayout(join_row)
        root.addWidget(self.lbl_servers)
        root.addWidget(self.servers, 1)
        open_row = QHBoxLayout()
        open_row.addWidget(self.btn_open, 1)
        open_row.addWidget(self.btn_open_export, 1)
        root.addLayout(open_row)

        root.addWidget(self.lbl_public)
        self.public_servers = QListWidget()
        dsstyle.apply_ds_list(self.public_servers, 20)
        self.public_servers.setMaximumHeight(120)
        self.public_servers.itemDoubleClicked.connect(self._join_public_selected)
        root.addWidget(self.public_servers)

        public_row = QHBoxLayout()
        self.btn_refresh_public = QPushButton(T("refresh"))
        self.btn_refresh_public.setToolTip(T("refresh_hint"))
        self.btn_refresh_public.clicked.connect(self._refresh_public_servers)
        self.public_status = QLabel("")
        self.public_status.setStyleSheet("color:#888;")
        public_row.addWidget(self.btn_refresh_public)
        public_row.addWidget(self.public_status, 1)
        root.addLayout(public_row)

        self.btn_join_public = QPushButton(T("join_public_selected"))
        self.btn_join_public.clicked.connect(self._join_public_selected)
        root.addWidget(self.btn_join_public)

        try:
            self.network.public_servers_changed.connect(self._on_public_servers)
        except Exception:
            pass
        try:
            self.network.chat_states_ready.connect(self.on_chat_states)
            self.network.chat_unread_changed.connect(self.on_chat_unread)
        except Exception:
            pass
        self._pub_timer = QTimer(self)
        self._pub_timer.setInterval(5000)
        self._pub_timer.timeout.connect(lambda: self.network.submit({"op": "refresh_public_servers"}))
        self._pub_timer.start()

    def retranslate(self) -> None:
        """Re-draw every label in this tab for the newly chosen language."""
        self.create_name.setPlaceholderText(T("server_name_placeholder"))
        self.btn_create.setText(T("create_server"))
        self.join_code.setPlaceholderText(T("fms_code_placeholder"))
        self.join_host.setPlaceholderText(T("fms_host_placeholder"))
        self.btn_join.setText(T("join_server"))
        self.btn_open.setText(T("open_selected"))
        self.btn_open_export.setText(T("fijson_open"))
        self.lbl_servers.setText(T("servers_title"))
        self.lbl_public.setText(T("public_servers_title"))
        self.btn_refresh_public.setText(T("refresh"))
        self.btn_refresh_public.setToolTip(T("refresh_hint"))
        self.btn_join_public.setText(T("join_public_selected"))
        # Room rows carry a translated "(host)" suffix, so the list is rebuilt
        # rather than patched.
        self._refresh_list()
        # The status line is redrawn from the list we already hold; waiting for
        # the next network round would leave the old language up indefinitely.
        found = self.public_servers.count()
        self.public_status.setText(T("public_servers_found", count=found) if found else "")
        for window in self._windows.values():
            retranslate_window = getattr(window, "retranslate", None)
            if retranslate_window:
                retranslate_window()

    def on_chat_states(self, rows: list) -> None:
        """Seed the room badges and drafts from the stored per-chat state."""
        changed = False
        for row in rows or []:
            cid = str((row or {}).get("chat_id") or "")
            if not cid.startswith("server:"):
                continue
            sid = cid.split(":", 1)[1]
            count = max(0, int((row or {}).get("unread") or 0))
            self._unread[sid] = count
            draft = str((row or {}).get("draft") or "")
            if draft:
                self._drafts[sid] = draft
            if count:
                changed = True
        if changed:
            self._refresh_list()

    def on_chat_unread(self, chat_id: str, count: int) -> None:
        chat_id = str(chat_id or "")
        if not chat_id.startswith("server:"):
            return
        sid = chat_id.split(":", 1)[1]
        if int(count) > 0:
            self._unread[sid] = int(count)
        else:
            self._unread.pop(sid, None)
        self._refresh_list()

    def mark_room_read(self, sid: str) -> None:
        """The user opened this room: its badge clears and the read is stored."""
        if not sid:
            return
        self._unread.pop(sid, None)
        self._refresh_list()
        if getattr(self.network, "_loop", None) is not None:
            self.network.submit(
                {"op": "mark_read", "chat_id": self.svc.room_chat_id(sid)}
            )

    def _refresh_public_servers(self) -> None:
        """Re-ask the network which servers exist, not just what we cached."""
        self.btn_refresh_public.setEnabled(False)
        self.public_status.setText(T("refreshing"))
        # A forced round waits on handshakes, so its answer can simply never
        # come.  The periodic timer keeps the list alive; the button must not
        # stay dead because one peer did not answer.
        QTimer.singleShot(8000, self._end_public_refresh)
        self.network.submit({"op": "refresh_public_servers", "force": True})

    def _end_public_refresh(self) -> None:
        if not self.btn_refresh_public.isEnabled():
            self.btn_refresh_public.setEnabled(True)
            if self.public_status.text() == T("refreshing"):
                self.public_status.setText("")

    def _on_public_servers(self, servers: list) -> None:
        self.public_servers.clear()
        for rec in servers or []:
            sid = rec.get("server_id", "")
            label = f"{rec.get('name', sid[:8])}  [{sid[:8]}]"
            net = network_badge(self.account, rec.get("network"))
            if net:
                label += f"  ·  {net}"
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, rec)
            item.setIcon(finet_icons.icon("hash", dsstyle.DS_MUTED, 18))
            self.public_servers.addItem(item)
        self.btn_refresh_public.setEnabled(True)
        self.public_status.setText(T("public_servers_found", count=len(servers or [])))

    def _join_public_selected(self, *_args) -> None:
        item = self.public_servers.currentItem()
        if not item:
            return
        rec = item.data(Qt.ItemDataRole.UserRole) or {}
        code = rec.get("join_code", "")
        if not code:
            QMessageBox.information(self, T("servers_title"), T("server_invite_required"))
            return
        try:
            self.svc.join_server(code)
        except DuplicateServerError as exc:
            sid = str(exc.value or "")
            window = self._ensure_window(sid) if sid else None
            if window is not None:
                window.show()
                window.raise_()
                window.activateWindow()
            else:
                QMessageBox.warning(self, T("msg_err"), T(self._duplicate_key(exc.reason)))
            return
        except Exception as e:
            QMessageBox.warning(self, T("msg_err"), str(e))
            return
        self._refresh_list()

    def _server_text(self, sid: str, server: dict, unread_by_sid: dict) -> str:
        title = server.get("name") or sid
        suffix = f" ({T('role_host')})" if server.get("is_host") else ""
        net = network_badge(self.account, server.get("network"))
        if net:
            suffix += f"  ·  {net}"
        unread = int(unread_by_sid.get(sid) or 0)
        badge = f"  \u25cf{unread}" if unread > 0 else ""
        return title + suffix + badge

    def refresh_network_label(self) -> None:
        """Redraw the rows when the set of active networks changes."""
        self._refresh_list()

    def _refresh_list(self) -> None:
        selected_sid = ""
        current = self.servers.currentItem()
        if current:
            selected_sid = current.data(Qt.ItemDataRole.UserRole) or ""
        # Fields are rooms too, but they live in their own tab: showing them
        # here as well would make the user think there are two copies.
        rows = [(sid, server) for sid, server in self.svc.active.items() if not server.get("field")]
        # Rebuilding the rows means destroying them; that happened on every
        # language switch and every room-list update, and it is where a native
        # crash surfaced.  With the same rooms on screen only their captions
        # change, so the rows are rewritten in place.
        same_rows = self.servers.count() == len(rows) and all(
            (self.servers.item(i).data(Qt.ItemDataRole.UserRole) or "") == sid
            for i, (sid, _server) in enumerate(rows)
        )
        if same_rows:
            for i, (sid, server) in enumerate(rows):
                self.servers.item(i).setText(self._server_text(sid, server, self._unread))
            return
        self.servers.clear()
        for sid, server in rows:
            item = QListWidgetItem(self._server_text(sid, server, self._unread))
            item.setData(Qt.ItemDataRole.UserRole, sid)
            item.setIcon(finet_icons.icon("voice", dsstyle.DS_MUTED, 18))
            self.servers.addItem(item)
            if sid == selected_sid:
                self.servers.setCurrentItem(item)

    def on_restored_servers(self, rows: list) -> None:
        """Recreate saved rooms and their transcripts after a restart.

        The database lives on the network thread, so the transcript is read
        there and rides along with the room; this slot only rebuilds the model
        and the list on the GUI thread.
        """
        if not rows:
            return
        for row in rows:
            sid = str((row or {}).get("id") or "")
            if not sid:
                continue
            history = [_history_payload(sid, m) for m in (row.get("messages") or [])]
            server = self.svc.restore_server(row, history)
            if server is not None:
                server["history"] = history
        self._refresh_list()

    def _ensure_window(self, sid: str) -> Optional[ServerWindow]:
        server = self.svc.active.get(sid)
        if not server:
            return None
        window = self._windows.get(sid)
        if window is None:
            window = ServerWindow(
                server, self.account, self.network, self.svc, self.board_service, self,
                password=self.password,
            )
            window.host_gone.connect(self._kick_room)
            window.foreground_changed.connect(self._on_room_foreground)
            window.media_activity_changed.connect(self.media_activity_changed.emit)
            window.load_draft(self._drafts.get(sid, ""))
            self._windows[sid] = window
        return window

    def active_media_window(self) -> Optional[ServerWindow]:
        for window in list(self._windows.values()):
            if window is None or sip.isdeleted(window):
                continue
            state = window.media_state()
            if state.get("in_voice") or state.get("sharing"):
                return window
        return None

    def open_room(self, sid: str) -> Optional[ServerWindow]:
        """Show the window of a room, creating it if needed.

        The Fields tab uses this to open a field after joining or creating it;
        the window itself is the normal room window, with chat, voice and
        boards already wired.
        """
        window = self._ensure_window(str(sid or ""))
        if window is not None:
            window.show()
            window.raise_()
            window.activateWindow()
        return window

    def _on_room_foreground(self, sid: str) -> None:
        """The service needs to know which room is on screen.

        Only that one reads its messages as they arrive; every other room,
        including one whose window is open but behind, counts them up.
        """
        self.svc.foreground_room = sid or ""
        if sid:
            self.mark_room_read(sid)

    def flush_drafts(self) -> None:
        """Write out every open room's unfinished line.

        The hub calls this before the network thread stops: a queued command
        does not survive the shutdown, and a half-typed message must not vanish.
        """
        for window in self._windows.values():
            try:
                window._save_draft()
            except Exception:
                logger.debug("room draft flush failed", exc_info=True)

    def on_peer_lost(self, peer_id: str) -> None:
        """A peer link died: kick everybody out of the rooms that peer hosted."""
        peer_id = str(peer_id or "")
        if not peer_id:
            return
        for sid, server in list(self.svc.active.items()):
            if server.get("is_host") or server.get("field"):
                # A Field outlives its caretaker: the election names the next
                # online member and that one reopens the room, so a dropped
                # link is a failover, not an eviction.
                continue
            if str(server.get("host_peer") or "") == peer_id:
                window = self._windows.get(sid)
                if window is not None:
                    window.host_gone_now()
                else:
                    self._kick_room(sid)

    def _kick_room(self, sid: str) -> None:
        """Close a room whose host is gone, and forget it."""
        sid = str(sid or "")
        if not sid:
            return
        server = self.svc.active.get(sid) or {}
        if server.get("field"):
            # The room entry has to survive: losing the caretaker is how a
            # Field changes hands.  Only this window goes away.
            window = self._windows.pop(sid, None)
            if window is not None:
                try:
                    window.close()
                except Exception:
                    logger.debug("closing a field window failed", exc_info=True)
            return
        window = self._windows.pop(sid, None)
        self.svc.active.pop(sid, None)
        self._unread.pop(sid, None)
        self._drafts.pop(sid, None)
        if getattr(self.svc, "current_id", "") == sid:
            self.svc.current_id = ""
        if window is not None:
            try:
                window.close()
            except Exception:
                logger.debug("closing a hostless room failed", exc_info=True)
            window.deleteLater()
        self._refresh_list()

    def _create_server(self) -> None:
        name = self.create_name.text().strip() or T("server_default_name", name=self.account.name)
        try:
            server = self.svc.create_server(name)
        except DuplicateServerError as exc:
            QMessageBox.warning(self, T("msg_err"), T(self._duplicate_key(exc.reason)))
            return
        except Exception as exc:  # noqa: BLE001 - a raising slot aborts PyQt6
            logger.exception("server creation failed")
            QMessageBox.warning(self, T("msg_err"), str(exc))
            return
        self.create_name.clear()
        self._refresh_list()
        window = self._ensure_window(server["id"])
        if window:
            window.show()
            window.raise_()
            window.activateWindow()

    @staticmethod
    def _duplicate_key(reason: str) -> str:
        return {
            "duplicate-name": "server_duplicate_name",
            "duplicate-id": "server_duplicate_name",
            "empty-name": "server_empty_name",
            "already-joined": "server_already_joined",
        }.get(str(reason or ""), "server_duplicate_name")

    def _join_server(self) -> None:
        code, embedded_host = _split_join_input(self.join_code.text())
        if not code:
            QMessageBox.warning(self, T("msg_err"), T("fms_enter_first"))
            return
        try:
            host_text = self.join_host.text().strip() or embedded_host
            host, port = _parse_host_port(host_text, DEFAULT_TCP_PORT)
            server = self.svc.join_server(code, host=host, port=port)
            self._refresh_list()
            window = self._ensure_window(server["id"])
            if window:
                window.show()
                window.raise_()
                window.activateWindow()
        except DuplicateServerError as exc:
            # Already in that room: open it instead of duplicating the record.
            sid = str(exc.value or "")
            window = self._ensure_window(sid) if sid else None
            if window is not None:
                QMessageBox.information(self, T("msg_err"), T("server_already_joined"))
                window.show()
                window.raise_()
                window.activateWindow()
            else:
                QMessageBox.warning(self, T("msg_err"), T(self._duplicate_key(exc.reason)))
        except Exception as exc:
            QMessageBox.warning(self, T("msg_err"), str(exc))

    def _open_selected(self, *_args) -> None:
        item = self.servers.currentItem()
        if not item:
            return
        sid = item.data(Qt.ItemDataRole.UserRole) or ""
        window = self._ensure_window(sid)
        if window:
            window.show()
            window.raise_()
            window.activateWindow()

    def on_packet(self, peer_id: str, packet: dict) -> None:
        payload = packet.get("payload") or {}
        sid = payload.get("server_id")
        if sid and sid in self.svc.active:
            window = self._ensure_window(sid)
            if window:
                window.on_packet(peer_id, packet)
            # Rebuilding the list on every packet (voice state, screen state,
            # each file chunk) kept the GUI thread busy for nothing; only these
            # change what the list shows.
            if packet.get("action") in ("join_ok", "admin"):
                self._refresh_list()
