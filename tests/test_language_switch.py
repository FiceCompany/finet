"""Switching the language must repaint every window that is already open.

Two failure classes live here and both are invisible until they bite:

  * A caption written straight from ``T()`` at construction time keeps the
    language it was born in.  Nothing looks wrong until the user switches and
    half the room stays Russian.
  * An exception raised inside ``retranslate()`` — or a call to a method that
    only exists on another class — does not produce a traceback.  PyQt6 turns it
    into exit code 127 and the process simply vanishes, so the run reports
    nothing at all.  (That is how ``ServerWindow.retranslate`` calling
    ``_refresh_participants()``, a ``VoiceDialog`` method, presented.)

Only driving the real cascade on real widgets catches either, so this suite
builds the hub, opens a room with its voice window, boards, a player, a viewer
and a call, and then switches RU ⇄ EN through the settings screen the user uses.

Every modal is neutralised for the whole process: ``QMessageBox.warning`` inside
``_toggle_voice`` blocks a headless run forever, which looks identical to a hang
and tells you nothing.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import finet.core.account as account_mod  # noqa: E402

account_mod.USERS_DIR = Path(tempfile.mkdtemp(prefix="finet-lang-users-"))

# No real hardware, and no driver that can stall the run for seconds.
from finet.ui import screen_share as _ui_screen  # noqa: E402

_ui_screen.list_camera_indexes = lambda max_tried=4, qt_count=None: [0]
_ui_screen.system_audio_status = lambda: {"available": False}

from finet.ui.i18n import LANG_DICT, current_lang, set_lang  # noqa: E402

CHECKS = 0
FAILURES = 0
POPUPS: list = []


def ok(label: str, condition: bool, detail: str = "") -> None:
    global CHECKS, FAILURES
    CHECKS += 1
    if condition:
        print(f"  [ok] {label}")
    else:
        FAILURES += 1
        print(f"  [FAIL] {label}" + (f" — {detail}" if detail else ""))


def tr(lang: str, key: str, **kwargs) -> str:
    text = str(LANG_DICT[lang][key])
    return text.format(**kwargs) if kwargs else text


_APP = None


def app():
    """One QApplication, held at module level (a local one is collected and the
    next widget then kills the process with no traceback)."""
    global _APP
    from PyQt6.QtWidgets import QApplication

    if _APP is None:
        _APP = QApplication.instance() or QApplication(sys.argv)
    return _APP


def _no_modals() -> None:
    """Replace every blocking dialog with a recorder."""
    from PyQt6.QtWidgets import QMessageBox

    def _record(_parent, _title, text, *a, **k):
        POPUPS.append(str(text))

    QMessageBox.information = staticmethod(lambda *a, **k: None)
    QMessageBox.warning = staticmethod(_record)
    QMessageBox.critical = staticmethod(_record)
    QMessageBox.question = staticmethod(
        lambda *a, **k: int(QMessageBox.StandardButton.Yes)
    )


def _wait_until(predicate, timeout: float = 5.0) -> bool:
    """Pump the event loop until ``predicate`` holds — device probes and queued
    signals answer asynchronously, and a caption check that races them is
    flaky rather than passing."""
    end = time.time() + timeout
    while time.time() < end:
        app().processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


def _first_audio_caption(kind: str = "input") -> str:
    """What a picker refilled *right now* shows as its default row.

    The caption is built from live ``sounddevice`` data, so the test compares
    against the same helper instead of hardcoding one of its two spellings.
    """
    from finet.ui import devices as devices_mod

    rows = devices_mod.audio_devices(kind)
    return str(rows[0][0]) if rows else ""


class _Net:
    """The room window's network stub: it records submits and owns no loop."""

    _loop = None

    def __init__(self):
        self.ops: list = []

    def submit(self, op):
        self.ops.append(op)


def _build():
    """Hub + every window the language cascade is supposed to reach."""
    from finet.services import screen_service as screen_svc
    from finet.services.server_service import ServerService
    from finet.ui import servers as servers_ui
    from finet.ui.gif_picker import GifPickerDialog
    from finet.ui.hub import MainHub
    from finet.ui.media import VideoPlayerDialog
    from finet.ui.screen_share import ScreenViewerWindow

    account = account_mod.register_account("languser", "pw", "#88aaff", "Verdana", "Verdana")
    account.lang = "RU"
    set_lang("RU")
    hub = MainHub(account, "pw")

    view = hub.servers_view
    # The public-server timer would otherwise submit against the live network.
    view._pub_timer.stop()
    view.network = _Net()
    service = ServerService(account, lambda _op: None)
    view.svc = service
    server = service.create_server("Room")
    window = view._ensure_window(server["id"])

    # Voice stays enabled: with it disabled the button only raises a modal
    # warning and the dialog — the part under test — is never built.
    window._toggle_voice()
    voice = window._voice_dialog
    assert voice is not None, "the voice dialog did not open"
    _wait_until(lambda: voice.input_device.count() > 0 and voice.camera_device.count() > 0)

    window._open_boards()
    boards_first = window._boards_hub
    window._open_boards()
    boards_reused = window._boards_hub is boards_first

    window._show_player(VideoPlayerDialog(b"", "clip.mp4", window))

    # A live camera share from another member.  The room builds its preview tiles
    # from this state itself, and a language switch rebuilds them — so the test
    # keeps the member id, never the widget.
    window.server_data["members"] = {
        "NIDT": {"nid": "NIDT", "name": "Bob · Jr", "color": "#ff8800"},
    }
    window._screen_shares["NIDT"] = {
        "name": "Bob · Jr",
        "kind": screen_svc.SHARE_CAMERA,
        "audio": ["microphone", "system"],
        "viewers": 3,
    }
    window._sync_members(window.server_data["members"])

    viewer = ScreenViewerWindow("Alice")
    picker = GifPickerDialog(owner="FN-PICK")
    picker._pool = type("_NoPool", (), {"start": staticmethod(lambda *_a, **_k: None)})()

    # Attach them the way the room does: the cascade only reaches a viewer and a
    # picker that belong to an open ServerWindow.
    window._viewer = viewer
    window._gif_picker = picker
    view._refresh_list()

    # A dialling call: its button must read "cancel", not "hang up", both
    # before and after the switch.
    hub.t2t_view._set_call_ui("outgoing", "Alice")

    return hub, {
        "window": window,
        "voice": voice,
        "voice_webrtc": bool(servers_ui.VOICE_ROOM_WEBRTC_AVAILABLE),
        "boards": boards_first,
        "boards_reused": boards_reused,
        "player": window._players[0],
        "tile_nid": "NIDT",
        "viewer": viewer,
        "picker": picker,
        "call": hub.t2t_view._call_dialog,
        "service": service,
        "server_id": server["id"],
    }


def _switch(hub, lang: str) -> str:
    """Change the language the way the user does, and report any error text."""
    before = len(POPUPS)
    hub.settings.lang.setCurrentText(lang)
    hub.settings._save()
    app().processEvents()
    return "; ".join(POPUPS[before:])


def _raw_key_texts(roots) -> list:
    """Any caption that is verbatim an i18n key means ``T()`` did not resolve it."""
    from PyQt6.QtWidgets import (
        QCheckBox,
        QComboBox,
        QLabel,
        QLineEdit,
        QPushButton,
        QTabWidget,
    )

    keys = set(LANG_DICT["EN"]) | set(LANG_DICT["RU"])
    found = []
    for root in roots:
        widgets = list(root.findChildren(QLabel)) + list(root.findChildren(QPushButton))
        widgets += list(root.findChildren(QCheckBox)) + list(root.findChildren(QLineEdit))
        widgets += list(root.findChildren(QComboBox))
        for widget in widgets:
            for text in (
                widget.text() if hasattr(widget, "text") else "",
                widget.toolTip(),
                widget.windowTitle(),
            ):
                if text in keys:
                    found.append(f"{type(widget).__name__}:{text}")
        for tab in root.findChildren(QTabWidget):
            for i in range(tab.count()):
                if tab.tabText(i) in keys:
                    found.append(f"QTabBar:{tab.tabText(i)}")
    return found


def _assert_language(hub, windows, lang: str) -> None:
    window = windows["window"]
    voice = windows["voice"]
    call = windows["call"]
    player = windows["player"]

    ok(f"[{lang}] the account really switched", hub.account.lang == lang, hub.account.lang)

    # ── the room window itself ──────────────────────────────────────────────
    for attr, key in (
        ("btn_send", "send"),
        ("btn_attach", "attach"),
        ("btn_photo", "photo"),
        ("btn_video", "video"),
        ("btn_gif", "gif"),
        ("btn_admin", "admin"),
        ("btn_boards", "boards"),
        ("btn_screen", "screen_share"),
        ("lbl_members", "members"),
    ):
        widget = getattr(window, attr)
        ok(
            f"[{lang}] room {attr} follows the language",
            widget.text() == tr(lang, key),
            repr(widget.text()),
        )
    ok(
        f"[{lang}] the chat input placeholder follows",
        window.input.placeholderText() == tr(lang, "chat_placeholder"),
        window.input.placeholderText(),
    )
    ok(
        f"[{lang}] the voice button reads join while not joined",
        window.btn_voice.text()
        == tr(lang, "voice_leave" if window._voice_joined else "voice_join"),
        window.btn_voice.text(),
    )

    # ── the voice dialog (state-dependent captions) ─────────────────────────
    if windows["voice_webrtc"]:
        status_key, info_key, join_key = (
            "voice_press_join",
            "voice_hint_participants",
            "voice_join",
        )
    else:
        status_key, info_key, join_key = (
            "voice_missing",
            "voice_missing_hint",
            "voice_join_unavailable",
        )
    ok(
        f"[{lang}] the voice window title follows",
        voice.windowTitle() == tr(lang, "voice_window_title"),
        voice.windowTitle(),
    )
    ok(
        f"[{lang}] the voice status line is redrawn from its key",
        voice.status_label.text() == tr(lang, status_key),
        voice.status_label.text(),
    )
    ok(
        f"[{lang}] the voice hint line is redrawn from its key",
        voice.info_label.text() == tr(lang, info_key),
        voice.info_label.text(),
    )
    ok(
        f"[{lang}] the join button keeps its caption with no session yet",
        voice.btn_join.text() == tr(lang, join_key),
        voice.btn_join.text(),
    )
    ok(
        f"[{lang}] the device captions follow",
        voice.lbl_device_in.text() == tr(lang, "device_microphone")
        and voice.lbl_device_cam.text() == tr(lang, "device_camera"),
        f"{voice.lbl_device_in.text()!r}/{voice.lbl_device_cam.text()!r}",
    )
    ok(
        f"[{lang}] the microphone picker's default row follows",
        voice.input_device.itemText(0) == _first_audio_caption("input"),
        voice.input_device.itemText(0),
    )
    ok(
        f"[{lang}] the camera picker's default row follows",
        voice.camera_device.itemText(0)
        in {tr(lang, "device_camera_default"), tr(lang, "device_camera_probing")},
        voice.camera_device.itemText(0),
    )
    ok(f"[{lang}] refilling the pickers is not an unsaved edit",
       not voice.devices_unsaved.dirty)

    # ── the boards hub, and the reuse fix ───────────────────────────────────
    ok(f"[{lang}] the boards hub was reused, not stacked", windows["boards_reused"])
    boards = windows["boards"]
    ok(
        f"[{lang}] the boards hub title follows",
        boards.windowTitle() == tr(lang, "boards"),
        boards.windowTitle(),
    )
    ok(
        f"[{lang}] the boards hub buttons follow",
        boards.btn_new.text() == tr(lang, "new_board")
        and boards.btn_open.text() == tr(lang, "board_open"),
        f"{boards.btn_new.text()!r}/{boards.btn_open.text()!r}",
    )

    # ── the video player ────────────────────────────────────────────────────
    from finet.ui.media import MULTIMEDIA_AVAILABLE

    if MULTIMEDIA_AVAILABLE:
        ok(
            f"[{lang}] the player buttons follow",
            player.btn_full.text() == tr(lang, "player_fullscreen")
            and player.speed_caption.text() == tr(lang, "player_speed_caption")
            and player.volume_caption.text() == tr(lang, "player_volume_caption"),
            f"{player.btn_full.text()!r}/{player.speed_caption.text()!r}",
        )
        ok(
            f"[{lang}] the player keeps its play/pause state",
            player.btn_play.text() == tr(lang, "player_pause" if player._playing else "player_play"),
            player.btn_play.text(),
        )
    else:
        ok(
            f"[{lang}] the player says playback is unavailable, in the language",
            player._unavailable_label.text() == tr(lang, "video_playback_unavailable"),
            player._unavailable_label.text(),
        )

    # ── the share tile: rebuilt from data, not from its own text ────────────
    tile = window._share_tiles.get(windows["tile_nid"])
    ok(
        f"[{lang}] the room shows the live share tile",
        tile is not None,
        str(list(window._share_tiles)),
    )
    if tile is not None:
        ok(
            f"[{lang}] the tile keeps a nickname containing the separator",
            tile.caption.text().startswith("Bob · Jr"),
            tile.caption.text(),
        )
        ok(
            f"[{lang}] the tile's viewer count follows",
            tile.caption.text().endswith(tr(lang, "screen_viewers", count=3)),
            tile.caption.text(),
        )
        ok(
            f"[{lang}] the camera tile placeholder follows",
            tile.preview.text() == tr(lang, "screen_live_camera")
            and tile.toolTip() == tr(lang, "screen_watch_camera"),
            f"{tile.preview.text()!r}/{tile.toolTip()!r}",
        )
        ok(
            f"[{lang}] the audio marks follow",
            tile.audio_label.text()
            == f"{tr(lang, 'screen_audio_mic_short')} {tr(lang, 'screen_audio_system_short')}",
            tile.audio_label.text(),
        )

    # ── the screen viewer ───────────────────────────────────────────────────
    viewer = windows["viewer"]
    ok(
        f"[{lang}] the viewer's clear button follows",
        viewer.btn_clear.text() == tr(lang, "screen_clear_mine"),
        viewer.btn_clear.text(),
    )
    ok(
        f"[{lang}] the viewer's source button follows",
        viewer.btn_repick.text() == tr(lang, "screen_change_source"),
        viewer.btn_repick.text(),
    )

    # ── the GIF picker ──────────────────────────────────────────────────────
    ok(
        f"[{lang}] the GIF picker search button follows",
        windows["picker"].btn_search.text() == tr(lang, "gif_search"),
        windows["picker"].btn_search.text(),
    )

    # ── t2t, the call window and the compact badge ──────────────────────────
    t2t = hub.t2t_view
    ok(
        f"[{lang}] the t2t sidebar hides legacy locals tab and updates search placeholder",
        not hasattr(t2t, "mode_tabs")
        and t2t.search.placeholderText() == tr(lang, "search_nid"),
        t2t.search.placeholderText(),
    )
    ok(
        f"[{lang}] the crypto badge follows",
        t2t.crypto_status.text()
        in {tr(lang, "e2ee_encrypted"), tr(lang, "e2ee_waiting"), tr(lang, "e2ee_select")},
        t2t.crypto_status.text(),
    )
    ok(
        f"[{lang}] the outgoing-call badge follows",
        t2t.call_status.text() == tr(lang, "call_outgoing"),
        t2t.call_status.text(),
    )
    ok(
        f"[{lang}] a dialling call still offers cancel, not hang up",
        call.btn_hangup.text() == tr(lang, "cancel"),
        call.btn_hangup.text(),
    )
    ok(
        f"[{lang}] the call window title carries the peer",
        call.windowTitle() == tr(lang, "call_window_title", name="Alice"),
        call.windowTitle(),
    )
    ok(
        f"[{lang}] the call status line follows",
        call.status_label.text() == tr(lang, "call_calling"),
        call.status_label.text(),
    )
    call.set_remote_flags(True, False)
    ok(
        f"[{lang}] the remote mute line follows",
        call.remote_state_label.text() == tr(lang, "call_remote_mic_off", name="Alice"),
        call.remote_state_label.text(),
    )

    # ── the settings, network and connections tabs ──────────────────────────
    ok(
        f"[{lang}] the settings device picker follows",
        hub.settings.device_input.itemText(0) == _first_audio_caption("input"),
        hub.settings.device_input.itemText(0),
    )
    ok(
        f"[{lang}] the network group titles follow",
        hub.network_tab.state_box.title() == tr(lang, "net_state_group")
        and hub.network_tab.dht_box.title() == tr(lang, "net_dht_group"),
        hub.network_tab.state_box.title(),
    )
    ok(
        f"[{lang}] the connections box titles follow",
        hub.connections_view.net_box.title() == tr(lang, "saved_networks")
        and hub.connections_view.mem_box.title() == tr(lang, "members"),
        f"{hub.connections_view.net_box.title()!r}",
    )

    # ── the Fi.Servers tab: row captions are patched in place ───────────────
    rows = [
        hub.servers_view.servers.item(i).text()
        for i in range(hub.servers_view.servers.count())
    ]
    ok(
        f"[{lang}] the room row carries the translated host suffix",
        any(f" ({tr(lang, 'role_host')})" in row for row in rows),
        str(rows),
    )
    ok(
        f"[{lang}] the servers tab chrome follows",
        hub.servers_view.btn_create.text() == tr(lang, "create_server")
        and hub.servers_view.lbl_public.text() == tr(lang, "public_servers_title"),
        hub.servers_view.btn_create.text(),
    )

    # ── BayEvery ────────────────────────────────────────────────────────────
    ok(
        f"[{lang}] BayEvery's buttons follow",
        hub.bay_view.btn_send.text() == tr(lang, "send")
        and hub.bay_view.peers_label.text() == tr(lang, "online_peers"),
        hub.bay_view.btn_send.text(),
    )

    # ── the tab bar and the raw-key sweep ───────────────────────────────────
    labels = [hub.tabs.tabText(i) for i in range(hub.tabs.count())]
    ok(
        f"[{lang}] every tab caption follows",
        tr(lang, "tab_t2t") in labels and tr(lang, "tab_servers") in labels,
        str(labels),
    )
    roots = [
        hub, window, voice, windows["boards"], player,
        windows["viewer"], windows["picker"], call,
    ]
    leaked = _raw_key_texts(roots)
    ok(f"[{lang}] no caption is an unresolved key", not leaked, "; ".join(leaked[:5]))


def main() -> int:
    app()
    _no_modals()
    hub, windows = _build()

    print("\n-- RU baseline --")
    set_lang("RU")
    _assert_language(hub, windows, "RU")

    print("\n-- a save that does not change the language stays local --")
    # Every retranslate() rebuilds widgets, including the tabs the user is not
    # looking at.  Running that cascade on an ordinary save (a theme, a device)
    # was both wasted work and the place the native crash appeared, so only a
    # real language change may trigger it.
    watched = (hub.network_tab, hub.connections_view, hub.servers_view, hub.t2t_view,
               hub.bay_view)
    calls: list = []
    for view in watched:
        view.retranslate = lambda view=view: calls.append(type(view).__name__)
    try:
        hub.settings.lang.setCurrentText("RU")
        hub.settings._save()
        app().processEvents()
    finally:
        for view in watched:
            view.__dict__.pop("retranslate", None)
    ok("an unchanged-language save retranslates nothing", calls == [], str(calls))
    ok("the account language is still RU", hub.account.lang == "RU", hub.account.lang)

    print("\n-- switch to EN through the settings screen --")
    row_before = hub.servers_view.servers.item(0)
    ok("the servers tab has a row to follow the switch", row_before is not None)
    error = _switch(hub, "EN")
    ok("switching to EN raises no error dialog", error == "", error)
    ok("the live language is EN", current_lang() == "EN", current_lang())
    _assert_language(hub, windows, "EN")
    # A row that is destroyed and recreated loses its selection and scroll
    # state; destroying it during repolish is also what crashed natively.
    ok(
        "the servers row was patched, not rebuilt",
        hub.servers_view.servers.item(0) is row_before,
        repr(hub.servers_view.servers.item(0)),
    )

    print("\n-- switch back to RU --")
    error = _switch(hub, "RU")
    ok("switching back raises no error dialog", error == "", error)
    _assert_language(hub, windows, "RU")

    print("\n-- a live call keeps its state across the switch --")
    # A language switch must never re-run set_state(): it resets the local mute
    # flags of a live call and restarts the duration timer.
    hub.t2t_view._set_call_ui("active", "Alice")
    call = windows["call"]
    call.btn_mute.setChecked(True)
    _switch(hub, "EN")
    ok("the mute survived the switch", call.btn_mute.isChecked())
    ok(
        "the mute button still reads its checked caption",
        call.btn_mute.text() == tr("EN", "call_mute_me_on"),
        call.btn_mute.text(),
    )
    en_prefix = str(LANG_DICT["EN"]["call_in_call"]).split("{time}")[0]
    ru_prefix = str(LANG_DICT["RU"]["call_in_call"]).split("{time}")[0]
    ok(
        "the duration line is redrawn in the new language",
        call.status_label.text().startswith(en_prefix)
        and not call.status_label.text().startswith(ru_prefix),
        call.status_label.text(),
    )
    hub.t2t_view._set_call_ui("idle")

    for widget in (windows["viewer"], windows["picker"], windows["boards"], hub):
        try:
            widget.close()
        except Exception:  # noqa: BLE001
            pass

    print()
    print(f"{CHECKS - FAILURES}/{CHECKS} checks passed")
    print("RESULT: " + ("FAIL" if FAILURES else "PASS"))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
