"""The locked, read-only #Actions channel of a Field.

A Field owns a fixed administration channel that cannot be renamed or deleted.
Nobody writes in it: the host fills it with room events and with a delivery
report for every chat line, so the channel is a truthful log rather than a
second chat.  The creator may switch it off or hide it from non-administrators,
and an old Field transcript without the channel must gain it when loaded again.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_actions_channel.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir

from finet.network.node import FinetNode  # noqa: E402
from finet.network.protocols import server as srv_proto  # noqa: E402
from finet.services.server_service import ServerService  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((bool(ok), name))
    suffix = f" ({detail})" if detail else ""
    print(("  [ok] " if ok else "  [FAIL] ") + name + suffix)


def test_protocol() -> None:
    print("\n-- protocol --")
    rooms = srv_proto.default_server_config()
    fields = srv_proto.default_server_config(field=True)
    check(
        "a server has no #Actions",
        all(c["id"] != srv_proto.ACTIONS_CHANNEL for c in srv_proto.channels_of(rooms)),
    )
    check(
        "a Field starts with #Actions",
        any(c["id"] == srv_proto.ACTIONS_CHANNEL for c in srv_proto.channels_of(fields)),
    )
    check("the channel is not renameable", srv_proto.apply_channel_op(
        fields, "rename", chan=srv_proto.ACTIONS_CHANNEL, name="renamed"
    ) == (False, None))
    check("the channel is not deletable", srv_proto.apply_channel_op(
        fields, "delete", chan=srv_proto.ACTIONS_CHANNEL
    ) == (False, None))
    check("the chat and voice channels stay renameable", srv_proto.apply_channel_op(
        fields, "rename", chan=srv_proto.GENERAL_CHANNEL, name="lobby"
    )[0])

    old = {"channels": [{"id": "general", "kind": "text", "name": ""}]}
    srv_proto.ensure_field_channels(old)
    check(
        "an old Field gains #Actions on load",
        any(c["id"] == srv_proto.ACTIONS_CHANNEL for c in srv_proto.channels_of(old)),
    )
    check("the default flags are on", old.get("actions_enabled") is True)

    visible = dict(fields)
    visible["actions_admin_only"] = True
    check(
        "an admin still sees #Actions",
        any(c["id"] == srv_proto.ACTIONS_CHANNEL
            for c in srv_proto.visible_channels(visible, is_admin=True)),
    )
    check(
        "a member does not see an admin-only #Actions",
        all(c["id"] != srv_proto.ACTIONS_CHANNEL
            for c in srv_proto.visible_channels(visible, is_admin=False)),
    )
    visible["actions_enabled"] = False
    check(
        "a switched-off #Actions is hidden from everyone",
        all(c["id"] != srv_proto.ACTIONS_CHANNEL
            for c in srv_proto.visible_channels(visible, is_admin=True)),
    )

    changed, notice = srv_proto.apply_channel_op(
        fields, "actions", actions_enabled=False, actions_admin_only=True
    )
    check("the creator can switch #Actions off", changed and notice is not None)
    check("the off flag is stored", fields.get("actions_enabled") is False)
    check("the admin-only flag is stored", fields.get("actions_admin_only") is True)

    packet = srv_proto.actions_packet(
        {"key": "notice_actions_join", "args": {"name": "Ann"}}, "field1"
    )
    payload = packet["payload"]
    check(
        "an actions line is a system message in #Actions",
        packet["action"] == "msg"
        and payload["kind"] == "system"
        and payload["chan"] == srv_proto.ACTIONS_CHANNEL
        and payload["server_id"] == "field1",
    )
    check("an actions line carries a timestamp", float(payload["ts"]) > 0)
    names = srv_proto.compact_names(["Ann", "Bob", "Ann"] + [f"M{i}" for i in range(20)])
    check(
        "a long participant list is shortened honestly",
        names.startswith("Ann, Bob") and names.endswith("+10"),
        names,
    )


def _account(nid: str = "creator", snpid: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        nid=nid,
        snpid=snpid,
        name="Ann" if nid == "creator" else "Mia",
        color="#ffffff",
        n_font="Arial",
        m_font="Consolas",
        status="online",
        description="",
        gender="none",
        mood_color="",
        mood_label="",
    )


def _field_service(account: SimpleNamespace) -> tuple[ServerService, dict, list]:
    commands: list = []
    service = ServerService(account, commands.append)
    cfg = srv_proto.default_server_config(field=True)
    room = {
        "id": "field1",
        "name": "Field",
        "host_peer": "peer1",
        "room_key": "key",
        "join_code": "",
        "is_host": True,
        "config": cfg,
        "history": [],
        "members": {},
        "boards": {},
        "field": {"creator": {"nid": account.nid, "name": account.name}},
    }
    service.active["field1"] = room
    service.current_id = "field1"
    return service, room, commands


def test_service() -> None:
    print("\n-- room service --")
    creator = _account()
    service, room, commands = _field_service(creator)
    check(
        "the creator can switch #Actions off",
        service.set_field_actions(False, True, server_id="field1"),
    )
    check(
        "the room config carries the new flags",
        room["config"]["actions_enabled"] is False
        and room["config"]["actions_admin_only"] is True,
    )
    check(
        "the creator cannot write in #Actions",
        service.send_chat("hello", channel=srv_proto.ACTIONS_CHANNEL, server_id="field1")
        is None,
    )

    room["config"]["actions_enabled"] = True
    check(
        "the creator still cannot write in an enabled #Actions",
        service.send_chat("hello", channel=srv_proto.ACTIONS_CHANNEL, server_id="field1")
        is None,
    )

    member = _account(nid="member")
    member_service, member_room, _cmd = _field_service(member)
    member_room["is_host"] = False
    member_room["field"] = {"creator": {"nid": "creator", "name": "Ann"}}
    member_room["config"]["actions_admin_only"] = True
    check(
        "a member cannot write in an admin-only #Actions",
        member_service.send_chat("hello", channel=srv_proto.ACTIONS_CHANNEL, server_id="field1")
        is None,
    )
    check(
        "a member can still write in the general chat",
        member_service.send_chat("hello", channel=srv_proto.GENERAL_CHANNEL, server_id="field1")
        is not None,
    )

    # A configuration change is a room event, so its notice lives in #Actions
    # while the log is on.  Switching it off must fall back to the general chat
    # rather than silently swallowing the line.
    commands.clear()
    notices = service.apply_admin({"videos_enabled": False}, server_id="field1")
    actions = [
        op.get("packet") or {}
        for op in commands
        if op.get("op") == "relay_server"
        and (op.get("packet") or {}).get("payload", {}).get("chan")
        == srv_proto.ACTIONS_CHANNEL
    ]
    check(
        "an admin notice goes to #Actions",
        bool(notices) and len(actions) >= 1,
        str(len(actions)),
    )
    check(
        "the #Actions notice is persisted",
        any(
            op.get("op") == "save_server_msg"
            and (op.get("meta") or {}).get("chan") == srv_proto.ACTIONS_CHANNEL
            for op in commands
        ),
    )

    room["config"]["actions_enabled"] = False
    commands.clear()
    service.apply_admin({"videos_enabled": True}, server_id="field1")
    fallback = [
        op.get("packet") or {}
        for op in commands
        if op.get("op") == "relay_server"
        and (op.get("packet") or {}).get("action") == "msg"
        and (op.get("packet") or {}).get("payload", {}).get("kind") == "system"
    ]
    check(
        "a disabled log falls back to the general chat",
        bool(fallback)
        and all("chan" not in (p.get("payload") or {}) for p in fallback),
        str(fallback),
    )


def _host_node(account: SimpleNamespace) -> tuple[FinetNode, list, list]:
    node = object.__new__(FinetNode)
    node.account = account
    node.peer_id = "peer-host"
    node.hosted_servers = {
        "field1": {
            "id": "field1",
            "field": {"creator": {"nid": account.nid, "name": account.name}},
            "config": srv_proto.default_server_config(field=True),
            "history": [],
        }
    }
    node.server_members = {"field1": {"p1"}}
    node.server_member_profiles = {
        "field1": {"p1": {"nid": "member", "name": "Mia"}}
    }
    relayed: list = []
    emitted: list = []

    async def fake_relay(server_id, packet, exclude=None):
        relayed.append(packet)

    node.relay_server = fake_relay  # type: ignore[method-assign]
    node.on_packet = lambda _peer, packet: emitted.append(packet)
    return node, relayed, emitted


def test_delivery_log() -> None:
    print("\n-- host delivery log --")
    node, relayed, emitted = _host_node(_account())

    asyncio.run(
        node._emit_room_action(
            "field1", {"key": "notice_actions_join", "args": {"name": "Mia"}}
        )
    )
    check(
        "the host writes a system line into #Actions",
        bool(relayed)
        and relayed[-1]["payload"]["kind"] == "system"
        and relayed[-1]["payload"]["chan"] == srv_proto.ACTIONS_CHANNEL,
        str(relayed[-1:]),
    )
    check("the log line is relayed to the room", len(relayed) == 1)
    node._deliver_room_system("field1", relayed[-1])
    check(
        "the host receives its own system line",
        bool(emitted) and emitted[-1]["payload"]["id"] == relayed[-1]["payload"]["id"],
        str(emitted[-1:]),
    )

    message = {
        "id": "m1",
        "kind": "text",
        "chan": "general",
        "sender": "Ann",
        "sender_nid": "creator",
        "body": "hello",
    }
    before = len(relayed)
    asyncio.run(node._log_room_delivery("field1", message, {"p1"}))
    check("a delivered message produces one log line", len(relayed) == before + 1)
    notice = relayed[-1]["payload"]["notice"]
    check(
        "delivery to everyone is reported as such",
        notice["key"] == "notice_actions_delivery_all"
        and notice["args"]["delivered"] == 2
        and notice["args"]["total"] == 2
        and "Ann" in notice["args"]["names"]
        and "Mia" in notice["args"]["names"],
        str(notice),
    )

    before = len(relayed)
    asyncio.run(node._log_room_delivery("field1", message, set()))
    notice = relayed[-1]["payload"]["notice"]
    check(
        "a missed recipient is named",
        len(relayed) == before + 1
        and notice["key"] == "notice_actions_delivery_partial"
        and notice["args"]["delivered"] == 1
        and notice["args"]["failed"] == "Mia",
        str(notice),
    )

    before = len(relayed)
    asyncio.run(
        node._log_room_delivery(
            "field1", dict(message, kind="system"), set()
        )
    )
    check("system lines do not log their own delivery", len(relayed) == before)

    node.server_members["field1"] = set()
    node.server_member_profiles["field1"] = {}
    before = len(relayed)
    asyncio.run(node._log_room_delivery("field1", message, set()))
    check("a solo room keeps the log quiet", len(relayed) == before)


def main() -> int:
    test_protocol()
    test_service()
    test_delivery_log()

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
