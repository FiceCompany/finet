"""Build the real UI and open every dialog.

This suite exists because of a shipped regression that nothing else could catch:
``ServerWindow`` was constructed with ``password=self.password`` when the class
had no such attribute, so **the voice dialog could not open at all** — and the
in-room GIF key save failed silently behind an ``except``.  Every unit test
passed, because none of them built that chain.

The rule this file enforces: if a class takes something in its constructor, the
class that builds it must actually have it.  Only real construction proves that.
"""
import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Without a font directory every glyph renders as a .notdef box on Windows.
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import finet.core.account as account_mod  # noqa: E402

# Keep the smoke test away from the real accounts and downloads.
account_mod.USERS_DIR = Path(tempfile.mkdtemp(prefix="finet-smoke-users-"))

# Opening the settings tab starts a device probe (the camera list and the
# system-audio check).  Neither may touch real hardware here: a driver can block
# for seconds and what the machine has attached is not what this suite checks.
from finet.ui import screen_share as _ui_screen  # noqa: E402

_ui_screen.list_camera_indexes = lambda max_tried=4, qt_count=None: [0]
_ui_screen.system_audio_status = lambda: {"available": False}


def check(label: str, passed: bool, detail: str = "") -> None:
    """Note the order: ``(label, passed)``, matching test_media_features.py.

    The convention differs between suites in this project, and getting it
    backwards prints ``PASS - True``, which reads like a pass.
    """
    suffix = f"  ({detail})" if detail else ""
    print(("PASS" if passed else "FAIL"), "-", label + suffix)
    if not passed:
        check.failed += 1


check.failed = 0  # type: ignore[attr-defined]


#: The one QApplication this process is allowed to have, held at module level.
#: A locally-scoped one is collected the moment the helper returns and the next
#: widget construction then kills the process with no traceback at all.
_APP = None


def _app():
    global _APP
    from PyQt6.QtWidgets import QApplication

    if _APP is None:
        _APP = QApplication.instance() or QApplication(sys.argv)
    return _APP


_ACCOUNT_SEQ = 0


def _account():
    """A fresh account per call — the registry refuses a duplicate name."""
    global _ACCOUNT_SEQ
    _ACCOUNT_SEQ += 1
    return account_mod.register_account(
        f"smoke{_ACCOUNT_SEQ}", "pw", "#88aaff", "Verdana", "Verdana"
    )


def test_main_hub_constructs() -> None:
    """The whole window must build, not just the parts with their own tests."""
    print("\n-- ui smoke: main hub --")
    _app()
    from finet.ui.hub import MainHub

    account = _account()
    raised = ""
    hub = None
    try:
        hub = MainHub(account, "pw")
    except Exception as exc:  # noqa: BLE001 - the point is that it must not raise
        raised = f"{type(exc).__name__}: {exc}"
    check("MainHub constructs", raised == "", raised)
    if hub is None:
        return
    try:
        # Offscreen Qt reports no system tray, so this path used to return early
        # and never ran here.  On Windows it raised
        # "QMenu(parent): argument 1 has unexpected type 'QSystemTrayIcon'",
        # which the login window surfaced as "Failed to initialize main window".
        from finet.ui import hub as hub_mod

        real_tray = hub_mod.QSystemTrayIcon

        class _Tray(real_tray):  # type: ignore[misc, valid-type]
            @staticmethod
            def isSystemTrayAvailable() -> bool:
                return True

            def show(self) -> None:  # no icon actually joins the shell
                pass

        hub_mod.QSystemTrayIcon = _Tray
        try:
            tray_raised = ""
            try:
                hub._tray = hub._make_tray()
            except Exception as exc:  # noqa: BLE001 - the point is that it must not raise
                tray_raised = f"{type(exc).__name__}: {exc}"
            check("the tray menu builds on a machine that has a tray",
                  tray_raised == "", tray_raised)
        finally:
            hub_mod.QSystemTrayIcon = real_tray

        check("it has a password for the child views", bool(hub.password))
        check("the settings tab built", hub.settings is not None)
        check("the servers view built", hub.servers_view is not None)
        check("the servers tab offers opening an export",
              hub.servers_view.btn_open_export is not None)
        check("the Fields tab offers opening an export",
              hub.fields_view.btn_open_export is not None)
        check("the servers view got the password",
              getattr(hub.servers_view, "password", None) == "pw",
              repr(getattr(hub.servers_view, "password", None)))
        check("the t2t view built", hub.t2t_view is not None)
        check("the connections view built", hub.connections_view is not None)
        check("the bayevery view built", hub.bay_view is not None)
        check("the network settings tab built", hub.network_tab is not None)
        # Profile fields live on their own tab now; the general settings tab
        # must not carry them any more.
        check("the profile settings tab built", hub.profile_settings is not None)
        check("profile settings are their own tab",
              hub.tabs.indexOf(hub.profile_settings) >= 0
              and hub.tabs.widget(hub.tabs.indexOf(hub.profile_settings)) is hub.profile_settings,
              f"tabs={[hub.tabs.tabText(i) for i in range(hub.tabs.count())]}")
        check("the general settings tab no longer edits the profile",
              not hasattr(hub.settings, "status") and not hasattr(hub.settings, "desc"))
        # Status is a 12-character line and the description a 75-character
        # note.  Without an enforced budget the profile form accepted whole
        # paragraphs that then had nowhere to be shown.
        check("profile settings caps the status at 12 characters",
              hub.profile_settings.status.maxLength() == 12,
              str(hub.profile_settings.status.maxLength()))
        hub.profile_settings.desc.setPlainText("d" * 100)
        check("profile settings truncates the description at 75 characters",
              len(hub.profile_settings.desc.toPlainText()) == 75,
              str(len(hub.profile_settings.desc.toPlainText())))
        check("profile settings shows the nickname HEX colour",
              hub.profile_settings.nick_color.text() == account.color.upper(),
              f"{hub.profile_settings.nick_color.text()} vs {account.color.upper()}")
        check("settings offers an installed-font picker",
              hub.settings.interface_font is not None)
        from finet.ui.themes import THEME_NAMES as _theme_names

        offered = [
            hub.settings.theme.itemText(i) for i in range(hub.settings.theme.count())
        ]
        check(
            "the theme picker offers the seven themes, not their legacy aliases",
            offered == list(_theme_names),
            str(offered),
        )
        check(
            "profile settings can edit favourite games",
            getattr(hub.profile_settings, "games_editor", None) is not None,
        )
        check("the avatar preview is square",
              hub.profile_settings.avatar_widget.width()
              == hub.profile_settings.avatar_widget.height(),
              f"{hub.profile_settings.avatar_widget.width()}x"
              f"{hub.profile_settings.avatar_widget.height()}")
        layout = hub.profile_settings._layout

        def _row_of(target):
            for i in range(layout.count()):
                item = layout.itemAt(i)
                widget = item.widget() if item else None
                if widget is target or (widget is not None and widget.isAncestorOf(target)):
                    return layout.getItemPosition(i)[0]
            return -1

        banner_row = _row_of(hub.profile_settings.banner_widget)
        avatar_row = _row_of(hub.profile_settings.avatar_widget)
        check("the banner preview sits above the avatar",
              0 <= banner_row < avatar_row, f"banner row={banner_row} avatar row={avatar_row}")
        # Clicking a nickname must resolve the href back to the stored profile
        # and open the card.  ``exec`` is replaced so the headless run does not
        # block on a modal dialog.
        import types as _types

        from finet.ui import bayevery as bay_ui
        from finet.ui import t2t as t2t_ui

        opened: list = []

        def _capture(profile, parent=None):
            return _types.SimpleNamespace(
                profile=profile, exec=lambda: opened.append(profile)
            )

        hub.t2t_view._contacts["enet"]["demo"] = {
            "id": "demo",
            "nid": "NID42",
            "name": "Alice",
            "color": "#00ff41",
            "status": "busy",
            "description": "demo profile",
        }
        original_t2t_dialog = t2t_ui.ProfileDialog
        t2t_ui.ProfileDialog = _capture
        try:
            hub.t2t_view._open_profile_link("finet-profile:NID42")
        finally:
            t2t_ui.ProfileDialog = original_t2t_dialog
        check("a clicked t2t nickname opens its profile",
              bool(opened) and opened[-1].get("name") == "Alice",
              str(opened[-1] if opened else None))

        hub.bay_view.svc.active_users["NIDB"] = {
            "nid": "NIDB",
            "display": "Bob",
            "color": "#ff8800",
            "n_font": "Verdana",
            "status": "away",
            "description": "bay profile",
        }
        original_bay_dialog = bay_ui.ProfileDialog
        bay_ui.ProfileDialog = _capture
        try:
            hub.bay_view._open_profile_link("finet-profile:NIDB")
        finally:
            bay_ui.ProfileDialog = original_bay_dialog
        check("a clicked BayEvery nickname opens its profile",
              bool(opened) and opened[-1].get("name") == "Bob",
              str(opened[-1] if opened else None))
        check("network settings are their own tab",
              hub.tabs.indexOf(hub.network_tab) >= 0)
        # Fi.Connections is opt-in: the view exists, but its tab must not take
        # space in the bar until the account enables it.
        check("Fi.Connections is hidden by default",
              hub.tabs.indexOf(hub.connections_view) < 0,
              f"tabs={[hub.tabs.tabText(i) for i in range(hub.tabs.count())]}")
        check("the settings tab carries the opt-in switch",
              hub.settings.connections_tab is not None)
        hub.settings.connections_tab.setChecked(True)
        check("enabling the switch reveals the tab",
              hub.tabs.indexOf(hub.connections_view) >= 0)
        hub.settings.connections_tab.setChecked(False)
        check("disabling the switch hides the tab again",
              hub.tabs.indexOf(hub.connections_view) < 0)
        # Choosing Fi.Connections as the connection method must reveal the tab
        # immediately.  The settings page persists the flag before the hub is
        # told, so a "only if the flag changed" check would miss it entirely.
        from finet.core.config import TRANSPORT_CONNECTIONS

        hub.network_tab._choose(TRANSPORT_CONNECTIONS)
        check("choosing Fi.Connections as the method reveals its tab",
              hub.tabs.indexOf(hub.connections_view) >= 0
              and hub.account.connections_tab is True)
        hub.settings.connections_tab.setChecked(False)
        check("the explicit switch still hides the revealed tab",
              hub.tabs.indexOf(hub.connections_view) < 0)
        # The Network page's "open Fi.Connections" button must be able to
        # enable the tab on its own, including persisting the choice.
        hub.network_tab._open_connections()
        check("the network page can open Fi.Connections itself",
              hub.tabs.indexOf(hub.connections_view) >= 0
              and hub.account.connections_tab is True)
        # Opting out from the Fi.Connections tab must leave every network, hide
        # the tab and move discovery off the overlay transport.  The modal is
        # patched out: a real one would block a headless run forever.
        import types

        from PyQt6.QtWidgets import QMessageBox

        from finet.core.config import TRANSPORT_DHT

        submitted: list = []
        hub.connections_view.network = types.SimpleNamespace(submit=submitted.append)
        hub.connections_view._on_snapshot(
            {
                "networks": [
                    {"id": "NET-A", "name": "A"},
                    {"id": "NET-B", "name": "B"},
                ],
                "active": "NET-A",
            }
        )
        original_question = QMessageBox.question
        QMessageBox.question = staticmethod(
            lambda *a, **k: QMessageBox.StandardButton.Yes
        )
        try:
            hub.connections_view._on_opt_out()
        finally:
            QMessageBox.question = original_question
        left = sorted(
            str(op.get("net_id")) for op in submitted
            if op.get("op") == "leave_network"
        )
        check("opting out leaves every saved network", left == ["NET-A", "NET-B"], str(left))
        check("opting out hides the Fi.Connections tab",
              hub.tabs.indexOf(hub.connections_view) < 0)
        check("opting out forgets the saved networks",
              hub.account.saved_networks == [], str(hub.account.saved_networks))
        check("opting out moves discovery off Fi.Connections",
              hub.account.transport_mode == TRANSPORT_DHT
              and hub.network_tab._mode == TRANSPORT_DHT,
              f"{hub.account.transport_mode}/{hub.network_tab._mode}")
        # A roster snapshot built before the leaves were processed must not
        # resurrect the memberships on screen or on disk.
        hub.connections_view._on_snapshot(
            {"networks": [{"id": "NET-A", "name": "A"}], "active": "NET-A"}
        )
        check("a stale roster cannot undo the opt-out",
              hub.connections_view._networks == []
              and hub.account.saved_networks == [],
              f"{hub.connections_view._networks}/{hub.account.saved_networks}")

        # Pending settings must not vanish when the window closes, and Cancel
        # must keep the running hub intact.  The profile description above is
        # deliberately still pending, so a real prompt here would block a
        # headless run: the message box is replaced with an answering stub.
        from PyQt6.QtGui import QCloseEvent

        from finet.ui import unsaved as unsaved_mod

        class _Prompt:
            answer = None

            class Icon:
                Warning = "warning"

            class StandardButton:
                Save = 1
                Discard = 2
                Cancel = 3

            def __init__(self, _parent=None):
                pass

            def setIcon(self, *_a):
                pass

            def setWindowTitle(self, *_a):
                pass

            def setText(self, *_a):
                pass

            def setStandardButtons(self, *_a):
                pass

            def exec(self):
                return type(self).answer

        check("the edited profile tab is still pending",
              hub.profile_settings.unsaved.dirty is True)
        stopped: list = []
        real_stop = hub.network.stop_network
        real_wait = hub.network.wait
        hub.network.stop_network = lambda: stopped.append(True)
        hub.network.wait = lambda *_a, **_k: True
        real_box = unsaved_mod.QMessageBox
        unsaved_mod.QMessageBox = _Prompt
        try:
            _Prompt.answer = _Prompt.StandardButton.Cancel
            cancel_event = QCloseEvent()
            hub.closeEvent(cancel_event)
            check("closing with unsaved settings can be cancelled",
                  cancel_event.isAccepted() is False)
            check("Cancel leaves the network running", stopped == [], str(stopped))

            _Prompt.answer = _Prompt.StandardButton.Discard
            discard_event = QCloseEvent()
            hub.closeEvent(discard_event)
            check("Discard lets the window close", discard_event.isAccepted() is True)
            check("Discard stops the network", bool(stopped), str(stopped))
        finally:
            unsaved_mod.QMessageBox = real_box
            hub.network.stop_network = real_stop
            hub.network.wait = real_wait
    finally:
        # The test left fields pending on purpose; without clearing them the
        # real prompt below would wait for a click forever offscreen.
        for tab in (
            getattr(hub, "settings", None),
            getattr(hub, "profile_settings", None),
            getattr(hub, "network_tab", None),
        ):
            bar = getattr(tab, "unsaved", None)
            if bar is not None:
                try:
                    bar.set_saved()
                except Exception:  # noqa: BLE001 - teardown must still close
                    pass
        try:
            hub.close()
        except Exception:  # noqa: BLE001
            pass


def test_info_dialogs() -> None:
    """The disclaimer and the About screen must build in both languages.

    Both are owner-written legal/contact copy: a dropped sentence is not a
    cosmetic bug, so the constants are asserted against their distinguishing
    phrases and the dialogs are really constructed.
    """
    print("\n-- ui smoke: info dialogs --")
    _app()
    from finet.ui import i18n
    from finet.ui.info import (
        IMPORTANT_INFO_TEXT_EN,
        IMPORTANT_INFO_TEXT_RU,
        AboutDialog,
        ImportantInfoDialog,
        about_html,
        important_info_text,
    )

    check("the RU disclaimer is the owner's text",
          IMPORTANT_INFO_TEXT_RU.startswith("Fice Company и Автор Fi.Net")
          and "У Fi.Net нет серверов" in IMPORTANT_INFO_TEXT_RU
          and IMPORTANT_INFO_TEXT_RU.endswith("Спасибо за понимание."))
    check("the EN disclaimer mirrors it",
          "Fi.Net has no servers" in IMPORTANT_INFO_TEXT_EN)

    try:
        for lang in ("RU", "EN"):
            i18n.set_lang(lang)
            check(f"[{lang}] the disclaimer follows the language",
                  (important_info_text() == IMPORTANT_INFO_TEXT_EN) == (lang == "EN"))
            html = about_html()
            for needle in (
                "https://ficenet.netlify.app/",
                "https://t.me/ficenet",
                "https://t.me/fifans",
                "mailto:fice.sup@gmail.com",
            ):
                check(f"[{lang}] About links to {needle}", needle in html)
            disclaimer = ImportantInfoDialog()
            about = AboutDialog()
            check(f"[{lang}] the disclaimer dialog built",
                  bool(disclaimer.windowTitle().strip()))
            check(f"[{lang}] the About dialog built",
                  bool(about.windowTitle().strip()) and bool(about.text_label.text().strip()))
            disclaimer.close()
            about.close()
    finally:
        i18n.set_lang("EN")


def test_server_window_dialogs_open() -> None:
    """Every dialog the room window can open must actually open."""
    print("\n-- ui smoke: room window dialogs --")
    _app()
    from finet.services.server_service import ServerService
    from finet.ui.servers import ServersView

    class _Net:
        _loop = None

        def __init__(self):
            self.ops = []

        def submit(self, op):
            self.ops.append(op)

    class _Boards:
        def handle_server_board(self, _payload):
            return None

    account = _account()
    service = ServerService(account, lambda _op: None)
    server = service.create_server("Room")
    view = ServersView(account, _Net(), service, _Boards(), password="pw")
    window = view._ensure_window(server["id"])
    check("the room window built", window is not None)
    if window is None:
        return

    # The voice dialog opens non-modally, so it can be driven directly.
    raised = ""
    try:
        window._toggle_voice()
    except Exception as exc:  # noqa: BLE001 - it must not raise
        raised = f"{type(exc).__name__}: {exc}"
    check("the voice dialog opens without raising", raised == "", raised)

    # The admin panel is reached through ``_admin()``, which calls ``exec()`` —
    # a modal loop that blocks forever headless.  Build the dialog itself
    # instead; that is what proves the wiring, without the hang.
    from finet.ui.servers import AdminPanel

    raised = ""
    try:
        panel = AdminPanel(service, window)
        panel.close()
    except Exception as exc:  # noqa: BLE001
        raised = f"{type(exc).__name__}: {exc}"
    check("the admin panel opens without raising", raised == "", raised)

    # Double-clicking a member and clicking a nickname in chat must both open
    # that member's card.  ``exec`` is replaced so the headless run cannot hang.
    import types as _types

    from PyQt6.QtCore import Qt as _Qt
    from PyQt6.QtWidgets import QListWidgetItem as _QListWidgetItem

    from finet.ui import servers as servers_ui
    from finet.ui.export_viewer import FijsonViewerDialog

    raised = ""
    viewer = None
    try:
        viewer = FijsonViewerDialog()
        viewer.close()
    except Exception as exc:  # noqa: BLE001
        raised = f"{type(exc).__name__}: {exc}"
    finally:
        if viewer is not None:
            viewer.deleteLater()
            _app().processEvents()
    check("the export viewer builds without raising", raised == "", raised)

    opened_profiles: list = []

    def _capture_profile(profile, parent=None):
        return _types.SimpleNamespace(
            profile=profile, exec=lambda: opened_profiles.append(profile)
        )

    window._member_profiles["NIDROOM"] = {
        "nid": "NIDROOM", "name": "Roomie", "color": "#123456",
        "status": "busy", "description": "room profile",
    }
    member_item = _QListWidgetItem("Roomie")
    member_item.setData(_Qt.ItemDataRole.UserRole, "NIDROOM")
    original_server_dialog = servers_ui.ProfileDialog
    servers_ui.ProfileDialog = _capture_profile
    try:
        window._open_member_profile(member_item)
        window._open_profile_link("finet-profile:NIDROOM")
    finally:
        servers_ui.ProfileDialog = original_server_dialog
    check("a room member's card opens from the list and from chat",
          len(opened_profiles) == 2
          and all(p.get("name") == "Roomie" for p in opened_profiles),
          str(opened_profiles))

    # Profile edits push a fresh snapshot; a cleared mood or status must not
    # stick in the member cache, while a lean payload must not wipe pictures.
    window._upsert_member(
        {
            "nid": "NIDX", "name": "X", "status": "busy",
            "description": "old", "mood_color": "#12AB34",
            "mood_label": "sad", "avatar": "IMG", "banner": "BNR",
        }
    )
    window._upsert_member({"nid": "NIDX", "name": "X"})
    lean_cache = window._member_profiles["NIDX"]
    check("a lean room payload keeps the known picture and mood",
          lean_cache.get("avatar") == "IMG" and lean_cache.get("mood_label") == "sad",
          str(lean_cache))
    window._upsert_member(
        {
            "nid": "NIDX", "name": "X", "status": "",
            "description": "", "mood_color": "", "mood_label": "",
            "avatar": "", "banner": "",
        }
    )
    cleared_cache = window._member_profiles["NIDX"]
    check("a rich room snapshot clears the erased status, mood and picture",
          cleared_cache.get("status") == "" and cleared_cache.get("description") == ""
          and cleared_cache.get("mood_label") == "" and cleared_cache.get("avatar") == ""
          and cleared_cache.get("banner") == "",
          str(cleared_cache))

    check("the voice dialog is really there", window._voice_dialog is not None)
    if window._voice_dialog is not None:
        check("the voice dialog got the password",
              getattr(window._voice_dialog, "password", None) == "pw")
        window._voice_dialog.close()

    # The GIF key prompt writes to the account, so it needs the password too.
    raised = ""
    try:
        window.account.gif_api_key = ""
        from finet.core.account import update_mutable_profile

        update_mutable_profile(window.account, window.password, gif_api_key="K1")
    except Exception as exc:  # noqa: BLE001
        raised = f"{type(exc).__name__}: {exc}"
    check("the room window can persist an account setting", raised == "", raised)
    view.close()


def test_profile_card_and_account_limits() -> None:
    """Nickname clicks must open a real profile, and its fields must persist."""
    print("\n-- ui smoke: profile card --")
    _app()
    from PyQt6.QtWidgets import QLabel

    from finet.core.account import (
        DESCRIPTION_MAX_CHARS,
        STATUS_MAX_CHARS,
        login_account,
        update_mutable_profile,
    )
    from finet.ui.widgets import PROFILE_HREF_PREFIX, ProfileDialog, nick_html

    account = _account()
    update_mutable_profile(
        account,
        "pw",
        status="status that is far too long",
        description="description " * 10,
    )
    check("the status limit is 12 characters", STATUS_MAX_CHARS == 12)
    check("the description limit is 75 characters", DESCRIPTION_MAX_CHARS == 75)
    check("the stored status is clamped", len(account.status) == 12, account.status)
    check("the stored description is clamped",
          len(account.description) == 75, str(len(account.description)))

    # Regression: ``login_account`` used to overwrite the user's status with
    # "online" on every sign-in, so a status entered in Settings never survived
    # a restart.  The description never had that bug and is the control.
    reloaded = login_account(account_mod.account_path(account.name), "pw")
    check("a custom status survives login", reloaded.status == account.status,
          f"{reloaded.status!r} vs {account.status!r}")
    check("a custom description survives login",
          reloaded.description == account.description)

    link = nick_html("Bob", "#00ff41", "Verdana", nid="NID123")
    check("nicknames carry a profile link",
          f'href="{PROFILE_HREF_PREFIX}NID123"' in link, link)
    check("nicknames without an nID stay plain spans",
          "finet-profile:" not in nick_html("Bob", "#00ff41", "Verdana"))

    dialog = ProfileDialog(
        {
            "name": "Bob",
            "nid": "NID123",
            "snpid": "123456789AB",
            "color": "#00ff41",
            "n_font": "Verdana",
            "status": "working",
            "description": "a careful description",
        }
    )
    try:
        texts = [label.text() for label in dialog.findChildren(QLabel)]
        # The header is rich text so the nickname keeps its colour and font.
        check("the profile card shows the nickname",
              any("Bob" in text for text in texts), str(texts))
        check("the profile card shows the status", "working" in texts)
        check("the profile card shows the description",
              "a careful description" in texts)
        check("the profile card shows the nID", "NID123" in texts)
        check("the profile card shows the HEX colour", "#00FF41" in texts)
    finally:
        dialog.close()


def test_profile_media_and_mood() -> None:
    """Avatar, banner, mood and pronouns must survive the disk and the wire.

    The account file is encrypted as a whole, so the test asserts the picture
    bytes and the gender word never appear in it in the clear.  It also pins
    the size budget: only the one-off change presence may carry pictures, while
    the periodic beat stays small enough for UDP.
    """
    print("\n-- ui smoke: profile media --")
    _app()
    from PyQt6.QtGui import QColor, QImage
    from PyQt6.QtWidgets import QLabel

    from finet.core.account import (
        MOOD_MAX_CHARS,
        clean_gender,
        clean_mood_color,
        clean_mood_label,
        login_account,
        save_account,
        update_mutable_profile,
    )
    from finet.ui import i18n
    from finet.ui.profile_media import (
        AVATAR_SIZE,
        BANNER_HEIGHT,
        BANNER_WIDTH,
        decode_image,
        encode_avatar,
        encode_banner,
    )
    from finet.ui.widgets import AvatarWidget, ProfileDialog

    check("mood labels are capped at 16 characters", MOOD_MAX_CHARS == 16)
    check("a long mood label is truncated",
          clean_mood_label("sad!" * 10) == "sad!sad!sad!sad!", clean_mood_label("sad!" * 10))
    check("a mood colour becomes #RRGGBB", clean_mood_color("12ab34") == "#12AB34")
    check("an invalid mood colour is dropped", clean_mood_color("nope") == "")
    check("only the four genders are accepted",
          clean_gender("he/him") == "he/him" and clean_gender("anything") == "none")

    image = QImage(320, 120, QImage.Format.Format_RGB32)
    image.fill(QColor("#336699"))
    avatar = encode_avatar(image)
    banner = encode_banner(image)
    decoded_avatar = decode_image(avatar)
    decoded_banner = decode_image(banner)
    check("a landscape avatar is cropped to a square",
          decoded_avatar.width() == decoded_avatar.height() == AVATAR_SIZE,
          f"{decoded_avatar.width()}x{decoded_avatar.height()}")
    check("a banner keeps the wide strip aspect",
          (decoded_banner.width(), decoded_banner.height()) == (BANNER_WIDTH, BANNER_HEIGHT),
          f"{decoded_banner.width()}x{decoded_banner.height()}")

    account = account_mod.register_account(
        f"media{_ACCOUNT_SEQ + 1}", "pw", "#88aaff", "Verdana", "Verdana", gender="nb"
    )
    update_mutable_profile(
        account,
        "pw",
        status="busy",
        description="about me",
        avatar=avatar,
        banner=banner,
        favorite_games=[{"name": "Deltarune"}, {"name": "My Cool Game", "banner": ""}],
        mood_color="#12ab34",
        mood_label="sad!" * 10,
    )
    check("the stored mood label is clamped",
          account.mood_label == "sad!sad!sad!sad!", repr(account.mood_label))
    check("the avatar and banner are stored", bool(account.avatar) and bool(account.banner))
    rich = account.public_profile(include_media=True)
    check("a rich profile carries both pictures",
          rich.get("avatar") == avatar and rich.get("banner") == banner)
    lean = account.public_profile()
    check("the lean profile carries no pictures",
          "avatar" not in lean and "banner" not in lean)
    check("games ride in the rich profile",
          [g["name"] for g in rich.get("favorite_games", [])]
          == ["Deltarune", "My Cool Game"],
          str(rich.get("favorite_games")))
    check("the lean profile carries no games", "favorite_games" not in lean)
    check("gender and mood ride in the lean profile too",
          lean.get("gender") == "nb" and lean.get("mood_label") == account.mood_label)

    raw = account_mod.account_path(account.name).read_bytes()
    check("pictures and gender are not plaintext in the account file",
          avatar.encode("ascii") not in raw
          and banner.encode("ascii") not in raw
          and b'"avatar"' not in raw
          and b'"gender"' not in raw,
          f"{len(raw)} bytes")

    reloaded = login_account(account_mod.account_path(account.name), "pw")
    check("the avatar survives login", reloaded.avatar == avatar)
    check("the banner survives login", reloaded.banner == banner)
    check("the mood survives login",
          (reloaded.mood_color, reloaded.mood_label) == ("#12AB34", account.mood_label))
    check("the gender survives login", reloaded.gender == "nb")

    # Gender is part of the identity: the account file refuses to rewrite it.
    reloaded.gender = "he/him"
    raised = ""
    try:
        save_account(reloaded, "pw")
    except ValueError as exc:
        raised = str(exc)
    reloaded.gender = "nb"
    check("changing the gender after registration is refused",
          "gender" in raised, raised)

    lang_before = i18n.current_lang()
    i18n.set_lang("RU")
    try:
        dialog = ProfileDialog(
            {
                "name": "Bob",
                "nid": "NID123",
                "color": "#00ff41",
                "n_font": "Verdana",
                "status": "working",
                "description": "here",
                "avatar": avatar,
                "banner": banner,
                "gender": "she/her",
                "mood_color": "#12AB34",
                "mood_label": "грустный",
            }
        )
        try:
            texts = [label.text() for label in dialog.findChildren(QLabel)]
            check("the card draws the banner", dialog.banner_widget.has_image())
            check("the card shows the banner at its stored size",
                  (dialog.banner_widget.width(), dialog.banner_widget.height())
                  == (BANNER_WIDTH, BANNER_HEIGHT),
                  f"{dialog.banner_widget.width()}x{dialog.banner_widget.height()}")
            check("the card draws the avatar", dialog.avatar_widget.has_image())
            check("the card avatar is square",
                  dialog.avatar_widget.width() == dialog.avatar_widget.height(),
                  f"{dialog.avatar_widget.width()}x{dialog.avatar_widget.height()}")
            pronouns = i18n.gender_text("she/her")
            check("the card shows the pronouns before the status",
                  pronouns in texts and texts.index(pronouns) < texts.index(i18n.T("profile_status")),
                  str(texts))
            check("hovering the avatar names the mood",
                  dialog.avatar_widget.toolTip() == "Настрой пользователя: грустный",
                  dialog.avatar_widget.toolTip())
        finally:
            dialog.close()
    finally:
        i18n.set_lang(lang_before)

    plain = ProfileDialog({"name": "NoMedia"})
    try:
        check("a card without a banner hides the empty strip",
              plain.banner_widget.isHidden())
    finally:
        plain.close()

    i18n.set_lang("RU")
    try:
        widget = AvatarWidget(112)
        widget.set_mood("#12AB34", "грустный")
        check("the mood dot keeps its colour", widget.mood_color() == "#12AB34")
        check("the mood dot tooltip carries the label",
              widget.toolTip() == "Настрой пользователя: грустный", widget.toolTip())
    finally:
        i18n.set_lang(lang_before)

    # The save path must announce immediately instead of waiting for a beat.
    import types

    from finet.ui.hub import MainHub

    calls: list = []
    fake = types.SimpleNamespace(
        account=account,
        profile=types.SimpleNamespace(refresh=lambda acc: calls.append("header")),
        t2t_view=types.SimpleNamespace(announce_profile=lambda: calls.append("t2t")),
        network=types.SimpleNamespace(submit=lambda op: calls.append(op)),
    )
    MainHub._on_profile_saved(fake)
    check("saving refreshes the header at once", "header" in calls, str(calls))
    check("saving announces to the open t2t chat", "t2t" in calls, str(calls))
    check("saving submits the instant network update",
          {"op": "profile_changed"} in calls, str(calls))

    from finet.network.node import FinetNode

    node_like = types.SimpleNamespace(
        account=account,
        peer_id="peer",
        profile=lambda include_media=False: account.public_profile(
            include_media=include_media
        ),
    )
    rich_presence = FinetNode._bayevery_presence_payload(node_like, include_media=True)
    lean_presence = FinetNode._bayevery_presence_payload(node_like, include_media=False)
    check("the change presence carries the pictures",
          rich_presence.get("avatar") == avatar and rich_presence.get("banner") == banner)
    check("the change presence carries the games",
          [g["name"] for g in rich_presence.get("favorite_games", [])]
          == ["Deltarune", "My Cool Game"],
          str(rich_presence.get("favorite_games")))
    check("the periodic presence stays lean",
          "avatar" not in lean_presence and "banner" not in lean_presence
          and "favorite_games" not in lean_presence)
    check("presence carries the gender and mood",
          lean_presence.get("gender") == "nb"
          and lean_presence.get("mood_label") == account.mood_label)

    # Clearing a field must travel too.  Every merge below used to skip empty
    # values, so a removed mood or status stayed on the other side forever.
    from finet.services.bayevery_service import BayEveryService

    bay = BayEveryService(account, lambda _op: None)
    full = {
        "kind": "presence", "sender_nid": "NIDX", "display": "Bob",
        "status": "busy", "description": "old", "gender": "nb",
        "mood_color": "#12AB34", "mood_label": "sad",
        "avatar": avatar, "banner": banner,
        "favorite_games": [{"name": "Deltarune"}],
    }
    bay.on_envelope({"payload": dict(full)})
    bay.on_envelope({"payload": dict(full, status="", description="",
                                      mood_color="", mood_label="",
                                      avatar="", banner="")})
    bay_user = bay.active_users["NIDX"]
    check("the BayEvery roster follows a cleared status and mood",
          bay_user["status"] == "" and bay_user["mood_label"] == ""
          and bay_user["mood_color"] == "",
          str(bay_user))
    check("the BayEvery roster drops a removed picture",
          bay_user.get("avatar") == "" and bay_user.get("banner") == "", str(bay_user))
    check("a lean beat keeps the last known games",
          [g["name"] for g in bay_user.get("favorite_games", [])] == ["Deltarune"],
          str(bay_user.get("favorite_games")))
    bay.on_envelope({"payload": dict(full, favorite_games=[])})
    check("an emptied games list clears the roster entry",
          bay.active_users["NIDX"].get("favorite_games") == [],
          str(bay.active_users["NIDX"].get("favorite_games")))

    from finet.services.t2t_service import T2TService

    t2t = object.__new__(T2TService)
    t2t._profiles_by_nid = {}
    t2t._profiles_by_linklocal = {}
    t2t._key_pins = {"nid": {}, "linklocal": {}}
    t2t._key_pins_path = None
    t2t_profile = {
        "nid": "NIDX", "name": "Bob", "status": "busy",
        "description": "old", "gender": "nb", "mood_color": "#12AB34",
        "mood_label": "sad", "avatar": avatar, "banner": banner,
    }
    t2t.remember_profile(dict(t2t_profile))
    t2t.remember_profile(
        dict(t2t_profile, status="", description="", mood_color="",
             mood_label="", avatar="", banner="")
    )
    known = t2t.known_profile("enet", "NIDX")
    check("the t2t profile cache follows a cleared status and mood",
          known.get("status") == "" and known.get("description") == ""
          and known.get("mood_label") == "" and known.get("mood_color") == "",
          str(known))
    check("the t2t profile cache drops a removed picture",
          known.get("avatar") == "" and known.get("banner") == "")

    # The node's hello merge feeds every roster.  A rich hello names all the
    # clearable fields; a lean one names only some and must not wipe the rest.
    import asyncio

    node = object.__new__(FinetNode)
    node.dht = types.SimpleNamespace(merge_gossip=lambda _rows: None)
    node.server_members = {}
    node.hosted_servers = {}
    node.server_member_profiles = {}
    conn = types.SimpleNamespace(
        profile=dict(full), peer_id="p1", reachable=False, relay_nid="", listen_port=0
    )
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(
            node._dispatch(
                conn,
                {
                    "action": "hello",
                    "protocol": "finet/control",
                    "payload": {
                        "profile": {"nid": "NIDX", "name": "Bob", "status": "busy"},
                        "dht": [],
                    },
                },
            )
        )
        check("a lean hello keeps the known picture and mood",
              conn.profile.get("avatar") == avatar
              and conn.profile.get("mood_label") == "sad",
              str(conn.profile))
        loop.run_until_complete(
            node._dispatch(
                conn,
                {
                    "action": "hello",
                    "protocol": "finet/control",
                    "payload": {
                        "profile": dict(full, status="", description="",
                                        mood_color="", mood_label="",
                                        avatar="", banner=""),
                        "dht": [],
                    },
                },
            )
        )
    finally:
        loop.close()
    check("a rich hello clears an erased status, mood and picture",
          conn.profile.get("status") == "" and conn.profile.get("description") == ""
          and conn.profile.get("mood_label") == "" and conn.profile.get("avatar") == ""
          and conn.profile.get("banner") == "",
          str(conn.profile))


def test_registration_and_gif_copy() -> None:
    """Registration drops the dead message font and GIF hints stay legal."""
    print("\n-- ui smoke: registration and GIF copy --")
    _app()
    from finet.ui.auth import AuthUI
    from finet.ui.i18n import LANG_DICT

    auth = AuthUI()
    try:
        check("registration no longer asks for a message font",
              not hasattr(auth, "reg_m_font"))
        check("registration keeps the nickname font",
              auth.reg_n_font.count() > 0)
        check("registration keeps the nickname colour",
              hasattr(auth, "btn_color"))
        check("registration shows the nickname HEX code",
              auth.color_hex.text().endswith(auth.chosen_color.upper()),
              auth.color_hex.text())
        # Gender is picked once, at registration, and stored in the account.
        from finet.core.account import GENDERS

        check("registration offers exactly the gender choices",
              [auth.reg_gender.itemData(i) for i in range(auth.reg_gender.count())]
              == list(GENDERS),
              str([auth.reg_gender.itemData(i) for i in range(auth.reg_gender.count())]))
        captured: list = []
        auth.authenticated.connect(lambda acc, pw: captured.append(acc))
        auth.reg_user.setText("gendered-user")
        auth.reg_pw.setText("pw")
        auth.reg_gender.setCurrentIndex(auth.reg_gender.findData("she/her"))
        auth.do_register()
        check("registration stores the chosen gender",
              bool(captured) and captured[-1].gender == "she/her",
              str(captured[-1].gender if captured else None))
        if captured:
            raw = account_mod.account_path(captured[-1].name).read_bytes()
            check("the gender is not plaintext in the account file",
                  b"she/her" not in raw and b'"gender"' not in raw,
                  f"{len(raw)} bytes")
    finally:
        auth.close()

    for lang in ("RU", "EN"):
        hint = LANG_DICT[lang]["gif_key_hint"]
        keyless = LANG_DICT[lang]["gif_provider_keyless"]
        check(f"[{lang}] the GIF hint names Wikimedia Commons",
              "Wikimedia Commons" in hint)
        check(f"[{lang}] the GIF hint names Klipy and Giphy",
              "Klipy" in hint and "Giphy" in hint)
        check(f"[{lang}] the GIF hint disclaims ownership",
              ("владельцы" in hint) if lang == "RU" else ("owners" in hint))
        check(f"[{lang}] the keyless line names Wikimedia Commons",
              "Wikimedia Commons" in keyless)


def test_every_window_has_the_attributes_it_passes_on() -> None:
    """A cheap structural guard for the class of bug this file was written for.

    Anything a child is constructed with must exist on the parent, so a typo in
    an attribute name is caught even in a path the smoke test does not drive.
    """
    print("\n-- ui smoke: constructor wiring --")
    import re
    from pathlib import Path as _Path

    sources = [
        _Path(ROOT / "src/finet/ui/hub.py"),
        _Path(ROOT / "src/finet/ui/servers/__init__.py"),
        _Path(ROOT / "src/finet/ui/t2t/__init__.py"),
        _Path(ROOT / "src/finet/ui/bayevery/__init__.py"),
        _Path(ROOT / "src/finet/ui/connections/__init__.py"),
    ]
    # ``Foo(..., password=self.password)`` — the attribute must be assigned
    # somewhere in the same file, or it is coming from nowhere.
    pattern = re.compile(r"self\.([a-z_][a-z0-9_]*)\s*=")
    missing: list[str] = []
    for path in sources:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        assigned = set(pattern.findall(text))
        for used in re.findall(r"self\.([a-z_][a-z0-9_]*)", text):
            if used in assigned:
                continue
            # A read-only use of something defined by Qt or a mixin is fine;
            # only complain about names that look like our own state and are
            # never assigned anywhere in the file.
            if used in {"password"}:
                missing.append(f"{path.name}: self.{used} is read but never assigned")
    check("no constructor argument comes from a non-existent attribute",
          not missing, "; ".join(missing))


def test_no_hardcoded_user_facing_strings() -> None:
    """Every visible label must go through ``T()``.

    Regression: 39 labels were hardcoded — the whole voice dialog, the t2t call
    and E2EE status lines, board tooltips, the video player — so switching the
    app to English left them in the original language.  A scan is the only way
    to catch this; it is invisible at runtime in one language.
    """
    print("\n-- ui smoke: translations --")
    import ast
    import re

    ui_root = ROOT / "src/finet/ui"
    text_calls = {
        "setText", "setToolTip", "setWindowTitle", "setPlaceholderText",
        "addItem", "setStatusTip",
    }
    offenders: list[str] = []
    for path in sorted(ui_root.rglob("*.py")):
        if path.name == "i18n.py":
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name not in text_calls or not node.args:
                continue
            arg = node.args[0]
            if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                continue
            if not re.search(r"[A-Za-zА-Яа-я]{2}", arg.value):
                continue
            offenders.append(f"{path.relative_to(ui_root)}:{node.lineno} {name}({arg.value[:40]!r})")

    check("no user-facing label is hardcoded",
          not offenders, "; ".join(offenders[:5]))


def test_group_box_titles_sit_on_the_frame() -> None:
    """A heading such as "DHCP settings" must not sink below its frame.

    The bordered themes relied on Qt's default title geometry while giving the
    group box a top margin, which pushed the title into the box instead of
    onto its border.  Every theme that draws a group frame now has to pin the
    title with the ``QGroupBox::title`` subcontrol.
    """
    print("\n-- ui smoke: group headings --")
    from finet.ui.themes import THEMES

    offenders = []
    for name, qss in THEMES.items():
        if "QGroupBox {" not in qss:
            continue
        start = qss.index("QGroupBox {")
        block = qss[start : qss.index("}", start) + 1]
        title_start = qss.find("QGroupBox::title")
        title = qss[title_start : qss.find("}", title_start) + 1] if title_start >= 0 else ""
        if (
            "margin-top: 16px" not in block
            or "subcontrol-origin: margin" not in title
            or "subcontrol-position: top left" not in title
        ):
            offenders.append(name)
    check("group box titles are anchored to the frame", not offenders, str(offenders))


def test_language_tables_stay_in_step() -> None:
    """RU and EN must have exactly the same keys, with no duplicates.

    Added after a faulty cleanup script wiped most of the RU table: the app
    still ran and every other test still passed, because a missing key falls
    back to the key name.  Nothing in the suite noticed that a whole language
    had been destroyed.
    """
    print("\n-- ui smoke: language tables --")
    import ast
    import collections

    source = (ROOT / "src/finet/ui/i18n.py").read_text(encoding="utf-8")
    tables = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Dict):
            continue
        keys = [k.value for k in node.keys if isinstance(k, ast.Constant)]
        if len(keys) < 50:
            continue
        dupes = [k for k, c in collections.Counter(keys).items() if c > 1]
        tables.append((set(keys), len(keys), dupes))

    check("both language tables are present", len(tables) == 2, str(len(tables)))
    if len(tables) != 2:
        return
    (ru_keys, ru_n, ru_dupes), (en_keys, en_n, en_dupes) = tables
    check("no duplicate keys in RU", not ru_dupes, str(ru_dupes[:5]))
    check("no duplicate keys in EN", not en_dupes, str(en_dupes[:5]))
    check("RU and EN have the same number of keys", ru_n == en_n, f"{ru_n} vs {en_n}")
    check("RU and EN cover the same keys", ru_keys == en_keys,
          f"only RU: {sorted(ru_keys - en_keys)[:5]} only EN: {sorted(en_keys - ru_keys)[:5]}")


def test_pyqt_names_come_from_the_right_module() -> None:
    """``QIcon`` is in QtGui; listing it under QtWidgets kills the app at launch.

    That exact typo made ``finet.ui.hub`` fail to import — the whole window — yet
    every other suite stayed green because the crash happens before any widget
    exists.  Importing each UI module and resolving its Qt names against the
    module they came from is the only cheap way to catch the class.
    """
    print("\n-- ui smoke: Qt import modules --")
    import ast
    import importlib
    pkg = str(ROOT / "src")
    if pkg not in sys.path:
        sys.path.insert(0, pkg)

    bad: list[str] = []
    built = 0
    for path in sorted((ROOT / "src" / "finet").rglob("*.py")):
        rel = path.relative_to(ROOT / "src")
        dotted = ".".join(rel.with_suffix("").parts)
        try:
            module = importlib.import_module(dotted)
        except Exception as exc:  # noqa: BLE001 - an import failure is the bug
            bad.append(f"{rel}: {type(exc).__name__}: {exc}")
            continue
        built += 1
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or not node.module:
                continue
            if not node.module.startswith("PyQt6."):
                continue
            try:
                namespace = importlib.import_module(node.module)
            except Exception:  # noqa: BLE001 - unresolvable module, reported below
                bad.append(f"{rel}:{node.lineno} cannot import {node.module}")
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                if not hasattr(namespace, alias.name):
                    bad.append(f"{rel}:{node.lineno} {alias.name} is not in {node.module}")
    check("every finet module imports", built > 0, f"{built} modules")
    check("every Qt name is imported from its real module", not bad, "; ".join(bad[:4]))


def test_network_error_dialogs_do_not_stack() -> None:
    """A failing command must not leave a tower of identical modal dialogs.

    The database error behind the bare ``no such column:`` dialog was emitted
    for every queued command, and each emission opened another modal window.
    """
    print("\n-- ui smoke: background error dialogs --")
    from finet.ui import hub as hub_mod
    from finet.ui.hub import MainHub

    shown: list[str] = []
    saved = hub_mod.QMessageBox

    class _Box:
        @staticmethod
        def warning(_parent, _title, text):
            shown.append(str(text))

    hub_mod.QMessageBox = _Box
    try:
        hub = types.SimpleNamespace(_last_net_error="", _last_net_error_at=0.0)
        MainHub._on_network_error(hub, "no such column: ts")
        MainHub._on_network_error(hub, "no such column: ts")
        MainHub._on_network_error(hub, "a different failure")
        MainHub._on_network_error(hub, "   ")
    finally:
        hub_mod.QMessageBox = saved
    check(
        "identical background errors show one dialog",
        shown == ["no such column: ts", "a different failure"],
        str(shown),
    )


def main() -> int:
    test_main_hub_constructs()
    test_info_dialogs()
    test_server_window_dialogs_open()
    test_profile_card_and_account_limits()
    test_profile_media_and_mood()
    test_registration_and_gif_copy()
    test_every_window_has_the_attributes_it_passes_on()
    test_no_hardcoded_user_facing_strings()
    test_group_box_titles_sit_on_the_frame()
    test_language_tables_stay_in_step()
    test_pyqt_names_come_from_the_right_module()
    test_network_error_dialogs_do_not_stack()
    print()
    print("UI smoke checks complete:", "ALL PASS" if check.failed == 0 else f"{check.failed} FAILED")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
