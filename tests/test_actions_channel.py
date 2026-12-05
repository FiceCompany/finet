"""The locked #Actions channel of a Field.

A Field owns a fixed administration channel that cannot be renamed or deleted.
The creator may switch it off or hide it from non-administrators, and an old
Field transcript without the channel must gain it when it is loaded again.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_actions_channel.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir

from finet.network.protocols import server as srv_proto  # noqa: E402
from finet.services.server_service import ServerService  # noqa: E402

RESULTS: list[tuple[bool, str]] = []


def check(name: str, ok: bool) -> None:
    RESULTS.append((bool(ok), name))
    print(("  [ok] " if ok else "  [FAIL] ") + name)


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


def _account(nid: str = "creator", snpid: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        nid=nid,
        snpid=snpid,
        name="Ann",
        color="#ffffff",
        n_font="Arial",
        m_font="Consolas",
        status="online",
        description="",
        gender="none",
        mood_color="",
        mood_label="",
    )


def _field_service(account: SimpleNamespace) -> tuple[ServerService, dict]:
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
    return service, room


def test_service() -> None:
    print("\n-- room service --")
    creator = _account()
    service, room = _field_service(creator)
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
        "a message to a switched-off #Actions is refused",
        service.send_chat("hello", channel=srv_proto.ACTIONS_CHANNEL, server_id="field1")
        is None,
    )

    room["config"]["actions_enabled"] = True
    check(
        "the creator may write in #Actions",
        service.send_chat("hello", channel=srv_proto.ACTIONS_CHANNEL, server_id="field1")
        is not None,
    )

    member = _account(nid="member")
    member_service, member_room = _field_service(member)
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


def main() -> int:
    test_protocol()
    test_service()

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
