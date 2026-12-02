"""Field demonstrations live in the voice channel — and the fixes stay fixed.

Covers the bug fixes of this round:
* a Field's demonstration can only be started or watched by ГЧ members, and
  the share roster goes only to them (plain rooms stay room-wide);
* a restored transcript keeps the channel of every line;
* the Field's create/rename/delete channel tools are on screen.

Run standalone:  python tests/test_demo_in_voice.py
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src")))

RESULTS: list[tuple[bool, str]] = []


def check(name: str, ok: bool) -> None:
    RESULTS.append((bool(ok), name))
    print(("  [ok] " if ok else "  [FAIL] ") + name)


class FakeConn:
    def __init__(self, peer_id: str = "peer") -> None:
        self.peer_id = peer_id
        self.sent: list = []

    async def send(self, packet) -> bool:
        self.sent.append(packet)
        return True


class FakeNode:
    def __init__(self, hosted) -> None:
        self.hosted_servers = hosted
        self.peer_id = "HOST"
        self.relayed: list = []
        self.peers: dict = {}
        self.on_packet = None

    async def relay_server(self, server_id, packet):
        self.relayed.append((server_id, packet))

    def get_peer(self, server_id, nid):
        return self.peers.get(nid)


def make_relay(hosted):
    from finet.services.screen_service import ScreenRelayHost

    node = FakeNode(hosted)
    relay = ScreenRelayHost(node)
    relay._peer_by_nid = lambda sid, nid: node.peers.get(nid)
    relay._send_quietly = lambda peer, packet: peer.send(packet)
    return relay, node


def test_gates() -> None:
    print("-- Field demos: ГЧ members only --")
    field_srv = {
        "field": {"creator": {"nid": "c"}},
        "config": {},
        "voice_members": {"alice": {"nid": "alice"}, "bob": {"nid": "bob"}},
    }
    plain_srv = {"config": {}, "voice_members": {"alice": {"nid": "alice"}}}

    from finet.services.screen_service import OP_DENIED, ScreenRelayHost

    check("a Field is voice-only", ScreenRelayHost._voice_only(field_srv))
    check("a plain room is not", not ScreenRelayHost._voice_only(plain_srv))
    check("alice is in the ГЧ", ScreenRelayHost._in_voice(field_srv, "alice"))
    check("mallory is not", not ScreenRelayHost._in_voice(field_srv, "mallory"))

    # _on_start: a non-participant cannot broadcast in a Field ...
    relay, node = make_relay({"s1": dict(field_srv)})
    conn = FakeConn()
    asyncio.run(relay._on_start(conn, "s1", {"kind": "screen"}, {"snpid": "s"}, "mallory"))
    denied = [p for p in conn.sent if (p.get("payload") or {}).get("op") == OP_DENIED]
    check("start refused outside the ГЧ", bool(denied)
          and denied[0]["payload"].get("reason") == "not-in-voice")

    relay, node = make_relay({"s1": dict(field_srv)})
    conn = FakeConn()
    asyncio.run(relay._on_start(conn, "s1", {"kind": "screen"}, {"snpid": "s"}, "alice"))
    denied = [p for p in conn.sent if (p.get("payload") or {}).get("op") == OP_DENIED]
    check("start allowed inside the ГЧ", not denied and bool(relay.shares("s1")))

    # ... but a plain room keeps its room-wide demo.
    relay, node = make_relay({"s1": dict(plain_srv)})
    conn = FakeConn()
    asyncio.run(relay._on_start(conn, "s1", {"kind": "screen"}, {"snpid": "s"}, "mallory"))
    denied = [p for p in conn.sent if (p.get("payload") or {}).get("op") == OP_DENIED]
    check("plain rooms are still room-wide", not denied and bool(relay.shares("s1")))

    # _on_watch: watching needs the ГЧ too.
    relay, node = make_relay({"s1": dict(field_srv, **{"voice_members": {"alice": {}}})})
    asyncio.run(relay._on_start(FakeConn(), "s1", {"kind": "screen"}, {"snpid": "s"}, "alice"))
    conn = FakeConn()
    node.peers = {"mallory": conn}
    asyncio.run(relay._on_watch("s1", {"target": "alice"}, {"snpid": "s"}, "mallory"))
    bad = [p for p in conn.sent if (p.get("payload") or {}).get("op") == OP_DENIED
           and (p.get("payload") or {}).get("reason") == "not-in-voice"]
    check("watch refused outside the ГЧ", bool(bad))

    relay, node = make_relay({"s1": dict(field_srv)})
    asyncio.run(relay._on_start(FakeConn(), "s1", {"kind": "screen"}, {"snpid": "s"}, "alice"))
    res = asyncio.run(relay.start_local_share("s1", "mallory", "M", "s", [], 0, None))
    check("local share refused outside the ГЧ",
          isinstance(res, dict) and res.get("reason") == "not-in-voice")
    res = asyncio.run(relay.start_local_share("s1", "alice", "A", "s", [], 0, None))
    check("local share allowed inside the ГЧ", res.get("nid") == "alice")

    # _broadcast_state: the roster goes to the ГЧ, not to the room.
    relay, node = make_relay({"s1": dict(field_srv)})
    asyncio.run(relay._on_start(FakeConn(), "s1", {"kind": "screen"}, {"snpid": "s"}, "alice"))
    in_voice = FakeConn("alice")
    outsider = FakeConn("mallory")
    node.peers = {"alice": in_voice, "mallory": outsider}
    asyncio.run(relay._broadcast_state("s1"))
    check("state reaches the ГЧ members", bool(in_voice.sent))
    check("state never reaches the room", not outsider.sent)

    relay, node = make_relay({"s2": dict(plain_srv)})
    asyncio.run(relay._on_start(FakeConn(), "s2", {"kind": "screen"}, {"snpid": "s"}, "z"))
    asyncio.run(relay._broadcast_state("s2"))
    check("plain rooms still relay to everyone", bool(node.relayed))


def test_history_channel() -> None:
    print("-- restored transcripts keep their channel --")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    from finet.ui.servers import _history_payload

    row = {
        "msg_id": "m1", "kind": "text", "body": "hello", "sender": "x", "ts": 1.0,
        "meta": {"nid": "n1", "chan": "voice-7"},
    }
    p = _history_payload("sid", row)
    check("the channel survives the database", p.get("chan") == "voice-7")
    row2 = {"msg_id": "m2", "kind": "text", "body": "hi", "sender": "x", "ts": 2.0, "meta": {}}
    check("old rows fall back to the default channel",
          _history_payload("sid", row2).get("chan") == "")


def test_field_buttons() -> None:
    print("-- the Field's channel tools are on screen --")
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__))))
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    try:
        import test_fields as tf
    except Exception:
        print("  [skip] test_fields helpers unavailable")
        return
    from finet.services.server_service import ServerService

    account = tf.make_account("gate-ui")
    net = tf.FakeNetwork()
    svc = ServerService(account, net.submit, current_port=lambda: 19431)
    record, key = tf.make_field(account, "Gate Field")
    server = svc.join_field(record, key)
    server["is_host"] = True
    win = tf.ServerWindow(server, account, net, svc, tf._StubBoards())
    try:
        check("create buttons are visible",
              not win.btn_add_chat.isHidden() and not win.btn_add_voice.isHidden())
        check("rename/delete buttons are visible",
              not win.btn_ren_chat.isHidden() and not win.btn_del_chat.isHidden()
              and not win.btn_ren_voice.isHidden() and not win.btn_del_voice.isHidden())
        check("edit buttons follow the selection",
              win.btn_ren_chat.isEnabled() and win.btn_del_chat.isEnabled())
    finally:
        try:
            win._info_timer.stop()
            win._conn_timer.stop()
        except Exception:
            pass
        win.close()
        win.deleteLater()
        app.processEvents()


def main() -> int:
    test_gates()
    test_history_channel()
    test_field_buttons()

    failed = [name for ok, name in RESULTS if not ok]
    print()
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED: " + "; ".join(failed))
        print("RESULT: FAIL")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
