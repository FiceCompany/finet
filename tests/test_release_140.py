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

        async def send_via_relay(self, to_nid, inner, hops=1, exclude=None) -> bool:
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

    account_mod.update_mutable_profile(acc, "pw", notify_servers=False, notify_drop=False)
    reloaded = account_mod.login_account(account_mod.account_path(acc.name), "pw")
    check(
        reloaded.notify_servers is False and reloaded.notify_drop is False and reloaded.notify_t2t is True,
        "per-source notification flags persist inside .fdbt",
    )
    check(not account_mod.notification_allowed(reloaded, "servers"), "disabled server notifications gate cleanly")
    check(not account_mod.notification_allowed(reloaded, "drop"), "disabled drop notifications gate cleanly")
    check(account_mod.notification_allowed(reloaded, "t2t"), "t2t notifications stay allowed")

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


def main() -> int:
    test_drop_code_relay_hints()
    test_relay_two_hops()
    test_drop_wan_via_relay_hint()
    test_banwords_precompiled()
    test_db_corrupt_recovery()
    test_network_diagnostics_ui()
    test_call_mini_widget_and_active_bar()
    test_granular_notifications()
    print(f"\n{checks - failed}/{checks} checks passed")
    print("RESULT: " + ("FAIL" if failed else "PASS"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
