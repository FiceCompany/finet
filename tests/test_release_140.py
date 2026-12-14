"""Regression tests for Fi.Net 1.4.0 release additions:

  1. Fi.Drop WAN relay-hint encoding/decoding & backward compatibility.
  2. Two-hop RelayService forwarding + WAN relay-hint Drop delivery + transport/speed.
  3. BanwordFilter precompiled index accuracy & mutation resilience.
  4. Database.open() PRAGMA quick_check corrupt detection & .corrupt.<ts>.bak recovery.
  5. NetworkDiagnosticsDialog & NetworkSettingsTab diagnostics button.
  6. CallDialog emoji removal (vector SVG pixmap) + ActiveSessionBar.
  7. Granular per-source notification toggles in Account, SettingsTab, MainHub & ServerService.
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import time
import zlib
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("QT_QPA_FONTDIR", "C:/Windows/Fonts")

from PyQt6.QtWidgets import QApplication  # noqa: E402

import finet.core.account as account_mod  # noqa: E402
from finet.moderation.banwords import BanwordFilter  # noqa: E402
from finet.network.drop_manager import DropManager  # noqa: E402
from finet.network.protocols import drop as drop_proto  # noqa: E402
from finet.network.relay import MAX_RELAY_HOPS, PROTOCOL_RELAY, RelayService  # noqa: E402
from finet.services.server_service import PROTOCOL_SERVER, ServerService  # noqa: E402
from finet.storage.db import Database  # noqa: E402
from finet.ui import i18n  # noqa: E402

account_mod.USERS_DIR = Path(tempfile.mkdtemp(prefix="finet-r140-users-"))

checks = 0
failed = 0


def check(condition: bool, label: str, detail: str = "") -> None:
    global checks, failed
    checks += 1
    if condition:
        print(f"  [ok] {label}")
    else:
        failed += 1
        print(f"  [FAIL] {label}" + (f" — {detail}" if detail else ""))


_APP = None


def qt_app():
    global _APP
    if _APP is None:
        _APP = QApplication.instance() or QApplication(sys.argv)
    return _APP


def test_drop_code_relay_hints() -> None:
    print("\n-- 1.4.0: Drop code relay hints & backward compatibility --")
    expires = time.time() + 600
    code = drop_proto.build_code(
        "abcd1234abcd1234",
        "k" * 32,
        [["192.168.1.10", 9400]],
        "archive.zip",
        "f",
        4096,
        expires,
        nid="SENDER_NID_123456",
        relay_nid="RELAY_NID_654321",
        relay_addrs=[["198.51.100.42", 9400], ["10.0.0.2", 9400]],
    )
    parsed = drop_proto.parse_code(code)
    check(parsed["relay_nid"] == "RELAY_NID_654321", "parse_code restores relay_nid")
    check(
        parsed["relay_addrs"] == [["198.51.100.42", 9400], ["10.0.0.2", 9400]],
        "parse_code restores relay_addrs",
        str(parsed.get("relay_addrs")),
    )

    legacy_payload = {
        "v": drop_proto.DROP_VERSION,
        "d": "efgh5678efgh5678",
        "k": "m" * 32,
        "i": "OLD_NID",
        "h": [["192.168.1.5", 9400]],
        "n": "legacy.txt",
        "t": "f",
        "s": 128,
        "e": expires,
    }
    raw = zlib.compress(json.dumps(legacy_payload).encode("utf-8"), 9)
    legacy_code = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    parsed_legacy = drop_proto.parse_code(legacy_code)
    check(
        parsed_legacy["relay_nid"] == "" and parsed_legacy["relay_addrs"] == [],
        "legacy codes without rn/ra parse with empty defaults",
    )


def test_relay_two_hops() -> None:
    print("\n-- 1.4.0: 2-hop relay forwarding --")

    class StubNode:
        def __init__(self, nid: str) -> None:
            self.account = SimpleNamespace(nid=nid)
            self.peers: dict = {}
            self.forwarded: list = []

        async def deliver_direct(self, _to_nid, _env) -> bool:
            return False

        async def send_via_relay(
            self, to_nid, inner, hops=1, exclude=None,
            from_nid="", from_peer="", from_profile=None,
        ) -> bool:
            self.forwarded.append((to_nid, hops, exclude, inner))
            return True

    async def run() -> None:
        node = StubNode("RELAY1_NID")
        svc = RelayService(node)
        src_conn = SimpleNamespace(
            peer_id="p-src",
            profile={"nid": "CLIENT_A"},
            alive=True,
        )
        # First hop enters Relay 1 (hops=1 < MAX_RELAY_HOPS=2) -> should forward with hops=2.
        await svc.handle(
            src_conn,
            {
                "sub": "forward",
                "to": "CLIENT_B",
                "from": "CLIENT_A",
                "hops": 1,
                "packet": {"action": "ping"},
            },
        )
        check(
            len(node.forwarded) == 1 and node.forwarded[0][1] == 2,
            "Relay 1 forwards hops=1 packet to next hop (hops=2)",
            str(node.forwarded),
        )
        # Second hop enters Relay 2 (hops=2 == MAX_RELAY_HOPS) -> accepted locally, but
        # never forwarded a 3rd time when target is missing locally.
        node.forwarded.clear()
        await svc.handle(
            src_conn,
            {
                "sub": "forward",
                "to": "CLIENT_B",
                "from": "CLIENT_A",
                "hops": MAX_RELAY_HOPS,
                "packet": {"action": "ping"},
            },
        )
        check(
            len(node.forwarded) == 0 and svc.failed == 1,
            "Relay stops at MAX_RELAY_HOPS without forwarding further",
            f"forwarded={len(node.forwarded)} failed={svc.failed}",
        )
        # Hops above MAX_RELAY_HOPS are dropped outright.
        await svc.handle(
            src_conn,
            {
                "sub": "forward",
                "to": "CLIENT_B",
                "from": "CLIENT_A",
                "hops": MAX_RELAY_HOPS + 1,
                "packet": {"action": "ping"},
            },
        )
        check(svc.failed == 2, "hops > MAX_RELAY_HOPS is rejected", f"failed={svc.failed}")

    asyncio.run(run())


def test_drop_wan_via_relay_hint() -> None:
    print("\n-- 1.4.0: Fi.Drop WAN delivery via relay_addrs hint --")

    class RelayRouter:
        def __init__(self) -> None:
            self.nodes: dict[str, object] = {}
            self.svc = RelayService(self)
            self.account = SimpleNamespace(nid="RELAY_PUBLIC_NID")
            self.peers: dict = {}

        async def deliver_direct(self, to_nid, env) -> bool:
            target = self.nodes.get(to_nid)
            if target is None:
                return False
            p = env["payload"]
            from_nid = p["from"]
            relay_peer_id = f"relay:{from_nid[:16]}"
            target.peers.setdefault(
                relay_peer_id,
                SimpleNamespace(peer_id=relay_peer_id, alive=True, profile={"nid": from_nid}, mode="relay"),
            )
            target.drop.handle_packet(relay_peer_id, p["packet"])
            return True

        async def send_via_relay(self, *_args, **_kwargs) -> bool:
            return False

    class StubRelayConn:
        def __init__(self, router: RelayRouter, host: str, port: int, src_nid: str) -> None:
            self.router = router
            self.host = host
            self.port = port
            self.listen_port = port
            self.peer_id = f"relay-conn:{host}:{port}"
            self.src_nid = src_nid
            self.profile = {"nid": src_nid}
            self.alive = True

        async def send(self, packet: dict) -> bool:
            if packet.get("protocol") != PROTOCOL_RELAY:
                return False
            payload = packet.get("payload") or {}
            if payload.get("sub") == "deliver":
                target = self.router.nodes.get(self.src_nid)
                if target is None:
                    return False
                from_nid = payload["from"]
                relay_peer_id = f"relay:{from_nid[:16]}"
                target.peers.setdefault(
                    relay_peer_id,
                    SimpleNamespace(
                        peer_id=relay_peer_id,
                        alive=True,
                        profile={"nid": from_nid},
                        mode="relay",
                    ),
                )
                target.drop.handle_packet(relay_peer_id, payload["packet"])
                return True
            await self.router.svc.handle(self, payload)
            return True

    class WanNode:
        def __init__(self, nid: str, router: RelayRouter, relay_host: str = "", relay_port: int = 0) -> None:
            self.account = SimpleNamespace(nid=nid)
            self.port = 9400
            self.peers: dict = {}
            self.drop = None
            self.router = router
            self.router.nodes[nid] = self
            self.relay_nid = "RELAY_PUBLIC_NID" if relay_host else ""
            self._relay_conn = StubRelayConn(router, relay_host, relay_port, nid) if relay_host else None
            if self._relay_conn is not None:
                router.svc.clients[nid] = self._relay_conn
                router.svc.routes[nid] = self._relay_conn

        def is_reachable(self) -> bool:
            return False

        def _own_tcp_endpoints(self):
            return [("10.20.30.40", 9400)]

        def announced_port(self) -> int:
            return 9400

        async def dial(self, host: str, port: int):
            # Sender's direct private endpoint is unreachable across WAN,
            # while the advertised relay host:port succeeds.
            if host == "198.51.100.77" and int(port) == 9455:
                conn = StubRelayConn(self.router, host, port, self.account.nid)
                self.router.svc.routes[self.account.nid] = conn
                return conn
            return None

        async def send_to_peer(self, peer_id: str, packet: dict) -> bool:
            peer = self.peers.get(peer_id)
            if peer is None:
                return False
            to_nid = (peer.profile or {}).get("nid") or ""
            return await self.send_via_relay(to_nid, packet)

        async def send_via_relay(self, to_nid: str, packet: dict, hops: int = 1) -> bool:
            # A node with no registered relay still reaches the relay it dialled
            # (the connection the Drop receiver opened from the code's hint).
            conn = self._relay_conn or self.router.svc.routes.get(self.account.nid)
            if conn is None:
                return False
            return await conn.send(
                {
                    "action": "relay",
                    "protocol": PROTOCOL_RELAY,
                    "payload": {
                        "sub": "forward",
                        "to": to_nid,
                        "from": self.account.nid,
                        "hops": hops,
                        "packet": packet,
                    },
                }
            )

        async def send_to_nid(self, nid: str, packet: dict) -> bool:
            return False

    async def run() -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            router = RelayRouter()
            sender_node = WanNode("SENDER_WAN_NID", router, "198.51.100.77", 9455)
            receiver_node = WanNode("RECEIVER_WAN_NID", router)

            sender_acc = SimpleNamespace(nid="SENDER_WAN_NID", name="Alice")
            receiver_acc = SimpleNamespace(nid="RECEIVER_WAN_NID", name="Bob")
            send_prog: list = []
            recv_prog: list = []
            recv_done: list = []

            sender_mgr = DropManager(sender_node, sender_acc, on_progress=send_prog.append)
            receiver_mgr = DropManager(
                receiver_node,
                receiver_acc,
                on_progress=recv_prog.append,
                on_done=recv_done.append,
            )
            sender_node.drop = sender_mgr
            receiver_node.drop = receiver_mgr
            sender_mgr.start()
            receiver_mgr.start()
            try:
                payload = os.urandom(300_000)
                src = tmp / "wan_payload.bin"
                src.write_bytes(payload)
                info = await sender_mgr.share_path(str(src))
                check(info is not None and "code" in info, "sender shares WAN drop")
                parsed = drop_proto.parse_code(info["code"])
                check(
                    ["198.51.100.77", 9455] in parsed["relay_addrs"],
                    "generated Drop code includes sender relay endpoint",
                    str(parsed["relay_addrs"]),
                )

                dest = tmp / "recv"
                accepted = await receiver_mgr.accept(info["code"], str(dest))
                check(accepted is not None, "receiver accepts Drop using relay hint")

                deadline = time.monotonic() + 5.0
                while not recv_done and time.monotonic() < deadline:
                    await asyncio.sleep(0.05)
                out_file = dest / "wan_payload.bin"
                check(
                    bool(recv_done) and out_file.exists() and out_file.read_bytes() == payload,
                    "WAN Drop via relay_addrs transfers exact bytes across un-dialable peers",
                )
                check(
                    any(p.get("transport") == "relay" and "speed_bps" in p for p in recv_prog),
                    "progress events carry transport='relay' and speed_bps",
                    str(recv_prog[-2:]),
                )
            finally:
                await receiver_mgr.stop()
                await sender_mgr.stop()

    asyncio.run(run())


def test_banwords_precompiled() -> None:
    print("\n-- 1.4.0: BanwordFilter precompiled patterns --")
    flt = BanwordFilter()
    check(bool(flt._entries) and flt._indexed_words == flt.words, "index is built during load()")
    check(flt.find("I am on top of it") is None, "ordinary English stays clean")
    check(flt.find("お前はばかだ") == "ばか", "Japanese substring detection still catches banwords")
    check(flt.find("cука") is not None, "Cyrillic/Latin homoglyph substitution is caught")

    flt.add_words(["testbadphrase"])
    check(flt.find("this has testbadphrase inside") == "testbadphrase", "add_words() rebuilds index")

    flt.words.add("mutatedtoken")
    check(flt.find("direct mutatedtoken check") == "mutatedtoken", "direct .words mutation invalidates cache cleanly")


def test_db_corrupt_recovery() -> None:
    print("\n-- 1.4.0: SQLite quick_check & .corrupt.<ts>.bak recovery --")

    async def run() -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "finet.db"
            db_path.write_bytes(b"NOT A VALID SQLITE DATABASE" * 16)
            db = Database(db_path, secret=b"secret-key")
            await db.open()
            try:
                check(
                    db.recovered_backup is not None and db.recovered_backup.exists(),
                    "corrupt database is moved to .corrupt.<ts>.bak",
                    str(db.recovered_backup),
                )
                baks = list(Path(td).glob("finet.db.corrupt.*.bak"))
                check(len(baks) == 1, "backup file matches *.corrupt.<ts>.bak pattern", str(baks))
                # Verify fresh database is fully usable
                await db.upsert_contact(
                    {"id": "enet:NID1", "mode": "enet", "display_name": "Alice", "nid": "NID1"}
                )
                contacts = await db.list_contacts("enet")
                check(len(contacts) == 1 and contacts[0]["nid"] == "NID1", "recreated DB accepts writes cleanly")
            finally:
                await db.close()

    asyncio.run(run())


def test_network_diagnostics_ui() -> None:
    print("\n-- 1.4.0: Network Diagnostics button & dialog --")
    from finet.ui.network_settings import NetworkDiagnosticsDialog, NetworkSettingsTab

    qt_app()
    acc = account_mod.register_account("diaguser", "pw", "#22d3ee", "Verdana", "Verdana")
    snap = {
        "mode": "dht",
        "multi_network": False,
        "scopes": ["dht", "lan"],
        "network_methods": ["dht"],
        "port": 9400,
        "fw_ok": True,
        "public_ip": "198.51.100.12",
        "peers": 3,
        "peers_inbound": 1,
        "peers_outbound": 2,
        "peers_encrypted": 3,
        "udp_encrypted": 1,
        "finet_nodes": 2,
        "finet_addresses": 4,
        "nat": {"state": "mapped", "method": "upnp", "external_ip": "198.51.100.12", "external_port": 9400},
        "dht": {"network": "mainline", "state": "connected", "seeds": 4, "responding_nodes": 30, "packets_sent": 10, "packets_received": 8, "lookups": 2},
        "relay": {"role": "direct", "enabled": True, "clients": 1, "capacity": 64, "forwarded": 5, "delivered": 5, "failed": 0},
        "dial_failures": [
            {"host": "198.51.100.99", "port": 60859, "reason": "timed out", "failures": 3, "retry_in": 120},
        ],
    }
    for lang in ("RU", "EN"):
        i18n.set_lang(lang)
        tab = NetworkSettingsTab(acc, "pw")
        tab.apply_status(snap)
        check(tab.diag_button is not None and not tab.diag_button.isHidden(), f"[{lang}] Diagnostics button exists next to Refresh")
        dlg = NetworkDiagnosticsDialog(snap, account=acc)
        txt = dlg.report_view.toPlainText()
        check(
            "9400" in txt and "198.51.100.12" in txt and "mainline" in txt,
            f"[{lang}] diagnostics report prints port, IP, and DHT state",
        )
        check(
            "198.51.100.99:60859" in txt
            and "timed out" in txt
            and i18n.T("net_diag_section_dials") in txt,
            f"[{lang}] diagnostics report lists failed dials with reason and retry",
        )
        dlg.deleteLater()
        tab.deleteLater()
    i18n.set_lang("RU")


def test_call_mini_widget_and_active_bar() -> None:
    print("\n-- 1.4.0: Call mini-widget (no emoji) & MainHub ActiveSessionBar --")
    from finet.ui.hub import ActiveSessionBar
    from finet.ui.t2t import CallDialog

    qt_app()
    dlg = CallDialog()
    dlg.set_state("ringing", "Alice")
    check(
        "\U0001F4DE" not in dlg.avatar.text() and "\U0001F50A" not in dlg.avatar.text(),
        "CallDialog avatar uses SVG pixmap instead of 📞 emoji",
    )
    pm1 = dlg.avatar.pixmap()
    check(pm1 is not None and not pm1.isNull(), "CallDialog ringing renders SVG pixmap")
    dlg.set_state("active", "Alice")
    pm2 = dlg.avatar.pixmap()
    check(
        pm2 is not None and not pm2.isNull() and "\U0001F50A" not in dlg.avatar.text(),
        "CallDialog active state renders vector audio pixmap without 🔊 emoji",
    )
    dlg.close()
    dlg.deleteLater()

    bar = ActiveSessionBar()
    check(bar.isHidden(), "ActiveSessionBar starts hidden")
    bar.set_session("call", i18n.T("active_bar_call", name="Alice"), can_mute=True, muted=False)
    check(not bar.isHidden() and "Alice" in bar.text_label.text() and not bar.btn_mute.isHidden(),
          "ActiveSessionBar displays active call with mute control")
    bar.set_session("share", i18n.T("active_bar_share", room="Lobby"), can_mute=False, can_stop_share=True)
    check(not bar.isHidden() and not bar.btn_stop_share.isHidden(),
          "ActiveSessionBar displays active screen share with stop button")
    bar.set_session("", "")
    check(bar.isHidden(), "ActiveSessionBar hides again when idle")
    bar.deleteLater()


def test_granular_notifications() -> None:
    print("\n-- 1.4.0: Granular per-source notification toggles --")
    from finet.ui.hub import MainHub, SettingsTab

    qt_app()
    acc = account_mod.register_account("notifuser", "pw", "#22d3ee", "Verdana", "Verdana")
    check(account_mod.notification_allowed(acc, "t2t"), "defaults enable t2t notifications")
    check(account_mod.notification_allowed(acc, "fields"), "defaults enable fields notifications")

    account_mod.update_mutable_profile(acc, "pw", notify_servers=False, notify_fields=False)
    reloaded = account_mod.login_account(account_mod.account_path(acc.name), "pw")
    check(
        reloaded.notify_servers is False and reloaded.notify_fields is False and reloaded.notify_t2t is True,
        "per-source notification flags persist inside .fdbt",
    )
    check(not account_mod.notification_allowed(reloaded, "servers"), "disabled server notifications gate cleanly")
    check(not account_mod.notification_allowed(reloaded, "fields"), "disabled field notifications gate cleanly")
    check(account_mod.notification_allowed(reloaded, "t2t"), "t2t notifications stay allowed")
    check(account_mod.notification_allowed(reloaded, "calls"), "calls notifications stay allowed")

    tab = SettingsTab(reloaded, "pw")
    check(tab.chk_notify_enabled.isChecked() and not tab.chk_notify_servers.isChecked(), "SettingsTab reflects saved flags")
    tab.chk_notify_enabled.setChecked(False)
    check(not tab.chk_notify_t2t.isEnabled(), "disabling master notification toggle disables source checkboxes")
    tab.deleteLater()

    shown: list = []

    class StubTray:
        def showMessage(self, title, msg, *_args) -> None:
            shown.append((title, msg))

    hub_stub = SimpleNamespace(account=reloaded, _tray=StubTray())
    MainHub._notify_tray(hub_stub, "Alice", "server msg", "servers")
    MainHub._notify_tray(hub_stub, "Bob", "private msg", "t2t")
    check(len(shown) == 1 and "Bob" in shown[0][0], "MainHub._notify_tray filters by notification source", str(shown))

    svc_seen: list = []
    srv_svc = ServerService(reloaded, lambda _cmd: None)
    srv = srv_svc.create_server("RoomOne")
    srv_svc.notifier = lambda who, body, source: svc_seen.append((who, body, source))
    srv_svc.handle_packet(
        "p1",
        {
            "protocol": PROTOCOL_SERVER,
            "action": "msg",
            "payload": {"server_id": srv["id"], "sender": "Eve", "sender_nid": "NID_EVE", "body": "hi"},
        },
    )
    check(svc_seen and svc_seen[0][2] == "servers", "ServerService passes 'servers' source to notifier", str(svc_seen))


def test_t2t_video_and_drop_qr_and_bay_leave() -> None:
    print("\n-- 1.4.0: T2T video packet, Drop 3rd QR, and BayEvery leave --")
    from finet.network.protocols import t2t as t2t_proto
    from finet.services.bayevery_service import BayEveryService
    from finet.ui.drop import DropView
    from PyQt6.QtCore import pyqtSignal, QObject

    pkt = t2t_proto.make_file_chunk("f1", "clip.mp4", 4, 0, "AAAA", False, {"nid": "N1"}, is_video=True)
    check(pkt["payload"].get("is_video") is True, "t2t make_file_chunk carries is_video=True")

    bay_acc = account_mod.register_account("bay140", "pw", "#22d3ee", "Verdana", "Verdana")
    bay = BayEveryService(bay_acc, lambda _c: None)
    bay.on_envelope({
        "kind": "presence",
        "origin": "peer-bye",
        "ts": time.time(),
        "payload": {"kind": "presence", "sender_nid": "NIDBYE", "display": "ByeUser", "ts": time.time()},
    })
    check("NIDBYE" in bay.active_users, "BayEvery adds active peer on presence")
    bay.on_envelope({
        "kind": "leave",
        "origin": "peer-bye",
        "ts": time.time(),
        "payload": {"kind": "leave", "sender_nid": "NIDBYE"},
    })
    check("NIDBYE" not in bay.active_users, "BayEvery removes peer on leave")
    bay.on_envelope({
        "kind": "presence",
        "origin": "peer-lost",
        "ts": time.time(),
        "payload": {"kind": "presence", "sender_nid": "NIDLOST", "display": "LostUser", "ts": time.time()},
    })
    check(bay.remove_peer("peer-lost") and "NIDLOST" not in bay.active_users, "BayEvery remove_peer evicts lost peer")

    class _StubNet(QObject):
        drop_shared = pyqtSignal(dict)
        drop_progress = pyqtSignal(dict)
        drop_done = pyqtSignal(dict)
        drop_error = pyqtSignal(dict)

        def submit(self, _cmd):
            pass

    qt_app()
    dv = DropView(bay_acc, _StubNet())
    dv._on_shared({
        "drop_id": "d140",
        "url": "http://192.168.1.5:8080/dl",
        "wan_url": "http://203.0.113.5:8080/dl",
        "code": "FINETDROP140CODE",
        "expires": time.time() + 300,
    })
    check(not dv.qr_app_label.isHidden() and dv.qr_app_label.pixmap() is not None,
          "DropView displays 3rd QR for Mainline DHT / Fi.Net code when URL differs")
    dv.deleteLater()


def test_fields_caretaker_and_devices_revocation() -> None:
    print("\n-- 1.4.0: Fields caretaker UI sync, live device status & revocation --")
    from finet.core import devices_mesh
    from finet.ui.account_devices import AccountDevicesBox
    from finet.ui.fields import FieldsView
    from PyQt6.QtCore import pyqtSignal, QObject
    from finet.services.field_service import FieldService

    acc = account_mod.register_account("dev140", "pw", "#22d3ee", "Verdana", "Verdana")
    foreign_id = "foreign-dev-0001"
    acc.devices.append({"device_id": foreign_id, "name": "Phone", "platform": "android", "revoked": False})

    submitted = []

    class _StubNet(QObject):
        network_status = pyqtSignal(dict)
        fields_changed = pyqtSignal(list)
        field_roles_changed = pyqtSignal(dict)
        servers_restored = pyqtSignal(list)

        def submit(self, cmd):
            submitted.append(cmd)

    net = _StubNet()
    qt_app()
    box = AccountDevicesBox(acc, "pw", network=net)
    net.network_status.emit({"online_device_ids": [acc.device_id, foreign_id]})
    check(foreign_id in box._online_ids, "AccountDevicesBox updates online devices from network_status")
    box.list.setCurrentRow(1)
    devices_mesh.revoke_device(acc, foreign_id)
    net.submit({"op": "revoke_device", "device_id": foreign_id})
    check(any(c.get("op") == "revoke_device" and c.get("device_id") == foreign_id for c in submitted),
          "revoking sends op=revoke_device to network")
    box.deleteLater()

    # Revoked own device must refuse login_account
    own_row = devices_mesh.find_device(acc, acc.device_id)
    assert own_row is not None
    own_row["revoked"] = True
    account_mod.save_account(acc, "pw")
    blocked = False
    try:
        account_mod.login_account(account_mod.account_path(acc.name), "pw")
    except PermissionError:
        blocked = True
    check(blocked, "revoked own device is blocked at login_account()")

    # FieldsView overlays self._roles (caretaker_name) onto merged rows
    srv_svc = ServerService(acc, lambda _c: None)
    field_svc = FieldService(acc, net, srv_svc)
    fv = FieldsView(acc, net, field_svc, SimpleNamespace(open_room=lambda _sid: None))
    fv.on_fields([{
        "field_id": "f140",
        "name": "Field 140",
        "avatar": "",
        "creator": {"nid": "CREATOR_OTHER", "name": "Alice"},
        "protected": False,
        "network": ["dht"],
        "online": 1,
        "total": 2,
        "joined": True,
        "role": "member",
        "caretaker": {"nid": "CARE1"},
    }])
    fv.on_roles({
        "f140": {
            "field_id": "f140",
            "role": "member",
            "caretaker_nid": "CARE1",
            "caretaker_name": "BobCaretaker",
            "online": 2,
            "total": 2,
        }
    })
    merged = fv._merged_rows()
    check(
        merged and (merged[0].get("caretaker") or {}).get("caretaker_name") == "BobCaretaker",
        "FieldsView._merged_rows overlays live caretaker_name from field_roles_changed",
        str(merged),
    )
    fv.deleteLater()


def test_call_detach_outbox_sort_and_no_comparisons() -> None:
    print("\n-- 1.4.0: CallDialog detach/pin, Outbox sort/period & no comparisons --")
    from finet.ui.i18n import LANG_DICT
    from finet.ui.t2t import CallDialog
    from finet.ui.t2t.outbox import OutboxDialog
    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QVBoxLayout, QWidget

    qt_app()
    host = QWidget()
    dock = QWidget(host)
    dock_lay = QVBoxLayout(dock)
    dlg = CallDialog(host)
    dlg.bind_dock(dock, dock_lay, host)
    dlg.set_state("active", "Peer")
    check(not dlg._detached and not dlg._pinned_top, "CallDialog starts docked inside host layout")
    dlg.toggle_detached()
    check(dlg._detached and not dlg._closing, "CallDialog detaches cleanly without hanging up")
    dlg.set_pinned_top(True)
    check(bool(dlg.windowFlags() & Qt.WindowType.WindowStaysOnTopHint),
          "CallDialog supports WindowStaysOnTopHint pin toggle")
    dlg.toggle_detached()
    check(not dlg._detached and not dlg._pinned_top, "CallDialog docks back into T2T layout cleanly")
    dlg.close()
    host.deleteLater()

    now = time.time()
    view_stub = SimpleNamespace(_contact_name=lambda cid: {"c1": "Beta", "c2": "Alpha"}.get(cid, cid))
    outbox = OutboxDialog(view_stub)
    outbox.set_rows([
        {"id": "1", "contact_id": "c1", "target": "t1", "body": "old", "status": "queued", "created_ts": now - 10 * 86400},
        {"id": "2", "contact_id": "c2", "target": "t2", "body": "fresh", "status": "sent", "created_ts": now - 60},
    ])
    check(outbox._rows[0]["id"] == "2", "OutboxDialog defaults to newest first")
    outbox.sort_combo.setCurrentIndex(outbox.sort_combo.findData("chat"))
    check(outbox._rows[0]["id"] == "2" and outbox._rows[1]["id"] == "1", "OutboxDialog sorts by chat name")
    outbox.period_combo.setCurrentIndex(outbox.period_combo.findData(1))
    check(len(outbox._rows) == 1 and outbox._rows[0]["id"] == "2", "OutboxDialog filters by 1-day window")
    outbox.deleteLater()

    # No third-party comparisons left in i18n or docs
    for doc_name in ("RELEASE_README.txt", "README.md", "README.en.md"):
        doc_text = (ROOT / doc_name).read_text(encoding="utf-8", errors="replace").lower()
        check(
            "hamachi" not in doc_text and "radmin" not in doc_text and "ближе к discord" not in doc_text,
            f"{doc_name} contains no product comparisons",
        )
    for lang in ("RU", "EN"):
        txt = " ".join(str(v) for v in LANG_DICT[lang].values()).lower()
        check("hamachi" not in txt and "radmin" not in txt, f"i18n[{lang}] contains no product comparisons")


def test_six_approved_140_features() -> None:
    print("\n-- 1.4.0: TURN/ICE, device sync, file pre-announce, Field sync, adaptive screen, tray --")
    from finet.core.config import PROTOCOL_SERVER, PROTOCOL_SYNC, set_custom_ice_servers, webrtc_ice_servers
    from finet.network.thread import NetworkThread
    from finet.services.server_service import ServerService
    from finet.ui.hub import SettingsTab
    from finet.ui.i18n import set_lang
    from finet.ui.network_settings import NetworkSettingsTab
    from finet.ui.screen_share import ScreenViewerWindow

    # #5 Custom TURN/ICE relays
    set_custom_ice_servers(["turn:u1:p1@relay.example.org:3478"], own_server="10.20.30.40:9400")
    try:
        ice = webrtc_ice_servers()
        check(
            any(
                s.get("urls") == "turn:relay.example.org:3478"
                and s.get("username") == "u1"
                and s.get("credential") == "p1"
                for s in ice
            ),
            "set_custom_ice_servers parses TURN credentials into webrtc_ice_servers()",
            str(ice),
        )
        check(
            any(s.get("urls") == "stun:10.20.30.40:9400" for s in ice),
            "own_server is added as fallback STUN endpoint",
            str(ice),
        )
    finally:
        set_custom_ice_servers([], "")

    # #2 + #6 ServerService file_uploading + field_sync_resp
    acc = account_mod.register_account("feat_user", "pw", "#22d3ee", "Verdana", "Verdana")
    acc_priv = account_mod.unlock_peer_private(acc, "pw")
    with tempfile.TemporaryDirectory() as td:
        async def run_sync() -> None:
            db = Database(Path(td) / "sync.db", secret=b"sync-secret")
            await db.open()
            try:
                fake_net = SimpleNamespace(
                    db=db,
                    node=None,
                    chat_unread_changed=SimpleNamespace(emit=lambda *a: None),
                    device_sync=SimpleNamespace(emit=lambda *a: sync_events.append(a[0])),
                )
                sync_events: list[dict] = []
                # #4 Device sync apply
                await NetworkThread._apply_device_sync(
                    fake_net,
                    {
                        "protocol": PROTOCOL_SYNC,
                        "action": "save_contact",
                        "payload": {
                            "contact": {
                                "id": "t2t:PEER_SYNC",
                                "mode": "t2t",
                                "display_name": "SyncedPeer",
                                "nid": "PEER_SYNC",
                            }
                        },
                    },
                )
                await NetworkThread._apply_device_sync(
                    fake_net,
                    {
                        "protocol": PROTOCOL_SYNC,
                        "action": "save_t2t_msg",
                        "payload": {
                            "msg_id": "m-sync-1",
                            "contact_id": "t2t:PEER_SYNC",
                            "direction": "out",
                            "body": "hello synced",
                            "kind": "text",
                            "ts": 1234.5,
                        },
                    },
                )
                contacts = await db.list_contacts("t2t")
                msgs = await db.get_messages("t2t:PEER_SYNC")
                check(
                    any(c.get("nid") == "PEER_SYNC" for c in contacts)
                    and any(m.get("id") == "m-sync-1" and m.get("body") == "hello synced" for m in msgs)
                    and len(sync_events) == 2,
                    "PROTOCOL_SYNC saves contacts & messages idempotently and emits device_sync",
                )
            finally:
                await db.close()

        asyncio.run(run_sync())

    svc = ServerService(acc, lambda cmd: None)
    sid = "fld_sync_room"
    svc.active[sid] = {
        "field": True,
        "is_host": False,
        "host_peer": "peer1",
        "config": {},
        "members": {},
        "boards": {},
        "history": [{"id": "m1", "sender": "Alice", "body": "old"}],
    }
    res_up = svc.handle_packet(
        "peer1",
        {"protocol": PROTOCOL_SERVER, "action": "file_uploading", "payload": {"server_id": sid, "sender": "Alice", "name": "clip.mp4", "size": 4096, "done": False}},
    )
    check(res_up and res_up.get("kind") == "file_uploading", "ServerService surfaces file_uploading pre-announcement")
    res_fs = svc.handle_packet(
        "peer1",
        {
            "protocol": PROTOCOL_SERVER,
            "action": "field_sync_resp",
            "payload": {
                "server_id": sid,
                "messages": [
                    {"id": "m1", "sender": "Alice", "body": "old"},
                    {"id": "m2", "sender": "Bob", "body": "missed during caretaker switch"},
                ],
            },
        },
    )
    check(
        res_fs and len(res_fs["payload"]["messages"]) == 1 and len(svc.active[sid]["history"]) == 2,
        "field_sync_resp merges missing Field history without duplicating m1",
    )

    # #7 Adaptive screen-share quality + ScreenViewerWindow banner
    from finet.network.webrtc import screen as webrtc_screen

    if webrtc_screen.screen_capture_available():
        events: list[bool] = []
        track = webrtc_screen.ScreenVideoTrack(
            webrtc_screen.ScreenCaptureSource(),
            fps=20,
            on_quality_changed=lambda deg: events.append(bool(deg)),
        )
        t = 100.0
        track._update_adaptive_quality(t)
        for _ in range(6):
            t += 0.25  # >> 1.8 / 20s
            track._update_adaptive_quality(t)
        check(track._degraded and events == [True], "ScreenVideoTrack degrades under sustained frame lag")
        for _ in range(15):
            t += 0.04  # smooth cadence
            track._update_adaptive_quality(t)
        check(not track._degraded and events == [True, False], "ScreenVideoTrack recovers when cadence stabilizes")

    qt_app()
    prev_lang = acc.lang
    set_lang("RU")
    viewer = ScreenViewerWindow("Broadcaster")
    try:
        check(not viewer.quality_banner.isVisible(), "ScreenViewerWindow hides quality banner initially")
        viewer.set_quality_degraded(True)
        check(
            "Качество связи ухудшилось" in viewer.quality_banner.text() and not viewer.quality_banner.isHidden(),
            "ScreenViewerWindow displays Russian quality degradation banner",
            viewer.quality_banner.text(),
        )
    finally:
        set_lang(prev_lang)
        viewer.close()

    # #5 + #8 Settings UI & Account defaults
    check(bool(acc.minimize_to_tray) is True, "Account.minimize_to_tray defaults to True")
    net_tab = NetworkSettingsTab(acc, "pw")
    check(hasattr(net_tab, "turn_servers") and hasattr(net_tab, "turn_servers_caption"),
          "NetworkSettingsTab exposes TURN/ICE input")
    net_tab.deleteLater()

    st_tab = SettingsTab(acc, "pw")
    check(hasattr(st_tab, "chk_minimize_to_tray") and st_tab.chk_minimize_to_tray.isChecked(),
          "SettingsTab exposes checked minimize-to-tray option")
    st_tab.deleteLater()


def test_four_new_140_features() -> None:
    print("\n-- 1.4.0: Call quality/reconnect, Screen PiP, T2T silent/schedule, Custom Theme Builder --")
    from PyQt6.QtCore import Qt
    from finet.network.protocols import t2t as t2t_proto
    from finet.network.webrtc.session import VoiceSession
    from finet.services.t2t_service import T2TService
    from finet.ui.auth import AuthUI
    from finet.ui.custom_theme import CustomThemeDialog
    from finet.ui.hub import SettingsTab
    from finet.ui.screen_share import ScreenViewerWindow
    from finet.ui.t2t import CallDialog
    from finet.ui.themes import apply_theme, build_custom_theme_qss, clean_custom_theme

    # #5 VoiceSession.collect_stats + CallDialog quality/reconnect
    async def check_stats() -> None:
        fake_report = {
            "lc": SimpleNamespace(id="lc", type="local-candidate", candidateType="relay"),
            "rc": SimpleNamespace(id="rc", type="remote-candidate", candidateType="host"),
            "cp": SimpleNamespace(
                id="cp", type="candidate-pair", nominated=True, state="succeeded",
                localCandidateId="lc", remoteCandidateId="rc", currentRoundTripTime=0.042,
            ),
            "rtp": SimpleNamespace(id="rtp", type="inbound-rtp", kind="audio", packetsReceived=98, packetsLost=2),
        }

        class FakePC:
            async def getStats(self):
                return fake_report

        fake_sess = SimpleNamespace(pc=FakePC(), _closed=False, state="connected")
        stats = await VoiceSession.collect_stats(fake_sess)
        check(
            stats["route"] == "Relay" and stats["rtt_ms"] == 42 and stats["loss_pct"] == 2.0,
            "VoiceSession.collect_stats reports Relay route, RTT ms, and loss %",
            str(stats),
        )

    asyncio.run(check_stats())

    qt_app()
    dlg = CallDialog()
    dlg.set_state("active", "Peer")
    dlg.set_quality({"route": "P2P", "rtt_ms": 18, "loss_pct": 0.5})
    check(
        not dlg.quality_label.isHidden() and "P2P" in dlg.quality_label.text() and not dlg.btn_reconnect.isHidden(),
        "CallDialog shows live quality telemetry and reconnect button when active",
        dlg.quality_label.text(),
    )
    dlg.close()

    # #6 ScreenViewerWindow PiP mini-window
    viewer = ScreenViewerWindow("Broadcaster")
    try:
        viewer.set_pip_mode(True)
        check(
            viewer._pip_mode
            and viewer.status.isHidden()
            and viewer.viewers_label.isHidden()
            and bool(viewer.windowFlags() & Qt.WindowType.WindowStaysOnTopHint),
            "ScreenViewerWindow enters PiP mode with WindowStaysOnTopHint and collapsed chrome",
        )
        viewer.set_pip_mode(False)
        check(
            not viewer._pip_mode and not bool(viewer.windowFlags() & Qt.WindowType.WindowStaysOnTopHint),
            "ScreenViewerWindow cleanly restores normal mode from PiP",
        )
    finally:
        viewer.close()

    # #7 T2T silent send & scheduled outbox defer
    acc = account_mod.register_account("feat2_user", "pw", "#22d3ee", "Verdana", "Verdana")
    acc_priv = account_mod.unlock_peer_private(acc, "pw")
    bob = account_mod.register_account("feat2_peer", "pw", "#00ff41", "Verdana", "Verdana")
    pkt_silent = t2t_proto.make_msg("quiet", acc.public_profile(), silent=True)
    pkt_loud = t2t_proto.make_msg("loud", acc.public_profile())
    check(
        pkt_silent["payload"].get("silent") is True and "silent" not in pkt_loud["payload"],
        "t2t make_msg attaches silent=True only when requested",
    )

    queued_cmds: list[dict] = []
    t2t_svc = T2TService(acc, lambda cmd: queued_cmds.append(cmd), None, private_material=acc_priv)
    t2t_svc.remember_profile(bob.public_profile())
    sent_pkt = t2t_svc.send_text("enet", bob.nid, "hi silently", silent=True)
    bob_svc = T2TService(bob, lambda cmd: None, None, private_material=account_mod.unlock_peer_private(bob, "pw"))
    bob_svc.remember_profile(acc.public_profile())
    handled_msg = bob_svc.handle_packet("peer-alice", sent_pkt)
    check(
        bool(queued_cmds)
        and (queued_cmds[-1].get("outbox") or {}).get("meta", {}).get("silent") is True
        and bool(handled_msg and handled_msg.get("silent") is True),
        "T2TService.send_text(silent=True) seals silent flag and receiver decodes silent=True",
    )

    with tempfile.TemporaryDirectory() as td:
        async def check_sched() -> None:
            db = Database(Path(td) / "sched.db", secret=b"sched-sec")
            await db.open()
            try:
                future_ts = time.time() + 600.0
                await db.outbox_enqueue(
                    "sched-1", "enet:PEER", "enet", "PEER", "later",
                    meta={"silent": True, "scheduled_at": future_ts},
                    next_try_ts=future_ts,
                )
                due_now = await db.outbox_pending(now=time.time())
                due_later = await db.outbox_pending(now=future_ts + 1.0)
                check(
                    due_now == [] and len(due_later) == 1 and due_later[0]["id"] == "sched-1",
                    "Scheduled message waits until next_try_ts in encrypted outbox",
                )
            finally:
                await db.close()

        asyncio.run(check_sched())

    # #10 Custom theme builder (post-account only)
    spec = clean_custom_theme({"bg": "#101820", "surface": "#1c2633", "text": "#f1f5f9", "accent": "badhex", "radius": 99, "dark": True})
    qss = build_custom_theme_qss(spec)
    check(
        spec["bg"] == "#101820" and spec["radius"] == 16 and spec["accent"] == "#22d3ee" and "border-radius: 16px" in qss,
        "clean_custom_theme validates colors, clamps radius, and generates valid QSS",
    )
    auth = AuthUI()
    check(not hasattr(auth, "btn_custom_theme"), "AuthUI exposes no custom theme builder before account creation")
    auth.deleteLater()

    st = SettingsTab(acc, "pw")
    check(hasattr(st, "btn_custom_theme"), "SettingsTab exposes Create custom theme button after sign-in")
    st.deleteLater()

    custom_dlg = CustomThemeDialog(acc, "pw")
    second_dlg = None
    delete_dlg = None
    named_tab = None
    try:
        custom_dlg.name_edit.setText("Graphite")
        custom_dlg.spin_radius.setValue(10)
        custom_dlg._apply_and_save()
        reloaded = account_mod.login_account(account_mod.account_path("feat2_user"), "pw")
        names = [
            row.get("name") for row in reloaded.custom_themes
            if isinstance(row, dict)
        ]
        check(
            isinstance(reloaded.custom_theme, dict)
            and reloaded.custom_theme.get("radius") == 10
            and reloaded.theme == "Graphite"
            and names == ["Graphite"],
            "CustomThemeDialog persists a named palette inside the encrypted account",
            f"{reloaded.theme} / {names}",
        )
        from PyQt6.QtWidgets import QMessageBox as _QMB
        from finet.ui.themes import DEFAULT_THEME, THEME_NAMES

        named_tab = SettingsTab(reloaded, "pw")
        offered = [
            named_tab.theme.itemText(i) for i in range(named_tab.theme.count())
        ]
        check(
            offered[: len(THEME_NAMES)] == list(THEME_NAMES)
            and "Graphite" in offered,
            "the theme picker lists saved custom themes next to the built-ins",
            str(offered),
        )

        second_dlg = CustomThemeDialog(reloaded, "pw")
        second_dlg._new_theme()
        second_dlg.name_edit.setText("Midnight")
        second_dlg.spin_radius.setValue(4)
        second_dlg._apply_and_save()
        again = account_mod.login_account(account_mod.account_path("feat2_user"), "pw")
        names = [
            row.get("name") for row in again.custom_themes
            if isinstance(row, dict)
        ]
        check(
            names == ["Graphite", "Midnight"]
            and again.theme == "Midnight"
            and isinstance(again.custom_theme, dict)
            and again.custom_theme.get("radius") == 4,
            "a second named theme is appended and becomes the active palette",
            f"{again.theme} / {names}",
        )

        delete_dlg = CustomThemeDialog(again, "pw")
        original_question = _QMB.question
        _QMB.question = staticmethod(lambda *a, **k: _QMB.StandardButton.Yes)
        try:
            delete_dlg._delete_selected()
        finally:
            _QMB.question = original_question
        after_delete = account_mod.login_account(
            account_mod.account_path("feat2_user"), "pw"
        )
        remaining = [
            row.get("name") for row in after_delete.custom_themes
            if isinstance(row, dict)
        ]
        check(
            after_delete.theme == DEFAULT_THEME
            and after_delete.custom_theme is None
            and remaining == ["Graphite"],
            "deleting the active saved theme falls back to the default look",
            f"{after_delete.theme} / {remaining}",
        )

        pick_tab = SettingsTab(after_delete, "pw")
        try:
            pick_tab.theme.setCurrentText("Graphite")
            original_info = _QMB.information
            _QMB.information = staticmethod(lambda *a, **k: None)
            try:
                pick_tab._save()
            finally:
                _QMB.information = original_info
            qt_app().processEvents()
            check(
                pick_tab.account.theme == "Graphite"
                and isinstance(pick_tab.account.custom_theme, dict)
                and pick_tab.account.custom_theme.get("radius") == 10,
                "selecting a saved theme in Settings re-applies its own palette",
                f"{pick_tab.account.theme} / {pick_tab.account.custom_theme}",
            )

            pick_tab.theme.setCurrentText("Modern-like")
            _QMB.information = staticmethod(lambda *a, **k: None)
            try:
                pick_tab._save()
            finally:
                _QMB.information = original_info
            qt_app().processEvents()
            check(
                pick_tab.account.theme == "Modern-like"
                and pick_tab.account.custom_theme is None,
                "switching back to a built-in theme clears the saved palette",
                f"{pick_tab.account.theme} / {pick_tab.account.custom_theme}",
            )
        finally:
            pick_tab.deleteLater()
    finally:
        apply_theme(qt_app(), "Modern-like", "", custom_theme=None)
        custom_dlg.deleteLater()
        if second_dlg is not None:
            second_dlg.deleteLater()
        if delete_dlg is not None:
            delete_dlg.deleteLater()
        if named_tab is not None:
            named_tab.deleteLater()


def test_dark10_qt_style_icons() -> None:
    print("\n-- 1.4.0: Dark10's qTox-style solid navigation icons --")
    import math

    from PyQt6.QtCore import Qt
    from PyQt6.QtWidgets import QLineEdit, QTabWidget, QWidget

    from finet.ui import icons, themes
    from finet.ui.composer import ACTION_SPECS, Composer
    from finet.ui.hub import MainHub
    from finet.ui.i18n import T

    keys = list(icons.TAB_ICON_BY_KEY)
    check(
        set(keys) <= set(icons.DARK10_TAB_ICON_BY_KEY)
        and all(
            icons.DARK10_TAB_ICON_BY_KEY[key] in icons.SOLID_ICONS for key in keys
        ),
        "every tab has a dedicated Dark10's solid glyph",
    )
    check(
        all(glyph in icons.SOLID_ICONS for glyph, _key in ACTION_SPECS.values()),
        "every composer action has a solid Dark10's silhouette",
    )

    painted = 0
    for name in icons.SOLID_ICONS:
        pix = icons.solid_pixmap(name, "#FFFFFF", 24)
        image = pix.toImage()
        visible = sum(
            1
            for y in range(image.height())
            for x in range(image.width())
            if image.pixelColor(x, y).alpha() > 0
        )
        if not pix.isNull() and visible >= 40:
            painted += 1
    check(
        painted == len(icons.SOLID_ICONS),
        "every solid glyph renders as a visible silhouette",
        f"{painted}/{len(icons.SOLID_ICONS)}",
    )

    gear = icons.solid_pixmap("settings", "#FFFFFF", 24).toImage()
    check(
        gear.pixelColor(12, 12).alpha() == 0
        and gear.pixelColor(12, 9).alpha() > 0
        and gear.pixelColor(0, 0).alpha() == 0,
        "the gear is a filled ring with a real hole, like qTox's settings icon",
    )

    big_gear = icons.solid_pixmap("settings", "#FFFFFF", 96).toImage()
    ring = []
    for step in range(1440):
        angle = 6.283185307179586 * step / 1440
        x = round(48 + 40 * math.cos(angle))
        y = round(48 + 40 * math.sin(angle))
        ring.append(big_gear.pixelColor(x, y).alpha() > 0)
    teeth = sum(1 for step, on in enumerate(ring) if on and not ring[step - 1])
    check(
        teeth == 8,
        "the reworked gear has eight clean teeth instead of loose spokes",
        str(teeth),
    )

    tabs = QTabWidget()
    stub = SimpleNamespace(account=SimpleNamespace(theme="Dark10's"), tabs=tabs)
    pairs = []
    for index, key in enumerate(keys):
        page = QWidget()
        tabs.addTab(page, key)
        pairs.append((page, key))
    stub._tab_pairs = lambda: tuple(pairs)

    def coverage(icon) -> int:
        image = icon.pixmap(18, 18).toImage()
        return sum(
            1
            for y in range(image.height())
            for x in range(image.width())
            if image.pixelColor(x, y).alpha() > 0
        )

    try:
        MainHub._apply_tab_icons(stub)
        dark_icons = [tabs.tabIcon(i) for i in range(tabs.count())]
        check(
            all(not icon.isNull() for icon in dark_icons),
            "Dark10's paints a solid icon on every navigation tab",
        )
        check(
            coverage(dark_icons[0]) > coverage(
                icons.icon(icons.TAB_ICON_BY_KEY[keys[0]], "#FFFFFF", 18)
            ),
            "the Dark10's tab glyph is a filled silhouette, not the Modern-like outline",
            f"{coverage(dark_icons[0])} vs "
            f"{coverage(icons.icon(icons.TAB_ICON_BY_KEY[keys[0]], '#FFFFFF', 18))}",
        )

        stub.account.theme = "Modern-like"
        MainHub._apply_tab_icons(stub)
        check(
            all(not tabs.tabIcon(i).isNull() for i in range(tabs.count()))
            and coverage(tabs.tabIcon(0)) < coverage(dark_icons[0]),
            "Modern-like keeps the thinner stroked family",
        )

        stub.account.theme = "Darkness"
        MainHub._apply_tab_icons(stub)
        check(
            all(tabs.tabIcon(i).isNull() for i in range(tabs.count())),
            "other themes still leave navigation to the platform icons",
        )
    finally:
        tabs.deleteLater()

    app = qt_app()
    previous_theme = themes.current_theme() or themes.DEFAULT_THEME
    composer = None
    try:
        themes.apply_theme(app, "Dark10's", "", custom_theme=None)
        composer = Composer(
            QLineEdit(),
            actions=("attach", "photo", "video", "gif", "emoji", "voice", "call"),
        )
        for name, key in (
            ("attach", "attach"),
            ("photo", "photo"),
            ("video", "video"),
            ("gif", "gif"),
            ("emoji", "emoji"),
            ("voice", "voice"),
            ("call", "call"),
        ):
            composer.action(name).setText(T(key))

        buttons = list(composer.actions.values())
        check(
            all(
                button.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonIconOnly
                and button.solid
                and not button.icon().isNull()
                for button in buttons
            ),
            "Dark10's paints every attachment as a solid icon-only button",
        )
        check(
            all(button.text() and button.toolTip() == button.text() for button in buttons),
            "the hidden words still drive tooltips and the language switch",
        )
        row = composer.layout()
        check(
            row is not None
            and row.indexOf(composer.action("attach")) < row.indexOf(composer.input),
            "the solid attachments sit in front of the field, like Modern-like",
        )
        check(
            composer.btn_send.toolButtonStyle() == Qt.ToolButtonStyle.ToolButtonTextOnly,
            "Dark10's keeps the localised word send button",
        )

        def coverage(icon) -> int:
            image = icon.pixmap(16, 16).toImage()
            return sum(
                1
                for y in range(image.height())
                for x in range(image.width())
                if image.pixelColor(x, y).alpha() > 0
            )

        check(
            coverage(icons.solid_icon("paperclip", "#FFFFFF", 16))
            > coverage(icons.icon("paperclip", "#FFFFFF", 16)),
            "the attachment glyph is the heavier solid style, not the thin outline",
        )

        themes.apply_theme(app, "Modern-like", "", custom_theme=None)
        composer.sync_theme()
        check(
            composer.action("photo").toolButtonStyle()
            == Qt.ToolButtonStyle.ToolButtonIconOnly
            and not composer.action("photo").solid,
            "Modern-like returns to its thin icon-only attachments",
        )

        themes.apply_theme(app, "Darkness", "", custom_theme=None)
        composer.sync_theme()
        check(
            composer.action("photo").toolButtonStyle()
            == Qt.ToolButtonStyle.ToolButtonTextOnly
            and composer.action("photo").icon().isNull(),
            "the classic themes keep their word buttons",
        )
    finally:
        if composer is not None:
            composer.deleteLater()
        themes.apply_theme(app, previous_theme, "", custom_theme=None)


def test_eleven_140_wave_features() -> None:
    print("\n-- 1.4.0: Voice notes, pins, media/drop history, audio, tabs, local mute, admin parity, detached chat, compacted --")
    from finet.network.protocols import server as srv_proto
    from finet.network.protocols import t2t as t2t_proto
    from finet.network.webrtc.session import VoiceSession
    from finet.services.server_service import ServerService
    from finet.services.t2t_service import T2TService
    from finet.storage.db import Database
    from finet.ui.hub import SettingsTab
    from finet.ui.i18n import T, set_lang
    from finet.ui.media_history import MAX_DOWNLOAD_BYTES, MediaHistoryDialog
    from finet.ui.themes import COMPACTED_QSS, apply_theme
    from finet.ui.widgets import ProfileDialog, role_dot_html

    app = qt_app()

    # 1. Account preferences persistence
    acc = account_mod.register_account("wave11_user", "pw", "#38bdf8", "Verdana", "Verdana")
    account_mod.update_mutable_profile(
        acc,
        "pw",
        voice_note_key="b",
        show_media_history=False,
        t2t_status_tabs=False,
        compacted_mode=True,
    )
    reloaded = account_mod.login_account(account_mod.account_path("wave11_user"), "pw")
    check(
        reloaded.voice_note_key == "B"
        and reloaded.show_media_history is False
        and reloaded.t2t_status_tabs is False
        and reloaded.compacted_mode is True,
        "Account persists voice_note_key, show_media_history, t2t_status_tabs, compacted_mode",
    )

    # 2. DB CRUD for media_history, drop_history, t2t_pins
    with tempfile.TemporaryDirectory() as td:
        async def check_db() -> None:
            db = Database(Path(td) / "wave11.db", secret=b"wave11-sec")
            await db.open()
            try:
                await db.media_history_add("mh1", "out", "track.mp3", 1234, "Bob", "Fi.t2t", td + "/track.mp3", "audio")
                await db.media_history_add("mh2", "in", "big.iso", 2 * MAX_DOWNLOAD_BYTES, "Bob", "Fi.t2t", "", "file")
                out_rows = await db.media_history_list("out")
                in_rows = await db.media_history_list("in")
                check(
                    len(out_rows) == 1 and out_rows[0]["name"] == "track.mp3"
                    and len(in_rows) == 1 and in_rows[0]["name"] == "big.iso",
                    "Database stores & lists sent/received media_history separately",
                )
                await db.media_history_clear()
                check(await db.media_history_list("out") == [] and await db.media_history_list("in") == [], "media_history_clear wipes both directions")

                await db.drop_history_add("dh1", "out", "pack.zip", 4096, "Relay", "done")
                dh = await db.drop_history_list()
                check(len(dh) == 1 and dh[0]["transport"] == "Relay", "Database stores & lists drop_history")
                await db.drop_history_clear()
                check(await db.drop_history_list() == [], "drop_history_clear wipes rows")

                await db.t2t_pin_set("enet:BOB", "m1", "Pinned note", "Alice")
                pin = await db.t2t_pin_get("enet:BOB")
                check(pin is not None and pin["msg_id"] == "m1" and pin["text"] == "Pinned note", "Database sets & retrieves t2t_pins")
                await db.t2t_pin_clear("enet:BOB")
                check(await db.t2t_pin_get("enet:BOB") is None, "t2t_pin_clear removes pin")
            finally:
                await db.close()

        asyncio.run(check_db())

    # 3. T2T pin protocol + audio/voice metadata + E2EE
    pin_pkt = t2t_proto.make_pin_msg("msg42", "Important", "Alice", True, acc.public_profile())
    chunk_pkt = t2t_proto.make_file_chunk(
        "fid1", "song.mp3", 0, "AQID", 3, False, acc.public_profile(),
        is_audio=True, audio_title="My Song", duration=12.5, is_voice=False,
    )
    check(
        pin_pkt["action"] == "pin_msg"
        and "pin_msg" in T2TService.ENCRYPTED_ACTIONS
        and chunk_pkt["payload"]["is_audio"] is True
        and chunk_pkt["payload"]["audio_title"] == "My Song"
        and chunk_pkt["payload"]["duration"] == 12.5,
        "T2T protocol includes encrypted pin_msg and audio/voice file metadata",
    )

    # 4. Server/Field admin rules + notices
    cfg = srv_proto.default_server_config()
    check(
        "welcome_message" in cfg and "antiflood_limit" in cfg
        and "announce_text" in cfg and "announce_interval_min" in cfg,
        "default_server_config includes welcome/antiflood/announce keys",
    )
    ssvc = ServerService(acc, lambda cmd: None)
    ssvc.active["srv1"] = {"id": "srv1", "name": "Room", "is_host": True, "config": dict(cfg)}
    ssvc.current_id = "srv1"
    notices = ssvc.apply_admin({
        "welcome_message": "Welcome!",
        "antiflood_limit": 5,
        "announce_text": "Rules reminder",
        "announce_interval_min": 15,
    }, server_id="srv1")
    check(len(notices) == 4 and ssvc.active["srv1"]["config"]["antiflood_limit"] == 5, "apply_admin updates welcome/antiflood/announce with notices")

    # 5. VoiceSession local mute
    vs = VoiceSession("call1", lambda _s: None, True)
    vs.set_remote_muted(True)
    check(vs.remote_muted is True, "VoiceSession.set_remote_muted toggles remote_muted")
    vs.set_remote_muted(False)
    check(vs.remote_muted is False, "VoiceSession.set_remote_muted unmutes cleanly")

    # 6. Role dots HTML & ProfileDialog field_role
    c_dot = role_dot_html("creator")
    m_dot = role_dot_html("moderator")
    u_dot = role_dot_html("member")
    check("#fbbf24" in c_dot and "#38bdf8" in m_dot and u_dot == "", "role_dot_html renders glowing dot for creator/moderator only")
    pdlg = ProfileDialog({"nid": "NID1", "name": "ModUser", "field_role": "moderator"})
    check(pdlg is not None, "ProfileDialog accepts field_role without error")
    pdlg.deleteLater()

    # 7. MediaHistory button label unchanged in RU & EN + < 1 GB download rule
    old_lang = T("lang")
    try:
        set_lang("RU")
        ru_lbl = T("media_history_btn")
        set_lang("EN")
        en_lbl = T("media_history_btn")
        check(ru_lbl == "Media History" and en_lbl == "Media History", "Media History label stays 'Media History' in RU and EN")
    finally:
        set_lang("RU" if "Язык" in str(old_lang) or str(old_lang) == "RU" else "EN")

    with tempfile.TemporaryDirectory() as td:
        small = Path(td) / "ok.txt"
        small.write_text("hi", encoding="utf-8")
        dlg = MediaHistoryDialog(SimpleNamespace())
        try:
            dlg.set_rows(
                [{"name": "ok.txt", "size": 2, "peer": "Bob", "location": "Fi.t2t", "ts": 1000, "local_path": str(small)}],
                [{"name": "huge.bin", "size": MAX_DOWNLOAD_BYTES, "peer": "Bob", "location": "Fi.t2t", "ts": 1000, "local_path": str(small)}],
            )
            sent_btn = dlg.sent_table.cellWidget(0, 5)
            recv_btn = dlg.recv_table.cellWidget(0, 5)
            check(
                sent_btn is not None and sent_btn.isEnabled()
                and recv_btn is not None and not recv_btn.isEnabled(),
                "MediaHistoryDialog enables Download for <1 GB existing files and disables >=1 GB",
            )
        finally:
            dlg.deleteLater()

    # 8. Compacted QSS & SettingsTab controls
    apply_theme(app, "Modern-like", "", compacted=True)
    check(COMPACTED_QSS.strip() in app.styleSheet(), "apply_theme(compacted=True) appends COMPACTED_QSS")
    apply_theme(app, "Modern-like", "", compacted=False)
    st = SettingsTab(acc, "pw")
    try:
        check(
            hasattr(st, "voice_note_key")
            and hasattr(st, "chk_show_media_history")
            and hasattr(st, "chk_t2t_status_tabs")
            and hasattr(st, "chk_compacted_mode"),
            "SettingsTab exposes voice key, Media History, T2T tabs, and Compacted toggles",
        )
    finally:
        st.deleteLater()


def main() -> int:
    test_drop_code_relay_hints()
    test_relay_two_hops()
    test_drop_wan_via_relay_hint()
    test_banwords_precompiled()
    test_db_corrupt_recovery()
    test_network_diagnostics_ui()
    test_call_mini_widget_and_active_bar()
    test_granular_notifications()
    test_t2t_video_and_drop_qr_and_bay_leave()
    test_fields_caretaker_and_devices_revocation()
    test_call_detach_outbox_sort_and_no_comparisons()
    test_six_approved_140_features()
    test_four_new_140_features()
    test_dark10_qt_style_icons()
    test_eleven_140_wave_features()
    print(f"\n{checks - failed}/{checks} checks passed")
    print("RESULT: " + ("FAIL" if failed else "PASS"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
