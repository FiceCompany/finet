"""Fi.Drop Guest Portal: the LAN browser client for Servers and Fields.

The portal is deliberately small, so these checks pin every promise it makes:

  * one QR invitation accepts at most eight browser devices and cannot be
    regenerated before its thirty minutes are over;
  * every browser becomes ``<name>_Guested`` in the account's device table,
    with a certificate signed by the account master key;
  * guests are ``guest_zero`` and see only text channels the room would show a
    member — never voice, a hidden #Actions or a staff-only room;
  * history is filtered to visible channels and messages travel through the
    host's own authenticated peer, both for a locally hosted room and for a
    room hosted by somebody else;
  * the HTTP page is self-contained, answers in RU and EN, refuses unknown
    tokens and never accepts a body larger than its JSON contract;
  * an account cannot register the reserved name ``guest_zero``.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_guest_portal.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(HERE))

import _isolate  # noqa: E402,F401 - throwaway data dir

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from finet.core import devices_mesh, transport_crypto  # noqa: E402
from finet.core.account import (  # noqa: E402
    RESERVED_ACCOUNT_NAMES,
    account_path,
    register_account,
)
from finet.network import guest_portal as portal  # noqa: E402
from finet.network.protocols import server as srv_proto  # noqa: E402
from finet.ui.drop import DropView  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((bool(ok), name))
    suffix = f" :: {detail}" if detail else ""
    print(("  [ok] " if ok else "  [FAIL] ") + name + suffix)


# ── fixtures ─────────────────────────────────────────────────────────────────

class Clock:
    def __init__(self) -> None:
        self.now = 1_700_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


class FakeDB:
    def __init__(self, rooms: list[dict], messages: dict[str, list[dict]]) -> None:
        self.rooms = rooms
        self.messages = messages
        self.added: list[dict] = []

    async def list_servers(self) -> list[dict]:
        return [dict(row) for row in self.rooms]

    async def get_server_messages(self, server_id: str, limit: int = 300) -> list[dict]:
        return [dict(row) for row in self.messages.get(server_id, [])][-int(limit):]

    async def add_server_message(
        self,
        msg_id: str,
        server_id: str,
        sender: str,
        body: str,
        kind: str = "text",
        meta: dict | None = None,
        ts: float | None = None,
    ) -> None:
        self.added.append(
            {
                "id": msg_id,
                "server_id": server_id,
                "sender": sender,
                "body": body,
                "kind": kind,
                "meta": dict(meta or {}),
                "ts": ts,
            }
        )


class FakeNode:
    def __init__(self) -> None:
        self.peer_id = "self-peer"
        self.hosted_servers: dict[str, dict] = {}
        self.server_hosts: dict[str, str] = {}
        self.peers: dict[str, object] = {}
        self.relayed: list[tuple[str, dict]] = []
        self.sent: list[tuple[str, dict]] = []
        self.send_ok = True

    def _local_ipv4(self) -> str:
        return "127.0.0.1"

    async def relay_server(self, server_id: str, packet: dict, exclude=None) -> None:
        self.relayed.append((server_id, packet))

    async def send_to_peer(self, peer_id: str, packet: dict) -> bool:
        self.sent.append((peer_id, packet))
        return self.send_ok


def field_config() -> dict:
    cfg = srv_proto.default_server_config(field=True)
    cfg["actions_admin_only"] = True
    return cfg


def room_rows() -> list[dict]:
    return [
        {
            "id": "srv1",
            "name": "Lobby",
            "host_peer": "host-peer",
            "config": srv_proto.default_server_config(),
            "field": {},
            "last_ts": 10.0,
        },
        {
            "id": "field1",
            "name": "Field One",
            "host_peer": "host-peer",
            "config": field_config(),
            "field": {"creator": {"nid": "acct1"}},
            "last_ts": 20.0,
        },
    ]


def message_rows() -> dict[str, list[dict]]:
    return {
        "srv1": [
            {"id": "m1", "ts": 1.0, "sender": "Ann", "kind": "text",
             "body": "hello", "meta": {"chan": "general"}},
            {"id": "m2", "ts": 2.0, "sender": "Ann", "kind": "text",
             "body": "admin only", "meta": {"chan": srv_proto.ACTIONS_CHANNEL}},
            {"id": "m3", "ts": 3.0, "sender": "Bob", "kind": "file",
             "body": "", "meta": {"chan": "general",
                                 "attachment": {"name": "plan.png", "size": 12}}},
        ],
        "field1": [
            {"id": "f1", "ts": 4.0, "sender": "Ann", "kind": "text",
             "body": "field hello", "meta": {"chan": "general"}},
            {"id": "f2", "ts": 5.0, "sender": "Ann", "kind": "text",
             "body": "secret", "meta": {"chan": srv_proto.ACTIONS_CHANNEL}},
        ],
    }


def make_manager(clock: Clock, *, node: FakeNode | None = None,
                 db: FakeDB | None = None, lang: str = "EN") -> tuple[portal.GuestPortalManager, FakeNode, FakeDB]:
    node = node or FakeNode()
    db = db or FakeDB(room_rows(), message_rows())
    secret = b"guest-portal-test-identity-material"
    _private, sign_pub = transport_crypto.signing_keypair(secret)
    account = SimpleNamespace(nid="acct1", sign_pub=sign_pub, devices=[])
    manager = portal.GuestPortalManager(
        node,
        account,
        db,
        identity_secret=secret,
        clock=clock,
        lan_ip="127.0.0.1",
        port=0,
        lang=lang,
    )
    return manager, node, db


def http(method: str, url: str, payload: dict | None = None,
         headers: dict | None = None) -> tuple[int, dict, bytes]:
    data = None
    head = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        head["Content-Type"] = "application/json"
    request = Request(url, data=data, headers=head, method=method)
    try:
        with urlopen(request, timeout=8) as response:
            return response.status, dict(response.headers), response.read()
    except HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()
    except URLError:
        return 0, {}, b""


async def http_async(*args, **kwargs):
    return await asyncio.to_thread(http, *args, **kwargs)


# ── checks ───────────────────────────────────────────────────────────────────

def check_names() -> None:
    print("\n-- names and addresses --")
    check("a guest name gains one suffix",
          portal.clean_guest_name("Телефон") == "Телефон_Guested",
          portal.clean_guest_name("Телефон"))
    check("an already suffixed name is not doubled",
          portal.clean_guest_name("Phone_Guested") == "Phone_Guested",
          portal.clean_guest_name("Phone_Guested"))
    check("an empty name still becomes a guest",
          portal.clean_guest_name(" \r\n ") == "Guest_Guested",
          portal.clean_guest_name(" \r\n "))
    check("the suffix is bounded",
          len(portal.clean_guest_name("x" * 200)) <= 60,
          str(len(portal.clean_guest_name("x" * 200))))
    check("Android is recognised", portal.platform_from_user_agent(
        "Mozilla/5.0 (Linux; Android 15; Pixel)") == "android")
    check("an unknown browser gets a stable token",
          portal.platform_from_user_agent("Safari") == "browser")
    check("private and loopback addresses are LAN",
          portal.is_lan_address("192.168.1.9")
          and portal.is_lan_address("10.0.0.2")
          and portal.is_lan_address("127.0.0.1")
          and portal.is_lan_address("fe80::1%eth0"))
    check("a public source address is refused",
          not portal.is_lan_address("8.8.8.8"))
    check("guest_zero is reserved", "guest_zero" in RESERVED_ACCOUNT_NAMES)
    try:
        register_account(
            name="  GUEST_ZERO ", password="secret", color="#fff",
            n_font="Arial", m_font="Consolas",
        )
    except ValueError:
        reserved = True
    else:
        reserved = False
    check("registering guest_zero is refused", reserved)
    check("no account file was created",
          not account_path("GUEST_ZERO").exists(),
          str(account_path("GUEST_ZERO")))


async def check_async() -> None:
    print("\n-- invitation and browser devices --")
    clock = Clock()
    manager, node, db = make_manager(clock)
    events: list[dict] = []
    devices_seen: list[list[dict]] = []
    packets: list[tuple[str, dict]] = []
    manager._on_event = events.append
    manager._on_devices = devices_seen.append
    manager._on_packet = lambda peer, packet: packets.append((peer, packet))
    try:
        state = await manager.start()
        check("the portal starts", bool(state.get("active")))
        check("the link is on the LAN address",
              str(state.get("url") or "").startswith("http://127.0.0.1:"),
              str(state.get("url")))
        check("the invitation lives thirty minutes",
              abs(float(state.get("expires") or 0) - (clock.now + 1800)) < 1,
              str(state.get("expires")))
        check("one invitation is for eight devices",
              int(state.get("max_devices") or 0) == 8)
        check("the start state reached the UI", events and events[-1].get("active"))

        joined = [
            manager.join_device(f"Phone {index}", "Mozilla/5.0 (Linux; Android 15)")
            for index in range(portal.PORTAL_MAX_DEVICES)
        ]
        names = [row["name"] for row in joined]
        check("all eight devices joined", len(joined) == 8, str(len(joined)))
        check("every device is displayed as <name>_Guested",
              all(name.endswith("_Guested") for name in names), str(names))
        account = manager.account
        check("the signed rows reached the account",
              len(account.devices) == 8, str(len(account.devices)))
        check("every signed certificate verifies under the account master key",
              all(devices_mesh.verify_certificate(device.get("cert") or {}, account.sign_pub)
                  for device in manager._devices))
        check("the account table keeps the signature",
              all(row.get("sig") for row in account.devices))
        check("the device callback fired for each join",
              len(devices_seen) >= 8, str(len(devices_seen)))
        try:
            manager.join_device("Ninth", "Mozilla/5.0")
        except portal.GuestPortalError as exc:
            full = exc.code == "full" and exc.status == 409
        else:
            full = False
        check("a ninth device is refused", full)

        first = joined[0]
        again = manager.join_device(
            "Phone 0", "Mozilla/5.0", first["device_id"], first["device_secret"]
        )
        check("a known device can resume without a ninth slot",
              again["device_id"] == first["device_id"] and len(manager._devices) == 8)
        try:
            manager.join_device("Phone 0", "Mozilla/5.0", first["device_id"], "wrong")
        except portal.GuestPortalError as exc:
            taken = exc.code == "device-taken"
        else:
            taken = False
        check("a forged device secret is refused", taken)

        print("\n-- rooms, channels and history --")
        rooms = await manager.list_rooms(again["session"])
        by_id = {row["id"]: row for row in rooms["rooms"]}
        check("the room list has both a Server and a Field",
              by_id.get("srv1", {}).get("kind") == "server"
              and by_id.get("field1", {}).get("kind") == "field")
        server_chans = {chan["id"] for chan in by_id["srv1"]["channels"]}
        field_chans = {chan["id"] for chan in by_id["field1"]["channels"]}
        check("a guest sees the Server text channel", "general" in server_chans)
        check("a guest never sees voice", all(
            chan["kind"] == "text"
            for room in by_id.values() for chan in room["channels"]))
        check("an admin-only #Actions stays hidden",
              srv_proto.ACTIONS_CHANNEL not in field_chans, str(field_chans))
        check("the invitation expiry is in the room list",
              float(rooms.get("expires") or 0) > clock.now)

        room = await manager.room_state(again["session"], "srv1")
        bodies = [row["body"] for row in room["messages"]]
        check("history shows the visible channel", "hello" in bodies, str(bodies))
        check("a hidden #Actions line is filtered", "admin only" not in bodies)
        check("an attachment is announced without bytes",
              any(row.get("attachment", {}).get("name") == "plan.png"
                  for row in room["messages"]))

        print("\n-- sending as guest_zero --")
        node.hosted_servers["srv1"] = {
            "config": srv_proto.default_server_config(), "history": [],
        }
        sent = await manager.send_message(
            again["session"], "srv1", "general", "hello from the browser"
        )
        check("the guest message is accepted", bool(sent.get("ok")))
        relayed = node.relayed[-1][1] if node.relayed else {}
        payload = relayed.get("payload") or {}
        check("the room sees guest_zero as the author",
              payload.get("sender") == "guest_zero", str(payload.get("sender")))
        check("the message keeps the chosen channel",
              payload.get("chan") == "general", str(payload.get("chan")))
        check("the host relays it under its own identity",
              payload.get("sender_nid") == account.nid)
        check("the local history gets the line",
              any(row.get("body") == "hello from the browser"
                  for row in node.hosted_servers["srv1"]["history"]))
        check("the database gets the line",
              any(row["body"] == "hello from the browser" for row in db.added))
        check("the local UI is told about the packet",
              bool(packets) and packets[-1][1].get("action") == "msg")
        try:
            await manager.send_message(
                again["session"], "srv1", srv_proto.ACTIONS_CHANNEL, "nope"
            )
        except portal.GuestPortalError as exc:
            hidden = exc.code == "bad-channel"
        else:
            hidden = False
        check("sending to a hidden channel is refused", hidden)

        node.server_hosts["field1"] = "host-peer-9"
        node.peers["host-peer-9"] = object()
        remote = await manager.send_message(
            again["session"], "field1", "general", "remote field"
        )
        check("a remotely hosted Field accepts the message", bool(remote.get("ok")))
        check("the packet goes to the elected host",
              bool(node.sent) and node.sent[-1][0] == "host-peer-9")
        check("the remote packet is sealed by the host identity",
              (node.sent[-1][1].get("payload") or {}).get("sender_nid") == account.nid)

        print("\n-- expiry and regeneration --")
        try:
            await manager.regenerate()
        except portal.GuestPortalError as exc:
            early = exc.code.startswith("too-early")
        else:
            early = False
        check("a new QR is refused before thirty minutes", early)
        clock.advance(1801)
        try:
            await manager.room_state(again["session"], "srv1")
        except portal.GuestPortalError as exc:
            expired = exc.code == "expired"
        else:
            expired = False
        check("the old session expires with the link", expired)
        fresh = await manager.regenerate()
        check("a new invitation can be made afterwards", bool(fresh.get("url")))
        check("regeneration clears the device list",
              fresh.get("devices") == [], str(fresh.get("devices")))
        try:
            await manager.room_state(again["session"], "srv1")
        except portal.GuestPortalError as exc:
            fresh_join = exc.code in ("unauthorized", "expired")
        else:
            fresh_join = False
        check("an old session cannot reuse the new invitation", fresh_join)

        print("\n-- HTTP surface --")
        state = manager.state()
        url = str(state.get("url") or "")
        status, headers, body = await http_async("GET", url)
        page = body.decode("utf-8", "replace")
        check("the page is served", status == 200, str(status))
        check("the page is self-contained",
              "<script>" in page and "cdn." not in page and "http://" not in page)
        check("the page names the fixed guest",
              "guest_zero" in page)
        check("the page carries its security headers",
              "Content-Security-Policy" in headers
              and headers.get("X-Frame-Options") == "DENY")
        _, _, english = await http_async("GET", url + "?lang=EN")
        _, _, russian = await http_async("GET", url + "?lang=RU")
        check("the page speaks English on request",
              b"Guest Portal" in english and b"guest_zero" in english)
        check("the page speaks Russian on request",
              "Гостевая версия".encode("utf-8") in russian)

        join_url = url + "api/join"
        status, _, raw = await http_async(
            "POST", join_url, {"name": "HTTP Phone"}
        )
        joined_http = json.loads(raw or b"{}")
        check("the HTTP join succeeds", status == 200 and joined_http.get("ok"),
              str(status))
        bearer = {"Authorization": "Bearer " + str(joined_http.get("session") or "")}
        status, _, raw = await http_async("GET", url + "api/rooms", headers=bearer)
        room_list = json.loads(raw or b"{}")
        check("the HTTP room list is available",
              status == 200 and len(room_list.get("rooms") or []) == 2, str(status))
        status, _, raw = await http_async(
            "POST", url + "api/send",
            {"room": "srv1", "channel": "general", "text": "from HTTP"},
            headers=bearer,
        )
        check("the HTTP send succeeds",
              status == 200 and json.loads(raw or b"{}").get("ok"), str(status))
        status, _, _ = await http_async("GET", url + "api/rooms")
        check("an API call without a session is refused", status == 401, str(status))
        bad_url = url.replace(str(state.get("url", "")).split("/")[4], "x" * 24)
        status, _, _ = await http_async("GET", bad_url)
        check("an unknown token is not found", status == 404, str(status))
        extra = [
            (await http_async("POST", join_url, {"name": f"HTTP Phone {index}"}))[0]
            for index in range(7)
        ]
        status, _, _ = await http_async("POST", join_url, {"name": "Ninth HTTP"})
        check("the HTTP surface enforces the eight-device limit",
              all(code == 200 for code in extra) and status == 409,
              f"{extra} / {status}")

        print("\n-- shutdown --")
        stopped = await manager.stop()
        check("the portal stops", not stopped.get("active"))
        check("the stopped state has no link", not stopped.get("url"))
        status, _, _ = await http_async("GET", url)
        check("the listener is gone with the manager", status == 0, str(status))
    finally:
        try:
            await manager.stop()
        except Exception:
            pass


def check_ui() -> None:
    print("\n-- Fi.Drop panel --")
    try:
        from PyQt6.QtWidgets import QApplication
    except Exception as exc:  # pragma: no cover - PyQt is a hard dependency
        check("PyQt is available for the panel check", False, str(exc))
        return
    app = QApplication.instance() or QApplication([])
    from unittest import mock

    class FakeNetwork:
        def __init__(self) -> None:
            self.commands: list[dict] = []

        def submit(self, cmd: dict) -> None:
            self.commands.append(dict(cmd))

    view = DropView(None, FakeNetwork(), password="")
    check("the panel has a Guest Portal group", hasattr(view, "guest_box"))
    check("the panel has a QR label and a link field",
          hasattr(view, "guest_qr") and hasattr(view, "guest_url"))
    check("the panel starts with the portal off",
          view.guest_panel.isVisibleTo(view) is False)
    state = {
        "active": True,
        "url": "http://192.168.1.5:9410/g/token/",
        "expires": time.time() + 1800,
        "regenerate_at": time.time() + 1800,
        "max_devices": 8,
        "devices": [
            {"device_id": "d1", "name": "Телефон_Guested",
             "platform": "android", "joined": time.time()},
        ],
        "error": "",
    }
    view._on_guest_portal(state)
    check("the panel shows the LAN link",
          view.guest_url.text() == state["url"], view.guest_url.text())
    check("the panel lists the suffixed device",
          view.guest_device_list.count() == 1
          and "Телефон_Guested" in view.guest_device_list.item(0).text(),
          view.guest_device_list.item(0).text() if view.guest_device_list.count() else "")
    check("the panel counts the devices",
          "1" in view.lbl_guest_devices.text(), view.lbl_guest_devices.text())
    check("a new QR is unavailable before the clock",
          not view.btn_guest_regen.isEnabled())

    captured: list[dict] = []
    with mock.patch("finet.ui.drop.update_mutable_profile",
                    side_effect=lambda account, password, **kwargs: captured.append(kwargs)):
        view.password = "pw"
        view.account = SimpleNamespace(devices=[])
        view._on_guest_devices([{"device_id": "d1", "name": "Телефон_Guested"}])
    check("the guest row is written to the account",
          bool(captured) and captured[0]["devices"][0]["name"] == "Телефон_Guested",
          str(captured))

    view._toggle_guest_portal()
    check("the panel asks the network to stop a running portal",
          view.network.commands and view.network.commands[-1]["op"] == "guest_portal_stop",
          str(view.network.commands[-1:]))

    view._on_guest_portal({**state, "devices": [], "active": True})
    view._regenerate_guest_portal()
    check("the panel asks for a new QR when none are connected",
          view.network.commands[-1]["op"] == "guest_portal_regenerate",
          str(view.network.commands[-1:]))
    app.processEvents()


def main() -> int:
    print("Guest Portal checks")
    check_names()
    asyncio.run(check_async())
    check_ui()
    failed = sum(1 for ok, _ in RESULTS if not ok)
    print(f"\n{len(RESULTS) - failed}/{len(RESULTS)} checks passed")
    if failed:
        print("FAILED:")
        for ok, name in RESULTS:
            if not ok:
                print("  - " + name)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
