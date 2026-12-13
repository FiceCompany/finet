"""Who is allowed to read what about a room, and how that line is built.

The requirement is a privacy one, not a cosmetic one: a guest who joins someone
else's server used to see the host's IPv4, IPv6, live connection state and
participant count in the room's status line.  None of that describes the room —
it describes the *host's machine*, and the host now decides whether even the FMS
code is shown.

Four things are pinned here:

  * the guest line carries the FMS code and nothing else, and disappears
    entirely when the host switches ``guests_see_fms`` off (or the code is not
    known yet — an empty ``FMS: `` label is not an answer);
  * the host line carries FMS, IPv4, IPv6, state and participant count, in the
    language the interface is using;
  * the switch really is in the admin panel and reaches the room's config;
  * the "Обновить" button re-queries the network instead of re-reading the local
    store, which is the difference between a fresh list and the same paper.

Read the caveat in ``test_fms_is_a_share_link_not_a_secret`` — hiding addresses
in the UI is a privacy boundary against the room window, not against a listener.
"""
from __future__ import annotations

import asyncio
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

account_mod.USERS_DIR = Path(tempfile.mkdtemp(prefix="finet-roles-users-"))

from finet.ui import screen_share as _ui_screen  # noqa: E402

_ui_screen.list_camera_indexes = lambda max_tried=4, qt_count=None: [0]
_ui_screen.system_audio_status = lambda: {"available": False}

from finet.ui.i18n import T, set_lang  # noqa: E402

CHECKS = 0
FAILURES = 0


def ok(label: str, condition: bool, detail: str = "") -> None:
    global CHECKS, FAILURES
    CHECKS += 1
    if condition:
        print(f"  [ok] {label}")
    else:
        FAILURES += 1
        print(f"  [FAIL] {label}" + (f" — {detail}" if detail else ""))


_APP = None


def app():
    global _APP
    from PyQt6.QtWidgets import QApplication

    if _APP is None:
        _APP = QApplication.instance() or QApplication(sys.argv)
    return _APP


def _no_modals() -> None:
    from PyQt6.QtWidgets import QMessageBox

    QMessageBox.information = staticmethod(lambda *a, **k: None)
    QMessageBox.warning = staticmethod(lambda *a, **k: None)
    QMessageBox.critical = staticmethod(lambda *a, **k: None)
    QMessageBox.question = staticmethod(
        lambda *a, **k: int(QMessageBox.StandardButton.Yes)
    )


class _Net:
    _loop = None

    def __init__(self):
        self.ops: list = []

    def submit(self, op):
        self.ops.append(op)


class _Boards:
    def handle_server_board(self, _payload):
        return None


_ACCOUNT_SEQ = 0


def _account(name: str = "roomer"):
    global _ACCOUNT_SEQ
    _ACCOUNT_SEQ += 1
    return account_mod.register_account(
        f"{name}{_ACCOUNT_SEQ}", "pw", "#88aaff", "Verdana", "Verdana"
    )


def _room(name: str = "Room"):
    """A hosted room, its window, and the network stub that records submits."""
    from finet.services.server_service import ServerService
    from finet.ui.servers import ServersView

    account = _account("host")
    network = _Net()
    service = ServerService(account, network.submit)
    server = service.create_server(name)
    view = ServersView(account, network, service, _Boards(), password="pw")
    view._pub_timer.stop()
    window = view._ensure_window(server["id"])
    window.server_data.update(
        {
            "join_code": "FMS-CODE-1",
            "ipv4": "198.51.100.7",
            "ipv6": "2001:db8::7",
            "members": {"NIDA": {"nid": "NIDA", "name": "A"}, "NIDB": {"nid": "NIDB", "name": "B"}},
        }
    )
    return view, window


# ── 1. the room status line, per role ────────────────────────────────────────
def test_room_info_line() -> None:
    print("\n-- what the host and a guest each read --")
    app()
    view, window = _room()
    info = window.server_info
    ok("the window is the host's own room", window.is_admin)

    set_lang("RU")
    window._refresh_server_info()
    host_line = info.text()
    for needle, key in (
        ("FMS: FMS-CODE-1", None),
        (T("info_ipv4"), "info_ipv4"),
        ("198.51.100.7", "ipv4 value"),
        (T("info_ipv6"), "info_ipv6"),
        ("2001:db8::7", "ipv6 value"),
        (T("info_state"), "info_state"),
        (T("state_hosting"), "hosting state"),
        (T("info_members"), "info_members"),
    ):
        ok(f"the host line carries {key or needle}", needle in host_line, host_line)
    ok("the host line counts the participants",
       host_line.rstrip().endswith(str(window._participant_count())),
       host_line)
    ok("the host is not shown a guest-restricted line",
       info.isVisibleTo(window))

    # A guest: the host's addresses and crowd size are nobody's business.
    window.is_admin = False
    window._refresh_server_info()
    guest_line = info.text()
    ok("a guest sees the FMS code", guest_line == "FMS: FMS-CODE-1", guest_line)
    for secret in ("198.51.100.7", "2001:db8::7", T("info_ipv4"), T("info_ipv6"),
                   T("info_state"), T("info_members")):
        ok(f"a guest is not shown {secret}", secret not in guest_line, guest_line)

    # The host can switch even the code off.
    window.server_data["config"] = dict(window.server_data.get("config") or {},
                                        guests_see_fms=False)
    window._refresh_server_info()
    ok("with the switch off a guest reads nothing", info.text() == "", info.text())
    ok("and the label is hidden rather than left as an empty strip",
       not info.isVisibleTo(window))

    window.server_data["config"] = dict(window.server_data["config"], guests_see_fms=True)
    window._refresh_server_info()
    ok("switching it back on restores the code", info.text() == "FMS: FMS-CODE-1",
       info.text())

    # A room whose code is not known yet must not show a dangling label.
    window.is_admin = False
    window.server_data["join_code"] = ""
    window._refresh_server_info()
    ok("no code, no line", info.text() == "" and not info.isVisibleTo(window),
       info.text())

    # The host's own line follows the language: these are captions, not memory.
    window.is_admin = True
    window.server_data["join_code"] = "FMS-CODE-1"
    set_lang("EN")
    window._refresh_server_info()
    en_line = info.text()
    ok("the host line is redrawn in English",
       T("info_ipv4") in en_line and T("info_members") in en_line, en_line)
    ok("the English line keeps the addresses",
       "198.51.100.7" in en_line and "2001:db8::7" in en_line, en_line)
    set_lang("RU")
    view.close()


# ── 2. the admin panel's switch reaches the room config ─────────────────────
def test_admin_panel_switch() -> None:
    print("\n-- the admin panel owns the switch --")
    app()
    from finet.ui.servers import AdminPanel

    view, window = _room("Configured")
    panel = AdminPanel(view.svc, window)
    ok("the panel defaults to showing guests the code",
       panel.guests_see_fms.isChecked(),
       str(window.server_data.get("config", {}).get("guests_see_fms")))
    panel.guests_see_fms.setChecked(False)
    panel._save()
    config = view.svc.current_data.get("config") or {}
    ok("saving the panel writes the choice into the room config",
       config.get("guests_see_fms") is False, str(config.get("guests_see_fms")))

    # The room reads its state back from the service, so the guest line must
    # follow the saved config rather than the last painted one.
    window.server_data["config"] = config
    window.is_admin = False
    window._refresh_server_info()
    ok("a guest of that room now sees nothing", window.server_info.text() == "",
       window.server_info.text())
    view.close()


# ── 3. the Fi.Servers refresh button really re-queries ─────────────────────
def test_public_refresh_button() -> None:
    print("\n-- the refresh button --")
    app()
    view, _window = _room("Refresh")
    button = view.btn_refresh_public
    ok("the button exists and is enabled", button.isEnabled(), button.text())
    # The caption is the account's language at build time; a switch has to reach
    # it like every other label in this view.
    set_lang("EN")
    view.retranslate()
    ok("its caption follows the language", button.text() == T("refresh"), button.text())
    set_lang("RU")

    view._refresh_public_servers()
    ops = view.network.ops
    forced = [o for o in ops if o.get("op") == "refresh_public_servers" and o.get("force") is True]
    ok("clicking it submits a forced refresh", bool(forced), str(ops[-1:]))
    ok("and the button goes dead while the round is running",
       not button.isEnabled())
    ok("the status line says so", view.public_status.text() == T("refreshing"),
       view.public_status.text())

    # The answer re-enables it and reports how many were found.
    view._on_public_servers([{"server_id": "a" * 32, "name": "One"},
                             {"server_id": "b" * 32, "name": "Two"}])
    ok("the answer re-enables the button", button.isEnabled())
    ok("the answer counts the servers",
       view.public_status.text() == T("public_servers_found", count=2),
       view.public_status.text())
    ok("both servers are listed", view.public_servers.count() == 2,
       str(view.public_servers.count()))

    # An empty answer must not read like an error and must not hang the button.
    view._refresh_public_servers()
    view._on_public_servers([])
    ok("an empty answer still re-enables the button", button.isEnabled())
    ok("an empty answer says none were found",
       view.public_status.text() == T("public_servers_found", count=0),
       view.public_status.text())

    # A peer that never answers must not leave the button dead forever.
    view._refresh_public_servers()
    view._end_public_refresh()
    ok("the safety timeout revives the button", button.isEnabled())
    ok("the safety timeout clears the waiting line",
       view.public_status.text() == "", view.public_status.text())

    # The periodic poll is the silent one: it re-reads, it does not force a
    # handshake round every five seconds.
    before = len([o for o in view.network.ops if o.get("op") == "refresh_public_servers"])
    view._pub_timer.timeout.emit()
    periodic = [o for o in view.network.ops
                if o.get("op") == "refresh_public_servers"][before:]
    ok("the timer also asks the network", bool(periodic), str(periodic))
    ok("the timer does not force a handshake round",
       all(not o.get("force") for o in periodic), str(periodic))

    set_lang("RU")

    # A public listing no longer carries the room key.  Clicking it must ask
    # for the invite code, otherwise the button is a dead end that looks like a
    # bug to the person using it.
    from unittest.mock import patch
    from PyQt6.QtWidgets import QInputDialog

    view._on_public_servers([{
        "server_id": "c" * 32,
        "name": "Locked",
        "invite_required": True,
        "host": "198.51.100.9",
        "port": 2345,
    }])
    view.public_servers.setCurrentRow(0)
    item = view.public_servers.item(0)
    ok("a locked public server is marked as needing a code",
       T("invite_badge") in item.text(), item.text())

    joined: list = []

    def fake_join(code, host="", port=0):
        joined.append((code, host, port))
        return {"id": "c" * 32}

    with patch.object(QInputDialog, "getText", return_value=("FMS-INVITE", True)), \
            patch.object(view.svc, "join_server", side_effect=fake_join):
        view._join_public_selected()
    ok("clicking asks for the invite code and joins with it",
       joined == [("FMS-INVITE", "198.51.100.9", 2345)], str(joined))

    joined.clear()
    with patch.object(QInputDialog, "getText", return_value=("", False)), \
            patch.object(view.svc, "join_server", side_effect=fake_join):
        view._join_public_selected()
    ok("cancelling the invite prompt does nothing", joined == [], str(joined))

    view.close()


def test_room_window_sizing() -> None:
    print("\n-- room windows open compact and can shrink --")
    app()
    view, window = _room("Sized")
    ok("the room does not start at a fixed desktop-sized 1000x700",
       window.width() <= 900 and window.height() <= 700,
       f"{window.width()}x{window.height()}")
    ok("the room has a resize grip", window.isSizeGripEnabled())
    window.resize(600, 500)
    app().processEvents()
    ok("the room can actually be made smaller",
       window.width() <= 620 and window.height() <= 620,
       f"{window.width()}x{window.height()}")
    window.close()
    view.close()


# ── 4. the network side of that button ──────────────────────────────────────
def test_node_refresh_round() -> None:
    print("\n-- what a forced refresh does on the wire --")
    from finet.network.node import FinetNode

    account = _account("booter")
    account.bootstrap_peers = ["198.51.100.7:9401"]
    node = FinetNode(account, port=0)
    node.hosted_servers["S1"] = {
        "id": "S1", "name": "Mine", "config": {"public": True},
        "host_peer": node.peer_id,
    }

    # A published room is never listed for its own owner.
    node._announce_public_servers()
    ok("a node never lists its own room", node.list_public_servers() == [],
       str(node.list_public_servers()))

    # Someone else's room on the same bootstrap is.
    fingerprint = node._bootstrap_fingerprint()
    node.dht.put("/finet/pub-srv/OTHER", {
        "server_id": "OTHER", "name": "Theirs", "host_nid": "not-my-nid",
        "bootstrap": fingerprint, "ts": time.time(),
    })
    node.dht.put("/finet/pub-srv/STRANGER", {
        "server_id": "STRANGER", "name": "Elsewhere", "host_nid": "other-nid",
        "bootstrap": "203.0.113.99:9401", "ts": time.time(),
    })
    # The default setup has no bootstrap at all; that room must still be seen.
    node.dht.put("/finet/pub-srv/GLOBAL", {
        "server_id": "GLOBAL", "name": "Default Setup", "host_nid": "global-nid",
        "bootstrap": "", "ts": time.time(),
    })
    # A room whose host stopped refreshing its record is gone, not "always on".
    node.dht.put("/finet/pub-srv/STALE", {
        "server_id": "STALE", "name": "Abandoned", "host_nid": "stale-nid",
        "bootstrap": fingerprint,
        "ts": time.time() - node.PUBLIC_SERVER_TTL - 60,
    })
    # A record dated far into the future must not outrank every refresh forever.
    node.dht.put("/finet/pub-srv/FUTURE", {
        "server_id": "FUTURE", "name": "From 2100", "host_nid": "future-nid",
        "bootstrap": fingerprint,
        "ts": time.time() + node.MEMBER_CLOCK_SKEW + 3600,
    })
    listed = [rec["server_id"] for rec in node.list_public_servers()]
    ok("another user's room on the same bootstrap is listed", "OTHER" in listed,
       str(listed))
    ok("a room from a different bootstrap group is not", "STRANGER" not in listed,
       str(listed))
    ok("a room with no bootstrap is listed (the default setup)", "GLOBAL" in listed,
       str(listed))
    ok("a room that stopped refreshing is not listed", "STALE" not in listed,
       str(listed))
    ok("a room dated far in the future is not listed", "FUTURE" not in listed,
       str(listed))
    ok("our own room is still not in there", "S1" not in listed, str(listed))

    # The refresh must actually re-query: re-announce, wake the bootstrap probe
    # and then read the list.
    async def _round() -> list:
        broadcasts: list = []

        async def _stub(packet):
            broadcasts.append(packet)
            return []

        node.broadcast = _stub
        node._bootstrap_wake.clear()
        before = float(
            (node.dht.get(f"/finet/pub-srv/S1") or {}).get("ts") or 0.0
        )
        time.sleep(0.01)
        result = await node.refresh_public_servers()
        after = float((node.dht.get(f"/finet/pub-srv/S1") or {}).get("ts") or 0.0)
        return [broadcasts, node._bootstrap_wake.is_set(), before, after, result]

    broadcasts, woke, before, after, result = asyncio.run(_round())
    ok("the refresh wakes the bootstrap probe", woke)
    ok("the refresh sends a hello round", bool(broadcasts), str(len(broadcasts)))
    ok("our own room is republished with a fresh timestamp", after > before,
       f"{before} -> {after}")
    ids = [rec["server_id"] for rec in result]
    ok("the returned list comes from the network, not from the old paper",
       "OTHER" in ids and "S1" not in ids, str(ids))


def test_fms_is_a_share_link_not_a_secret() -> None:
    """State exactly what hiding the addresses buys, by decoding the code.

    The FMS line is deliberately left visible to a guest: without it they cannot
    join.  It is base64 of ``server_id|host_peer|room_key|ipv6|ipv4|port``, so a
    guest who reads it already holds the host's addresses and the room key.  A
    test that claimed the guest restriction hid those from *them* would let
    somebody ship a false promise, so the round trip is asserted here.
    """
    print("\n-- the honest limit of hiding the addresses --")
    from finet.network.protocols import server as srv_proto

    sid = "c" * 32
    values = (sid, "peer-host-1", "room-key-secret", "2001:db8::7", "198.51.100.7", 9401)
    code = srv_proto.make_join_code(*values)
    ok("the code is what the guest is shown", code.startswith("FMS"), code[:12])
    ok("decoding it returns the room id, host peer and room key",
       srv_proto.parse_join_code(code)[:3] == values[:3], str(srv_proto.parse_join_code(code)[:3]))
    ok("and the host's addresses and port travel inside it",
       srv_proto.parse_join_code(code)[3:] == values[3:], str(srv_proto.parse_join_code(code)[3:]))
    ok("a code with too few fields is refused, not half-trusted",
       _raises(lambda: srv_proto.parse_join_code("FMS" + "aGk")), "accepted")


def _raises(fn) -> bool:
    try:
        fn()
    except ValueError:
        return True
    return False


# ── 5. status tokens on the Network tab ─────────────────────────────────────
def test_state_word() -> None:
    print("\n-- wire tokens to captions --")
    from finet.ui.i18n import LANG_DICT
    from finet.ui.network_settings import NetworkSettingsTab

    word = NetworkSettingsTab._state_word
    ok("an empty state stays a dash", word("") == "—", word(""))
    ok("a hyphenated token becomes an underscore key",
       word("no-routers") == T("state_no_routers"), word("no-routers"))
    ok("and the caption is resolved, not the key",
       word("no-routers") != "state_no_routers", word("no-routers"))

    # The full set the network layer can put on the wire: a token without a
    # caption shows up on the Network tab as "state_error", which is the exact
    # bug class the rest of the translations keep re-introducing.
    emitted = (
        "connected", "connecting", "searching", "no-routers", "stopped", "error",
        "pending", "idle", "failed", "disabled", "off", "unconfigured",
        "unavailable", "mapped", "invalid",
    )
    for token in emitted:
        key = f"state_{token.replace('-', '_')}"
        got = word(token)
        ok(f"[{token}] has a caption in both languages",
           key in LANG_DICT["RU"] and key in LANG_DICT["EN"], key)
        ok(f"[{token}] renders that caption", got == T(key) and got != key, got)
    ru_text = word("connected")
    set_lang("EN")
    ok("one token, two different words", word("connected") != ru_text,
       f"{ru_text!r} / {word('connected')!r}")
    set_lang("RU")


def main() -> int:
    app()
    _no_modals()
    test_room_info_line()
    test_admin_panel_switch()
    test_public_refresh_button()
    test_room_window_sizing()
    test_node_refresh_round()
    test_fms_is_a_share_link_not_a_secret()
    test_state_word()
    print()
    print(f"{CHECKS - FAILURES}/{CHECKS} checks passed")
    print("RESULT: " + ("FAIL" if FAILURES else "PASS"))
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
