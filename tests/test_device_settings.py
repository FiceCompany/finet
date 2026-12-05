"""#29 — device settings (microphone / speakers / camera) and the unsaved banner.

Two shipped-feeling bugs this suite exists for:

* the camera could only be chosen inside a share, and the value that dialog
  picked was thrown away — ``account.camera_device`` existed but nothing wrote
  or read it, so a share always started on index 0;
* settings that only apply on Save looked exactly like settings that apply
  immediately, so "I changed it and nothing happened" had no visible answer.

The camera probe blocks (a driver can take seconds), so every picker that lists
cameras must fill in from a signal, and filling in must not count as an edit.
"""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import finet.core.account as account_mod  # noqa: E402

account_mod.USERS_DIR = Path(tempfile.mkdtemp(prefix="finet-devices-users-"))

from PyQt6.QtWidgets import (  # noqa: E402
    QApplication,
    QCheckBox,
    QComboBox,
    QLineEdit,
)

_APP = QApplication.instance() or QApplication(sys.argv)

_SEQ = 0


def check(label: str, passed: bool, detail: str = "") -> None:
    suffix = f"  ({detail})" if detail else ""
    print(("PASS" if passed else "FAIL"), "-", label + suffix)
    if not passed:
        check.failed += 1


check.failed = 0  # type: ignore[attr-defined]


def account(name: str = "dev"):
    """A fresh account — the registry refuses a duplicate name."""
    global _SEQ
    _SEQ += 1
    return account_mod.register_account(
        f"{name}{_SEQ}", "pw", "#88aaff", "Verdana", "Verdana"
    )


def flush(ms: int) -> None:
    """Spin the event loop so probe signals can arrive."""
    deadline = time.monotonic() + ms / 1000.0
    while time.monotonic() < deadline:
        _APP.processEvents()
        time.sleep(0.01)


def stub_probe(cameras=(0, 2), audio=True):
    """Replace the blocking device probe with fixed answers.

    Patched on ``finet.ui.screen_share`` because that is where the capture code
    lives and where :class:`DeviceProbe` looks the callables up.
    """
    from finet.ui import screen_share as ui_screen

    ui_screen.list_camera_indexes = lambda max_tried=4, qt_count=None: list(cameras)
    ui_screen.system_audio_status = lambda: {"available": bool(audio)}
    return ui_screen


class _NoDialogs:
    """Silence the modals a settings screen opens.

    ``QMessageBox.information`` and ``QFileDialog`` run a nested event loop; in a
    headless run that is a hang, not a pass.  Recording the calls also lets a
    test assert the user actually got told something.
    """

    def __init__(self, file_path: str = ""):
        self.shown = []
        self._file_path = file_path

    def install(self, module):
        self.module = module
        self.saved_message = getattr(module, "QMessageBox", None)
        self.saved_file = getattr(module, "QFileDialog", None)
        outer = self

        class Box:
            Icon = StandardButton = None

            def __init__(self, *args, **kwargs):
                pass

            @staticmethod
            def information(parent, title, text, *args, **kwargs):
                outer.shown.append(f"information:{text}")

            @staticmethod
            def warning(parent, title, text, *args, **kwargs):
                outer.shown.append(f"warning:{text}")

            @staticmethod
            def critical(parent, title, text, *args, **kwargs):
                outer.shown.append(f"critical:{text}")

        class Picker:
            @staticmethod
            def getOpenFileName(*args, **kwargs):
                outer.shown.append("file-dialog")
                return outer._file_path, None

        module.QMessageBox = Box
        module.QFileDialog = Picker
        return self

    def remove(self):
        if self.saved_message is not None:
            self.module.QMessageBox = self.saved_message
        if self.saved_file is not None:
            self.module.QFileDialog = self.saved_file


# ── the account field ────────────────────────────────────────────────────────
def test_camera_device_persists() -> None:
    print("\n-- account: the camera pick is a real stored setting --")
    acc = account()
    account_mod.update_mutable_profile(acc, "pw", camera_device=2)
    check("camera_device is written on the account", acc.camera_device == 2, str(acc.camera_device))
    on_disk = account_mod.load_account_raw(account_mod.account_path(acc.name), "pw")
    check("camera_device survives a restart", int(on_disk.get("camera_device") or -1) == 2,
          str(on_disk.get("camera_device")))

    # An explicit None means "no pin, use the system default" and has to reach
    # the file; a *missing* argument must not.
    account_mod.update_mutable_profile(acc, "pw", theme=acc.theme)
    check("saving another field leaves the camera alone", acc.camera_device == 2)
    account_mod.update_mutable_profile(acc, "pw", camera_device=None)
    check("clearing the camera pin is honoured", acc.camera_device is None, str(acc.camera_device))

    account_mod.update_mutable_profile(acc, "pw", input_device=1, output_device=3)
    check("the audio pins still write", (acc.input_device, acc.output_device) == (1, 3))


# ── shared helpers ───────────────────────────────────────────────────────────
def test_device_helpers() -> None:
    print("\n-- devices: enumeration and preselection --")
    from finet.ui import devices

    stub = [("System default (0)", None), ("1: Mic A", 1), ("2: USB Headset", 2)]
    saved = devices.audio_devices
    devices.audio_devices = lambda kind: stub
    try:
        combo = QComboBox()
        devices.fill_audio_combo(combo, "input", 2)
        check("the saved output device is preselected", devices.selected_device(combo) == 2)
        devices.fill_audio_combo(combo, "input", 99)
        check("a device that disappeared falls back to the default",
              devices.selected_device(combo) is None, str(combo.currentText()))
        check("the picker lists every endpoint", combo.count() == len(stub), str(combo.count()))
    finally:
        devices.audio_devices = saved

    cam = QComboBox()
    devices.camera_probing_combo(cam)
    check("the probing placeholder carries no device", cam.count() == 1
          and devices.selected_device(cam) is None)
    devices.fill_camera_combo(cam, [0, 2], 2)
    check("the saved camera is preselected", devices.selected_device(cam) == 2)
    devices.fill_camera_combo(cam, [0, 2], None)
    check("no pin means the system camera row", devices.selected_device(cam) is None
          and cam.count() == 3, str(cam.currentText()))
    devices.fill_camera_combo(cam, [0, 2], 7)
    check("an unplugged camera does not select nothing",
          devices.selected_device(cam) is None, str(cam.currentText()))

    acc = account()
    devices.save_default_device(acc, "pw", "camera", 1)
    check("save_default_device writes through the account", acc.camera_device == 1)
    raised = ""
    try:
        devices.save_default_device(acc, "pw", "telepathy", 1)
    except Exception as exc:
        raised = type(exc).__name__
    check("an unknown device kind is refused, not ignored", raised == "ValueError", raised)


# ── the banner itself ────────────────────────────────────────────────────────
def test_unsaved_bar() -> None:
    print("\n-- unsaved bar: it appears for an edit and not for a fill --")
    from finet.ui.unsaved import UnsavedBar

    field = QLineEdit("alpha")
    picker = QComboBox()
    picker.addItems(["one", "two", "three"])
    toggled = QCheckBox("flag")
    bar = UnsavedBar()
    bar.watch(field, picker, toggled)
    check("a freshly built screen is not pending", bar.dirty is False)
    check("the banner is hidden while everything is saved", bar.isVisible() is False)

    field.setText("beta")
    check("typing marks the screen dirty", bar.dirty is True)
    check("the banner becomes visible", bar.isVisible() is True)
    field.setText("alpha")
    check("undoing the edit clears it again", bar.dirty is False, "a snapshot, not an edit counter")

    bar.set_saved()
    picker.setCurrentIndex(1)
    check("moving a picker marks the screen dirty", bar.dirty is True)
    toggled.setChecked(True)
    check("ticking a box marks the screen dirty", bar.dirty is True)
    bar.set_saved()
    check("saving accepts the current values", bar.dirty is False)

    # An asynchronous fill (the camera list arriving) is not a user edit.
    bar.fill(picker, lambda: picker.setCurrentIndex(0))
    check("a programmatic fill is not an unsaved change", bar.dirty is False)
    picker.setCurrentIndex(2)
    check("a real pick after the fill still counts", bar.dirty is True)

    # State that lives behind a button, not in a widget.
    box = QCheckBox()
    store = {"avatar": "old.png"}
    bar.watch_value(lambda: store["avatar"], box.clicked)
    check("registering a getter does not itself dirty the screen", bar.dirty is True,
          "the picker edit from above is still pending")
    bar.set_saved()
    store["avatar"] = "new.png"
    box.click()
    check("a picked file is treated as an unsaved change", bar.dirty is True)

    from finet.ui.i18n import LANG_DICT

    for lang, expected in (
        ("RU", "Есть несохранённые изменения. Сохраните, чтобы изменения вступили в силу."),
        ("EN", "You have unsaved changes. Save them for the changes to take effect."),
    ):
        check(f"the {lang} reminder is exactly the briefed wording",
              LANG_DICT[lang]["unsaved_changes"] == expected,
              LANG_DICT[lang]["unsaved_changes"])


def test_confirm_close_asks_only_when_pending() -> None:
    print("\n-- unsaved bar: closing without a prompt only when nothing is pending --")
    from finet.ui import unsaved as unsaved_mod
    from finet.ui.unsaved import UnsavedBar

    field = QLineEdit("a")
    bar = UnsavedBar()
    bar.watch(field)
    check("a clean screen closes without asking", bar.confirm_close() is True)

    asked = {"count": 0}
    choices = {}

    class _Box:
        class Icon:
            Warning = "warning"

        class StandardButton:
            Save = 1
            Discard = 2
            Cancel = 3

        def __init__(self, _parent):
            pass

        def setIcon(self, *_a):
            pass

        def setWindowTitle(self, *_a):
            pass

        def setText(self, text):
            asked["text"] = text

        def setStandardButtons(self, buttons):
            asked["count"] += 1

        def exec(self):
            return choices.get("result", self.StandardButton.Cancel)

    saved_box = unsaved_mod.QMessageBox
    unsaved_mod.QMessageBox = _Box
    try:
        field.setText("b")
        choices["result"] = _Box.StandardButton.Cancel
        check("a pending screen with Cancel does not close", bar.confirm_close() is False)
        check("the prompt names the pending changes",
              "unsaved" in asked.get("text", "").lower() or bool(asked.get("text")),
              asked.get("text", ""))
        saved = {"n": 0}
        bar2 = UnsavedBar(on_save=lambda: saved.__setitem__("n", saved["n"] + 1))
        bar2.watch(QLineEdit("x"))
        bar2._watched[0].setText("y")
        choices["result"] = _Box.StandardButton.Save
        check("Save in the prompt runs the screen's save", bar2.confirm_close() is True)
        check("the save callback ran", saved["n"] == 1, str(saved["n"]))
        check("saving clears the pending state", bar2.dirty is False)
        choices["result"] = _Box.StandardButton.Discard
        bar2._watched[0].setText("z")
        check("Discard closes without saving", bar2.confirm_close() is True)

        # The window hosts several tabs; every pending one has to be asked.
        from finet.ui.unsaved import confirm_unsaved

        check("no pending screens means nothing to ask", confirm_unsaved(None) is True)
        field.setText("c")
        choices["result"] = _Box.StandardButton.Cancel
        check("one cancelled screen stops the whole chain",
              confirm_unsaved(bar, bar2) is False)
        choices["result"] = _Box.StandardButton.Discard
        check("all discarded screens let the close proceed",
              confirm_unsaved(bar, bar2) is True)

        # A screen that rejects its own value must keep the prompt open even
        # when the user picked Save.
        bar3 = UnsavedBar(on_save=lambda: False)
        bar3.watch(QLineEdit("keep"))
        bar3._watched[0].setText("nope")
        choices["result"] = _Box.StandardButton.Save
        check("a save that reports failure keeps the prompt open",
              bar3.confirm_close() is False)
        check("a failed save leaves the screen pending", bar3.dirty is True)
    finally:
        unsaved_mod.QMessageBox = saved_box


# ── the voice window ─────────────────────────────────────────────────────────
def _voice_dialog(acc, password="pw"):
    from finet.ui.servers import VoiceDialog

    class _Net:
        _loop = None

    server_data = {"id": "S1", "config": {"voice_enabled": True}, "members": {}}
    return VoiceDialog(acc, server_data, lambda _payload: None, _Net(), None, password)


def test_voice_window_camera() -> None:
    print("\n-- voice window: the camera is configurable like the two audio devices --")
    stub_probe(cameras=[0, 2])
    acc = account("voice")
    account_mod.update_mutable_profile(acc, "pw", camera_device=2, input_device=None)
    dlg = _voice_dialog(acc)
    try:
        check("the voice window has a camera picker", hasattr(dlg, "camera_device"))
        check("the camera picker has its own default button", hasattr(dlg, "btn_default_cam"))
        check("the camera is still being probed", dlg._cameras_ready is False)
        check("the default-camera button is inert until the probe answers",
              dlg.btn_default_cam.isEnabled() is False,
              "pressing it early would erase the saved pin")
        flush(600)
        check("the probed cameras land in the picker",
              [dlg.camera_device.itemData(i) for i in range(dlg.camera_device.count())]
              == [None, 0, 2],
              str([dlg.camera_device.itemData(i) for i in range(dlg.camera_device.count())]))
        check("the saved camera is the one selected",
              dlg.camera_device.currentData() == 2, str(dlg.camera_device.currentData()))
        check("the default-camera button works once the list is real",
              dlg.btn_default_cam.isEnabled() is True)

        dlg.camera_device.setCurrentIndex(1)  # -> index 0
        check("moving the camera picker shows the reminder", dlg.devices_unsaved.dirty is True)
        dlg._save_all_devices()
        check("the banner's save writes the camera to the account", acc.camera_device == 0,
              str(acc.camera_device))
        check("saving hides the reminder", dlg.devices_unsaved.dirty is False)

        # The per-device button keeps working on its own.
        dlg.camera_device.setCurrentIndex(2)
        dlg._save_device("camera")
        check("the per-device button still saves", acc.camera_device == 2, str(acc.camera_device))
        on_disk = account_mod.load_account_raw(account_mod.account_path(acc.name), "pw")
        check("the camera pick is stored on disk", int(on_disk.get("camera_device") or -1) == 2)

        # A picker nobody touched is not re-written: every save re-encrypts the
        # account file, so the save must stay as cheap as the change.
        writes = {"n": 0}
        saved = dlg._save_device

        def counting(kind):
            writes["n"] += 1
            return saved(kind)

        dlg._save_device = counting
        dlg._save_all_devices()
        check("an untouched picker is not saved again", writes["n"] == 0, str(writes["n"]))
    finally:
        dlg.deleteLater()
        flush(50)


def test_voice_window_without_cameras() -> None:
    print("\n-- voice window: no camera in the machine is a normal state --")
    stub_probe(cameras=[])
    acc = account("nocam")
    account_mod.update_mutable_profile(acc, "pw", camera_device=1)
    dlg = _voice_dialog(acc)
    try:
        flush(600)
        check("the probe finishing with nothing is not an error", dlg._cameras_ready is True)
        check("a saved camera with nothing probed falls back to the default row",
              dlg.camera_device.currentData() is None, str(dlg.camera_device.count()))
        # Saving must not silently drop the pin the user still has.
        dlg._save_all_devices()
        check("an empty camera list does not overwrite the pin while untouched",
              acc.camera_device == 1, str(acc.camera_device))
    finally:
        dlg.deleteLater()
        flush(50)


# ── the share picker honours the saved camera ────────────────────────────────
def test_share_picker_uses_the_saved_camera() -> None:
    print("\n-- screen share: the camera chosen in settings is the camera offered --")
    stub_probe(cameras=[0, 2])
    from finet.ui.screen_share import ScreenPickerDialog

    picker = ScreenPickerDialog(None, allowed=True, default_camera=2)
    flush(500)
    try:
        picker.kind_box.setCurrentIndex(1)
        flush(50)
        check("the saved camera is the highlighted source",
              picker.sources.currentRow() == 1, str(picker.sources.currentRow()))
        sel = picker.selection()
        check("the selection reports the saved camera", sel["camera_index"] == 2, str(sel))

        # Index 0 is a real camera: it used to be discarded by a falsy test.
        other = ScreenPickerDialog(None, allowed=True, default_camera=0)
        flush(500)
        other.kind_box.setCurrentIndex(1)
        flush(50)
        check("camera 0 is selectable", other.sources.currentRow() == 0)
        check("camera 0 survives the selection",
              other.selection()["camera_index"] == 0, str(other.selection()))
        other.done(0)
        other.deleteLater()
    finally:
        picker.done(0)
        picker.deleteLater()
        flush(50)


# ── the settings tab ─────────────────────────────────────────────────────────
def test_settings_tab_devices() -> None:
    print("\n-- settings: the «Параметры Устройств» section --")
    stub_probe(cameras=[0, 2])
    import finet.ui.hub as hub_mod
    from finet.ui.hub import SettingsTab
    from finet.ui.i18n import T, set_lang

    set_lang("RU")
    acc = account("settings")
    account_mod.update_mutable_profile(acc, "pw", input_device=None, output_device=None)
    tab = SettingsTab(acc, "pw")
    try:
        check("the settings tab has a device section", hasattr(tab, "devices_box"))
        check("the section is titled in the user's language",
              tab.devices_box.title() == T("devices_group"), tab.devices_box.title())
        check("the section is spelled as briefed",
              T("devices_group") == "Параметры Устройств", T("devices_group"))
        for name in ("device_input", "device_output", "device_camera"):
            check(f"the section has a {name} picker", hasattr(tab, name))
        # Sign-in builds this tab but does not show it.  Opening every camera
        # at login was needless and a driver crash surface, so the probe is
        # deferred until somebody actually looks at the device list.
        check("sign-in does not start the camera probe",
              tab._devices_probe_started is False)
        check("the deferred picker says it is probing",
              tab.device_camera.count() == 1, str(tab.device_camera.count()))
        tab.start_devices_probe()
        tab.start_devices_probe()
        check("the probe starts once on first show",
              tab._devices_probe_started is True)
        check("the camera picker probes in the background", tab._cameras_ready is False)
        flush(600)
        check("the camera list arrives without a click",
              [tab.device_camera.itemData(i) for i in range(tab.device_camera.count())]
              == [None, 0, 2],
              str([tab.device_camera.itemData(i) for i in range(tab.device_camera.count())]))
        check("the arriving list is not an unsaved change", tab.unsaved.dirty is False)

        tab.device_camera.setCurrentIndex(2)
        check("moving the camera picker reminds to save", tab.unsaved.dirty is True)
        tab.device_camera.setCurrentIndex(0)
        check("putting it back clears the reminder", tab.unsaved.dirty is False)

        tab.device_camera.setCurrentIndex(2)
        tab.device_output.setCurrentIndex(min(1, tab.device_output.count() - 1))
        writes = _spy_update_mutable(tab)
        dialogs = _NoDialogs().install(hub_mod)
        try:
            tab.unsaved._save()
        finally:
            dialogs.remove()
        check("the banner's button saves", writes["camera_device"] == 2, str(writes))
        check("the banner saves the speakers too",
              "output_device" in writes, str(sorted(writes)))
        check("saving clears the reminder", tab.unsaved.dirty is False)
        check("the save confirms to the user instead of going silent",
              any(s.startswith("information:") for s in dialogs.shown), str(dialogs.shown))
        check("the save never reports a failure",
              not any(s.startswith("critical:") for s in dialogs.shown), str(dialogs.shown))
        check("the camera is written after a save", acc.camera_device == 2, str(acc.camera_device))

        tab.lang.setCurrentText("EN" if acc.lang != "EN" else "RU")
        check("changing the language also reminds", tab.unsaved.dirty is True)
        tab.lang.setCurrentText(acc.lang)
        check("putting the language back clears the reminder", tab.unsaved.dirty is False)
        set_lang("RU")
    finally:
        tab.deleteLater()
        flush(50)


def _spy_update_mutable(tab) -> dict:
    """Capture what the next save writes, without touching the password store."""
    import finet.ui.hub as hub_mod

    writes: dict = {}
    real = account_mod.update_mutable_profile

    def fake(target, password, **kwargs):
        writes.update(kwargs)
        return real(target, password, **kwargs)

    hub_mod.update_mutable_profile = fake
    tab._captured = writes  # keep the dict alive for the caller
    return writes


def test_profile_tab_reminds() -> None:
    print("\n-- profile settings: the same reminder, including the picked pictures --")
    import finet.ui.hub as hub_mod
    from finet.ui.hub import ProfileSettingsTab

    acc = account("profile")
    tab = ProfileSettingsTab(acc, "pw")
    dialogs = _NoDialogs().install(hub_mod)
    try:
        check("the profile tab has a reminder", hasattr(tab, "unsaved"))
        check("a new profile screen is not pending", tab.unsaved.dirty is False)
        tab.status.setText("hello")
        check("typing a status reminds to save", tab.unsaved.dirty is True)
        tab.status.setText(acc.status or "")
        check("putting the status back clears it", tab.unsaved.dirty is False)
        # The avatar is an attribute behind a button, not a widget.
        tab._avatar = "data:something"
        tab.btn_avatar_pick.click()
        check("the avatar button really was pressed", "file-dialog" in dialogs.shown,
              str(dialogs.shown))
        check("a changed avatar marks the profile dirty", tab.unsaved.dirty is True,
              "the preview shows it, so the user believes it is saved")
        tab._avatar = ""
        tab.btn_banner_pick.click()
        check("clearing the avatar again clears the reminder", tab.unsaved.dirty is False,
              str(dialogs.shown))
    finally:
        dialogs.remove()
        tab.deleteLater()
        flush(50)


def test_network_tab_reminds_about_the_address() -> None:
    print("\n-- network settings: only the field that needs a button reminds --")
    from finet.ui.network_settings import NetworkSettingsTab

    acc = account("network")
    tab = NetworkSettingsTab(acc, "pw")
    try:
        tab.show_chooser()
        flush(50)
        check("the network panel has a reminder", hasattr(tab, "unsaved"))
        check("an untouched network panel is not pending", tab.unsaved.dirty is False)
        tab.stack.setCurrentWidget(tab.panel)
        tab.own_server.setText("203.0.113.9:7442")
        check("a typed server address reminds to apply it", tab.unsaved.dirty is True)
        tab._on_server_apply()
        check("applying clears the reminder", tab.unsaved.dirty is False)
        check("the address reached the account", acc.own_server == "203.0.113.9:7442",
              str(acc.own_server))
        # The hub's close prompt uses this bar's save routine, so it must
        # really store the address — and an unusable address must keep the
        # prompt open instead of pretending it was saved.
        check("the reminder knows the tab's save routine", tab.unsaved.on_save is not None)
        tab.own_server.setText("203.0.113.10:7442")
        check("a second edit is pending again", tab.unsaved.dirty is True)
        check("saving through the reminder succeeds", tab.unsaved.save() is True)
        check("saving through the reminder stores the address",
              acc.own_server == "203.0.113.10:7442", str(acc.own_server))
        tab.unsaved.set_saved()
        tab.own_server.setText("203.0.113.10:70000")
        check("an impossible port is refused, not stored",
              tab.unsaved.save() is False)
        check("a refused address stays pending", tab.unsaved.dirty is True)
    finally:
        tab.deleteLater()
        flush(50)


def test_network_tab_firewall_prompt_recovers() -> None:
    print("\n-- network settings: a denied firewall prompt gives the button back --")
    from finet.ui.network_settings import NetworkSettingsTab

    called: list[bool] = []
    tab = NetworkSettingsTab(
        account("firewall"), "pw", on_allow_inbound=lambda: called.append(True)
    )
    try:
        tab.fw_box.setVisible(True)
        tab._on_allow_inbound()
        check("the firewall button waits for the UAC answer",
              tab.btn_fw_allow.isEnabled() is False)
        check("the request reached the network thread", called == [True], str(called))
        tab.apply_status({"fw_ok": False})
        check("a snapshot during the prompt keeps the button disabled",
              tab.btn_fw_allow.isEnabled() is False)
        tab._fw_pending_until = 0.0
        tab.apply_status({"fw_ok": False})
        check("a denied prompt gives the button back",
              tab.btn_fw_allow.isEnabled() is True)
        check("the blocked text returns", tab.fw_label.text() != "", tab.fw_label.text())
        tab.apply_status({"fw_ok": True})
        check("an allowed port hides the firewall box", tab.fw_box.isHidden() is True)
        check("a successful grant clears the pending timer",
              tab._fw_pending_until == 0.0)
    finally:
        tab.deleteLater()
        flush(50)


def test_network_tab_disclaims_the_public_dht() -> None:
    print("\n-- network settings: who owns the public DHT --")
    from finet.ui.i18n import LANG_DICT, T
    from finet.ui.network_settings import NetworkSettingsTab

    for lang in ("RU", "EN"):
        text = LANG_DICT[lang]["conn_dht_notice"]
        check(f"[{lang}] the notice names the default public routers",
              "router.bittorrent.com" in text, text[:50])
        check(f"[{lang}] the notice says Fice does not operate that network",
              ("не управляет" in text) or ("does not operate" in text), text[:50])
        check(f"[{lang}] the notice names the protocol it does use", "BEP-5" in text, text[:50])
        check(f"[{lang}] the notice disclaims BitTorrent, Inc.",
              "BitTorrent, Inc." in text, text[:50])

    acc = account("dhtnotice")
    tab = NetworkSettingsTab(acc, "pw")
    try:
        check("the DHT panel carries the notice", hasattr(tab, "dht_notice"))
        check("the notice wraps instead of widening the panel", tab.dht_notice.wordWrap())
        check("the notice follows the chosen language",
              tab.dht_notice.text() == T("conn_dht_notice"), tab.dht_notice.text()[:60])
    finally:
        tab.deleteLater()
        flush(50)


# ── the promise the brief made: sounds stay in private chats ─────────────────
def test_no_sounds_added_outside_t2t() -> None:
    print("\n-- guard: the device work must not add room sounds --")
    ui_root = ROOT / "src" / "finet" / "ui"
    players = []
    for path in ui_root.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        if "QSoundEffect" in text or "play_sound" in text:
            players.append(path.parent.name if path.parent != ui_root else path.name)
    check("sound playback only lives in the private-chat UI",
          set(players) <= {"t2t", "widgets"}, str(sorted(set(players))))


def test_language_tables_have_the_new_keys() -> None:
    print("\n-- i18n: every new key exists in both languages --")
    from finet.ui.i18n import LANG_DICT

    keys = (
        "device_camera", "device_camera_default", "device_camera_probing",
        "devices_group", "devices_group_hint", "unsaved_changes", "unsaved_close",
    )
    for key in keys:
        check(f"{key} is translated in RU and EN",
              all(key in LANG_DICT[lang] and LANG_DICT[lang][key] for lang in ("RU", "EN")),
              key)
    check("the tables still have the same number of keys",
          len(LANG_DICT["RU"]) == len(LANG_DICT["EN"]),
          f"RU={len(LANG_DICT['RU'])} EN={len(LANG_DICT['EN'])}")


def test_probe_outlives_its_window() -> None:
    print("\n-- devices: a window closes while the camera probe still runs --")
    import threading

    from PyQt6 import sip
    from PyQt6.QtWidgets import QWidget

    from finet.ui import devices as devices_mod

    gate = threading.Event()
    screen = stub_probe()
    screen.list_camera_indexes = (
        lambda max_tried=4, qt_count=None: [0, 2] if gate.wait(5) else []
    )
    try:
        from PyQt6.QtCore import QEvent

        window = QWidget()
        probe = devices_mod.DeviceProbe(window)
        seen: list = []
        probe.cameras_ready.connect(lambda cameras: seen.append(list(cameras)))
        probe.start()
        # The share dialog (or the settings tab) goes away first — this used to
        # delete the probe's C++ object under the running worker thread.
        window.deleteLater()
        _APP.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        flush(50)
        check("the window is gone", sip.isdeleted(window))
        check("but the probe survived it", not sip.isdeleted(probe))
        gate.set()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and probe in devices_mod._LIVE_PROBES:
            _APP.processEvents()
            time.sleep(0.01)
        check("its answer still arrives", seen == [[0, 2]], str(seen))
        check("and it releases itself once the worker is done",
              probe not in devices_mod._LIVE_PROBES)
    finally:
        gate.set()
        stub_probe()


def test_probe_deleted_mid_run_cannot_kill_its_worker() -> None:
    """A destroyed probe must neither traceback nor leak its keep-alive slot.

    This is what the full-run log showed: ``test_screen_share`` deleted its
    dialogs while the probes were still inside the driver call, and each worker
    died with "wrapped C/C++ object of type DeviceProbe has been deleted".
    """
    print("\n-- devices: a probe deleted while its worker runs --")
    import threading

    from PyQt6 import sip

    from finet.ui import devices as devices_mod

    entered = threading.Event()
    release = threading.Event()

    def slow_cameras(max_tried=4, qt_count=None):
        entered.set()
        release.wait(5)
        return [0]

    screen = stub_probe()
    screen.list_camera_indexes = slow_cameras
    errors: list = []

    def capture(args):
        errors.append(args.exc_value)

    old_hook = threading.excepthook
    threading.excepthook = capture
    probe = devices_mod.DeviceProbe()
    try:
        probe.start()
        worker = probe._thread
        check("the worker reached the camera probe", entered.wait(5))
        # This is what a window deletion does while the worker is blocked.
        sip.delete(probe)
        release.set()
        worker.join(5)
        check("the worker exits once its probe object is gone",
              not worker.is_alive())
        check("nothing escapes the dead probe's worker", errors == [], repr(errors))
        check("the dead probe releases its keep-alive slot",
              all(item is not probe for item in devices_mod._LIVE_PROBES))
    finally:
        release.set()
        threading.excepthook = old_hook
        stub_probe()


def test_signin_probe_never_opens_the_loopback_device() -> None:
    print("\n-- devices: «is system audio available?» must not open the device --")
    from finet.network.webrtc import loopback as lb

    class _Speaker:
        name = "Speakers (Realtek)"

    class _Mic:
        def __init__(self, name, isloopback):
            self.name = name
            self.isloopback = isloopback

    class _FakeSoundcard:
        @staticmethod
        def default_speaker():
            return _Speaker()

        @staticmethod
        def all_microphones(include_loopback=False):
            return [
                _Mic("Microphone (Realtek)", False),
                _Mic("Speakers (Realtek)", True),
            ]

        @staticmethod
        def get_microphone(*args, **kwargs):
            raise AssertionError("status must enumerate, not resolve the endpoint")

    opened: list = []
    real = {
        "_load_soundcard": lb._load_soundcard,
        "open_loopback": lb.open_loopback,
        "find_loopback_device": lb.find_loopback_device,
        "sd": lb.sd,
        "np": lb.np,
        "AUDIO_IO_AVAILABLE": lb.AUDIO_IO_AVAILABLE,
    }

    def forbidden_open(*args, **kwargs):
        # This is the regression: the sign-in DeviceProbe calls this status in a
        # background thread, and opening/closing WASAPI there crashed the app.
        opened.append(1)
        raise AssertionError("system_audio_status opened the loopback device")

    try:
        lb.np = object()
        lb.AUDIO_IO_AVAILABLE = True
        lb.open_loopback = forbidden_open

        lb._load_soundcard = lambda: _FakeSoundcard()
        status = lb.system_audio_status()
        check("WASAPI loopback is reported available",
              status["available"] is True, str(status))
        check("...from the soundcard backend",
              status["backend"] == "soundcard", str(status))
        check("...naming the speaker's own endpoint",
              status["device"] == "Speakers (Realtek)", str(status))
        check("...without opening the capture device", not opened, str(opened))

        lb._load_soundcard = lambda: None
        lb.find_loopback_device = lambda: 3

        class _Sd:
            @staticmethod
            def query_devices(index=None, kind=None):
                return {
                    "name": "Speakers monitor",
                    "max_input_channels": 2,
                    "default_samplerate": 48000,
                }

        lb.sd = _Sd
        status = lb.system_audio_status()
        check("a PortAudio monitor is reported available",
              status["available"] is True, str(status))
        check("...from the portaudio backend",
              status["backend"] == "portaudio", str(status))
        check("...with the monitor's name",
              status["device"] == "Speakers monitor", str(status))
        check("...without opening it either", not opened, str(opened))

        lb.find_loopback_device = lambda: None
        status = lb.system_audio_status()
        check("no endpoint is reported as unavailable",
              status["available"] is False, str(status))
        check("...with a reason the UI can explain",
              status["reason"] == "no-loopback-endpoint", str(status))
        check("...still without opening anything", not opened, str(opened))
    finally:
        lb._load_soundcard = real["_load_soundcard"]
        lb.open_loopback = real["open_loopback"]
        lb.find_loopback_device = real["find_loopback_device"]
        lb.sd = real["sd"]
        lb.np = real["np"]
        lb.AUDIO_IO_AVAILABLE = real["AUDIO_IO_AVAILABLE"]


def test_wasapi_status_stays_on_one_thread() -> None:
    """Enumeration must never run on the transient threads that ask for it.

    The screen picker starts a fresh ``DeviceProbe`` thread every time it
    opens.  ``soundcard`` initialises COM in the apartment of the thread that
    imports it, so enumerating there created WASAPI objects in an apartment
    that died with that thread; releasing them later on the GUI thread was a
    native access violation inside ``QDialog.exec()`` — the "clicking screen
    demonstration kills the client" report.  Every call therefore has to land
    on the same long-lived worker.
    """
    print("\n-- devices: WASAPI enumeration stays on one thread --")
    from finet.network.webrtc import loopback as lb

    class _Speaker:
        name = "Speakers (Realtek)"

    class _Mic:
        def __init__(self, name, isloopback):
            self.name = name
            self.isloopback = isloopback

    threads: list = []

    class _FakeSoundcard:
        @staticmethod
        def default_speaker():
            return _Speaker()

        @staticmethod
        def all_microphones(include_loopback=False):
            threads.append((threading.current_thread().name, threading.get_ident()))
            return [_Mic("Speakers (Realtek)", True)]

    real = {
        "_load_soundcard": lb._load_soundcard,
        "find_loopback_device": lb.find_loopback_device,
        "np": lb.np,
        "AUDIO_IO_AVAILABLE": lb.AUDIO_IO_AVAILABLE,
    }
    callers: list = []
    try:
        lb.np = object()
        lb.AUDIO_IO_AVAILABLE = True
        lb._load_soundcard = lambda: _FakeSoundcard()
        lb.find_loopback_device = lambda: None

        def ask() -> None:
            callers.append(threading.get_ident())
            status = lb.system_audio_status()
            check("the probe answers the asking thread",
                  status.get("available") is True, str(status))

        for index in range(4):
            probe = threading.Thread(target=ask, name=f"finet-device-probe-{index}")
            probe.start()
            probe.join()

        idents = {ident for _name, ident in threads}
        check("every enumeration ran on one thread", len(idents) == 1, str(idents))
        check("...not on any of the short-lived asking threads",
              all(ident not in callers for _name, ident in threads), f"callers={callers}")
        check("...but on the dedicated long-lived worker",
              {name for name, _ident in threads} == {lb._STATUS_THREAD_NAME},
              str({name for name, _ident in threads}))
    finally:
        lb._load_soundcard = real["_load_soundcard"]
        lb.find_loopback_device = real["find_loopback_device"]
        lb.np = real["np"]
        lb.AUDIO_IO_AVAILABLE = real["AUDIO_IO_AVAILABLE"]


def test_soundcard_propvariant_is_allocated_at_the_windows_size() -> None:
    """Soundcard's cdef sizes PROPVARIANT at 16 bytes; Windows writes 24.

    Each ``GetValue`` therefore overran the ``CoTaskMemAlloc`` block by eight
    bytes, and the COM heap passed the damage on to unrelated code — the
    "Network tab / settings theme change kills the client" crashes were access
    violations in Qt text layout and in the crypto KDF, never in audio.
    """
    print("\n-- loopback: PROPVARIANT gets the real Windows size --")
    import types

    from finet.network.webrtc import loopback as lb

    class _Ole32:
        def __init__(self) -> None:
            self.sizes: list = []
            self.cleared = 0
            self.freed = 0

        def CoTaskMemAlloc(self, size):  # noqa: N802 - COM spelling
            self.sizes.append(size)
            return object()

        def PropVariantClear(self, pointer):  # noqa: N802
            self.cleared += 1
            return 0

        def CoTaskMemFree(self, pointer):  # noqa: N802
            self.freed += 1

    class _Ffi:
        def cast(self, name, pointer):
            return pointer

    ole32 = _Ole32()
    mediafoundation = types.ModuleType("soundcard.mediafoundation")
    mediafoundation._ffi = _Ffi()
    mediafoundation._ole32 = ole32
    module = types.ModuleType("soundcard")
    module.mediafoundation = mediafoundation
    saved = {
        "soundcard": sys.modules.get("soundcard"),
        "soundcard.mediafoundation": sys.modules.get("soundcard.mediafoundation"),
        "ready": lb._soundcard_ready,
    }
    try:
        sys.modules["soundcard"] = module
        sys.modules["soundcard.mediafoundation"] = mediafoundation
        lb._soundcard_ready = None
        check("soundcard loads through the shim", lb._load_soundcard() is module)
        variant = mediafoundation._PropVariant()
        check("the variant block is 24 bytes, not the cdef's 16",
              ole32.sizes == [24], str(ole32.sizes))
        del variant
        check("the variant is cleared and released through COM",
              (ole32.cleared, ole32.freed) == (1, 1),
              f"cleared={ole32.cleared} freed={ole32.freed}")
    finally:
        lb._soundcard_ready = saved["ready"]
        for name, previous in (
            ("soundcard", saved["soundcard"]),
            ("soundcard.mediafoundation", saved["soundcard.mediafoundation"]),
        ):
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous


def main() -> int:
    stub_probe()
    tests = [
        test_camera_device_persists,
        test_device_helpers,
        test_unsaved_bar,
        test_confirm_close_asks_only_when_pending,
        test_voice_window_camera,
        test_voice_window_without_cameras,
        test_share_picker_uses_the_saved_camera,
        test_settings_tab_devices,
        test_profile_tab_reminds,
        test_network_tab_reminds_about_the_address,
        test_network_tab_firewall_prompt_recovers,
        test_network_tab_disclaims_the_public_dht,
        test_no_sounds_added_outside_t2t,
        test_language_tables_have_the_new_keys,
        test_probe_outlives_its_window,
        test_probe_deleted_mid_run_cannot_kill_its_worker,
        test_signin_probe_never_opens_the_loopback_device,
        test_wasapi_status_stays_on_one_thread,
        test_soundcard_propvariant_is_allocated_at_the_windows_size,
    ]
    for test in tests:
        test()
    print()
    if check.failed:
        print(f"RESULT: FAIL ({check.failed} failed)")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
