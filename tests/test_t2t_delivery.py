"""Fi.t2t delivery: two real chat views, real keys, real encryption.

"t2t does not work" had three causes, each invisible to tests that seeded both
profiles by hand:

* a keyless description of a contact (a LAN announce, a typed-in nID, a search
  stub) *replaced* the stored profile, erasing the encryption key — after
  which every send failed with "recipient encryption key is unavailable";
* a message written before the key arrived was simply refused;
* the key handshake was answered once per session, so a peer who restarted
  never received our key again and could not write to us.

The views here are the real ``T2TView`` and ``T2TService``; only the network is
replaced by a wire that hands each submitted packet to the other view.  The
last section repeats the essentials over two real TCP nodes.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from typing import Dict, List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from test_services_all import make_account, wait_for  # noqa: E402
from finet.core.e2ee import encrypt_json, public_key_b64  # noqa: E402
from finet.network.node import FinetNode  # noqa: E402
from finet.network.protocols import t2t as t2t_proto  # noqa: E402
from finet.services.t2t_service import T2TService  # noqa: E402
from finet.ui.i18n import T  # noqa: E402
from finet.ui.t2t import T2TView  # noqa: E402

checks: List[tuple] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


class Wire:
    """Delivers what one view submits to the view it is addressed to."""

    def __init__(self) -> None:
        self.by_nid: Dict[str, "T2TView"] = {}
        self.queue: list = []
        self.sent: List[dict] = []

    def attach(self, view: "T2TView") -> None:
        self.by_nid[view.account.nid] = view

    def pump(self) -> int:
        delivered = 0
        while self.queue:
            sender_nid, op = self.queue.pop(0)
            target = self.by_nid.get(op.get("nid") or "")
            if target is None:
                continue
            target.on_packet(f"peer-{sender_nid[:8]}", op["packet"])
            delivered += 1
        return delivered


class WireNet:
    """The parts of NetworkThread a chat view uses."""

    def __init__(self, wire: Wire, nid: str) -> None:
        self.wire = wire
        self.nid = nid
        self._loop = None
        self.node = None
        self.db = None
        self.ops: List[dict] = []

    def submit(self, op: dict) -> None:
        self.ops.append(op)
        if op.get("op") == "send_nid":
            self.wire.sent.append(op["packet"])
            self.wire.queue.append((self.nid, op))


def make_view(wire: Wire, name: str, account=None, priv=None, pins_path=None):
    if account is None:
        account, priv = make_account(name)
    net = WireNet(wire, account.nid)
    svc = T2TService(account, net.submit, None, private_material=priv, key_pins_path=pins_path)
    view = T2TView(account, net, svc)
    wire.attach(view)
    return view, account, priv


def last_text(view: "T2TView") -> str:
    return view.chat.toPlainText().strip().splitlines()[-1] if view.chat.toPlainText().strip() else ""


def test_handshake_and_queue() -> None:
    print("\n-- t2t: key exchange, queue and delivery --")
    with tempfile.TemporaryDirectory() as tmp:
        pins = Path(tmp) / "bob-keys.json"
        _handshake_and_queue(pins)


def _handshake_and_queue(pins: Path) -> None:
    wire = Wire()
    alice, acc_a, _ = make_view(wire, "ALICE")
    bob, acc_b, priv_b = make_view(wire, "BOB", pins_path=pins)

    # Alice looks Bob up by nID and writes immediately — before any answer.
    alice.search.setText(acc_b.nid)
    alice._find()
    check("looking someone up asks for their key", any(
        p.get("action") == "presence" and (p.get("payload") or {}).get("to_nid") == acc_b.nid
        for p in wire.sent))
    alice.input.setText("hello before the key")
    alice._send()
    check("a message without the key is queued, not refused",
          alice.svc.pending_count("enet", acc_b.nid) == 1)
    chat_text = alice.chat.toPlainText()
    cid = alice.svc.contact_id("enet", acc_b.nid)
    peer_label = alice._contact_name(cid)
    check(
        "it is shown as waiting",
        T("t2t_offline_notice", name=peer_label) in chat_text
        or T("t2t_waiting_key", name=peer_label) in chat_text
        or "⏳" in chat_text,
        chat_text[-120:],
    )

    wire.pump()
    wire.pump()
    check("Bob learnt Alice's key from her hello", bob.svc.has_key("enet", acc_a.nid))
    check("Alice learnt Bob's key from his reply", alice.svc.has_key("enet", acc_b.nid))
    check("the queued message went out by itself", alice.svc.pending_count("enet", acc_b.nid) == 0)
    check("Bob received it decrypted", "hello before the key" in bob.chat.toPlainText(),
          bob.chat.toPlainText()[-120:])
    replies = [p for p in wire.sent if p.get("action") == "presence" and (p.get("payload") or {}).get("reply")]
    check("the answer is marked as a reply", len(replies) >= 1)
    before = len(wire.sent)
    wire.pump()
    check("replies are not answered (no ping-pong)", len(wire.sent) == before)

    # A keyless description of Bob — what LAN discovery reports — must not
    # erase the key.
    alice.on_peer({"mode": "locals", "linklocal": acc_b.linklocal, "nid": acc_b.nid,
                   "name": "BOB", "host": "10.0.0.7", "port": 9400, "peer_key": "x"})
    check("a LAN announce without a key keeps Bob's key", alice.svc.has_key("enet", acc_b.nid))
    stored = alice._contacts["enet"].get(alice.svc.contact_id("enet", acc_b.nid)) or {}
    check("the contact list keeps the key too", bool(stored.get("ecdh_pub")))
    saves = [op for op in alice.network.ops if op.get("op") == "save_contact"
             and (op["contact"].get("nid") == acc_b.nid)]
    check("the saved contact carries the key", bool(saves) and bool(saves[-1]["contact"]["profile_json"].get("ecdh_pub")))

    alice.input.setText("second")
    alice._send()
    wire.pump()
    check("sending still works afterwards", "second" in bob.chat.toPlainText())

    # Bob answers: the chat runs both ways.
    bob.current_mode, bob.current_target = "enet", acc_a.nid
    bob.current_contact_id = bob.svc.contact_id("enet", acc_a.nid)
    bob.input.setText("hi Alice")
    bob._send()
    wire.pump()
    check("the reply reaches Alice", "hi Alice" in alice.chat.toPlainText())

    # What was drawn live is not drawn again from history.
    cid = alice.svc.contact_id("enet", acc_b.nid)
    check("live messages are remembered as rendered", len(alice._rendered_ids.get(cid, set())) >= 3,
          str(len(alice._rendered_ids.get(cid, set()))))

    # Bob restarts: the trust-on-first-use pin survives on disk, so a forged
    # hello cannot replace Alice's key after a restart.
    wire.by_nid.pop(acc_b.nid, None)
    bob2, _, _ = make_view(wire, "BOB", account=acc_b, priv=priv_b, pins_path=pins)
    check("a restarted Bob keeps Alice's pinned key", bob2.svc.has_key("enet", acc_a.nid))
    forged = dict(acc_a.public_profile(), ecdh_pub=public_key_b64(os.urandom(32)))
    bob2.svc.remember_profile(forged)
    check("a forged key after a restart is ignored too",
          bob2.svc.known_profile("enet", acc_a.nid).get("ecdh_pub") == acc_a.ecdh_pub)
    for key in list(alice._presence_echoed):
        alice._presence_echoed[key] -= 60.0  # the restart took longer than the cooldown
    bob2.search.setText(acc_a.nid)
    bob2._find()
    bob2.input.setText("back again")
    bob2._send()
    wire.pump()
    wire.pump()
    check("Alice answers a restarted peer again", bob2.svc.has_key("enet", acc_a.nid))
    check("and its message arrives", "back again" in alice.chat.toPlainText())

    for view in (alice, bob, bob2):
        view.deleteLater()


def test_forged_key_is_refused() -> None:
    print("\n-- t2t: a forged key cannot take over a contact --")
    with tempfile.TemporaryDirectory() as tmp:
        _forged_key_is_refused(Path(tmp) / "bob-keys.json")


def _forged_key_is_refused(pins: Path) -> None:
    acc_a, priv_a = make_account("ALICE")
    acc_b, priv_b = make_account("BOB")
    mallory, priv_m = make_account("MALLORY")
    svc_b = T2TService(acc_b, lambda _op: None, None, private_material=priv_b, key_pins_path=pins)
    svc_b.remember_profile(acc_a.public_profile())
    forged = dict(acc_a.public_profile(), ecdh_pub=public_key_b64(priv_m))
    svc_b.remember_profile(forged)
    check("a different key for a known person is ignored",
          svc_b.known_profile("enet", acc_a.nid).get("ecdh_pub") == acc_a.ecdh_pub)

    # A message sealed with Mallory's key but claiming to come from Alice.
    pkt = t2t_proto.make_msg("I am Alice", forged)
    pkt["payload"]["to_nid"] = acc_b.nid
    pkt["payload"]["transport"] = "enet"
    context = svc_b._e2ee_context("enet", acc_a.nid)
    blob = encrypt_json(priv_m, public_key_b64(priv_m), acc_b.ecdh_pub, dict(pkt["payload"]), context)
    pkt["payload"] = {"id": "x", "sender": forged, "transport": "enet", "to_nid": acc_b.nid, "e2ee": blob}
    handled = svc_b.handle_packet("peer", pkt)
    text = ((handled or {}).get("payload") or {}).get("text", "")
    check("a message under a pinned name with another key is dropped",
          handled is None and "I am Alice" not in str(handled), repr(handled))


async def _two_real_nodes(pins_a: Path, pins_b: Path) -> None:
    print("\n-- t2t: two real nodes, keys from the handshake --")
    acc_a, priv_a = make_account("NODEA")
    acc_b, priv_b = make_account("NODEB")
    node_a = FinetNode(acc_a, port=19430)
    node_b = FinetNode(acc_b, port=19431, bootstrap=["127.0.0.1:19430"])
    for node in (node_a, node_b):
        node._open_nat_mapping = lambda: asyncio.sleep(0)
        node._start_rendezvous = lambda: None
        node._discover_stun_mapping = lambda: asyncio.sleep(0, result={})
        node._get_public_ip = lambda: asyncio.sleep(0, result="")
    out_a: list = []
    svc_a = T2TService(acc_a, out_a.append, None, private_material=priv_a, key_pins_path=pins_a)
    svc_b = T2TService(acc_b, lambda _op: None, None, private_material=priv_b, key_pins_path=pins_b)
    got_b: list = []

    def on_b(pid, pkt):
        handled = svc_b.handle_packet(pid, pkt)
        if handled and handled.get("kind") == "msg":
            got_b.append(handled["payload"].get("text"))

    # What the UI does with a new peer: remember the profile from the hello.
    node_a.on_peer = lambda peer: svc_a.remember_profile(peer.get("profile") or {})
    node_b.on_peer = lambda peer: svc_b.remember_profile(peer.get("profile") or {})
    node_b.on_packet = on_b
    await node_a.start()
    await node_b.start()
    try:
        await wait_for(lambda: node_a.peer_id in node_b.peers and node_b.peer_id in node_a.peers, 10)
        check("the nodes connected", node_b.peer_id in node_a.peers)
        check("the handshake delivered Bob's key without seeding", svc_a.has_key("enet", acc_b.nid))
        svc_a.remember_profile({"nid": acc_b.nid, "name": "NODEB", "linklocal": acc_b.linklocal})
        check("a keyless profile afterwards keeps it", svc_a.has_key("enet", acc_b.nid))
        pkt = svc_a.send_text("enet", acc_b.nid, "over real tcp")
        sent = await node_a.send_to_nid(acc_b.nid, pkt)
        delivered = await wait_for(lambda: "over real tcp" in got_b, 5)
        check("the message is routed and decrypted", sent and delivered, str(got_b))
    finally:
        await node_a.stop()
        await node_b.stop()


def main() -> int:
    app = QApplication.instance() or QApplication(sys.argv)
    QMessageBox.warning = staticmethod(lambda *a, **k: None)
    QMessageBox.information = staticmethod(lambda *a, **k: None)
    test_handshake_and_queue()
    test_forged_key_is_refused()
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(_two_real_nodes(Path(tmp) / "a.json", Path(tmp) / "b.json"))
    app.processEvents()
    print()
    failed = [label for label, passed in checks if not passed]
    print(f"{len(checks) - len(failed)}/{len(checks)} checks passed")
    if failed:
        print("FAILED:")
        for label in failed:
            print(f"  - {label}")
    print("RESULT:", "PASS" if not failed else "FAIL")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
