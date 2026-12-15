"""Main hub after authentication."""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path

from typing import List

from PyQt6.QtCore import QObject, QSize, Qt, QEvent, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QColor, QCursor, QDesktopServices, QIcon, QKeySequence, QPainter, QPixmap, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QFileDialog,
    QFontComboBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSlider,
    QSpinBox,
    QSystemTrayIcon,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from finet.core.account import (
    DESCRIPTION_MAX_CHARS,
    MOOD_MAX_CHARS,
    STATUS_MAX_CHARS,
    clean_description,
    clean_gender,
    clean_mood_color,
    clean_mood_label,
    clean_status,
    notification_allowed,
    save_account,
    unlock_peer_private,
    update_mutable_profile,
)
from finet.core.audio import (
    CALL_LIMIT_SECONDS,
    DEFAULT_CALL_SOUND,
    DEFAULT_NOTIFY_SOUND,
    NOTIFY_LIMIT_SECONDS,
    import_custom_sound,
    sounds_in,
    validate_sound,
)
from finet.core.backup import (
    build_backup_payload,
    create_backup,
    read_backup_json,
    restore_backup,
)
from finet.core.config import (
    DOWNLOADS_DIR,
    ICONS_DIR,
    SOUNDS_DIR,
    TEMP_DIR,
    TRANSPORT_AUTO,
    TRANSPORT_BOOTSTRAP,
    TRANSPORT_CONNECTIONS,
    TRANSPORT_DHT,
    TRANSPORT_SERVER,
    set_custom_ice_servers,
)
from finet.version import VERSION as APP_VERSION
from finet.network.thread import NetworkThread
from finet.services.bayevery_service import BayEveryService
from finet.services.board_service import BoardService
from finet.services.field_service import FieldService
from finet.services.server_service import ServerService
from finet.services.t2t_service import T2TService
from finet.ui.app_icon import (
    DEFAULT_ICON_TOKEN,
    apply_app_icon,
    icon_catalogue,
    import_custom_icon,
    load_icon,
)
from finet.ui.bayevery import BayEveryView
from finet.ui.connections import ConnectionsView
from finet.ui.account_devices import AccountDevicesBox
from finet.ui.devices import (
    DeviceProbe,
    camera_probing_combo,
    fill_audio_combo,
    fill_camera_combo,
    selected_device,
)
from finet.ui.i18n import T, gender_text, set_lang
from finet.ui.drop import DropView
from finet.ui.fields import FieldsView
from finet.ui.info import AboutDialog, ImportantInfoDialog
from finet.ui.motion import PulseDot
from finet.ui.network_settings import NetworkSettingsTab
from finet.ui.profile_media import (
    BANNER_HEIGHT,
    BANNER_WIDTH,
    IMAGE_FILTER,
    avatar_from_file,
    banner_from_file,
)
from finet.ui.servers import ServersView
from finet.ui.t2t import T2TView
from finet.ui.themes import (
    THEME_NAMES,
    account_custom_theme,
    apply_interface_font,
    apply_theme,
    clean_custom_theme,
    clean_custom_theme_library,
    clean_custom_theme_name,
    find_custom_theme,
    normalize_theme,
)
from finet.ui import emoji_pack
from finet.ui import icons as finet_icons
from finet.ui.clipboard_history import ClipboardHistoryDialog, ClipboardHistoryManager
from finet.ui.games import FavoriteGamesEditor
from finet.ui.global_search import GlobalSearchDialog
from finet.ui.lock_screen import LockDialog
from finet.ui.unsaved import UnsavedBar, confirm_unsaved
from finet.ui.vu_meter import MicLevelMeter
from finet.ui.whats_new import WhatsNewDialog
from finet.ui.widgets import AvatarWidget, BannerWidget, ProfileHeader, display_color
from finet.ui.widgets.audio import play_audio_file

logger = logging.getLogger("finet.ui.hub")


class SettingsTab(QWidget):
    icon_changed = pyqtSignal()
    look_changed = pyqtSignal()
    settings_saved = pyqtSignal()

    def __init__(
        self,
        account,
        password: str,
        parent=None,
        on_language_changed=None,
        on_connections_tab_changed=None,
        network=None,
    ):
        super().__init__(parent)
        self.account = account
        self.password = password
        self.network = network
        self.on_language_changed = on_language_changed
        self.on_connections_tab_changed = on_connections_tab_changed
        self.settings_tabs = QTabWidget(self)
        self._label_keys = []

        def _make_subtab():
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            page = QWidget()
            form = QFormLayout(page)
            scroll.setWidget(page)
            return scroll, form

        self._tab_general_scroll, self._layout_general = _make_subtab()
        self._tab_t2t_scroll, self._layout_t2t = _make_subtab()
        self._tab_notify_scroll, self._layout_notify = _make_subtab()
        self._tab_sound_scroll, self._layout_sound = _make_subtab()
        self._tab_hotkeys_scroll, self._layout_hotkeys = _make_subtab()
        self._tab_automation_scroll, self._layout_automation = _make_subtab()
        self._tab_privacy_scroll, self._layout_privacy = _make_subtab()
        self._tab_recovery_scroll, self._layout_recovery = _make_subtab()
        self._tab_voice_scroll = self._tab_sound_scroll
        self._layout_voice = self._layout_sound
        self._tab_chats_scroll = self._tab_t2t_scroll
        self._layout_chats = self._layout_t2t
        self._layout = self._layout_general

        self.settings_tabs.addTab(self._tab_general_scroll, T("settings_tab_general"))
        self.settings_tabs.addTab(self._tab_t2t_scroll, T("settings_tab_t2t"))
        self.settings_tabs.addTab(self._tab_notify_scroll, T("settings_notify_tab"))
        self.settings_tabs.addTab(self._tab_sound_scroll, T("settings_tab_sound"))
        self.settings_tabs.addTab(self._tab_hotkeys_scroll, T("settings_tab_hotkeys"))
        self.settings_tabs.addTab(self._tab_automation_scroll, T("settings_tab_automation"))
        self.settings_tabs.addTab(self._tab_privacy_scroll, T("settings_tab_privacy_devices"))
        self.settings_tabs.addTab(self._tab_recovery_scroll, T("settings_tab_recovery"))

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.settings_tabs, 1)

        self.theme = QComboBox()
        self._reload_theme_choices(select=str(getattr(account, "theme", "") or ""))
        self.btn_custom_theme = QPushButton(T("custom_theme_btn"))
        self.btn_custom_theme.clicked.connect(self._open_custom_theme)
        theme_row = self._row_with_button(self.theme, self.btn_custom_theme)
        self.lang = QComboBox()
        self.lang.addItems(["RU", "EN"])
        self.lang.setCurrentText(account.lang)
        self.interface_font = QFontComboBox()
        self._saved_interface_font = str(getattr(account, "interface_font", "") or "")
        if self._saved_interface_font:
            from PyQt6.QtGui import QFont

            self.interface_font.setCurrentFont(QFont(self._saved_interface_font))
        self._initial_interface_font = self.interface_font.currentFont().family()
        self.connections_tab = QCheckBox(T("connections_tab_toggle"))
        self.connections_tab.setChecked(bool(getattr(account, "connections_tab", False)))
        self.connections_tab.setToolTip(T("connections_tab_hint"))
        self.connections_tab.toggled.connect(self._on_connections_tab_toggled)
        self.chk_minimize_to_tray = QCheckBox(T("minimize_to_tray_toggle"))
        self.chk_minimize_to_tray.setChecked(bool(getattr(account, "minimize_to_tray", True)))
        self.chk_show_media_history = QCheckBox(T("show_media_history_toggle"))
        self.chk_show_media_history.setChecked(bool(getattr(account, "show_media_history", True)))
        self.chk_t2t_status_tabs = QCheckBox(T("t2t_status_tabs_toggle"))
        self.chk_t2t_status_tabs.setChecked(bool(getattr(account, "t2t_status_tabs", True)))
        self.chk_compacted_mode = QCheckBox(T("compacted_mode_toggle"))
        self.chk_compacted_mode.setChecked(bool(getattr(account, "compacted_mode", False)))
        self.chk_scroll_down_btn = QCheckBox(T("show_scroll_down_toggle"))
        self.chk_scroll_down_btn.setChecked(bool(getattr(account, "show_scroll_down_btn", True)))
        self.chk_t2t_formatting = QCheckBox(T("t2t_formatting_enable"))
        self.chk_t2t_formatting.setChecked(bool(getattr(account, "t2t_formatting_enabled", True)))
        self.chk_ghost_mode = QCheckBox(T("ghost_mode_toggle"))
        self.chk_ghost_mode.setChecked(bool(getattr(account, "ghost_mode", False)))
        self.lbl_ghost_hint = QLabel(T("ghost_mode_hint"))
        self.lbl_ghost_hint.setWordWrap(True)
        self.lbl_ghost_hint.setStyleSheet("color: palette(mid);")
        self.voice_note_key = QLineEdit(str(getattr(account, "voice_note_key", "V") or "V"))
        self.voice_note_key.setMaxLength(12)
        self.chk_global_search_hotkey = QCheckBox(T("global_search_hotkey_label"))
        self.chk_global_search_hotkey.setChecked(bool(getattr(account, "global_search_hotkey_enabled", True)))
        self.global_search_hotkey_edit = QLineEdit(str(getattr(account, "global_search_hotkey", "Ctrl+K") or "Ctrl+K"))
        self.global_search_hotkey_edit.setMaxLength(32)
        self.chk_lock_hotkey = QCheckBox(T("lock_hotkey_enable"))
        self.chk_lock_hotkey.setChecked(bool(getattr(account, "lock_hotkey_enabled", True)))
        self.lock_hotkey_edit = QLineEdit(str(getattr(account, "lock_hotkey", "Ctrl+L") or "Ctrl+L"))
        self.lock_hotkey_edit.setMaxLength(32)
        self.chk_clip_hotkey = QCheckBox(T("clip_hotkey_enable"))
        self.chk_clip_hotkey.setChecked(bool(getattr(account, "clipboard_history_enabled", True)))
        self.clip_hotkey_edit = QLineEdit(str(getattr(account, "clipboard_hotkey", "Ctrl+Shift+V") or "Ctrl+Shift+V"))
        self.clip_hotkey_edit.setMaxLength(32)
        self.lbl_tab_switch_hotkeys_hint = QLabel(T("tab_switch_hotkeys_hint"))
        self.lbl_tab_switch_hotkeys_hint.setWordWrap(True)
        self.lbl_tab_switch_hotkeys_hint.setStyleSheet("color: palette(mid);")
        self.app_icon = QComboBox()
        self.app_icon.setIconSize(QSize(20, 20))
        self.btn_icon = QPushButton(T("app_icon_add"))
        self.btn_icon.clicked.connect(self._add_icon)
        self._reload_icons()
        icon_row = self._row_with_button(self.app_icon, self.btn_icon)
        self.notify = QComboBox()
        self.call_sound = QComboBox()
        self.btn_notify_add = QPushButton(T("sound_add"))
        self.btn_notify_add.clicked.connect(lambda: self._add_sound("notify"))
        self.btn_call_add = QPushButton(T("sound_add"))
        self.btn_call_add.clicked.connect(lambda: self._add_sound("call"))
        self._reload_sounds()
        notify_row = self._row_with_button(self.notify, self.btn_notify_add)
        call_row = self._row_with_button(self.call_sound, self.btn_call_add)
        self.downloads_dir = QLineEdit(getattr(account, "downloads_dir", "") or "")
        self.downloads_dir.setPlaceholderText(DOWNLOADS_DIR.name)
        self.btn_downloads = QPushButton(T("browse"))
        self.btn_downloads.clicked.connect(self._choose_downloads_dir)
        downloads_row = QWidget()
        downloads_layout = QHBoxLayout(downloads_row)
        downloads_layout.setContentsMargins(0, 0, 0, 0)
        downloads_layout.addWidget(self.downloads_dir, 1)
        downloads_layout.addWidget(self.btn_downloads)
        self.nid = QLabel(account.nid)
        self.nid.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.linklocal = QLabel(account.linklocal)
        self.linklocal.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)

        self.btn_important = QPushButton(T("important_info"))
        self.btn_important.clicked.connect(lambda: ImportantInfoDialog(self).exec())
        self.btn_about = QPushButton(T("about_us"))
        self.btn_about.clicked.connect(lambda: AboutDialog(self).exec())
        info_row = QWidget()
        info_layout = QHBoxLayout(info_row)
        info_layout.setContentsMargins(0, 0, 0, 0)
        info_layout.addWidget(self.btn_about)
        info_layout.addWidget(self.btn_important)
        info_layout.addStretch(1)

        self.btn_save = QPushButton(T("save"))
        self.btn_save.clicked.connect(self._save)

        self._build_notify_group(account)
        self._build_gif_group(account)
        self._build_emoji_group(account)
        self._build_devices_group(account)
        self._build_automation_group(account)
        self._build_privacy_security_group(account)
        self._build_blocked_group()
        self._build_recovery_group()
        self.account_devices = AccountDevicesBox(account, password, network=network)
        self.unsaved = UnsavedBar(self._save)

        # Sub-tab 0: General
        self._add_row("nid_label", self.nid, form=self._layout_general)
        self._add_row("linklocal_label", self.linklocal, form=self._layout_general)
        self._add_row("theme", theme_row, form=self._layout_general)
        self._add_row("lang", self.lang, form=self._layout_general)
        self._add_row("interface_font", self.interface_font, form=self._layout_general)
        self._add_row("app_icon", icon_row, form=self._layout_general)
        self._add_row("downloads_dir", downloads_row, form=self._layout_general)
        self._layout_general.addRow(self.connections_tab)
        self._layout_general.addRow(self.chk_minimize_to_tray)
        self._layout_general.addRow(self.chk_show_media_history)
        self._layout_general.addRow(self.chk_compacted_mode)
        self._layout_general.addRow(info_row)

        # Sub-tab 1: t2t Settings
        self._layout_t2t.addRow(self.chk_t2t_status_tabs)
        self._layout_t2t.addRow(self.chk_scroll_down_btn)
        self._layout_t2t.addRow(self.chk_t2t_formatting)
        self._layout_t2t.addRow(self.emoji_box)

        # Sub-tab 2: Notifications & GIF
        self._layout_notify.addRow(self.notify_box)
        self._layout_notify.addRow(self.gif_box)

        # Sub-tab 3: Sound (audio/video devices, Noise Gate, notification & call sounds)
        self._layout_sound.addRow(self.devices_box)
        self._add_row("notify_sound", notify_row, form=self._layout_sound)
        self._add_row("call_sound", call_row, form=self._layout_sound)

        # Sub-tab 4: Hotkeys
        self._layout_hotkeys.addRow(self.chk_global_search_hotkey, self.global_search_hotkey_edit)
        self._layout_hotkeys.addRow(self.chk_lock_hotkey, self.lock_hotkey_edit)
        self._layout_hotkeys.addRow(self.chk_clip_hotkey, self.clip_hotkey_edit)
        self._add_row("voice_note_key_label", self.voice_note_key, form=self._layout_hotkeys)
        self._layout_hotkeys.addRow(self.lbl_tab_switch_hotkeys_hint)

        # Sub-tab 5: Automation
        self._layout_automation.addRow(self.automation_box)

        # Sub-tab 6: Privacy & Devices
        self._layout_privacy.addRow(self.chk_ghost_mode)
        self._layout_privacy.addRow(self.lbl_ghost_hint)
        self._layout_privacy.addRow(self.chk_verify_sha256)
        self._add_row("auto_lock_label", self.auto_lock_spin, form=self._layout_privacy)
        self._layout_privacy.addRow(self.panic_box)
        self._layout_privacy.addRow(self.account_devices)
        self._layout_privacy.addRow(self.blocked_group)

        # Sub-tab 7: Recovery (.fibackup)
        self._layout_recovery.addRow(self.backup_group)

        outer.addWidget(self.unsaved)
        outer.addWidget(self.btn_save)

        self.unsaved.watch(
            self.theme, self.lang, self.interface_font, self.app_icon,
            self.chk_minimize_to_tray, self.chk_show_media_history,
            self.chk_t2t_status_tabs, self.chk_compacted_mode, self.chk_scroll_down_btn,
            self.chk_t2t_formatting, self.chk_ghost_mode, self.chk_verify_sha256,
            self.auto_lock_spin, self.panic_pin_edit, self.panic_action_combo,
            self.chk_global_search_hotkey, self.global_search_hotkey_edit,
            self.voice_note_key, self.chk_lock_hotkey, self.lock_hotkey_edit,
            self.chk_clip_hotkey, self.clip_hotkey_edit,
            self.notify, self.call_sound,
            self.chk_notify_enabled, self.chk_notify_t2t, self.chk_notify_calls,
            self.chk_notify_servers, self.chk_notify_fields,
            self.downloads_dir, self.emoji_pack, self.device_input, self.device_output,
            self.device_camera, self.mic_noise_gate_slider,
        )
        self._applied_theme = self._theme_token(account.theme)
        self._applied_font = str(getattr(account, "interface_font", "") or "")
        self._applied_compacted = bool(getattr(account, "compacted_mode", False))
        self._applied_icon = (
            str(getattr(account, "app_icon", "") or "") or DEFAULT_ICON_TOKEN
        )
        # The probe is deliberately not started here: it opens every camera, and doing that on each sign-in was both...
        self._devices_probe_started = False

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        self.start_devices_probe()

    def _build_notify_group(self, account) -> None:
        self.notify_box = QGroupBox(T("notify_group"))
        lay = QVBoxLayout(self.notify_box)
        self.chk_notify_enabled = QCheckBox(T("notify_enable_all"))
        self.chk_notify_enabled.setChecked(bool(getattr(account, "notify_enabled", True)))
        self.chk_notify_enabled.toggled.connect(self._sync_notify_checkboxes)
        lay.addWidget(self.chk_notify_enabled)

        row1 = QHBoxLayout()
        row2 = QHBoxLayout()
        self.chk_notify_t2t = QCheckBox(T("notify_src_t2t"))
        self.chk_notify_t2t.setChecked(bool(getattr(account, "notify_t2t", True)))
        self.chk_notify_calls = QCheckBox(T("notify_src_calls"))
        self.chk_notify_calls.setChecked(bool(getattr(account, "notify_calls", True)))
        self.chk_notify_servers = QCheckBox(T("notify_src_servers"))
        self.chk_notify_servers.setChecked(bool(getattr(account, "notify_servers", True)))
        self.chk_notify_fields = QCheckBox(T("notify_src_fields"))
        self.chk_notify_fields.setChecked(bool(getattr(account, "notify_fields", True)))
        row1.addWidget(self.chk_notify_t2t)
        row1.addWidget(self.chk_notify_calls)
        row1.addWidget(self.chk_notify_servers)
        row1.addStretch(1)
        row2.addWidget(self.chk_notify_fields)
        row2.addStretch(1)
        lay.addLayout(row1)
        lay.addLayout(row2)
        self._sync_notify_checkboxes()

    def _sync_notify_checkboxes(self) -> None:
        master = self.chk_notify_enabled.isChecked()
        for box in (
            self.chk_notify_t2t,
            self.chk_notify_calls,
            self.chk_notify_servers,
            self.chk_notify_fields,
        ):
            box.setEnabled(master)

    def start_devices_probe(self) -> None:
        """Run the camera/audio probe once, when the settings page is opened.

        The camera list cannot be read synchronously (a driver may block for
        seconds), and the answer only matters while this page is visible.
        """
        if self._devices_probe_started:
            return
        self._devices_probe_started = True
        self._devices_probe.start()

    # ── devices ──────────────────────────────────────────────────────────────
    def _build_devices_group(self, account) -> None:
        """The three devices this account uses, in one place.

        They used to be pickable only inside the voice window, so the screen
        share and a call silently kept using the system default.  Cameras are
        listed by a background probe (``DeviceProbe``): opening one on the GUI
        thread is what made the share dialog hang.
        """
        box = QGroupBox(T("devices_group"))
        form = QFormLayout(box)

        self.device_input = QComboBox()
        fill_audio_combo(
            self.device_input, "input", getattr(account, "input_device", None)
        )
        self.device_output = QComboBox()
        fill_audio_combo(
            self.device_output, "output", getattr(account, "output_device", None)
        )
        self.device_camera = QComboBox()
        camera_probing_combo(self.device_camera)
        self._cameras: List[int] = []
        self._cameras_ready = False

        self._box_row(form, "device_microphone", self.device_input)
        self._box_row(form, "device_output", self.device_output)
        self._box_row(form, "device_camera", self.device_camera)

        self.mic_level_meter = MicLevelMeter(box)
        form.addRow("", self.mic_level_meter)

        self.mic_noise_gate_slider = QSlider(Qt.Orientation.Horizontal)
        self.mic_noise_gate_slider.setRange(0, 100)
        gate_val = max(0, min(100, int(getattr(account, "mic_noise_gate", 0) or 0)))
        self.mic_noise_gate_slider.setValue(gate_val)
        self.lbl_noise_gate_val = QLabel(f"{gate_val}%")
        self.mic_noise_gate_slider.valueChanged.connect(
            lambda v: self.lbl_noise_gate_val.setText(f"{int(v)}%")
        )
        gate_row = QHBoxLayout()
        gate_row.setContentsMargins(0, 0, 0, 0)
        gate_row.addWidget(self.mic_noise_gate_slider, 1)
        gate_row.addWidget(self.lbl_noise_gate_val)
        gate_wrap = QWidget()
        gate_wrap.setLayout(gate_row)
        self._box_row(form, "mic_noise_gate_label", gate_wrap)

        hint = QLabel(T("devices_group_hint"))
        hint.setWordWrap(True)
        hint.setStyleSheet("color: palette(mid);")
        self._label_keys.append(("devices_group_hint", hint, ""))
        form.addRow("", hint)

        self.devices_box = box
        self._devices_probe = DeviceProbe(box)
        self._devices_probe.cameras_ready.connect(self._on_cameras_ready)

    def _build_automation_group(self, account) -> None:
        self._snippets = dict(getattr(account, "t2t_snippets", None) or {})
        box = QGroupBox(T("automation_title"))
        lay = QVBoxLayout(box)
        self.lbl_automation_hint = QLabel(T("automation_hint"))
        self.lbl_automation_hint.setWordWrap(True)
        self.lbl_automation_hint.setStyleSheet("color: palette(mid);")
        lay.addWidget(self.lbl_automation_hint)

        self.list_snippets = QListWidget()
        self.list_snippets.setMaximumHeight(160)
        lay.addWidget(self.list_snippets)

        row = QHBoxLayout()
        self.edit_snippet_cmd = QLineEdit()
        self.edit_snippet_cmd.setPlaceholderText(T("automation_cmd_ph"))
        self.edit_snippet_cmd.setMaxLength(32)
        self.edit_snippet_val = QLineEdit()
        self.edit_snippet_val.setPlaceholderText(T("automation_val_ph"))
        self.edit_snippet_val.setMaxLength(300)
        self.btn_snippet_add = QPushButton(T("automation_add"))
        self.btn_snippet_add.clicked.connect(self._add_snippet)
        self.btn_snippet_remove = QPushButton(T("automation_remove"))
        self.btn_snippet_remove.clicked.connect(self._remove_snippet)
        row.addWidget(self.edit_snippet_cmd, 1)
        row.addWidget(self.edit_snippet_val, 2)
        row.addWidget(self.btn_snippet_add)
        row.addWidget(self.btn_snippet_remove)
        lay.addLayout(row)
        self.automation_box = box
        self._refresh_snippets_list()

    def _refresh_snippets_list(self) -> None:
        self.list_snippets.clear()
        for cmd in sorted(self._snippets):
            val = self._snippets[cmd]
            self.list_snippets.addItem(f"{cmd}  ->  {val}")

    def _add_snippet(self) -> None:
        cmd = str(self.edit_snippet_cmd.text() or "").strip()
        val = str(self.edit_snippet_val.text() or "").strip()
        if not cmd or not val:
            return
        if not cmd.startswith("/"):
            cmd = "/" + cmd
        self._snippets[cmd] = val
        self.edit_snippet_cmd.clear()
        self.edit_snippet_val.clear()
        self._refresh_snippets_list()
        try:
            self.unsaved.mark_dirty()
        except Exception:
            pass

    def _remove_snippet(self) -> None:
        item = self.list_snippets.currentItem()
        if item is None:
            return
        cmd = str(item.text() or "").split("->", 1)[0].strip()
        if cmd in self._snippets:
            self._snippets.pop(cmd, None)
            self._refresh_snippets_list()
            try:
                self.unsaved.mark_dirty()
            except Exception:
                pass

    def _box_row(self, form: QFormLayout, key: str, field) -> None:
        """A labelled row inside a group box, retranslated like every other one."""
        label = QLabel(T(key))
        self._label_keys.append((key, label, ""))
        form.addRow(label, field)

    def _on_cameras_ready(self, cameras: list) -> None:
        """The background camera probe answered; fill the picker without dirtying it."""
        self._cameras = [int(index) for index in (cameras or [])]
        self._cameras_ready = True
        try:
            self.unsaved.fill(
                self.device_camera,
                lambda: fill_camera_combo(
                    self.device_camera, self._cameras,
                    getattr(self.account, "camera_device", None),
                ),
            )
        except RuntimeError:
            pass

    # ── GIF catalogue ────────────────────────────────────────────────────────
    def _build_gif_group(self, account) -> None:
        """The GIF catalogue key, the provider it belongs to, and what it buys.

        The keyless catalogues are *archives* — excellent for engravings,
        diagrams and historical film, hopeless for reaction GIFs — so the picker
        looks broken to anybody who has used Discord.  A free key from Giphy
        (what Discord itself uses) or Klipy is what changes that, and it is a
        per-user credential, which is why it lives here rather than in some
        server's admin panel.
        """
        from finet.services import gif_service

        box = QGroupBox(T("gif_group"))
        form = QFormLayout(box)

        self.gif_provider_combo = QComboBox()
        for name in gif_service.GIF_KEYED_PROVIDERS:
            self.gif_provider_combo.addItem(name.upper(), name)
        current_provider = str(getattr(account, "gif_provider", "") or "").strip().lower()
        if current_provider not in gif_service.GIF_KEYED_PROVIDERS:
            if str(getattr(account, "gif_api_key", "") or "").strip():
                current_provider = gif_service.LEGACY_KEYED_PROVIDER
            else:
                current_provider = gif_service.RECOMMENDED_KEYED_PROVIDER
        self.gif_provider_combo.setCurrentIndex(gif_service.GIF_KEYED_PROVIDERS.index(current_provider))
        self.gif_provider_combo.currentIndexChanged.connect(self._on_gif_provider_changed)
        self._box_row(form, "gif_provider_pick", self.gif_provider_combo)

        self.gif_key = QLineEdit(str(getattr(account, "gif_api_key", "") or ""))
        self.gif_key.setPlaceholderText(T("gif_key_placeholder"))
        self.gif_key.setEchoMode(QLineEdit.EchoMode.Password)
        self.gif_key.focusOutEvent = self._wrap_focus_out(
            self.gif_key.focusOutEvent, self._on_gif_key_changed
        )
        self.gif_key_caption = QLabel(T("gif_key_label"))
        form.addRow(self.gif_key_caption, self.gif_key)

        self.gif_provider_label = QLabel("—")
        self.gif_provider_label.setWordWrap(True)
        self.gif_provider_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.gif_provider_caption = QLabel(T("gif_provider"))
        form.addRow(self.gif_provider_caption, self.gif_provider_label)

        hint = QLabel(T("gif_key_hint"))
        hint.setWordWrap(True)
        hint.setOpenExternalLinks(True)
        hint.setStyleSheet("color: palette(mid);")
        self._label_keys.append(("gif_key_hint", hint, ""))
        form.addRow("", hint)

        self.gif_box = box
        self._refresh_gif_provider()

    # ── emoji packs ──────────────────────────────────────────────────────────
    def _build_emoji_group(self, account) -> None:
        """Let the user replace the system emoji with their own image set.

        The pack is a ZIP of images named after Unicode code points; the format
        is the one every emoji pack already uses, so importing one needs no
        conversion.  Selection is saved with the rest of the tab rather than
        written through on change: the picker and every open chat redraw from
        ``account.emoji_pack``, and a half-chosen pack should not leak into
        them before the user presses Save.
        """
        box = QGroupBox(T("emoji_pack_group"))
        form = QFormLayout(box)

        self.emoji_pack = QComboBox()
        self.btn_emoji_import = QPushButton(T("emoji_pack_import"))
        self.btn_emoji_import.clicked.connect(self._import_emoji_pack)
        self.btn_emoji_delete = QPushButton(T("emoji_pack_delete"))
        self.btn_emoji_delete.clicked.connect(self._delete_emoji_pack)
        self.emoji_pack.currentIndexChanged.connect(self._sync_emoji_buttons)

        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.addWidget(self.emoji_pack, 1)
        row_layout.addWidget(self.btn_emoji_import)
        row_layout.addWidget(self.btn_emoji_delete)
        form.addRow(row)

        hint = QLabel(T("emoji_pack_hint"))
        hint.setWordWrap(True)
        hint.setStyleSheet("color: palette(mid);")
        self._label_keys.append(("emoji_pack_hint", hint, ""))
        form.addRow("", hint)

        self.emoji_box = box
        self._reload_emoji_packs()

    def _reload_emoji_packs(self, select: str | None = None) -> None:
        """Rebuild the pack picker, keeping the requested pack selected."""
        combo = getattr(self, "emoji_pack", None)
        if combo is None:
            return
        if select is None:
            wanted = str(combo.currentData() or getattr(self.account, "emoji_pack", "") or "")
        else:
            wanted = str(select or "")
        combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem(T("emoji_pack_default"), "")
            for row in emoji_pack.list_packs(self.account):
                label = f"{row['name']}  ({int(row.get('count') or 0)})"
                combo.addItem(label, str(row.get("id") or ""))
            index = combo.findData(wanted)
            combo.setCurrentIndex(index if index >= 0 else 0)
        finally:
            combo.blockSignals(False)
        self._sync_emoji_buttons()

    def _sync_emoji_buttons(self) -> None:
        button = getattr(self, "btn_emoji_delete", None)
        if button is not None:
            button.setEnabled(bool(self.emoji_pack.currentData()))

    def _import_emoji_pack(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, T("emoji_pack_import"), "", "ZIP (*.zip);;All files (*)"
        )
        if not path:
            return
        try:
            info = emoji_pack.import_pack(self.account, path)
        except Exception as exc:  # noqa: BLE001 - a bad archive is a user error
            QMessageBox.warning(self, T("msg_err"), T("emoji_pack_bad", error=str(exc)))
            return
        self._reload_emoji_packs(select=str(info.get("id") or ""))
        try:
            self.unsaved.mark_dirty()
        except Exception:
            pass
        QMessageBox.information(
            self,
            T("emoji_pack_group"),
            T("emoji_pack_imported", name=info.get("name", ""), count=info.get("count", 0)),
        )

    def _delete_emoji_pack(self) -> None:
        pack_id = str(self.emoji_pack.currentData() or "")
        if not pack_id:
            return
        name = self.emoji_pack.currentText()
        answer = QMessageBox.question(
            self,
            T("emoji_pack_delete"),
            T("emoji_pack_delete_confirm", name=name),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        emoji_pack.delete_pack(self.account, pack_id)
        self._reload_emoji_packs(select="")
        try:
            self.unsaved.mark_dirty()
        except Exception:
            pass

    def _refresh_gif_provider(self) -> None:
        """Say which catalogue is actually answering, in the user's language."""
        from finet.services import gif_service

        name = gif_service.active_provider()
        if gif_service.provider_needs_key(name):
            text = T("gif_provider_keyed", provider=name.upper())
        else:
            text = T("gif_provider_keyless", provider=name)
        self.gif_provider_label.setText(text)

    def _on_gif_provider_changed(self) -> None:
        """Switch the keyed catalogue the account's GIF key unlocks.

        The key field is generic, so moving it to another provider re-maps it
        live and drops the old provider's key — otherwise the picker would keep
        answering from the catalogue the user just switched away from.
        """
        from finet.services import gif_service

        name = self.gif_provider_combo.currentData() or "giphy"
        if name == str(getattr(self.account, "gif_provider", "") or ""):
            return
        self.account.gif_provider = name
        gif_service.apply_account_key(self.account)
        self._refresh_gif_provider()
        try:
            update_mutable_profile(self.account, self.password, gif_provider=name)
        except Exception as exc:  # noqa: BLE001 - the choice still applies live
            logger.warning("could not persist the GIF provider: %s", exc)

    def _on_gif_key_changed(self) -> None:
        """Apply a new key live, then persist it.

        Live first: the key decides which catalogue answers and what the picker's
        search box is labelled, so waiting for Save would leave the user looking
        at a picker that still says the old thing.
        """
        from finet.services import gif_service

        key = self.gif_key.text().strip()
        if key == str(getattr(self.account, "gif_api_key", "") or ""):
            return
        provider = str(self.gif_provider_combo.currentData() or "")
        self.account.gif_provider = provider
        self.account.gif_api_key = key
        gif_service.apply_account_key(self.account)
        self._refresh_gif_provider()
        try:
            update_mutable_profile(
                self.account, self.password, gif_api_key=key, gif_provider=provider
            )
        except Exception as exc:  # noqa: BLE001 - the field still applies live
            logger.warning("could not persist the GIF key: %s", exc)

    @staticmethod
    def _wrap_focus_out(original, callback):
        """Call ``callback`` when a widget loses focus, keeping the original."""
        def handler(event):
            try:
                callback()
            finally:
                original(event)
        return handler

    def _add_row(self, key: str, field, fallback: str = "", form: QFormLayout | None = None) -> None:
        label = QLabel(T(key))
        if label.text() == key and fallback:
            label.setText(fallback)
        self._label_keys.append((key, label, fallback))
        (form or self._layout).addRow(label, field)

    def _build_privacy_security_group(self, account) -> None:
        self.chk_verify_sha256 = QCheckBox(T("verify_sha256_label"))
        self.chk_verify_sha256.setChecked(bool(getattr(account, "verify_file_sha256", False)))
        self.auto_lock_spin = QSpinBox()
        self.auto_lock_spin.setRange(0, 1440)
        self.auto_lock_spin.setValue(max(0, min(1440, int(getattr(account, "auto_lock_minutes", 0) or 0))))

        self.panic_box = QGroupBox(T("panic_pin_group"))
        pform = QFormLayout(self.panic_box)
        self.panic_pin_edit = QLineEdit()
        self.panic_pin_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.panic_pin_edit.setMaxLength(32)
        has_pin = bool(getattr(account, "panic_pin_hash", ""))
        self.panic_pin_edit.setPlaceholderText(T("panic_pin_set_ph") if has_pin else T("panic_pin_ph"))
        self._clear_panic_pin_requested = False
        self.btn_clear_panic_pin = QPushButton(T("panic_pin_clear"))
        self.btn_clear_panic_pin.setEnabled(has_pin)
        self.btn_clear_panic_pin.clicked.connect(self._request_clear_panic_pin)
        pin_row = self._row_with_button(self.panic_pin_edit, self.btn_clear_panic_pin)
        self.panic_action_combo = QComboBox()
        self._refill_panic_actions(str(getattr(account, "panic_action", "clear_cache") or "clear_cache"))
        self._box_row(pform, "panic_pin_label", pin_row)
        self._box_row(pform, "panic_action_label", self.panic_action_combo)

    def _refill_panic_actions(self, selected: str = "") -> None:
        cur = selected or str(self.panic_action_combo.currentData() or getattr(self.account, "panic_action", "clear_cache") or "clear_cache")
        self.panic_action_combo.blockSignals(True)
        self.panic_action_combo.clear()
        self.panic_action_combo.addItem(T("panic_action_clear_cache"), "clear_cache")
        self.panic_action_combo.addItem(T("panic_action_hide_chats"), "hide_chats")
        idx = self.panic_action_combo.findData(cur)
        self.panic_action_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.panic_action_combo.blockSignals(False)

    def _request_clear_panic_pin(self) -> None:
        self._clear_panic_pin_requested = True
        self.panic_pin_edit.clear()
        self.panic_pin_edit.setPlaceholderText(T("panic_pin_ph"))
        self.btn_clear_panic_pin.setEnabled(False)
        self.unsaved.set_dirty()

    def _build_blocked_group(self) -> None:
        self.blocked_group = QGroupBox(T("blocked_list_label"))
        lay = QVBoxLayout(self.blocked_group)
        self.blocked_list = QListWidget()
        self.blocked_list.setMaximumHeight(110)
        self.btn_unblock_contact = QPushButton(T("t2t_unblock_user"))
        self.btn_unblock_contact.setIcon(
            finet_icons.theme_icon("block", getattr(self.account, "theme", ""), size=14)
        )
        self.btn_unblock_contact.clicked.connect(self._unblock_selected)
        lay.addWidget(self.blocked_list)
        lay.addWidget(self.btn_unblock_contact)
        self.refresh_blocked_list()

    def refresh_blocked_list(self) -> None:
        if not hasattr(self, "blocked_list"):
            return
        self.blocked_list.clear()
        blocked = [str(x).strip() for x in (getattr(self.account, "blocked_nids", None) or []) if str(x).strip()]
        if not blocked:
            self.blocked_list.addItem(T("blocked_none"))
            self.btn_unblock_contact.setEnabled(False)
            return
        self.btn_unblock_contact.setEnabled(True)
        for nid in blocked:
            self.blocked_list.addItem(nid)

    def _unblock_selected(self) -> None:
        item = self.blocked_list.currentItem()
        if item is None:
            return
        nid = str(item.text() or "").strip()
        blocked = [str(x).strip() for x in (getattr(self.account, "blocked_nids", None) or []) if str(x).strip()]
        if nid not in blocked:
            return
        self.account.blocked_nids = [x for x in blocked if x != nid]
        try:
            save_account(self.account, self.password)
        except Exception:
            logger.debug("save_account on unblock failed", exc_info=True)
        self.refresh_blocked_list()

    def _build_recovery_group(self) -> None:
        theme = getattr(self.account, "theme", "")
        self.backup_group = QGroupBox(T("backup_title"))
        lay = QVBoxLayout(self.backup_group)
        self.backup_hint = QLabel(T("backup_hint"))
        self.backup_hint.setWordWrap(True)
        self.backup_hint.setStyleSheet("color: palette(mid);")
        lay.addWidget(self.backup_hint)
        row = QHBoxLayout()
        self.btn_backup_create = QPushButton(T("backup_create_btn"))
        self.btn_backup_create.setIcon(finet_icons.theme_icon("backup", theme, size=15))
        self.btn_backup_create.clicked.connect(self._create_fibackup)
        self.btn_backup_restore = QPushButton(T("backup_restore_btn"))
        self.btn_backup_restore.setIcon(finet_icons.theme_icon("refresh", theme, size=15))
        self.btn_backup_restore.clicked.connect(self._restore_fibackup)
        self.btn_backup_read_json = QPushButton(T("backup_read_json_btn"))
        self.btn_backup_read_json.setIcon(finet_icons.theme_icon("eye", theme, size=15))
        self.btn_backup_read_json.clicked.connect(self._read_fibackup_json)
        for btn in (self.btn_backup_create, self.btn_backup_restore, self.btn_backup_read_json):
            row.addWidget(btn)
        row.addStretch(1)
        lay.addLayout(row)

    def _ask_backup_password(self) -> str:
        pw, ok = QInputDialog.getText(
            self,
            T("backup_title"),
            T("backup_pw_prompt"),
            QLineEdit.EchoMode.Password,
        )
        return pw if ok and pw else ""

    def _create_fibackup(self) -> None:
        path, _ = QFileDialog.getSaveFileName(
            self, T("backup_create_btn"), f"{self.account.name}.fibackup", "FiBackup (*.fibackup)"
        )
        if not path:
            return
        pw = self._ask_backup_password()
        if not pw:
            return
        try:
            payload = build_backup_payload(self.account)
            out = create_backup(Path(path), payload, pw)
            QMessageBox.information(self, T("backup_title"), T("backup_saved_ok", path=str(out)))
        except Exception as exc:
            QMessageBox.warning(self, T("msg_err"), T("backup_err", err=str(exc)))

    def _restore_fibackup(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, T("backup_restore_btn"), "", "FiBackup (*.fibackup);;All files (*)"
        )
        if not path:
            return
        pw = self._ask_backup_password()
        if not pw:
            return
        try:
            payload = read_backup_json(Path(path), pw)
            restore_backup(self.account, payload, self.password)
            self.refresh_blocked_list()
            QMessageBox.information(self, T("backup_title"), T("backup_restored_ok"))
            self.settings_saved.emit()
        except Exception as exc:
            QMessageBox.warning(self, T("msg_err"), T("backup_err", err=str(exc)))

    def _read_fibackup_json(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self, T("backup_read_json_btn"), "", "FiBackup (*.fibackup);;All files (*)"
        )
        if not path:
            return
        pw = self._ask_backup_password()
        if not pw:
            return
        try:
            payload = read_backup_json(Path(path), pw)
        except Exception as exc:
            QMessageBox.warning(self, T("msg_err"), T("backup_err", err=str(exc)))
            return
        pretty = json.dumps(payload, ensure_ascii=False, indent=2)
        dlg = QDialog(self)
        dlg.setWindowTitle(T("backup_json_title"))
        dlg.resize(620, 460)
        lay = QVBoxLayout(dlg)
        view = QPlainTextEdit()
        view.setReadOnly(True)
        view.setPlainText(pretty)
        lay.addWidget(view, 1)
        btns = QHBoxLayout()
        btn_dl = QPushButton(T("backup_download_json"))
        btn_dl.setIcon(finet_icons.theme_icon("backup", getattr(self.account, "theme", ""), size=14))

        def _save_json() -> None:
            out, _ = QFileDialog.getSaveFileName(
                dlg, T("backup_download_json"), f"{self.account.name}.fibackup.json", "JSON (*.json)"
            )
            if out:
                Path(out).write_text(pretty, encoding="utf-8")
                QMessageBox.information(dlg, T("backup_title"), T("backup_json_saved", path=out))

        btn_dl.clicked.connect(_save_json)
        btn_close = QPushButton(T("btn_close"))
        btn_close.clicked.connect(dlg.accept)
        btns.addWidget(btn_dl)
        btns.addStretch(1)
        btns.addWidget(btn_close)
        lay.addLayout(btns)
        dlg.exec()

    @staticmethod
    def _row_with_button(field, button) -> QWidget:
        """A picker and an "add your own" button sharing one form row."""
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(field, 1)
        layout.addWidget(button)
        return row

    def _custom_theme_library(self) -> list[dict]:
        return clean_custom_theme_library(
            getattr(self.account, "custom_themes", [])
        )

    def _theme_token(self, name: str) -> str:
        """A stable identity for a named palette or a built-in theme."""
        cleaned = clean_custom_theme_name(name)
        for entry in self._custom_theme_library():
            if entry["name"].casefold() == cleaned.casefold():
                return entry["name"]
        return normalize_theme(cleaned)

    def _saved_theme_spec(self, name: str) -> dict | None:
        entry = find_custom_theme(self._custom_theme_library(), name)
        return clean_custom_theme(entry) if entry is not None else None

    def _reload_theme_choices(self, select: str = "") -> None:
        """Offer the built-ins plus every named palette from the account."""
        target = clean_custom_theme_name(select) or self.theme.currentText()
        builtins = list(THEME_NAMES)
        custom = [entry["name"] for entry in self._custom_theme_library()]
        self.theme.blockSignals(True)
        try:
            self.theme.clear()
            self.theme.addItems(builtins)
            if custom:
                self.theme.addItems(custom)
            if target in builtins or target in custom:
                self.theme.setCurrentText(target)
            else:
                resolved = self._theme_token(target)
                self.theme.setCurrentText(
                    resolved
                    if resolved in builtins or resolved in custom
                    else normalize_theme(resolved)
                )
        finally:
            self.theme.blockSignals(False)

    def retranslate(self) -> None:
        for key, label, fallback in self._label_keys:
            value = T(key)
            label.setText(fallback if value == key and fallback else value)
        self.btn_save.setText(T("save"))
        self.btn_downloads.setText(T("browse"))
        self.btn_icon.setText(T("app_icon_add"))
        self.btn_custom_theme.setText(T("custom_theme_btn"))
        self.btn_notify_add.setText(T("sound_add"))
        self.btn_call_add.setText(T("sound_add"))
        self.btn_important.setText(T("important_info"))
        self.btn_about.setText(T("about_us"))
        self.connections_tab.setText(T("connections_tab_toggle"))
        self.connections_tab.setToolTip(T("connections_tab_hint"))
        self.chk_minimize_to_tray.setText(T("minimize_to_tray_toggle"))
        self.chk_show_media_history.setText(T("show_media_history_toggle"))
        self.chk_t2t_status_tabs.setText(T("t2t_status_tabs_toggle"))
        self.chk_compacted_mode.setText(T("compacted_mode_toggle"))
        self.chk_scroll_down_btn.setText(T("show_scroll_down_toggle"))
        self.chk_t2t_formatting.setText(T("t2t_formatting_enable"))
        self.chk_ghost_mode.setText(T("ghost_mode_toggle"))
        self.lbl_ghost_hint.setText(T("ghost_mode_hint"))
        self.chk_lock_hotkey.setText(T("lock_hotkey_enable"))
        self.chk_clip_hotkey.setText(T("clip_hotkey_enable"))
        self.chk_global_search_hotkey.setText(T("global_search_hotkey_label"))
        self.lbl_tab_switch_hotkeys_hint.setText(T("tab_switch_hotkeys_hint"))
        self.chk_verify_sha256.setText(T("verify_sha256_label"))
        self.panic_box.setTitle(T("panic_pin_group"))
        self.btn_clear_panic_pin.setText(T("panic_pin_clear"))
        has_pin = bool(getattr(self.account, "panic_pin_hash", "")) and not getattr(self, "_clear_panic_pin_requested", False)
        self.panic_pin_edit.setPlaceholderText(T("panic_pin_set_ph") if has_pin else T("panic_pin_ph"))
        self._refill_panic_actions()
        self.settings_tabs.setTabText(0, T("settings_tab_general"))
        self.settings_tabs.setTabText(1, T("settings_tab_t2t"))
        self.settings_tabs.setTabText(2, T("settings_notify_tab"))
        self.settings_tabs.setTabText(3, T("settings_tab_sound"))
        self.settings_tabs.setTabText(4, T("settings_tab_hotkeys"))
        self.settings_tabs.setTabText(5, T("settings_tab_automation"))
        self.settings_tabs.setTabText(6, T("settings_tab_privacy_devices"))
        self.settings_tabs.setTabText(7, T("settings_tab_recovery"))
        self.automation_box.setTitle(T("automation_title"))
        self.lbl_automation_hint.setText(T("automation_hint"))
        self.edit_snippet_cmd.setPlaceholderText(T("automation_cmd_ph"))
        self.edit_snippet_val.setPlaceholderText(T("automation_val_ph"))
        self.btn_snippet_add.setText(T("automation_add"))
        self.btn_snippet_remove.setText(T("automation_remove"))
        if hasattr(self, "mic_level_meter"):
            self.mic_level_meter.lbl_title.setText(T("mic_level_label"))
            self.mic_level_meter.btn_test.setText(
                T("mic_test_stop") if self.mic_level_meter.btn_test.isChecked() else T("mic_test_start")
            )
        self.blocked_group.setTitle(T("blocked_list_label"))
        self.btn_unblock_contact.setText(T("t2t_unblock_user"))
        self.refresh_blocked_list()
        self.backup_group.setTitle(T("backup_title"))
        self.backup_hint.setText(T("backup_hint"))
        self.btn_backup_create.setText(T("backup_create_btn"))
        self.btn_backup_restore.setText(T("backup_restore_btn"))
        self.btn_backup_read_json.setText(T("backup_read_json_btn"))
        self.notify_box.setTitle(T("notify_group"))
        self.chk_notify_enabled.setText(T("notify_enable_all"))
        self.chk_notify_t2t.setText(T("notify_src_t2t"))
        self.chk_notify_calls.setText(T("notify_src_calls"))
        self.chk_notify_servers.setText(T("notify_src_servers"))
        self.chk_notify_fields.setText(T("notify_src_fields"))
        self.devices_box.setTitle(T("devices_group"))
        self.account_devices.retranslate()
        self.gif_box.setTitle(T("gif_group"))
        self.gif_key_caption.setText(T("gif_key_label"))
        self.gif_provider_caption.setText(T("gif_provider"))
        self.gif_key.setPlaceholderText(T("gif_key_placeholder"))
        self._refresh_gif_provider()
        self.emoji_box.setTitle(T("emoji_pack_group"))
        self.btn_emoji_import.setText(T("emoji_pack_import"))
        self.btn_emoji_delete.setText(T("emoji_pack_delete"))
        self._reload_emoji_packs(select=str(self.emoji_pack.currentData() or ""))
        self._refill_device_pickers()
        self.unsaved.retranslate()

    def _refill_device_pickers(self) -> None:
        """Rebuild the device pickers so their captions follow the new language.

        Only the "system default" row is translatable — the numbered rows carry
        the driver's own device names — and a language switch must not register
        as a device change, so every refill goes through ``unsaved.fill``.
        """
        self.unsaved.fill(
            self.device_input,
            lambda: fill_audio_combo(
                self.device_input, "input", getattr(self.account, "input_device", None)
            ),
        )
        self.unsaved.fill(
            self.device_output,
            lambda: fill_audio_combo(
                self.device_output, "output", getattr(self.account, "output_device", None)
            ),
        )
        if not self._cameras_ready:
            self.unsaved.fill(self.device_camera, lambda: camera_probing_combo(self.device_camera))
            return
        self.unsaved.fill(
            self.device_camera,
            lambda: fill_camera_combo(
                self.device_camera, self._cameras,
                getattr(self.account, "camera_device", None),
            ),
        )

    def _reload_sounds(self) -> None:
        try:
            SOUNDS_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        all_names = sounds_in(SOUNDS_DIR)
        for combo, current, default, limit in (
            (
                self.notify, getattr(self.account, "notify_sound", ""),
                DEFAULT_NOTIFY_SOUND, NOTIFY_LIMIT_SECONDS,
            ),
            (
                self.call_sound, getattr(self.account, "call_sound", ""),
                DEFAULT_CALL_SOUND, CALL_LIMIT_SECONDS,
            ),
        ):
            names = [
                name for name in all_names
                if name == default or validate_sound(SOUNDS_DIR / name, limit)[0]
            ]
            combo.clear()
            combo.addItems(names)
            wanted = current if current in names else default
            index = combo.findText(wanted)
            if index >= 0:
                combo.setCurrentIndex(index)

    def _reload_icons(self) -> None:
        """Rebuild the icon picker, keeping the account's choice selected."""
        self.app_icon.clear()
        entries = icon_catalogue()
        for token, label, _path in entries:
            icon = load_icon(token)
            self.app_icon.addItem(icon if not icon.isNull() else QIcon(), label, token)
        saved = str(getattr(self.account, "app_icon", "") or "") or DEFAULT_ICON_TOKEN
        index = self.app_icon.findData(saved)
        if index >= 0:
            self.app_icon.setCurrentIndex(index)

    def _add_icon(self) -> None:
        path, _filter = QFileDialog.getOpenFileName(
            self,
            T("app_icon_add"),
            str(ICONS_DIR),
            "Images (*.png *.ico *.jpg *.jpeg *.bmp)",
        )
        if not path:
            return
        try:
            token = import_custom_icon(path)
        except ValueError:
            QMessageBox.warning(self, T("app_icon"), T("app_icon_bad"))
            return
        self._reload_icons()
        index = self.app_icon.findData(token)
        if index >= 0:
            self.app_icon.setCurrentIndex(index)

    def _add_sound(self, kind: str) -> None:
        """Copy a user file into the sounds folder after checking its length."""
        notify = kind == "notify"
        limit = NOTIFY_LIMIT_SECONDS if notify else CALL_LIMIT_SECONDS
        path, _filter = QFileDialog.getOpenFileName(
            self,
            T("sound_pick_title"),
            str(SOUNDS_DIR),
            "Audio (*.ogg *.wav *.mp3 *.flac *.m4a *.opus)",
        )
        if not path:
            return
        try:
            if Path(path).stat().st_size > 20 * 1024 * 1024:
                QMessageBox.warning(self, T("sound_add"), T("sound_bad"))
                return
        except OSError:
            QMessageBox.warning(self, T("sound_add"), T("sound_bad"))
            return
        ok, reason = validate_sound(path, limit)
        if not ok:
            if reason == "too-long":
                QMessageBox.warning(
                    self, T("sound_add"), T("sound_too_long", seconds=f"{limit:g}")
                )
            else:
                QMessageBox.warning(self, T("sound_add"), T("sound_bad"))
            return
        name = import_custom_sound(path, kind, SOUNDS_DIR)
        self._reload_sounds()
        combo = self.notify if notify else self.call_sound
        index = combo.findText(name)
        if index >= 0:
            combo.setCurrentIndex(index)

    def _choose_downloads_dir(self) -> None:
        """Pick the folder received files are saved to."""
        start = self.downloads_dir.text().strip() or str(DOWNLOADS_DIR)
        chosen = QFileDialog.getExistingDirectory(self, T("downloads_dir"), start)
        if chosen:
            self.downloads_dir.setText(chosen)

    def _on_connections_tab_toggled(self, checked: bool) -> None:
        """Show or hide the Fi.Connections tab, and remember the choice."""
        try:
            update_mutable_profile(
                self.account, self.password, connections_tab=bool(checked)
            )
        except Exception as exc:  # noqa: BLE001 - the tab still changes live
            logger.warning("could not persist the Fi.Connections tab choice: %s", exc)
        if self.on_connections_tab_changed:
            self.on_connections_tab_changed(bool(checked))

    def _chosen_interface_font(self) -> str:
        chosen = self.interface_font.currentFont().family()
        if chosen == self._initial_interface_font:
            return self._saved_interface_font
        return chosen

    def _save(self) -> bool:
        theme = self.theme.currentText().strip()
        custom_spec = self._saved_theme_spec(theme)
        if theme not in THEME_NAMES and custom_spec is None:
            theme = normalize_theme(theme)
        theme_token = self._theme_token(theme)
        theme_changed = theme_token != self._applied_theme
        font = self._chosen_interface_font()
        icon_token = str(self.app_icon.currentData() or "") or DEFAULT_ICON_TOKEN
        previous_lang = str(getattr(self.account, "lang", "") or "")
        restyle = (
            theme_changed
            or font != self._applied_font
            or self.chk_compacted_mode.isChecked() != self._applied_compacted
        )
        icon_changed = icon_token != self._applied_icon
        try:
            extra_theme = (
                {"custom_theme": custom_spec} if theme_changed else {}
            )
            extra_panic = {}
            new_pin = self.panic_pin_edit.text().strip()
            if new_pin:
                extra_panic["panic_pin"] = new_pin
            elif getattr(self, "_clear_panic_pin_requested", False):
                extra_panic["panic_pin"] = ""
            update_mutable_profile(
                self.account,
                self.password,
                theme=theme,
                lang=self.lang.currentText(),
                interface_font=font,
                app_icon=icon_token,
                notify_sound=self.notify.currentText(),
                call_sound=self.call_sound.currentText(),
                notify_enabled=self.chk_notify_enabled.isChecked(),
                notify_t2t=self.chk_notify_t2t.isChecked(),
                notify_calls=self.chk_notify_calls.isChecked(),
                notify_servers=self.chk_notify_servers.isChecked(),
                notify_fields=self.chk_notify_fields.isChecked(),
                minimize_to_tray=self.chk_minimize_to_tray.isChecked(),
                show_media_history=self.chk_show_media_history.isChecked(),
                t2t_status_tabs=self.chk_t2t_status_tabs.isChecked(),
                compacted_mode=self.chk_compacted_mode.isChecked(),
                show_scroll_down_btn=self.chk_scroll_down_btn.isChecked(),
                t2t_formatting_enabled=self.chk_t2t_formatting.isChecked(),
                ghost_mode=self.chk_ghost_mode.isChecked(),
                verify_file_sha256=self.chk_verify_sha256.isChecked(),
                auto_lock_minutes=int(self.auto_lock_spin.value()),
                panic_action=str(self.panic_action_combo.currentData() or "clear_cache"),
                mic_noise_gate=int(self.mic_noise_gate_slider.value()),
                t2t_snippets=dict(self._snippets),
                voice_note_key=(self.voice_note_key.text().strip() or "V").upper(),
                global_search_hotkey_enabled=self.chk_global_search_hotkey.isChecked(),
                global_search_hotkey=(self.global_search_hotkey_edit.text().strip() or "Ctrl+K"),
                lock_hotkey_enabled=self.chk_lock_hotkey.isChecked(),
                lock_hotkey=(self.lock_hotkey_edit.text().strip() or "Ctrl+L"),
                clipboard_history_enabled=self.chk_clip_hotkey.isChecked(),
                clipboard_hotkey=(self.clip_hotkey_edit.text().strip() or "Ctrl+Shift+V"),
                downloads_dir=self.downloads_dir.text().strip(),
                emoji_pack=str(self.emoji_pack.currentData() or ""),
                connections_tab=self.connections_tab.isChecked(),
                gif_api_key=self.gif_key.text().strip(),
                gif_provider=str(self.gif_provider_combo.currentData() or ""),
                input_device=selected_device(self.device_input),
                output_device=selected_device(self.device_output),
                **(
                    {"camera_device": selected_device(self.device_camera)}
                    if self._cameras_ready
                    else {}
                ),
                **extra_panic,
                **extra_theme,
            )
            self._clear_panic_pin_requested = False
            self.panic_pin_edit.clear()
            has_pin = bool(getattr(self.account, "panic_pin_hash", ""))
            self.panic_pin_edit.setPlaceholderText(T("panic_pin_set_ph") if has_pin else T("panic_pin_ph"))
            self.btn_clear_panic_pin.setEnabled(has_pin)
            self.unsaved.set_saved()
            from finet.services import gif_service

            gif_service.apply_account_key(self.account)
            self._refresh_gif_provider()
            set_lang(self.account.lang)
            # Retranslating every tab rebuilds their widgets; doing that on a save that did not touch the language was bo...
            if self.on_language_changed and self.account.lang != previous_lang:
                self.on_language_changed()
            app = QApplication.instance()
            if app is not None and icon_changed:
                self._applied_icon = icon_token
                if not apply_app_icon(app, self.account).isNull():
                    self.icon_changed.emit()
            self._applied_theme = self._theme_token(self.account.theme)
            self._applied_font = str(getattr(self.account, "interface_font", "") or "")
            self._applied_compacted = bool(getattr(self.account, "compacted_mode", False))
            self.settings_saved.emit()
            QMessageBox.information(self, T("save"), T("ok"))
            if restyle:
                QTimer.singleShot(0, self._apply_look)
            return True
        except Exception as e:
            QMessageBox.critical(self, T("msg_err"), str(e))
            return False

    def _open_custom_theme(self) -> None:
        from finet.ui.custom_theme import CustomThemeDialog

        def after_custom_theme() -> None:
            self._reload_theme_choices(
                select=str(getattr(self.account, "theme", "") or "")
            )
            self._applied_theme = self._theme_token(self.account.theme)
            self.look_changed.emit()

        dlg = CustomThemeDialog(
            self.account,
            self.password,
            on_applied=after_custom_theme,
            parent=self,
        )
        dlg.exec()

    def _apply_look(self) -> None:
        """Reapply the saved font and theme outside any click or modal loop."""
        app = QApplication.instance()
        if app is None:
            return
        try:
            apply_interface_font(app, self.account.interface_font)
            apply_theme(
                app,
                self.account.theme,
                self.account.interface_font,
                custom_theme=account_custom_theme(self.account),
                compacted=bool(getattr(self.account, "compacted_mode", False)),
            )
        except Exception:  # noqa: BLE001 - a failed restyle must not close the app
            logger.exception("applying the interface look failed")
        self.look_changed.emit()


class ProfileSettingsTab(QWidget):
    """Avatar, banner, mood and the two profile lines.

    Kept apart from the general settings: these fields are shown to other
    people, so changing one has to be announced immediately, while a theme or a
    downloads folder only concerns this machine.  The nickname colour and font
    are part of the Fi.nID seed and stay read-only here, like the gender chosen
    at registration.
    """

    def __init__(self, account, password: str, parent=None, on_profile_saved=None):
        super().__init__(parent)
        self.account = account
        self.password = password
        self.on_profile_saved = on_profile_saved
        self._avatar = str(getattr(account, "avatar", "") or "")
        self._banner = str(getattr(account, "banner", "") or "")
        self._mood_color = clean_mood_color(getattr(account, "mood_color", ""))

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._content = QWidget()
        self._layout = QFormLayout(self._content)
        self._scroll.setWidget(self._content)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self._scroll)
        self._label_keys = []
        self._hint_keys = []

        self.banner_widget = BannerWidget(BANNER_HEIGHT)
        self.banner_widget.setFixedWidth(BANNER_WIDTH)
        self.banner_widget.set_banner(self._banner)
        self.btn_banner_pick = QPushButton(T("banner_pick"))
        self.btn_banner_pick.clicked.connect(self._pick_banner)
        self.btn_banner_remove = QPushButton(T("banner_remove"))
        self.btn_banner_remove.clicked.connect(self._remove_banner)
        banner_row = QWidget()
        banner_layout = QHBoxLayout(banner_row)
        banner_layout.setContentsMargins(0, 0, 0, 0)
        banner_layout.addWidget(self.btn_banner_pick)
        banner_layout.addWidget(self.btn_banner_remove)
        banner_layout.addStretch(1)

        self.avatar_widget = AvatarWidget(128)
        self.avatar_widget.set_avatar(self._avatar)
        self.avatar_widget.set_mood(self._mood_color, getattr(account, "mood_label", ""))
        self.btn_avatar_pick = QPushButton(T("avatar_pick"))
        self.btn_avatar_pick.clicked.connect(self._pick_avatar)
        self.btn_avatar_remove = QPushButton(T("avatar_remove"))
        self.btn_avatar_remove.clicked.connect(self._remove_avatar)
        avatar_side = QVBoxLayout()
        avatar_side.setContentsMargins(0, 0, 0, 0)
        avatar_side.addWidget(self.btn_avatar_pick)
        avatar_side.addWidget(self.btn_avatar_remove)
        avatar_side.addStretch(1)
        avatar_row = QWidget()
        avatar_layout = QHBoxLayout(avatar_row)
        avatar_layout.setContentsMargins(0, 0, 0, 0)
        avatar_layout.addWidget(self.avatar_widget, 0, Qt.AlignmentFlag.AlignTop)
        avatar_layout.addLayout(avatar_side, 1)

        gender = clean_gender(getattr(account, "gender", "none"))
        self.gender_label = QLabel(gender_text(gender))
        self.status = QLineEdit(clean_status(account.status))
        self.status.setMaxLength(STATUS_MAX_CHARS)
        self.desc = QTextEdit()
        self.desc.setPlainText(clean_description(account.description))
        self.desc.setFixedHeight(78)
        self.desc.textChanged.connect(self._limit_description)

        self._mood_swatch = QLabel()
        self._mood_swatch.setFixedSize(20, 20)
        self.btn_mood_pick = QPushButton(T("mood_pick"))
        self.btn_mood_pick.clicked.connect(self._pick_mood_color)
        self.btn_mood_clear = QPushButton(T("mood_clear"))
        self.btn_mood_clear.clicked.connect(self._clear_mood)
        self.mood_label = QLineEdit(clean_mood_label(getattr(account, "mood_label", "")))
        self.mood_label.setMaxLength(MOOD_MAX_CHARS)
        self.mood_label.textChanged.connect(self._refresh_mood_preview)
        mood_color_row = QWidget()
        mood_color_layout = QHBoxLayout(mood_color_row)
        mood_color_layout.setContentsMargins(0, 0, 0, 0)
        mood_color_layout.addWidget(self._mood_swatch)
        mood_color_layout.addWidget(self.btn_mood_pick)
        mood_color_layout.addWidget(self.btn_mood_clear)
        mood_color_layout.addStretch(1)
        self._refresh_mood_swatch()

        self.nick_color = QLabel(display_color(account.color) or account.color)
        self.nick_color.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.nick_font = QLabel(account.n_font)
        self.games_editor = FavoriteGamesEditor(getattr(account, "favorite_games", []))

        self.btn_save = QPushButton(T("save"))
        self.btn_save.clicked.connect(self._save)
        self.unsaved = UnsavedBar(self._save)

        self._layout.addRow(self.banner_widget)
        self._layout.addRow(banner_row)
        self._add_hint("banner_hint")
        self._layout.addRow(avatar_row)
        self._add_hint("avatar_hint")
        self._add_row("gender", self.gender_label)
        self._add_hint("gender_hint")
        self._add_row("profile_status", self.status)
        self._add_row("profile_description", self.desc)
        self._add_row("mood_color", mood_color_row)
        self._add_row("mood_label", self.mood_label)
        self._add_hint("mood_hint")
        self._add_row("profile_color", self.nick_color)
        self._add_row("n_font", self.nick_font)
        self._layout.addRow(self.games_editor)
        self._layout.addRow(self.unsaved)
        self._layout.addRow(self.btn_save)

        self.unsaved.watch(self.status, self.desc, self.mood_label)
        self.unsaved.watch_value(
            self._picture_state,
            self.btn_avatar_pick.clicked,
            self.btn_avatar_remove.clicked,
            self.btn_banner_pick.clicked,
            self.btn_banner_remove.clicked,
            self.btn_mood_pick.clicked,
            self.btn_mood_clear.clicked,
            self.games_editor.changed,
        )

    def _picture_state(self) -> tuple:
        """The preview-only half of the profile: the two images and the colour."""
        return (self._avatar, self._banner, self._mood_color, self.games_editor.state())

    def _add_row(self, key: str, field) -> None:
        label = QLabel(T(key))
        self._label_keys.append((key, label))
        self._layout.addRow(label, field)

    def _add_hint(self, key: str) -> None:
        hint = QLabel(T(key))
        hint.setWordWrap(True)
        hint.setStyleSheet("color: palette(mid);")
        self._hint_keys.append((key, hint))
        self._layout.addRow("", hint)

    def retranslate(self) -> None:
        for key, label in self._label_keys:
            label.setText(T(key))
        for key, label in self._hint_keys:
            label.setText(T(key))
        self.btn_save.setText(T("save"))
        self.unsaved.retranslate()
        self.btn_avatar_pick.setText(T("avatar_pick"))
        self.btn_avatar_remove.setText(T("avatar_remove"))
        self.btn_banner_pick.setText(T("banner_pick"))
        self.btn_banner_remove.setText(T("banner_remove"))
        self.btn_mood_pick.setText(T("mood_pick"))
        self.btn_mood_clear.setText(T("mood_clear"))
        self.gender_label.setText(gender_text(clean_gender(self.account.gender)))
        self.games_editor.retranslate()
        self._refresh_mood_preview()

    def _limit_description(self) -> None:
        text = self.desc.toPlainText()
        if len(text) <= DESCRIPTION_MAX_CHARS:
            return
        cursor = self.desc.textCursor()
        position = min(cursor.position(), DESCRIPTION_MAX_CHARS)
        self.desc.blockSignals(True)
        self.desc.setPlainText(text[:DESCRIPTION_MAX_CHARS])
        self.desc.blockSignals(False)
        cursor = self.desc.textCursor()
        cursor.setPosition(position)
        self.desc.setTextCursor(cursor)

    def _pick_avatar(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, T("avatar_pick"), "", IMAGE_FILTER)
        if not path:
            return
        try:
            self._avatar = avatar_from_file(path)
        except Exception as exc:  # noqa: BLE001 - a bad file is a normal mistake
            QMessageBox.warning(self, T("msg_err"), T("image_error", error=str(exc)))
            return
        self.avatar_widget.set_avatar(self._avatar)

    def _remove_avatar(self) -> None:
        self._avatar = ""
        self.avatar_widget.set_avatar("")

    def _pick_banner(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, T("banner_pick"), "", IMAGE_FILTER)
        if not path:
            return
        try:
            self._banner = banner_from_file(path)
        except Exception as exc:  # noqa: BLE001 - a bad file is a normal mistake
            QMessageBox.warning(self, T("msg_err"), T("image_error", error=str(exc)))
            return
        self.banner_widget.set_banner(self._banner)

    def _remove_banner(self) -> None:
        self._banner = ""
        self.banner_widget.set_banner("")

    def _refresh_mood_swatch(self) -> None:
        if self._mood_color:
            self._mood_swatch.setStyleSheet(
                f"background-color:{self._mood_color}; border:1px solid #666;"
            )
        else:
            self._mood_swatch.setStyleSheet("background:transparent; border:1px dashed #666;")

    def _refresh_mood_preview(self) -> None:
        self.avatar_widget.set_mood(self._mood_color, self.mood_label.text())

    def _pick_mood_color(self) -> None:
        color = QColorDialog.getColor(
            QColor(self._mood_color or "#88aaff"), self, T("mood_color")
        )
        if not color.isValid():
            return
        self._mood_color = clean_mood_color(color.name())
        self._refresh_mood_swatch()
        self._refresh_mood_preview()

    def _clear_mood(self) -> None:
        self._mood_color = ""
        self.mood_label.clear()
        self._refresh_mood_swatch()
        self._refresh_mood_preview()

    def _save(self) -> bool:
        try:
            update_mutable_profile(
                self.account,
                self.password,
                status=self.status.text(),
                description=self.desc.toPlainText(),
                avatar=self._avatar,
                banner=self._banner,
                favorite_games=self.games_editor.games(),
                mood_color=self._mood_color,
                mood_label=self.mood_label.text(),
            )
        except Exception as exc:  # noqa: BLE001 - surface it, never swallow a save
            QMessageBox.critical(self, T("msg_err"), str(exc))
            return False
        self.unsaved.set_saved()
        if self.on_profile_saved:
            self.on_profile_saved()
        QMessageBox.information(self, T("save"), T("ok"))
        return True


class ActiveSessionBar(QFrame):
    """Persistent mini-bar in MainHub when a call, voice room, or share is live."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("ActiveSessionBar")
        # A neutral wash rather than white-on-white: the bar lives on the light
        # canvases of the classic themes and on a dark canvas elsewhere, and
        # grey translucency reads on both.
        self.setStyleSheet(
            "#ActiveSessionBar { background: rgba(128, 128, 128, 0.10); "
            "border: 1px solid rgba(128, 128, 128, 0.32); border-radius: 4px; }"
        )
        self.on_mute = None
        self.on_stop_share = None
        self.on_return = None
        self.on_end = None
        self._muted = False

        row = QHBoxLayout(self)
        row.setContentsMargins(12, 6, 12, 6)
        row.setSpacing(8)

        self.dot = QLabel()
        self.dot.setFixedSize(9, 9)
        self.dot.setStyleSheet("border-radius: 4px; background: #4ade80; border: none;")
        self.icon_label = QLabel()
        self.icon_label.setFixedSize(16, 16)
        self.icon_label.setStyleSheet("border: none; background: transparent;")
        self.text_label = QLabel("")
        self.text_label.setStyleSheet("font-weight: 600; border: none; background: transparent;")

        self.btn_mute = QPushButton(T("active_bar_mute"))
        self.btn_mute.setIcon(finet_icons.icon("mic", finet_icons.NEUTRAL, 14))
        self.btn_mute.clicked.connect(lambda: self.on_mute and self.on_mute())

        self.btn_stop_share = QPushButton(T("active_bar_stop_share"))
        self.btn_stop_share.setIcon(finet_icons.icon("screen", finet_icons.NEUTRAL, 14))
        self.btn_stop_share.clicked.connect(lambda: self.on_stop_share and self.on_stop_share())

        self.btn_return = QPushButton(T("active_bar_open"))
        self.btn_return.clicked.connect(lambda: self.on_return and self.on_return())

        self.btn_end = QPushButton(T("active_bar_end"))
        self.btn_end.setIcon(finet_icons.icon("phone_off", "#ffffff", 14))
        self.btn_end.setStyleSheet(
            "background:#d93025; color:white; font-weight:600; padding:4px 10px; border-radius:6px;"
        )
        self.btn_end.clicked.connect(lambda: self.on_end and self.on_end())

        row.addWidget(self.dot)
        row.addWidget(self.icon_label)
        row.addWidget(self.text_label, 1)
        row.addWidget(self.btn_mute)
        row.addWidget(self.btn_stop_share)
        row.addWidget(self.btn_return)
        row.addWidget(self.btn_end)
        self.setVisible(False)

    def set_session(
        self,
        kind: str,
        text: str,
        *,
        can_mute: bool = False,
        muted: bool = False,
        can_stop_share: bool = False,
    ) -> None:
        if not kind:
            self.setVisible(False)
            return
        self._muted = bool(muted)
        is_share = kind == "share"
        color = "#22d3ee" if is_share else "#4ade80"
        icon_name = "screen" if is_share else ("voice" if kind == "voice" else "phone")
        self.dot.setStyleSheet(f"border-radius: 4px; background: {color}; border: none;")
        self.icon_label.setPixmap(finet_icons.pixmap(icon_name, color, 16))
        self.text_label.setText(text)
        self.btn_mute.setVisible(can_mute)
        self.btn_mute.setText(T("active_bar_unmute") if self._muted else T("active_bar_mute"))
        self.btn_mute.setIcon(
            finet_icons.icon("mic_off" if self._muted else "mic", "#f87171" if self._muted else finet_icons.NEUTRAL, 14)
        )
        self.btn_stop_share.setVisible(can_stop_share)
        self.btn_return.setText(T("active_bar_open"))
        self.btn_end.setText(T("active_bar_end"))
        self.setVisible(True)


class NotificationToast(QFrame):
    """A small always-on-top card used when the OS tray balloon is silent.

    Windows may mute ``QSystemTrayIcon.showMessage`` for an unpackaged app,
    Focus Assist may swallow it, and a desktop without a system tray has no
    balloon at all.  The card is the same notification without those
    dependencies: it is a top-level tool window, so it also appears while the
    main window is hidden in the tray, and it never takes focus.
    """

    clicked = pyqtSignal()

    WIDTH = 380
    HEIGHT = 38
    MIN_WIDTH = 210
    MAX_WIDTH = 430

    def __init__(self) -> None:
        super().__init__(
            None,
            Qt.WindowType.ToolTip
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus,
        )
        self.setObjectName("NotificationToast")
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.setFixedSize(self.WIDTH, self.HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setStyleSheet(
            """
            QFrame#NotificationToast {
                background: rgba(20, 22, 26, 238);
                border: 1px solid rgba(255, 255, 255, 34);
                border-radius: 10px;
            }
            QLabel#toastText {
                color: #e8eaed;
                font-size: 12px;
                background: transparent;
            }
            """
        )
        row = QHBoxLayout(self)
        row.setContentsMargins(14, 0, 14, 0)
        row.setSpacing(0)
        self.text_label = QLabel("")
        self.text_label.setObjectName("toastText")
        self.text_label.setTextFormat(Qt.TextFormat.PlainText)
        row.addWidget(self.text_label, 1)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

    def show_notification(self, text: str, timeout_ms: int = 3000) -> None:
        """Show one short line, then disappear without any ceremony."""
        line = " ".join(str(text or "").split())
        elided = self.fontMetrics().elidedText(
            line, Qt.TextElideMode.ElideRight, self.MAX_WIDTH - 30
        )
        self.text_label.setText(elided)
        width = min(
            self.MAX_WIDTH,
            max(self.MIN_WIDTH, self.fontMetrics().horizontalAdvance(elided) + 30),
        )
        self.setFixedSize(width, self.HEIGHT)
        self._place()
        self.show()
        self.raise_()
        self._hide_timer.start(max(1200, int(timeout_ms)))

    def _place(self) -> None:
        screen = QApplication.screenAt(QCursor.pos()) or QApplication.primaryScreen()
        if screen is None:
            return
        area = screen.availableGeometry()
        self.move(
            area.right() - self.width() - 18,
            area.bottom() - self.height() - 18,
        )

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt name
        self._hide_timer.stop()
        self.hide()
        self.clicked.emit()
        super().mousePressEvent(event)


class MainHub(QWidget):
    def __init__(self, account, password: str):
        super().__init__()
        self.setObjectName("FiShell")
        self.account = account
        self.password = password
        self._last_net_error = ""
        self._last_net_error_at = 0.0
        self._toast: NotificationToast | None = None
        self._toast_source = ""
        self._closing = False
        self.setWindowTitle(f"Fi.Net — {account.name}")
        self.resize(1100, 700)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(12)

        self.app_bar = QFrame()
        self.app_bar.setObjectName("HubAppBar")
        head = QHBoxLayout(self.app_bar)
        head.setContentsMargins(0, 0, 0, 10)
        head.setSpacing(10)
        self.profile = ProfileHeader(account)
        self.net_status = QLabel(T("connecting"))
        self.net_status.setObjectName("NetStatus")
        self.net_status.setProperty("state", "pending")
        self.net_pulse = PulseDot(self)
        self.net_pulse.set_state("pending")
        head.addWidget(self.profile, 1)
        head.addWidget(self.net_pulse)
        head.addWidget(self.net_status)
        theme_name = getattr(account, "theme", "")
        self.btn_dnd = QPushButton(T("dnd_btn"))
        self.btn_dnd.setCheckable(True)
        self.btn_dnd.setChecked(bool(getattr(account, "dnd_mode", False)))
        self.btn_dnd.setIcon(finet_icons.theme_icon("dnd", theme_name, size=15))
        self.btn_dnd.toggled.connect(self._set_dnd_mode)
        head.addWidget(self.btn_dnd)
        self.btn_lock = QPushButton(T("lock_btn"))
        self.btn_lock.setIcon(finet_icons.theme_icon("lock", theme_name, size=15))
        self.btn_lock.clicked.connect(self.lock_window)
        head.addWidget(self.btn_lock)
        self.btn_media_history = QPushButton(T("media_history_btn"))
        self.btn_media_history.setIcon(finet_icons.theme_icon("history", theme_name, size=15))
        self.btn_media_history.clicked.connect(self._open_media_history)
        self.btn_media_history.setVisible(bool(getattr(account, "show_media_history", True)))
        head.addWidget(self.btn_media_history)
        self.btn_global_search = QPushButton(T("global_search_btn"))
        self.btn_global_search.setIcon(finet_icons.theme_icon("search", theme_name, size=15))
        self.btn_global_search.clicked.connect(self.open_global_search)
        head.addWidget(self.btn_global_search)
        self.btn_about = QPushButton(T("about_us"))
        self.btn_about.setObjectName("AppAbout")
        self.btn_about.clicked.connect(lambda: AboutDialog(self).exec())
        head.addWidget(self.btn_about)
        layout.addWidget(self.app_bar)

        self.active_bar = ActiveSessionBar(self)
        self.active_bar.on_mute = self._on_active_bar_mute
        self.active_bar.on_stop_share = self._on_active_bar_stop_share
        self.active_bar.on_return = self._on_active_bar_return
        self.active_bar.on_end = self._on_active_bar_end
        layout.addWidget(self.active_bar)
        self._call_activity: dict = {"active": False}

        self.tabs = QTabWidget()
        self.tabs.currentChanged.connect(self._on_tab_changed)
        layout.addWidget(self.tabs, 1)

        try:
            private_material = unlock_peer_private(account, password)
        except Exception as exc:  # noqa: BLE001 - a broken key is not a silent mode
            logger.exception("could not unlock the account identity key")
            raise RuntimeError(T("identity_unlock_failed")) from exc
        if not private_material:
            raise RuntimeError(T("identity_unlock_failed"))
        self.network = NetworkThread(account, identity_secret=private_material)
        self.network.status_changed.connect(self._on_status)
        self.network.peer_found.connect(self._on_peer)
        self.network.packet_received.connect(self._on_packet)
        self.network.bayevery_message.connect(self._on_bay)
        self.network.error.connect(self._on_network_error)
        self.network.ready.connect(self._on_ready)
        self.network.nid_lookup.connect(self._on_nid_lookup)
        self.network.finished.connect(self._on_network_finished)

        set_custom_ice_servers(
            getattr(account, "turn_servers", []) or [],
            getattr(account, "own_server", "") or "",
        )
        self.t2t_svc = T2TService(
            account, self.network.submit, None,
            private_material=private_material,
            sign_pin_lookup=self._transport_sign_pin,
        )
        self.bay_svc = BayEveryService(account, self.network.submit)
        self.server_svc = ServerService(
            account,
            self.network.submit,
            current_port=lambda: self.network.node.port if self.network.node else self.network.port,
            current_public_ip=self._current_public_ip,
        )
        self.board_svc = BoardService(account, self.network.submit, self.server_svc)
        self.field_svc = FieldService(
            account,
            self.network,
            self.server_svc,
            private_material=private_material,
            password=self.password,
        )

        self.t2t_view = T2TView(account, self.network, self.t2t_svc, password=self.password)
        self.bay_view = BayEveryView(account, self.bay_svc)
        self.servers_view = ServersView(
            account, self.network, self.server_svc, self.board_svc, password=self.password
        )
        self.fields_view = FieldsView(
            account, self.network, self.field_svc, self.servers_view
        )
        self.drop_view = DropView(account, self.network)
        self.connections_view = ConnectionsView(
            account, password, self.network, on_open_chat=self._open_t2t_chat
        )
        self.connections_view.opt_out_requested.connect(self._leave_connections)
        self.settings = SettingsTab(
            account, password,
            on_language_changed=self._refresh_language,
            on_connections_tab_changed=self._set_connections_tab_visible,
            network=self.network,
        )
        self.t2t_view._on_blocked_changed = self.settings.refresh_blocked_list
        self.servers_view.on_forward_to_t2t = self._forward_to_t2t
        self.bay_view.on_forward_to_t2t = self._forward_to_t2t
        self.t2t_view.drop_link_clicked.connect(self._open_drop_code)
        self.servers_view.drop_link_clicked.connect(self._open_drop_code)
        self.bay_view.drop_link_clicked.connect(self._open_drop_code)
        self.clipboard_manager = ClipboardHistoryManager.install_global(self)
        self.clipboard_manager.set_enabled(bool(getattr(account, "clipboard_history_enabled", True)))
        self.profile_settings = ProfileSettingsTab(
            account, password, on_profile_saved=self._on_profile_saved
        )
        self.network_tab = NetworkSettingsTab(
            account, password,
            on_transport_changed=self._update_transport_mode,
            on_bootstrap_changed=self._update_bootstrap_peers,
            on_dht_changed=self._update_dht_network,
            on_relay_changed=self._update_relay_enabled,
            on_open_connections=self._open_connections_tab,
            on_refresh=self._refresh_network_info,
            on_auto_detect=self._select_best_dht,
            on_active_networks_changed=self._update_active_networks,
            on_dht_servers_changed=self._update_dht_servers,
            on_allow_inbound=lambda: self.network.submit({"op": "allow_inbound"}),
        )
        self.network.network_status.connect(self.network_tab.apply_status)
        self.network.network_status.connect(self._on_network_status)
        self.network_tab.switch_relay_requested.connect(
            lambda: self.network.submit({"op": "switch_relay"})
        )
        self.network.device_revoked_self.connect(self._on_self_device_revoked)
        self.network.device_sync.connect(self.t2t_view.on_device_sync)
        self.network.peer_lost.connect(self._on_peer_lost)
        self.network.chat_unread_changed.connect(self._on_chat_unread_changed)
        self.network.chat_states_ready.connect(self._on_chat_states)

        self.tabs.addTab(self.t2t_view, T("tab_t2t"))
        self.tabs.addTab(self.bay_view, T("tab_bay"))
        self.tabs.addTab(self.servers_view, T("tab_servers"))
        self.tabs.addTab(self.fields_view, T("tab_fields"))
        self.tabs.addTab(self.drop_view, T("tab_drop"))
        self.tabs.addTab(self.network_tab, T("tab_network"))
        self.tabs.addTab(self.settings, T("tab_settings"))
        self.tabs.addTab(self.profile_settings, T("tab_profile_settings"))
        self._sync_connections_tab()

        self._tray_unread: dict[str, int] = {}
        self._tray_unread_total = 0
        self._tray_base_icon = None
        self.network.start()
        self._tray = self._make_tray()
        self._refresh_tray_unread()
        self.settings.icon_changed.connect(self._refresh_app_icon)
        self.settings.look_changed.connect(self._apply_tab_icons)
        self.settings.settings_saved.connect(self._on_settings_saved)
        self.t2t_view.message_notice.connect(lambda who, text: self._notify_tray(who, text, "t2t"))
        self.t2t_view.call_notice.connect(lambda who, text: self._notify_tray(who, text, "calls"))
        self.t2t_view.call_activity_changed.connect(self._on_call_activity)
        self.servers_view.media_activity_changed.connect(self._refresh_active_bar)
        self.server_svc.notifier = self._notify_tray
        self._tab_shortcuts: list[QShortcut] = []
        self._lock_shortcut: QShortcut | None = None
        self._clip_shortcut: QShortcut | None = None
        self._search_shortcut: QShortcut | None = None
        self._lock_open = False
        self._last_activity_ts = time.monotonic()
        self._setup_shortcuts()
        self._install_idle_watcher()
        QTimer.singleShot(500, self._maybe_show_whats_new)

    def _on_tab_changed(self, index: int) -> None:
        """Landing on the chat tab is looking at the conversation."""
        self._apply_tab_icons()
        view = getattr(self, "t2t_view", None)
        if view is None or self.tabs.widget(index) is not view:
            return
        try:
            view.mark_current_read()
        except Exception:
            logger.debug("marking the open chat read failed", exc_info=True)

    # -- system tray ----------------------------------------------------------
    def _make_tray(self):
        """A tray icon and menu, when the platform offers one."""
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return None
        icon = self.windowIcon()
        if icon.isNull():
            icon = load_icon(getattr(self.account, "app_icon", ""))
        if icon.isNull():
            icon = QApplication.windowIcon()
        if icon.isNull():
            icon = QIcon.fromTheme("network-server", QIcon())
        self._tray_base_icon = QIcon(icon)
        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip(f"Fi.Net — {self.account.name}")
        menu = QMenu(self)
        self._tray_status_action = menu.addAction(
            T("tray_status", name=self.account.name, state=T("connecting"))
        )
        self._tray_status_action.setEnabled(False)
        self._tray_state_text = T("connecting")
        self._tray_unread_action = menu.addAction("")
        self._tray_unread_action.setEnabled(False)
        self._tray_unread_action.setVisible(False)
        menu.addSeparator()
        act_open = menu.addAction(T("tray_open"), self._show_from_tray)
        act_hide = menu.addAction(T("tray_hide"), self.hide)
        menu.addSeparator()
        act_t2t = menu.addAction(T("tab_t2t"), lambda: self._open_tray_tab(self.t2t_view))
        act_servers = menu.addAction(
            T("tab_servers"), lambda: self._open_tray_tab(self.servers_view)
        )
        act_fields = menu.addAction(
            T("tab_fields"), lambda: self._open_tray_tab(self.fields_view)
        )
        act_drop = menu.addAction(T("tab_drop"), lambda: self._open_tray_tab(self.drop_view))
        act_net = menu.addAction(
            T("tab_network"), lambda: self._open_tray_tab(self.network_tab)
        )
        menu.addSeparator()
        act_copy_nid = menu.addAction(T("tray_copy_nid"), self._copy_nid_from_tray)
        act_notify = menu.addAction(T("tray_notifications"))
        act_notify.setCheckable(True)
        act_notify.setChecked(bool(getattr(self.account, "notify_enabled", True)))
        act_notify.toggled.connect(self._toggle_notifications_from_tray)
        self._tray_notify_action = act_notify
        act_dnd = menu.addAction(T("dnd_tray"))
        act_dnd.setCheckable(True)
        act_dnd.setChecked(bool(getattr(self.account, "dnd_mode", False)))
        act_dnd.toggled.connect(getattr(self, "_set_dnd_mode", lambda *_: None))
        self._tray_dnd_action = act_dnd
        act_lock = menu.addAction(T("lock_btn"), getattr(self, "lock_window", lambda: None))
        menu.addSeparator()
        act_quit = menu.addAction(T("tray_quit"), self._quit_from_tray)
        self._tray_menu = menu
        self._tray_actions = (
            (act_open, "tray_open"),
            (act_hide, "tray_hide"),
            (act_t2t, "tab_t2t"),
            (act_servers, "tab_servers"),
            (act_fields, "tab_fields"),
            (act_drop, "tab_drop"),
            (act_net, "tab_network"),
            (act_copy_nid, "tray_copy_nid"),
            (act_notify, "tray_notifications"),
            (act_dnd, "dnd_tray"),
            (act_lock, "lock_btn"),
            (act_quit, "tray_quit"),
        )
        tray.setContextMenu(menu)
        tray.activated.connect(self._on_tray_activated)
        tray.show()
        refresh_unread = getattr(self, "_refresh_tray_unread", None)
        if callable(refresh_unread):
            refresh_unread()
        return tray

    def _open_tray_tab(self, widget: QWidget) -> None:
        self._show_from_tray()
        idx = self.tabs.indexOf(widget)
        if idx >= 0:
            self.tabs.setCurrentIndex(idx)

    def _copy_nid_from_tray(self) -> None:
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self.account.nid)
        if getattr(self, "_tray", None) is not None:
            self._tray.showMessage(
                "Fi.Net",
                T("tray_nid_copied"),
                QSystemTrayIcon.MessageIcon.Information,
                2500,
            )

    # -- unread counter -------------------------------------------------------
    def _unread_source(self, chat_id: str) -> str:
        """Which notification switch owns a stored chat id."""
        cid = str(chat_id or "")
        if not cid.startswith("server:"):
            return "t2t"
        sid = cid.split(":", 1)[1]
        try:
            server = (self.server_svc.active or {}).get(sid) or {}
        except Exception:
            server = {}
        return "fields" if isinstance(server, dict) and server.get("field") else "servers"

    def _on_chat_unread_changed(self, chat_id: str, count: int) -> None:
        cid = str(chat_id or "")
        if not cid:
            return
        value = max(0, int(count or 0))
        if value:
            self._tray_unread[cid] = value
        else:
            self._tray_unread.pop(cid, None)
        self._refresh_tray_unread()

    def _on_chat_states(self, rows: list) -> None:
        """Seed the tray from the counters stored by earlier sessions."""
        self._tray_unread.clear()
        for row in rows or []:
            cid = str((row or {}).get("chat_id") or "")
            value = max(0, int((row or {}).get("unread") or 0))
            if cid and value:
                self._tray_unread[cid] = value
        self._refresh_tray_unread()

    def _refresh_tray_unread(self) -> None:
        """Show a badge only for chats whose notification source is enabled."""
        total = 0
        for cid, value in self._tray_unread.items():
            if value > 0 and notification_allowed(self.account, self._unread_source(cid)):
                total += value
        self._tray_unread_total = total
        tray = getattr(self, "_tray", None)
        if tray is None:
            return
        try:
            tray.setToolTip(
                T("tray_unread_tip", name=self.account.name, count=total)
                if total
                else f"Fi.Net — {self.account.name}"
            )
        except Exception:
            logger.debug("tray tooltip update failed", exc_info=True)
        action = getattr(self, "_tray_unread_action", None)
        if action is not None:
            action.setText(T("tray_unread_action", count=total))
            action.setVisible(total > 0)
        base = getattr(self, "_tray_base_icon", None)
        if base is None or base.isNull():
            return
        if total <= 0:
            tray.setIcon(base)
            return
        # Build every size the tray may ask for instead of one large pixmap:
        # a 64 px badge scaled down to a 16 px tray cell makes the digits
        # unreadable, while drawing each size keeps them legible.
        text = str(total) if total < 100 else "99+"
        badge = QIcon()
        for size in (16, 24, 32, 48, 64):
            pixmap = QPixmap(size, size)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            try:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
                base.paint(painter, 0, 0, size, size)
                diameter = max(
                    9, int(size * (0.86 if len(text) > 2 else 0.66))
                )
                left = size - diameter
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor("#d93025"))
                painter.drawEllipse(left, 0, diameter, diameter)
                painter.setPen(QColor("#ffffff"))
                font = painter.font()
                font.setPixelSize(
                    max(7, int(diameter * (0.42 if len(text) > 2 else 0.64)))
                )
                font.setBold(True)
                painter.setFont(font)
                painter.drawText(
                    left, 0, diameter, diameter, Qt.AlignmentFlag.AlignCenter, text
                )
            finally:
                painter.end()
            badge.addPixmap(pixmap)
        tray.setIcon(badge)

    def _toggle_notifications_from_tray(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self.account.notify_enabled = enabled
        chk = getattr(self.settings, "chk_notify_enabled", None)
        if chk is not None and chk.isChecked() != enabled:
            chk.blockSignals(True)
            chk.setChecked(enabled)
            chk.blockSignals(False)
            self.settings._sync_notify_checkboxes()
        try:
            update_mutable_profile(self.account, self.password, notify_enabled=enabled)
        except Exception:
            logger.debug("saving tray notify toggle failed", exc_info=True)
        self._refresh_tray_unread()

    def _quit_from_tray(self) -> None:
        self._force_quit = True
        self.close()

    def _refresh_app_icon(self) -> None:
        """Follow a newly saved icon in the title bar and the tray."""
        icon = load_icon(str(getattr(self.account, "app_icon", "") or ""))
        if icon.isNull():
            return
        self.setWindowIcon(icon)
        self._tray_base_icon = QIcon(icon)
        self._refresh_tray_unread()

    def _on_tray_activated(self, reason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            self._show_from_tray()

    def _show_from_tray(self) -> None:
        window = self.window()
        window.showNormal()
        window.raise_()
        window.activateWindow()

    def _on_call_activity(self, info: dict) -> None:
        self._call_activity = dict(info or {"active": False})
        self._refresh_active_bar()

    def _refresh_active_bar(self) -> None:
        call = getattr(self, "_call_activity", None) or {}
        if call.get("active"):
            state = str(call.get("state") or "")
            peer = str(call.get("peer") or T("call_peer"))
            can_mute = state == "active"
            muted = bool(call.get("muted"))
            self.active_bar.set_session(
                "call",
                T("active_bar_call", name=peer),
                can_mute=can_mute,
                muted=muted,
                can_stop_share=False,
            )
            return
        win = self.servers_view.active_media_window() if hasattr(self, "servers_view") else None
        if win is not None:
            st = win.media_state()
            room = str(st.get("room_name") or st.get("server_id") or "")
            in_voice = bool(st.get("in_voice"))
            sharing = bool(st.get("sharing"))
            kind = "share" if (sharing and not in_voice) else "voice"
            text = (
                T("active_bar_voice", room=room)
                if in_voice
                else T("active_bar_share", room=room)
            )
            self.active_bar.set_session(
                kind,
                text,
                can_mute=in_voice,
                muted=bool(st.get("muted")),
                can_stop_share=sharing,
            )
            return
        self.active_bar.set_session("", "")

    def _on_active_bar_mute(self) -> None:
        if (getattr(self, "_call_activity", None) or {}).get("active"):
            self.t2t_view.toggle_call_mute()
            return
        win = self.servers_view.active_media_window()
        if win is not None:
            win.toggle_voice_mute()
            self._refresh_active_bar()

    def _on_active_bar_stop_share(self) -> None:
        win = self.servers_view.active_media_window()
        if win is not None:
            win.stop_media_share()
            self._refresh_active_bar()

    def _on_active_bar_return(self) -> None:
        if (getattr(self, "_call_activity", None) or {}).get("active"):
            self.tabs.setCurrentWidget(self.t2t_view)
            self.t2t_view.focus_call()
            return
        win = self.servers_view.active_media_window()
        if win is not None:
            win.focus_media()

    def _on_active_bar_end(self) -> None:
        if (getattr(self, "_call_activity", None) or {}).get("active"):
            self.t2t_view.hangup_call()
            return
        win = self.servers_view.active_media_window()
        if win is not None:
            win.leave_voice_room()
            self._refresh_active_bar()

    def _notify_tray(self, who: str, text: str, source: str = "t2t") -> None:
        """Play a sound and show the notice as an in-app card and a balloon.

        The card is the reliable half: it works with no system tray, with
        Windows notifications muted, and while the main window is hidden.  The
        balloon stays for platforms where it is the user's preferred surface.
        """
        if not notification_allowed(getattr(self, "account", None), source):
            return
        src = str(source or "t2t").strip().lower()
        key = "notify_from_call" if src == "calls" else "notify_from_message"
        line = T(key, who=str(who or T("member_unknown")))
        if src == "mention":
            line = f"@{T('mention_self_badge')}: {line}"
        MainHub._show_toast(self, line, src)
        if src in ("servers", "fields", "local", "mention"):
            try:
                name = str(getattr(self.account, "notify_sound", "") or "")
                path = SOUNDS_DIR / (name or DEFAULT_NOTIFY_SOUND)
                if not path.is_file():
                    path = SOUNDS_DIR / DEFAULT_NOTIFY_SOUND
                if path.is_file():
                    parent = self if isinstance(self, QWidget) else None
                    play_audio_file(path, volume=0.5, parent=parent, channel="notify")
            except Exception:
                logger.debug("room notification sound failed", exc_info=True)
        tray = getattr(self, "_tray", None)
        if tray is None:
            return
        try:
            if hasattr(tray, "supportsMessages") and not tray.supportsMessages():
                return
            tray.showMessage(
                line[:120],
                str(text or "")[:200],
                QSystemTrayIcon.MessageIcon.Information,
                2500,
            )
        except Exception:
            logger.debug("tray notification failed", exc_info=True)

    def _show_toast(self, line: str, source: str) -> None:
        """Show or refresh the one-line in-app notification card."""
        try:
            toast = getattr(self, "_toast", None)
            if toast is None:
                toast = NotificationToast()
                toast.clicked.connect(lambda: MainHub._open_toast_source(self))
                self._toast = toast
            self._toast_source = source
            toast.show_notification(line)
        except Exception:
            logger.debug("in-app notification failed", exc_info=True)

    def _open_toast_source(self) -> None:
        """A click on the card brings up the place the notice came from."""
        source = str(getattr(self, "_toast_source", "") or "")
        target = {
            "t2t": getattr(self, "t2t_view", None),
            "calls": getattr(self, "t2t_view", None),
            "servers": getattr(self, "servers_view", None),
            "fields": getattr(self, "fields_view", None),
            "mention": getattr(self, "servers_view", None),
        }.get(source)
        if target is None:
            return
        try:
            self._show_from_tray()
            self.tabs.setCurrentWidget(target)
        except Exception:
            logger.debug("opening a notification target failed", exc_info=True)

    def changeEvent(self, event) -> None:
        """Coming back to the window is reading the chat that is on screen."""
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            try:
                if self.tabs.currentWidget() is self.t2t_view:
                    self.t2t_view.mark_current_read()
            except Exception:
                logger.debug("marking the open chat read failed", exc_info=True)
        super().changeEvent(event)

    def _set_connections_tab_visible(self, visible: bool) -> None:
        self.account.connections_tab = bool(visible)
        self._sync_connections_tab()

    def _leave_connections(self) -> None:
        """The user opted out of Fi.Connections from its own tab.

        The view already submitted a leave for every network; here the choice
        is made durable, the tab disappears and, if overlays were the active
        transport, discovery goes back to Mainline DHT.
        """
        self.account.connections_tab = False
        self._sync_connections_tab()
        try:
            update_mutable_profile(
                self.account,
                self.password,
                connections_tab=False,
                saved_networks=[],
                active_network_id="",
            )
        except Exception as exc:  # noqa: BLE001 - the session already left
            logger.warning("could not persist leaving Fi.Connections: %s", exc)
        if str(getattr(self.account, "transport_mode", "") or "").lower() == TRANSPORT_CONNECTIONS:
            self.network_tab.choose_mode(TRANSPORT_DHT)

    def _sync_connections_tab(self) -> None:
        """Add or remove the Fi.Connections tab without losing its state."""
        wanted = bool(getattr(self.account, "connections_tab", False))
        if self.settings.connections_tab.isChecked() != wanted:
            self.settings.connections_tab.blockSignals(True)
            self.settings.connections_tab.setChecked(wanted)
            self.settings.connections_tab.blockSignals(False)
        index = self.tabs.indexOf(self.connections_view)
        if wanted and index < 0:
            anchor = max(0, self.tabs.indexOf(self.network_tab))
            self.tabs.insertTab(anchor, self.connections_view, T("tab_connections"))
        elif not wanted and index >= 0:
            self.tabs.removeTab(index)
        self._apply_tab_icons()

    def _tab_pairs(self):
        return (
            (self.t2t_view, "tab_t2t"),
            (self.bay_view, "tab_bay"),
            (self.servers_view, "tab_servers"),
            (self.fields_view, "tab_fields"),
            (self.drop_view, "tab_drop"),
            (self.connections_view, "tab_connections"),
            (self.network_tab, "tab_network"),
            (self.settings, "tab_settings"),
            (self.profile_settings, "tab_profile_settings"),
        )

    def _apply_tab_icons(self) -> None:
        """Give the navigation its own glyphs in the themes that ask for them.

        Modern-like draws the thin stroked family; Dark10's switches to the
        solid qTox-style silhouettes, where the whole icon is one filled shape
        instead of an outline; Chinatown draws its lacquer line family, whose
        junctions are solid amber dew-drops.  The other themes keep the platform
        look they were designed around.  The selected tab is painted in the
        theme's accent so the eye lands on it; the rest stay in the muted ink
        that reads on every surface step.
        """
        theme = normalize_theme(self.account.theme)
        modern = theme == "Modern-like"
        dark10 = theme == "Dark10's"
        chinatown = theme == "Chinatown"
        current = self.tabs.currentIndex()
        for widget, key in self._tab_pairs():
            index = self.tabs.indexOf(widget)
            if index < 0:
                continue
            if not modern and not dark10 and not chinatown:
                self.tabs.setTabIcon(index, QIcon())
                continue
            if chinatown:
                glyph = finet_icons.CHINATOWN_TAB_ICON_BY_KEY.get(key, "network")
                color = "#F5B041" if index == current else "#A68E80"
                self.tabs.setTabIcon(index, finet_icons.chinatown_icon(glyph, color, 18))
                continue
            if dark10:
                glyph = finet_icons.DARK10_TAB_ICON_BY_KEY.get(key, "contact")
                color = "#6BC260" if index == current else "#BDBDB7"
                self.tabs.setTabIcon(index, finet_icons.solid_icon(glyph, color, 18))
                continue
            glyph = finet_icons.TAB_ICON_BY_KEY.get(key, "network")
            color = finet_icons.ACCENT if index == current else finet_icons.NEUTRAL
            self.tabs.setTabIcon(index, finet_icons.icon(glyph, color, 18))
        pulse = getattr(self, "net_pulse", None)
        if pulse is not None:
            pulse.sync_theme()
        if chinatown:
            install = getattr(self, "_install_lacquer_backdrop", None)
            if install is not None:
                install()

    def _install_lacquer_backdrop(self) -> None:
        """Give the lacquered shell its glow layer, including at first show."""
        try:
            from finet.ui import glass

            glass.install_backdrop(self)
        except Exception:  # noqa: BLE001 - a missing glow must not break the hub
            logger.debug("Chinatown backdrop failed", exc_info=True)

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        if normalize_theme(self.account.theme) == "Chinatown":
            self._install_lacquer_backdrop()

    def _open_connections_tab(self) -> None:
        """Open Fi.Connections from the Network settings page."""
        if not getattr(self.account, "connections_tab", False):
            self.account.connections_tab = True
            self._sync_connections_tab()
            try:
                update_mutable_profile(self.account, self.password, connections_tab=True)
            except Exception as exc:  # noqa: BLE001 - the tab is already shown
                logger.warning("could not persist the Fi.Connections tab choice: %s", exc)
        index = self.tabs.indexOf(self.connections_view)
        if index >= 0:
            self.tabs.setCurrentIndex(index)

    def _refresh_network_info(self) -> None:
        """Force an immediate discovery sweep from the Refresh button."""
        self.network.submit({"op": "refresh_discovery"})

    def _on_profile_saved(self) -> None:
        """Push an edited profile out now instead of on the next heartbeat.

        The periodic hello/presence beats are what used to carry status and
        description changes, so a save became visible to other people only
        after three to five seconds — or never, if their client cached the old
        profile.  The open t2t chat gets a direct presence request, and the
        node broadcasts a fresh hello plus a rich BayEvery presence.
        """
        self.profile.refresh(self.account)
        try:
            self.t2t_view.announce_profile()
        except Exception:
            logger.exception("t2t profile announce failed")
        try:
            self.network.submit({"op": "profile_changed"})
        except Exception:
            logger.exception("profile change submit failed")

    def _open_t2t_chat(self, nid: str) -> None:
        """Jump from a Fi.Connections member straight into their private chat."""
        if not nid:
            return
        self.tabs.setCurrentWidget(self.t2t_view)
        try:
            self.t2t_view.open_chat_with(nid)
        except Exception as exc:  # noqa: BLE001 - the tab is already open
            logger.warning("could not open t2t chat for %s: %s", nid[:12], exc)

    def _transport_sign_pin(self, nid: str) -> str:
        node = self.network.node
        return node.sign_pin(nid) if node else ""

    def _current_public_ip(self) -> str:
        if not self.network.node:
            return ""
        mapping = getattr(self.network.node, "stun_mapping", {}) or {}
        if mapping.get("address"):
            return str(mapping.get("address"))
        rec = self.network.node.dht.get_nid(self.account.nid) or {}
        return str(rec.get("public_ip") or "")

    def _on_ready(self) -> None:
        self.t2t_svc.db = self.network.db
        port = self.network.node.port if self.network.node else "?"
        mode = getattr(self.network.node, "transport_mode", "tcp")
        self.net_status.setText(f"{T('connected')} :{port} [{mode}]")
        self._net_state("online")

    def _on_nid_lookup(self, nid: str, record: object) -> None:
        if record and isinstance(record, dict):
            profile = record.get("profile") or {}
            self.t2t_view.on_peer(
                {
                    "peer_id": record.get("peer_id", ""),
                    "nid": nid,
                    "name": profile.get("name", nid[:8]),
                    "mode": "enet",
                    "profile": profile,
                    "snpid": profile.get("snpid", ""),
                }
            )

    def _update_bootstrap_peers(self, peers: list[str]) -> None:
        self.network.submit({"op": "set_bootstrap", "peers": list(peers)})

    def _update_transport_mode(self, mode: str, peers: list[str], own_server: str = "") -> None:
        extras = list(getattr(self.account, "active_networks", []) or [])
        if mode == TRANSPORT_SERVER or TRANSPORT_SERVER in extras:
            self.network.submit({"op": "set_own_server", "address": own_server or ""})
        self.network.submit({"op": "set_transport_mode", "mode": mode, "peers": list(peers)})
        if mode == TRANSPORT_CONNECTIONS:
            self.account.connections_tab = True
            self._sync_connections_tab()

    def _update_dht_network(self, network: str, routers: list[str]) -> None:
        self.network.submit({"op": "set_dht_network", "network": network, "routers": list(routers)})

    def _update_dht_servers(self, servers: list[str]) -> None:
        self.network.submit({"op": "set_dht_servers", "servers": list(servers)})

    def _update_active_networks(self, networks: list[str], multi: bool) -> None:
        self.network.submit({
            "op": "set_active_networks",
            "networks": list(networks),
            "multi": bool(multi),
        })
        if TRANSPORT_SERVER in networks:
            self.network.submit({
                "op": "set_own_server",
                "address": str(getattr(self.account, "own_server", "") or ""),
            })
        if TRANSPORT_CONNECTIONS in networks:
            self.account.connections_tab = True
            self._sync_connections_tab()
        for view in (self.bay_view, self.servers_view):
            refresh = getattr(view, "refresh_network_label", None)
            if refresh:
                refresh()

    def _select_best_dht(self) -> None:
        self.network.submit({"op": "select_best_dht"})

    def _update_relay_enabled(self, enabled: bool) -> None:
        self.network.submit({"op": "set_relay_enabled", "enabled": bool(enabled)})

    def _on_self_device_revoked(self, _device_id: str) -> None:
        try:
            update_mutable_profile(self.account, self.password, devices=self.account.devices)
        except Exception:
            logger.debug("saving self-revoked device state failed", exc_info=True)
        QMessageBox.warning(self, T("msg_err"), T("acct_devices_revoked_status"))
        self.close()

    def _on_network_status(self, snapshot: dict) -> None:
        """Show the active discovery scope in the header status line."""
        if not isinstance(snapshot, dict):
            return
        node = self.network.node
        port = node.port if node else "?"
        mode = str(snapshot.get("mode") or "")
        label = {
            TRANSPORT_AUTO: T("conn_mode_auto"),
            TRANSPORT_DHT: T("conn_mode_dht"),
            TRANSPORT_BOOTSTRAP: T("conn_mode_bootstrap"),
            TRANSPORT_CONNECTIONS: T("conn_mode_connections"),
            TRANSPORT_SERVER: T("conn_mode_server"),
        }.get(mode, mode)
        if snapshot.get("multi_network"):
            label += " · " + T("net_multi_suffix")
        self.net_status.setText(f"{T('connected')} :{port} · {label}")
        self._net_state("online")
        self._tray_state_text = f"{T('connected')} :{port}"
        if getattr(self, "_tray_status_action", None) is not None:
            self._tray_status_action.setText(
                T("tray_status", name=self.account.name, state=self._tray_state_text)
            )
        if getattr(self, "_tray_notify_action", None) is not None:
            self._tray_notify_action.blockSignals(True)
            self._tray_notify_action.setChecked(bool(getattr(self.account, "notify_enabled", True)))
            self._tray_notify_action.blockSignals(False)

    def _refresh_language(self) -> None:
        """Update the shell immediately; views use the saved language at open."""
        for widget, key in self._tab_pairs():
            index = self.tabs.indexOf(widget)
            if index >= 0:
                self.tabs.setTabText(index, T(key))
        self._apply_tab_icons()
        theme_name = getattr(self.account, "theme", "")
        self.btn_dnd.setText(T("dnd_btn"))
        self.btn_dnd.setIcon(finet_icons.theme_icon("dnd", theme_name, size=15))
        self.btn_lock.setText(T("lock_btn"))
        self.btn_lock.setIcon(finet_icons.theme_icon("lock", theme_name, size=15))
        self.btn_media_history.setText(T("media_history_btn"))
        self.btn_media_history.setIcon(finet_icons.theme_icon("history", theme_name, size=15))
        self.btn_global_search.setText(T("global_search_btn"))
        self.btn_global_search.setIcon(finet_icons.theme_icon("search", theme_name, size=15))
        self.btn_about.setText(T("about_us"))
        self.settings.retranslate()
        self.profile_settings.retranslate()
        self.network_tab.retranslate()
        for view in (
            self.t2t_view, self.bay_view, self.connections_view,
            self.servers_view, self.fields_view, self.drop_view,
        ):
            retranslate = getattr(view, "retranslate", None)
            if retranslate:
                retranslate()
        for action, key in getattr(self, "_tray_actions", ()):
            action.setText(T(key))
        if getattr(self, "_tray_status_action", None) is not None:
            state_txt = getattr(self, "_tray_state_text", T("connecting"))
            self._tray_status_action.setText(
                T("tray_status", name=self.account.name, state=state_txt)
            )
        self._refresh_tray_unread()
        self._refresh_active_bar()
        self.net_status.setText(T("connected") if self.network.node else T("connecting"))
        self._net_state("online" if self.network.node else "pending")

    def _net_state(self, state: str) -> None:
        """Drive the header pulse and the status pill from one state string."""
        self.net_pulse.set_state(state)
        if self.net_status.property("state") != state:
            self.net_status.setProperty("state", state)
            style = self.net_status.style()
            style.unpolish(self.net_status)
            style.polish(self.net_status)

    def _on_status(self, s: str) -> None:
        key = {"connected": "connected", "disconnected": "disconnected", "connecting": "connecting"}.get(s, s)
        try:
            self.net_status.setText(T(key))
        except Exception:
            self.net_status.setText(s)
        self._net_state({"connected": "online", "connecting": "pending"}.get(s, "offline"))

    def _on_network_error(self, message: str) -> None:
        """Show a background failure once instead of once per failed command.

        A broken database used to emit the same error for every queued
        command, stacking identical modal dialogs until the window looked
        frozen.  Identical text is collapsed onto one dialog per minute; the
        full message always reaches the log file.
        """
        text = str(message or "").strip()
        if not text:
            return
        logger.warning("network error: %s", text)
        now = time.monotonic()
        if text == self._last_net_error and now - self._last_net_error_at < 60.0:
            return
        self._last_net_error = text
        self._last_net_error_at = now
        QMessageBox.warning(self, T("msg_err"), text)

    def _on_peer_lost(self, peer_id: str) -> None:
        try:
            self.t2t_view.on_peer_lost(peer_id)
        except Exception:
            logger.exception("t2t peer_lost handler failed")
        try:
            self.servers_view.on_peer_lost(peer_id)
        except Exception:
            logger.exception("peer_lost handler failed")
        try:
            self.bay_view.on_peer_lost(peer_id)
        except Exception:
            logger.exception("bayevery peer_lost handler failed")

    def _on_peer(self, peer: dict) -> None:
        try:
            self.t2t_view.on_peer(peer)
        except Exception:
            logger.exception("on_peer handler failed")

    def _on_packet(self, peer_id: str, packet: dict) -> None:
        try:
            self.t2t_view.on_packet(peer_id, packet)
        except Exception:
            logger.exception("t2t on_packet failed for %s", peer_id)
        try:
            self.servers_view.on_packet(peer_id, packet)
        except Exception:
            logger.exception("servers on_packet failed for %s", peer_id)

    def _on_settings_saved(self) -> None:
        self.btn_media_history.setVisible(bool(getattr(self.account, "show_media_history", True)))
        self._refresh_tray_unread()
        self._rebind_dynamic_shortcuts()
        if hasattr(self, "clipboard_manager"):
            self.clipboard_manager.set_enabled(
                bool(getattr(self.account, "clipboard_history_enabled", True))
            )
        theme_name = getattr(self.account, "theme", "")
        self.btn_dnd.setIcon(finet_icons.theme_icon("dnd", theme_name, size=15))
        self.btn_lock.setIcon(finet_icons.theme_icon("lock", theme_name, size=15))
        self.btn_media_history.setIcon(finet_icons.theme_icon("history", theme_name, size=15))
        self.btn_global_search.setIcon(finet_icons.theme_icon("search", theme_name, size=15))
        for view in (self.t2t_view, self.bay_view, self.servers_view):
            refresh = getattr(view, "refresh_settings", None)
            if refresh:
                refresh()
        self.network_tab.retranslate()
        gate_val = int(getattr(self.account, "mic_noise_gate", 0) or 0)
        voice_sess = getattr(self.t2t_view, "voice_session", None)
        if voice_sess is not None and hasattr(voice_sess, "set_noise_gate"):
            voice_sess.set_noise_gate(gate_val)

    def _setup_shortcuts(self) -> None:
        for num in range(1, 9):
            sc = QShortcut(QKeySequence(f"Ctrl+Alt+{num}"), self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(lambda n=num: self._switch_tab_by_number(n))
            self._tab_shortcuts.append(sc)
        self._rebind_dynamic_shortcuts()

    def _rebind_dynamic_shortcuts(self) -> None:
        for attr in ("_lock_shortcut", "_clip_shortcut", "_search_shortcut"):
            old = getattr(self, attr, None)
            if old is not None:
                old.setEnabled(False)
                old.deleteLater()
                setattr(self, attr, None)
        if bool(getattr(self.account, "lock_hotkey_enabled", True)):
            seq = str(getattr(self.account, "lock_hotkey", "Ctrl+L") or "Ctrl+L").strip() or "Ctrl+L"
            sc_lock = QShortcut(QKeySequence(seq), self)
            sc_lock.setContext(Qt.ShortcutContext.WindowShortcut)
            sc_lock.activated.connect(self.lock_window)
            self._lock_shortcut = sc_lock
        if bool(getattr(self.account, "clipboard_history_enabled", True)):
            seq_c = str(getattr(self.account, "clipboard_hotkey", "Ctrl+Shift+V") or "Ctrl+Shift+V").strip() or "Ctrl+Shift+V"
            sc_clip = QShortcut(QKeySequence(seq_c), self)
            sc_clip.setContext(Qt.ShortcutContext.WindowShortcut)
            sc_clip.activated.connect(self.open_clipboard_history)
            self._clip_shortcut = sc_clip
        if bool(getattr(self.account, "global_search_hotkey_enabled", True)):
            seq_s = str(getattr(self.account, "global_search_hotkey", "Ctrl+K") or "Ctrl+K").strip() or "Ctrl+K"
            sc_search = QShortcut(QKeySequence(seq_s), self)
            sc_search.setContext(Qt.ShortcutContext.WindowShortcut)
            sc_search.activated.connect(self.open_global_search)
            self._search_shortcut = sc_search

    def _install_idle_watcher(self) -> None:
        class _IdleWatcher(QObject):
            def __init__(self, owner: "MainHub") -> None:
                super().__init__(owner)
                self._owner = owner

            def eventFilter(self, _obj, ev) -> bool:  # noqa: N802
                if ev.type() in (
                    QEvent.Type.KeyPress,
                    QEvent.Type.MouseButtonPress,
                    QEvent.Type.MouseMove,
                    QEvent.Type.Wheel,
                ):
                    self._owner._last_activity_ts = time.monotonic()
                return False

        self._idle_filter = _IdleWatcher(self)
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self._idle_filter)
        self._idle_timer = QTimer(self)
        self._idle_timer.setInterval(10_000)
        self._idle_timer.timeout.connect(self._check_auto_lock)
        self._idle_timer.start()

    def _check_auto_lock(self) -> None:
        if self._closing or getattr(self, "_lock_open", False):
            return
        mins = int(getattr(self.account, "auto_lock_minutes", 0) or 0)
        if mins <= 0:
            return
        if (time.monotonic() - self._last_activity_ts) >= mins * 60:
            self.lock_window()

    def _execute_panic_action(self) -> None:
        try:
            if hasattr(self, "clipboard_manager"):
                self.clipboard_manager.clear()
        except Exception:
            pass
        try:
            if TEMP_DIR.exists():
                for child in TEMP_DIR.iterdir():
                    try:
                        if child.is_file():
                            child.unlink()
                    except OSError:
                        pass
        except OSError:
            pass
        if str(getattr(self.account, "panic_action", "clear_cache") or "") == "hide_chats":
            try:
                self.t2t_view.current_contact_id = ""
                self.t2t_view.current_target = ""
                self.t2t_view.chat.clear()
                for win in list(getattr(self.t2t_view, "_detached_chats", {}).values()):
                    try:
                        win.close()
                    except Exception:
                        pass
            except Exception:
                pass
            try:
                self.bay_view.chat.clear()
            except Exception:
                pass

    def open_global_search(self) -> None:
        def _jump(entry: dict) -> None:
            tgt = entry.get("target") or {}
            ttype = str(tgt.get("type") or "")
            if ttype in ("t2t_contact", "t2t_msg"):
                cid = str(tgt.get("contact_id") or "")
                idx = self.tabs.indexOf(self.t2t_view)
                if idx >= 0:
                    self.tabs.setCurrentIndex(idx)
                if cid and hasattr(self.t2t_view, "select_contact_by_id"):
                    self.t2t_view.select_contact_by_id(cid)
            elif ttype == "room":
                sid = str(tgt.get("server_id") or "")
                idx = self.tabs.indexOf(self.servers_view)
                if idx >= 0:
                    self.tabs.setCurrentIndex(idx)
                if sid:
                    self.servers_view.open_room(sid)
            elif ttype == "bayevery":
                idx = self.tabs.indexOf(self.bay_view)
                if idx >= 0:
                    self.tabs.setCurrentIndex(idx)
            elif ttype == "file":
                local = str(tgt.get("local_path") or "").strip()
                if local:
                    p = Path(local)
                    if p.exists():
                        from finet.ui.file_viewer import FilePreviewDialog, can_preview_file

                        if can_preview_file(p):
                            FilePreviewDialog(p, theme=getattr(self.account, "theme", ""), parent=self).exec()
                        else:
                            QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))

        dlg = GlobalSearchDialog(
            theme=getattr(self.account, "theme", ""),
            network=self.network,
            t2t_view=self.t2t_view,
            bay_view=self.bay_view,
            servers_view=self.servers_view,
            on_activate=_jump,
            parent=self,
        )
        dlg.exec()

    def _switch_tab_by_number(self, number: int) -> None:
        order = (
            self.t2t_view,
            self.bay_view,
            self.servers_view,
            self.fields_view,
            self.drop_view,
            self.network_tab,
            self.settings,
            self.profile_settings,
        )
        idx = int(number) - 1
        if 0 <= idx < len(order):
            tab_index = self.tabs.indexOf(order[idx])
            if tab_index >= 0:
                self.tabs.setCurrentIndex(tab_index)

    def _set_dnd_mode(self, enabled: bool) -> None:
        enabled = bool(enabled)
        self.account.dnd_mode = enabled
        if self.btn_dnd.isChecked() != enabled:
            self.btn_dnd.blockSignals(True)
            self.btn_dnd.setChecked(enabled)
            self.btn_dnd.blockSignals(False)
        tray_act = getattr(self, "_tray_dnd_action", None)
        if tray_act is not None and tray_act.isChecked() != enabled:
            tray_act.blockSignals(True)
            tray_act.setChecked(enabled)
            tray_act.blockSignals(False)
        try:
            update_mutable_profile(self.account, self.password, dnd_mode=enabled)
        except Exception:
            logger.debug("saving dnd_mode failed", exc_info=True)

    def lock_window(self) -> None:
        if getattr(self, "_lock_open", False):
            return
        self._lock_open = True
        try:
            dlg = LockDialog(self.account, self.password, theme=getattr(self.account, "theme", ""), parent=self)
            dlg.exec()
            self._last_activity_ts = time.monotonic()
            if getattr(dlg, "panic_triggered", False):
                self._execute_panic_action()
        finally:
            self._lock_open = False

    def open_clipboard_history(self) -> None:
        if not hasattr(self, "clipboard_manager"):
            return

        def _insert(text: str) -> None:
            w = self.tabs.currentWidget()
            inp = getattr(w, "input", None)
            if inp is not None and hasattr(inp, "insert"):
                inp.insert(text)
                inp.setFocus()

        dlg = ClipboardHistoryDialog(
            self.clipboard_manager,
            theme=getattr(self.account, "theme", ""),
            on_insert=_insert,
            parent=self,
        )
        dlg.exec()

    def _open_drop_code(self, code: str) -> None:
        idx = self.tabs.indexOf(self.drop_view)
        if idx >= 0:
            self.tabs.setCurrentIndex(idx)
        self.drop_view.prefill_receive_code(code)

    def _forward_to_t2t(self, text: str, source_label: str = "") -> None:
        idx = self.tabs.indexOf(self.t2t_view)
        if idx >= 0:
            self.tabs.setCurrentIndex(idx)
        self.t2t_view.forward_text_to_contact(text, source_label=source_label)

    def _maybe_show_whats_new(self) -> None:
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return
        if not self.isVisible():
            return
        if str(getattr(self.account, "last_seen_whats_new", "") or "") == APP_VERSION:
            return
        self.account.last_seen_whats_new = APP_VERSION
        try:
            update_mutable_profile(self.account, self.password, last_seen_whats_new=APP_VERSION)
        except Exception:
            logger.debug("saving last_seen_whats_new failed", exc_info=True)
        WhatsNewDialog(
            lang=getattr(self.account, "lang", "RU"),
            theme=getattr(self.account, "theme", ""),
            parent=self,
        ).exec()

    def _open_media_history(self) -> None:
        from finet.ui.media_history import MediaHistoryDialog

        MediaHistoryDialog(self.network, self).exec()

    def _on_bay(self, envelope: dict) -> None:
        try:
            self.bay_view.on_envelope(envelope)
        except Exception:
            logger.exception("bay on_envelope failed")

    def _on_network_finished(self) -> None:
        """Finish a close that had to wait for the network thread."""
        if self._closing:
            self.close()

    def closeEvent(self, event) -> None:
        if not self._closing:
            if (
                event.spontaneous()
                and not getattr(self, "_force_quit", False)
                and getattr(self, "_tray", None) is not None
                and bool(getattr(self.account, "minimize_to_tray", True))
            ):
                self.hide()
                event.ignore()
                if not getattr(self, "_tray_hint_shown", False):
                    self._tray_hint_shown = True
                    self._tray.showMessage(
                        "Fi.Net",
                        T("tray_minimized_hint"),
                        QSystemTrayIcon.MessageIcon.Information,
                        3000,
                    )
                return
            if not confirm_unsaved(
                getattr(self.settings, "unsaved", None),
                getattr(self.profile_settings, "unsaved", None),
                getattr(self.network_tab, "unsaved", None),
            ):
                self._force_quit = False
                event.ignore()
                return
            self._closing = True
            try:
                app = QApplication.instance()
                if app is not None and hasattr(self, "_idle_filter"):
                    app.removeEventFilter(self._idle_filter)
                if hasattr(self, "_idle_timer"):
                    self._idle_timer.stop()
            except Exception:
                pass
            try:
                self.t2t_view.flush_draft()
                self.t2t_view.close()
            except Exception:
                logger.debug("draft flush failed", exc_info=True)
            try:
                self.servers_view.flush_drafts()
            except Exception:
                logger.debug("room draft flush failed", exc_info=True)
            for win in list(getattr(self.servers_view, "_windows", {}).values()):
                try:
                    win.close()
                except Exception:
                    pass
            if getattr(self, "_tray", None) is not None:
                self._tray.hide()
            toast = getattr(self, "_toast", None)
            if toast is not None:
                self._toast = None
                try:
                    toast.close()
                    toast.deleteLater()
                except Exception:
                    logger.debug("closing the notification card failed", exc_info=True)
            self.network.stop_network()
        if self.network.isRunning() and not self.network.wait(3000):
            logger.info("network thread is still stopping; waiting for it")
            event.ignore()
            return
        super().closeEvent(event)
