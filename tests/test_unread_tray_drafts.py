"""Unread badges, tray balloons and unfinished lines (Fi.Net 1.3).

Three things a user judges as "the app lost my chat":

* a message that arrived while no window was open is invisible on restart — so
  every conversation carries a stored unread counter and the lists show it;
* a half-typed line thrown away when the window closes or the app quits;
* a notification that steals focus, or plays a sound somewhere the user never
  asked for one.  Sounds belong to private chats only; rooms and BayEvery get a
  silent tray balloon at most.

The views are the real ones, driven through the real ``NetworkThread`` signal
names; only the network itself is a double that records submitted commands.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

import finet.core.account as account_mod  # noqa: E402

account_mod.USERS_DIR = Path(tempfile.mkdtemp(prefix="finet-unread-users-"))

from PyQt6.QtCore import QObject, pyqtSignal  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from finet.services.server_service import ServerService  # noqa: E402
from finet.ui.servers import ServersView  # noqa: E402

checks: list[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


_APP = None


def _app():
    global _APP
    if _APP is None:
        _APP = QApplication.instance() or QApplication(sys.argv)
    return _APP


_SEQ = 0


def _account() -> account_mod.Account:
    global _SEQ
    _SEQ += 1
    return account_mod.register_account(
        f"unread{_SEQ}", "pw", "#88aaff", "Verdana", "Verdana"
    )


class FakeNet(QObject):
    """The signals the views connect to, and a log of submitted commands."""

    public_servers_changed = pyqtSignal(list)
    server_upload_progress = pyqtSignal(dict)
    screen_track_ready = pyqtSignal(str, str, object)
    chat_states_ready = pyqtSignal(list)
    chat_unread_changed = pyqtSignal(str, int)

    def __init__(self) -> None:
        super().__init__()
        self.ops: list[dict] = []
        # Every view gates its database commands on the loop existing, so the
        # sentinel is what lets this suite see them.  Nothing here may drive the
        # loop for real; a path that did would fail loudly on a bare object.
        self._loop = object()
        self.node = None
        self.db = None

    def submit(self, op: dict) -> None:
        self.ops.append(op)

    def of(self, name: str) -> list[dict]:
        return [op for op in self.ops if op.get("op") == name]


class _Boards:
    def handle_server_board(self, _payload):
        return None


def _room():
    """A real service, view and one open room window."""
    account = _account()
    net = FakeNet()
    svc = ServerService(account, net.submit)
    server = svc.create_server("Room")
    view = ServersView(account, net, svc, _Boards(), password="pw")
    return account, net, svc, view, server["id"]


def _msg_packet(sid: str, *, nid: str, body: str = "hi") -> dict:
    from finet.services.server_service import PROTOCOL_SERVER

    return {
        "protocol": PROTOCOL_SERVER,
        "action": "msg",
        "payload": {
            "server_id": sid,
            "sender": "Alice",
            "sender_nid": nid,
            "body": body,
        },
    }


def test_room_unread() -> None:
    print("\n-- rooms: unread counting --")
    _app()
    account, net, svc, view, sid = _room()

    check("a room's chat id is namespaced", svc.room_chat_id(sid) == f"server:{sid}")

    svc.handle_packet("peer-1", _msg_packet(sid, nid="NIDALICE"))
    bumps = net.of("bump_unread")
    check("a line in a room nobody looks at counts as unread", len(bumps) == 1, str(bumps))
    check("the count is stored under the room chat id",
          bumps and bumps[0]["chat_id"] == f"server:{sid}", str(bumps))

    net.ops.clear()
    svc.handle_packet("peer-1", _msg_packet(sid, nid=account.nid))
    check("our own echoed line stays read", net.of("bump_unread") == [], str(net.ops))

    net.ops.clear()
    svc.foreground_room = sid
    svc.handle_packet("peer-1", _msg_packet(sid, nid="NIDALICE"))
    check("the room on screen is being read, not counted",
          svc.foreground_room == sid and net.of("bump_unread") == [], str(net.ops))
    svc.foreground_room = ""

    net.chat_unread_changed.emit(f"server:{sid}", 3)
    check("the live signal moves the badge", view._unread.get(sid) == 3, str(view._unread))
    check("the room list shows the count", "\u25cf3" in view.servers.item(0).text(),
          view.servers.item(0).text())
    net.chat_unread_changed.emit("enet:whoever", 5)
    check("a private-chat count does not badge a room",
          view._unread.get(sid) == 3 and len(view._unread) == 1, str(view._unread))

    net.ops.clear()
    view.mark_room_read(sid)
    reads = net.of("mark_read")
    check("opening a room marks it read in the database",
          reads and reads[-1]["chat_id"] == f"server:{sid}", str(reads))
    check("reading a room clears the badge", view._unread.get(sid) is None, str(view._unread))
    check("and the list stops showing it", "\u25cf" not in view.servers.item(0).text(),
          view.servers.item(0).text())

    # A restart hands the stored rows over once, in the same start-up pass as
    # the saved rooms; the badge has to come back from that.
    view.on_chat_states([
        {"chat_id": f"server:{sid}", "unread": 2, "draft": ""},
        {"chat_id": "enet:other", "unread": 9, "draft": "not a room"},
    ])
    check("a stored room badge is restored", view._unread.get(sid) == 2, str(view._unread))
    check("a private chat row never enters the room badges",
          "other" not in view._unread and "enet:other" not in view._unread, str(view._unread))
    check("the restored count is drawn", "\u25cf2" in view.servers.item(0).text(),
          view.servers.item(0).text())
    view.close()


def test_room_drafts() -> None:
    print("\n-- rooms: unfinished lines --")
    _app()
    account, net, svc, view, sid = _room()
    window = view._ensure_window(sid)
    check("the room window built", window is not None)
    if window is None:
        return

    window.input.setText("writing ab")
    window._save_draft()
    saves = net.of("save_chat_state")
    check("a paused line is stored under the room",
          saves and saves[-1]["chat_id"] == f"server:{sid}"
          and saves[-1]["draft"] == "writing ab", str(saves))

    net.ops.clear()
    window.load_draft("back from the restart")
    check("the stored line is put back", window.input.text() == "back from the restart",
          window.input.text())
    check("restoring a draft does not re-save it", net.of("save_chat_state") == [],
          str(net.ops))

    # A window built for the first time after a restart gets its line from the
    # stored rows, without the user typing anything.
    account2 = _account()
    net2 = FakeNet()
    svc2 = ServerService(account2, net2.submit)
    room2 = svc2.create_server("Second")["id"]
    view2 = ServersView(account2, net2, svc2, _Boards(), password="pw")
    view2.on_chat_states([{"chat_id": f"server:{room2}", "unread": 0, "draft": "typed earlier"}])
    window2 = view2._ensure_window(room2)
    check("the room reopens with its unfinished line",
          window2 is not None and window2.input.text() == "typed earlier",
          window2.input.text() if window2 else "")
    check("restoring on open writes nothing back", net2.of("save_chat_state") == [],
          str(net2.ops))

    window2.input.setText("typing again")
    view2.flush_drafts()
    flushed = net2.of("save_chat_state")
    check("quitting flushes what is being typed",
          flushed and flushed[-1]["draft"] == "typing again", str(flushed))
    net2.ops.clear()
    window2.close()
    closed = net2.of("save_chat_state")
    check("closing the room window saves its line too",
          closed and closed[-1]["draft"] == "typing again", str(closed))
    view.close()
    view2.close()


def test_room_foreground_follows_the_window() -> None:
    print("\n-- rooms: which window is in front --")
    _app()
    account, net, svc, view, sid = _room()
    window = view._ensure_window(sid)
    if window is None:
        check("the room window built", False)
        return
    check("the window reports its room", window.sid == sid, window.sid)

    view._on_room_foreground(sid)
    check("the service learns the room in front", svc.foreground_room == sid,
          svc.foreground_room)
    view._on_room_foreground("")
    check("and forgets it when the window loses focus", svc.foreground_room == "",
          svc.foreground_room)

    seen: list[str] = []
    # Offscreen Qt never reports an active window, so the two states the report
    # depends on are pinned here: this is what decides whether a room badges.
    window.show()
    window.isActiveWindow = lambda: True  # type: ignore[method-assign]
    window.foreground_changed.connect(seen.append)
    window._report_foreground()
    check("an active, visible window announces its room", seen == [sid], str(seen))
    check("and the room stops counting while it is on screen",
          svc.foreground_room == sid, svc.foreground_room)

    seen.clear()
    window.isVisible = lambda: False  # type: ignore[method-assign]
    window._report_foreground()
    check("a hidden window gives up the foreground", seen == [""], str(seen))

    seen.clear()
    window.isVisible = lambda: True  # type: ignore[method-assign]
    window.close()
    check("closing the window clears the foreground", seen == [""], str(seen))
    check("so later lines in it count as unread again", svc.foreground_room == "",
          svc.foreground_room)
    view.close()


def test_t2t_badges_and_drafts() -> None:
    print("\n-- private chats: badges, notices and drafts --")
    _app()
    from finet.services.t2t_service import T2TService
    from finet.ui.t2t import T2TView

    account = _account()
    net = FakeNet()
    svc = T2TService(account, net.submit, None)
    view = T2TView(account, net, svc)
    cid = svc.contact_id("enet", "NIDALICE", "")
    view._add_contact_ui("enet", {"nid": "NIDALICE", "name": "Alice"}, "peer-1", persist=False)
    item = view.list_enet.item(0)
    check("the contact is listed", item is not None and "Alice" in item.text(),
          item.text() if item else "")

    notices: list[tuple[str, str]] = []
    view.message_notice.connect(lambda who, text: notices.append((who, text)))

    def _fake_handle(_peer_id, _packet):
        return {
            "kind": "msg",
            "payload": {"text": "are you there", "id": "m1", "ts": 1.0},
            "sender": {"nid": "NIDALICE", "name": "Alice", "color": "#fff", "n_font": "Verdana"},
            "transport": "",
        }

    svc.handle_packet = _fake_handle  # type: ignore[method-assign]
    view.current_contact_id = ""
    view.on_packet("peer-1", {"action": "msg"})
    bumps = net.of("bump_unread")
    check("a line nobody saw counts as unread",
          bumps and bumps[-1]["chat_id"] == cid, str(bumps))
    check("the tray hears about it", notices == [("Alice", "are you there")], str(notices))
    net.chat_unread_changed.emit(cid, 1)
    check("the contact row carries the count",
          "\u25cf1" in view.list_enet.item(0).text(), view.list_enet.item(0).text())

    # Reading it — opening the chat — clears the counter on screen and on disk.
    net.ops.clear()
    view.current_contact_id = cid
    view.show()
    view.mark_current_read()
    check("opening the chat marks it read",
          net.of("mark_read") and net.of("mark_read")[-1]["chat_id"] == cid, str(net.ops))
    check("and the badge disappears", "\u25cf" not in view.list_enet.item(0).text(),
          view.list_enet.item(0).text())

    # Offscreen Qt never reports an active window; the reader test depends on
    # it, so activation is pinned to prove a chat being looked at stays read.
    view.isActiveWindow = lambda: True  # type: ignore[method-assign]
    check("a chat on screen in a focused window has a reader",
          view._reader_present(cid), cid)
    net.ops.clear()
    notices.clear()
    view.on_packet("peer-1", {"action": "msg"})
    check("a chat that is on screen does not badge itself",
          net.of("bump_unread") == [] and notices == [], f"{net.ops}/{notices}")

    view.input.setText("half a sentence")
    view._save_draft()
    saves = net.of("save_chat_state")
    check("the unfinished line is stored",
          saves and saves[-1]["chat_id"] == cid and saves[-1]["draft"] == "half a sentence",
          str(saves))
    net.ops.clear()
    view.on_chat_states([{"chat_id": cid, "unread": 0, "draft": "came back to this"}])
    view.current_contact_id = cid
    view._restore_draft(cid)
    check("the line is there again after a restart",
          view.input.text() == "came back to this", view.input.text())
    check("restoring does not write it back", net.of("save_chat_state") == [], str(net.ops))
    net.ops.clear()
    view.flush_draft()
    check("quitting flushes the private chat draft",
          net.of("save_chat_state") != [], str(net.ops))
    view.close()


def test_tray_balloon() -> None:
    print("\n-- tray: a balloon, not a stolen focus --")
    _app()
    import types

    from finet.ui.hub import MainHub
    from finet.ui.i18n import T

    shown: list = []

    class _Tray:
        def showMessage(self, title, body, icon, ms):
            shown.append((title, body, icon, ms))

    raised: list = []
    hub = types.SimpleNamespace(
        _tray=_Tray(),
        window=lambda: types.SimpleNamespace(
            showNormal=lambda: raised.append("show"),
            raise_=lambda: raised.append("raise"),
            activateWindow=lambda: raised.append("activate"),
        ),
    )
    MainHub._notify_tray(hub, "Alice", "are you there")
    check("the balloon uses the one-line Fi.Net format",
          shown
          and shown[0][0] == T("notify_from_message", who="Alice")
          and shown[0][1] == "are you there"
          and shown[0][3] <= 3000,
          str(shown))
    check("a balloon never raises the window", raised == [], str(raised))
    toast = getattr(hub, "_toast", None)
    check("the in-app card is the same one-line notice",
          toast is not None
          and toast.text_label.text() == T("notify_from_message", who="Alice"),
          toast.text_label.text() if toast is not None else "no card")
    check("the card disappears quickly",
          toast is not None and 0 < toast._hide_timer.interval() <= 3000,
          str(toast._hide_timer.interval()) if toast is not None else "no card")

    shown.clear()
    hub._tray = None
    MainHub._notify_tray(hub, "Alice", "no tray here")
    check("a platform without a tray drops the notice instead of raising",
          shown == [], str(shown))
    check("the in-app card still shows without a tray",
          toast is not None and "Alice" in toast.text_label.text(),
          toast.text_label.text() if toast is not None else "no card")

    class _Boom:
        def showMessage(self, *_a):
            raise RuntimeError("no notification server")

    hub._tray = _Boom()
    raised = ""
    try:
        MainHub._notify_tray(hub, "Alice", "broken tray")
    except Exception as exc:
        raised = f"{type(exc).__name__}: {exc}"
    check("a failing tray does not break the message path", raised == "", raised)
    if toast is not None:
        toast.close()
        toast.deleteLater()

    from finet.ui import i18n

    for lang in ("RU", "EN"):
        i18n.set_lang(lang)
        check(f"[{lang}] the tray menu is translated",
              bool(i18n.T("tray_open")) and bool(i18n.T("tray_quit"))
              and not i18n.T("tray_open").startswith("tray_"),
              f"{i18n.T('tray_open')}/{i18n.T('tray_quit')}")
    i18n.set_lang("EN")


def test_tray_menu_builds_on_a_platform_that_has_a_tray() -> None:
    """The start-up crash: the menu was parented to the tray object itself.

    ``QMenu(tray)`` is refused by PyQt6 — a QSystemTrayIcon is a QObject, not a
    QWidget — and because offscreen Qt reports no tray, every other check here
    faked the tray and never ran the building code.  On Windows that meant
    "Failed to initialize main window" instead of a login.
    """
    print("\n-- tray: building the menu for real --")
    _app()
    import types

    from PyQt6.QtWidgets import QWidget
    from finet.ui import hub as hub_mod
    from finet.ui import i18n
    from finet.ui.hub import MainHub

    real_tray = hub_mod.QSystemTrayIcon

    class _Tray(real_tray):  # type: ignore[misc, valid-type]
        @staticmethod
        def isSystemTrayAvailable() -> bool:
            return True

        def show(self) -> None:  # no icon actually joins the shell
            pass

    hub_mod.QSystemTrayIcon = _Tray
    try:
        host = QWidget()
        host.account = types.SimpleNamespace(name="Alice")
        host._show_from_tray = lambda: None
        host._on_tray_activated = lambda reason: None
        host._copy_nid_from_tray = lambda: None
        host._toggle_notifications_from_tray = lambda enabled: None
        host._quit_from_tray = lambda: None
        raised = ""
        tray = None
        try:
            tray = MainHub._make_tray(host)
        except Exception as exc:
            raised = f"{type(exc).__name__}: {exc}"
        check("a machine with a tray gets one without breaking start-up",
              raised == "" and tray is not None, raised)
        menu = tray.contextMenu() if tray is not None else None
        labels = [a.text() for a in menu.actions() if a.text()] if menu else []
        check("the menu offers open and quit",
              i18n.T("tray_open") in labels and i18n.T("tray_quit") in labels,
              str(labels))
        check("the menu is owned by a widget, so it outlives the call",
              menu is not None and isinstance(menu.parent(), QWidget),
              type(menu.parent()).__name__ if menu else "no menu")
    finally:
        hub_mod.QSystemTrayIcon = real_tray


def test_sounds_stay_in_private_chats() -> None:
    """The standing rule: notification sounds exist only for t2t calls and chats."""
    print("\n-- scope: sounds belong to t2t only --")
    ui_root = ROOT / "src" / "finet" / "ui"
    shared_player = Path("widgets") / "audio.py"
    offenders = [
        str(path.relative_to(ui_root))
        for path in sorted(ui_root.rglob("*.py"))
        if "QSoundEffect" in path.read_text(encoding="utf-8")
        and path.parent.name != "t2t"
        and path.relative_to(ui_root) != shared_player
    ]
    check("no sound is played outside the private chats", not offenders, str(offenders))

    services = [
        path.name
        for path in sorted((ROOT / "src" / "finet" / "services").glob("*.py"))
        if "QSoundEffect" in path.read_text(encoding="utf-8")
    ]
    check("no service plays a sound of its own", services == [], str(services))


def main() -> int:
    test_room_unread()
    test_room_drafts()
    test_room_foreground_follows_the_window()
    test_t2t_badges_and_drafts()
    test_tray_balloon()
    test_tray_menu_builds_on_a_platform_that_has_a_tray()
    test_sounds_stay_in_private_chats()

    print()
    passed = sum(1 for _l, p in checks if p)
    print(f"{passed}/{len(checks)} checks passed")
    print("RESULT:", "PASS" if passed == len(checks) else "FAIL")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
