"""Server lifecycle regression checks.

Covers two user reports:

  (#12) "if the host crashes, the members are not kicked (but they should be)".
        The drop path is: FinetNode._prune_dead_peers -> _forget_dead_peer ->
        on_peer_lost, which the NetworkThread turns into a peer_lost signal,
        the hub forwards to ServersView.on_peer_lost, which calls
        ServerWindow.host_gone_now (or _kick_room when no window is open).
        A member whose host merely goes quiet is kicked after
        HOST_GONE_AFTER_ATTEMPTS failed rejoins.

  (#14) "creating a server does not check that it collides with another one".
        ServerService.create_server rejects an empty name, a name that is
        already used (case-insensitively) and a duplicate server id;
        join_server rejects joining a room that is already active.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_server_lifecycle.py
"""
from __future__ import annotations

import asyncio
import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from finet.core.account import Account
from finet.core.e2ee import public_key_b64
from finet.core.identity import (
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network import node as node_mod
from finet.services.server_service import DuplicateServerError, ServerService
from finet.ui import i18n
from finet.ui.servers import ServerWindow, ServersView

failed = 0


def check(cond: bool, msg: str, detail: str = "") -> bool:
    global failed
    if cond:
        print(f"  [ok] {msg}")
    else:
        failed += 1
        suffix = f" :: {detail}" if detail else ""
        print(f"  [FAIL] {msg}{suffix}")
    return bool(cond)


def make_account(name: str) -> Account:
    seed, salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    return Account(
        name=name, password_hash="x", password_salt=salt, color="#ffffff",
        n_font="Verdana", m_font="Verdana", nid=generate_nid(seed),
        linklocal=generate_linklocal(seed), identity_salt=salt,
        peer_pub=pub.hex(), peer_priv_enc=priv.hex(), snpid=generate_snpid(seed),
        ecdh_pub=public_key_b64(priv),
    )


# ── tiny fakes ──────────────────────────────────────────────────────────────
class FakeSignal:
    def __init__(self) -> None:
        self.emitted: list = []
        self._slots: list = []

    def connect(self, slot) -> None:
        self._slots.append(slot)

    def emit(self, *args) -> None:
        self.emitted.append(args)
        for slot in list(self._slots):
            slot(*args)


class DeadConn:
    alive = False

    def __init__(self, peer_id: str) -> None:
        self.peer_id = peer_id


class LiveConn:
    alive = True

    def __init__(self, peer_id: str) -> None:
        self.peer_id = peer_id


# ── #12a: node prune fires on_peer_lost and schedules server cleanup ────────
def test_prune_dead_peer_fires_callback() -> None:
    print("\n-- node: pruning a dead peer notifies listeners --")

    scheduled: list = []

    class Stub:
        pass

    stub = Stub()
    stub.peers = {"P1": DeadConn("P1"), "P2": LiveConn("P2")}
    stub.on_peer_lost = lambda pid: lost.append(pid)
    stub._loop = None  # no loop -> skip the threadsafe scheduling branch
    stub.relay_service = types.SimpleNamespace(forget=lambda conn: forgotten.append(conn.peer_id))
    stub._drop_relay_peers = lambda conn: dropped.append(conn.peer_id)

    async def _remove_peer_from_servers(conn):  # pragma: no cover - not run here
        scheduled.append(conn.peer_id)

    stub._remove_peer_from_servers = _remove_peer_from_servers

    lost: list = []
    forgotten: list = []
    dropped: list = []

    stub._forget_dead_peer = types.MethodType(node_mod.FinetNode._forget_dead_peer, stub)
    prune = types.MethodType(node_mod.FinetNode._prune_dead_peers, stub)
    prune()

    check(lost == ["P1"], "on_peer_lost fired for the dead peer only", str(lost))
    check(forgotten == ["P1"], "relay_service.forget called for the dead peer", str(forgotten))
    check(dropped == ["P1"], "_drop_relay_peers called for the dead peer", str(dropped))
    check("P1" not in stub.peers, "the dead peer was evicted from node.peers")
    check("P2" in stub.peers, "the live peer was left alone")


def test_prune_skips_replaced_connection() -> None:
    print("\n-- node: a re-dialled connection is not evicted by a stale prune --")

    class Stub:
        pass

    live = LiveConn("P1")
    dead = DeadConn("P1")
    stub = Stub()
    # The healthy re-dial already replaced the dead entry under the same id.
    stub.peers = {"P1": live}
    lost: list = []
    stub.on_peer_lost = lambda pid: lost.append(pid)
    stub._loop = None
    stub.relay_service = types.SimpleNamespace(forget=lambda conn: None)
    stub._drop_relay_peers = lambda conn: None
    stub._remove_peer_from_servers = lambda conn: None

    # Hand the *dead* object to the forget path directly: prune must not evict
    # the live replacement, and forget must not fire for a mismatched entry.
    stub._forget_dead_peer = types.MethodType(node_mod.FinetNode._forget_dead_peer, stub)
    prune = types.MethodType(node_mod.FinetNode._prune_dead_peers, stub)
    stub.peers = {"P1": live}  # only the live one present
    prune()
    check(lost == [], "pruning a table with only live peers notifies nobody", str(lost))
    check("P1" in stub.peers, "the live replacement survives the prune")

    # Now simulate the guard: a dead conn whose id maps to a different object.
    stub.peers = {"P1": live}
    forget = types.MethodType(node_mod.FinetNode._forget_dead_peer, stub)
    # _prune_dead_peers would have skipped this via the identity guard; calling
    # forget directly still must not raise and must notify for the dead conn.
    forget(dead)
    check(lost == ["P1"], "forget notifies for the dead connection", str(lost))


def test_forget_schedules_server_cleanup_on_loop() -> None:
    print("\n-- node: forget schedules _remove_peer_from_servers on the running loop --")

    async def scenario() -> list:
        scheduled: list = []

        class Stub:
            pass

        stub = Stub()
        stub.peers = {}
        stub.on_peer_lost = lambda pid: None
        stub.relay_service = types.SimpleNamespace(forget=lambda conn: None)
        stub._drop_relay_peers = lambda conn: None

        async def _remove_peer_from_servers(conn):
            scheduled.append(conn.peer_id)

        stub._remove_peer_from_servers = _remove_peer_from_servers
        stub._loop = asyncio.get_running_loop()

        forget = types.MethodType(node_mod.FinetNode._forget_dead_peer, stub)
        forget(DeadConn("P9"))
        # Let the scheduled coroutine run.
        await asyncio.sleep(0.05)
        return scheduled

    scheduled = asyncio.run(scenario())
    check(scheduled == ["P9"], "the server-cleanup coroutine ran on the loop", str(scheduled))


def test_forget_swallows_errors() -> None:
    print("\n-- node: a raising on_peer_lost must not break the prune --")

    class Stub:
        pass

    stub = Stub()
    stub.peers = {"P1": DeadConn("P1")}
    stub._loop = None
    stub.relay_service = types.SimpleNamespace(forget=lambda conn: (_ for _ in ()).throw(RuntimeError("boom")))
    stub._drop_relay_peers = lambda conn: (_ for _ in ()).throw(RuntimeError("boom2"))

    def bad_lost(pid):
        raise RuntimeError("boom3")

    stub.on_peer_lost = bad_lost
    stub._remove_peer_from_servers = lambda conn: None

    stub._forget_dead_peer = types.MethodType(node_mod.FinetNode._forget_dead_peer, stub)
    prune = types.MethodType(node_mod.FinetNode._prune_dead_peers, stub)
    try:
        prune()
        ok = True
    except Exception as exc:  # noqa: BLE001
        ok = False
        print("   unexpected raise:", repr(exc))
    check(ok, "every step is individually guarded, prune never raises")
    check("P1" not in stub.peers, "the dead peer is still evicted despite the errors")


# ── #12b: ServerWindow host_gone_now / _check_connection ─────────────────────
def _window_stub(is_host: bool = False, sid: str = "S1") -> types.SimpleNamespace:
    stub = types.SimpleNamespace()
    stub.server_data = {"id": sid, "is_host": is_host}
    stub._host_gone = False
    stub._rejoin_attempts = 0
    stub._last_room_event = 0.0  # long ago -> the quiet path is eligible
    stub._reconnect_notice_shown = False
    stub._grabber = None
    stub._screen = types.SimpleNamespace(broadcasting=False)
    stub.chat = types.SimpleNamespace(appended=[])
    stub.chat.append = lambda html: stub.chat.appended.append(html)
    stub._conn_timer = types.SimpleNamespace(stopped=False)
    stub._conn_timer.stop = lambda: setattr(stub._conn_timer, "stopped", True)
    stub.host_gone = FakeSignal()
    stub._stop_screen_share = lambda: setattr(stub, "_screen_stopped", True)
    stub._close_viewer = lambda: setattr(stub, "_viewer_closed", True)
    stub.HOST_GONE_AFTER_ATTEMPTS = ServerWindow.HOST_GONE_AFTER_ATTEMPTS
    stub.svc = types.SimpleNamespace(rejoin=lambda s: None)
    return stub


def test_host_gone_now_is_idempotent_and_stops_timer() -> None:
    print("\n-- window: host_gone_now fires once, stops the retry timer --")
    i18n.set_lang("EN")
    stub = _window_stub()
    host_gone_now = types.MethodType(ServerWindow.host_gone_now, stub)
    stub.host_gone_now = host_gone_now

    host_gone_now()
    check(stub._host_gone is True, "the window is marked host-gone")
    check(stub._conn_timer.stopped is True, "the rejoin timer was stopped")
    check(stub.host_gone.emitted == [("S1",)], "host_gone emitted once with the room id",
          str(stub.host_gone.emitted))
    check(stub._viewer_closed is True, "the local viewer was closed")
    check(any(html for html in stub.chat.appended), "a system notice was appended")

    host_gone_now()  # second call must be a no-op
    check(len(stub.host_gone.emitted) == 1, "host_gone does not emit twice",
          str(stub.host_gone.emitted))


def test_check_connection_kicks_after_cap() -> None:
    print("\n-- window: a quiet host is kicked after HOST_GONE_AFTER_ATTEMPTS --")
    i18n.set_lang("EN")
    stub = _window_stub(is_host=False)
    stub.host_gone_now = types.MethodType(ServerWindow.host_gone_now, stub)
    check_connection = types.MethodType(ServerWindow._check_connection, stub)
    stub._check_connection = check_connection

    cap = ServerWindow.HOST_GONE_AFTER_ATTEMPTS
    for _ in range(cap - 1):
        check_connection()
    check(stub._host_gone is False, "not kicked before the cap", str(stub._rejoin_attempts))
    check(stub._rejoin_attempts == cap - 1, "rejoin attempts counted", str(stub._rejoin_attempts))
    check_connection()
    check(stub._host_gone is True, "kicked exactly at the cap")
    check(stub.host_gone.emitted == [("S1",)], "host_gone emitted from the retry path",
          str(stub.host_gone.emitted))


def test_check_connection_ignores_host_and_recent_events() -> None:
    print("\n-- window: the host itself never self-kicks; recent activity resets --")
    i18n.set_lang("EN")

    host = _window_stub(is_host=True)
    host.host_gone_now = types.MethodType(ServerWindow.host_gone_now, host)
    host._check_connection = types.MethodType(ServerWindow._check_connection, host)
    import time as _time
    host._last_room_event = 0.0
    for _ in range(20):
        host._check_connection()
    check(host._host_gone is False, "the host window never kicks itself")
    check(host.host_gone.emitted == [], "no host_gone from a host window",
          str(host.host_gone.emitted))

    member = _window_stub(is_host=False)
    member.host_gone_now = types.MethodType(ServerWindow.host_gone_now, member)
    member._check_connection = types.MethodType(ServerWindow._check_connection, member)
    member._last_room_event = _time.time()  # just now -> not quiet
    for _ in range(20):
        member._check_connection()
    check(member._rejoin_attempts == 0, "a recently-active member does not retry",
          str(member._rejoin_attempts))


def test_on_packet_resets_rejoin_attempts() -> None:
    print("\n-- window: any inbound packet resets the rejoin counter --")
    import inspect
    src = inspect.getsource(ServerWindow.on_packet)
    check("_rejoin_attempts = 0" in src,
          "on_packet clears _rejoin_attempts so a live host is never kicked")


# ── #12c: ServersView.on_peer_lost / _kick_room ──────────────────────────────
def _view_stub(active: dict, windows: dict) -> types.SimpleNamespace:
    stub = types.SimpleNamespace()
    stub.svc = types.SimpleNamespace(active=active, current_id="")
    stub._windows = windows
    #: A real view carries these per-room dicts, and a kicked room has to leave
    #: both of them behind: a ghost badge or a draft for a dead room is a bug.
    stub._unread = {"S1": 4}
    stub._drafts = {"S1": "half-typed"}
    stub.refreshed = 0
    stub._refresh_list = lambda: setattr(stub, "refreshed", stub.refreshed + 1)
    return stub


class _FakeWindow:
    def __init__(self, on_host_gone=None) -> None:
        self.closed = False
        self.deleted = False
        self.host_gone_now_called = False
        self._on_host_gone = on_host_gone

    def host_gone_now(self) -> None:
        # Mirror the real wiring: host_gone_now emits host_gone, which the view
        # connected to _kick_room(sid) in _ensure_window.
        self.host_gone_now_called = True
        if self._on_host_gone is not None:
            self._on_host_gone()

    def close(self) -> None:
        self.closed = True

    def deleteLater(self) -> None:
        self.deleted = True


def test_on_peer_lost_kicks_matching_rooms() -> None:
    print("\n-- view: on_peer_lost kicks members of rooms the lost peer hosted --")
    active = {
        "S1": {"id": "S1", "is_host": False, "host_peer": "DEAD"},
        "S2": {"id": "S2", "is_host": False, "host_peer": "ALIVE"},
        "S3": {"id": "S3", "is_host": True, "host_peer": "DEAD"},  # our own room
    }
    stub = _view_stub(active, {})
    stub._kick_room = types.MethodType(ServersView._kick_room, stub)
    # The open window's host_gone_now reaches _kick_room("S1") via the signal.
    win = _FakeWindow(on_host_gone=lambda: stub._kick_room("S1"))
    stub._windows = {"S1": win}
    on_peer_lost = types.MethodType(ServersView.on_peer_lost, stub)

    on_peer_lost("DEAD")
    check(win.host_gone_now_called is True, "the open window of the dead host was told")
    check("S1" not in stub.svc.active, "the dead-host room was removed from active", str(list(stub.svc.active)))
    check("S2" in stub.svc.active, "an unrelated member room was left alone")
    check("S3" in stub.svc.active, "our own hosted room is never kicked")


def test_on_peer_lost_without_window_kicks_directly() -> None:
    print("\n-- view: a dead host with no open window is still removed --")
    active = {"S1": {"id": "S1", "is_host": False, "host_peer": "DEAD"}}
    stub = _view_stub(active, {})
    stub._kick_room = types.MethodType(ServersView._kick_room, stub)
    on_peer_lost = types.MethodType(ServersView.on_peer_lost, stub)
    on_peer_lost("DEAD")
    check("S1" not in stub.svc.active, "the room was removed even with no window")


def test_kick_room_closes_and_forgets() -> None:
    print("\n-- view: _kick_room closes the window, clears current_id, refreshes --")
    win = _FakeWindow()
    active = {"S1": {"id": "S1", "is_host": False, "host_peer": "DEAD"}}
    stub = _view_stub(active, {"S1": win})
    stub.svc.current_id = "S1"
    kick = types.MethodType(ServersView._kick_room, stub)
    kick("S1")
    check("S1" not in stub._windows, "the window was popped")
    check("S1" not in stub.svc.active, "the room was popped from active")
    check(stub.svc.current_id == "", "current_id was cleared when it pointed at the room")
    check(win.closed and win.deleted, "the window was closed and scheduled for deletion")
    check(stub.refreshed >= 1, "the server list was refreshed")
    check("S1" not in stub._unread, "the dead room lost its unread badge", str(stub._unread))
    check("S1" not in stub._drafts, "the dead room lost its unfinished line", str(stub._drafts))


def test_kick_room_ignores_unknown_and_empty() -> None:
    print("\n-- view: _kick_room tolerates unknown/empty ids --")
    stub = _view_stub({"S1": {"id": "S1"}}, {})
    kick = types.MethodType(ServersView._kick_room, stub)
    try:
        kick("")
        kick("NOPE")
        ok = True
    except Exception as exc:  # noqa: BLE001
        ok = False
        print("   raised:", repr(exc))
    check(ok, "unknown and empty ids do not raise")
    check("S1" in stub.svc.active, "an unrelated room is untouched")


def test_hub_wires_peer_lost() -> None:
    print("\n-- hub: peer_lost is connected to servers_view.on_peer_lost --")
    import inspect
    from finet.ui import hub as hub_mod
    src = inspect.getsource(hub_mod.MainHub.__init__)
    check("peer_lost.connect" in src and "_on_peer_lost" in src,
          "MainHub connects network.peer_lost to its _on_peer_lost slot")
    handler = inspect.getsource(hub_mod.MainHub._on_peer_lost)
    check("servers_view.on_peer_lost" in handler,
          "_on_peer_lost forwards to the servers view")


# ── #14: duplicate server creation ───────────────────────────────────────────
def test_create_server_rejects_duplicates() -> None:
    print("\n-- service: duplicate/empty server names are rejected --")
    account = make_account("HOSTY")
    submitted: list = []
    svc = ServerService(account, submitted.append, current_port=lambda: 19720,
                        current_public_ip=lambda: "")

    first = svc.create_server("Game Night")
    check(first["name"] == "Game Night", "the first server is created")
    check(len(svc.active) == 1, "exactly one active server", str(len(svc.active)))

    try:
        svc.create_server("Game Night")
        dup_ok = False
    except DuplicateServerError as exc:
        dup_ok = exc.reason == "duplicate-name"
    check(dup_ok, "an identical name raises duplicate-name")

    try:
        svc.create_server("   game night  ")
        ci_ok = False
    except DuplicateServerError as exc:
        ci_ok = exc.reason == "duplicate-name"
    check(ci_ok, "the name check is case/whitespace-insensitive")

    for bad in ("", "   "):
        try:
            svc.create_server(bad)
            empty_ok = False
        except DuplicateServerError as exc:
            empty_ok = exc.reason == "empty-name"
        check(empty_ok, f"an empty name ({bad!r}) raises empty-name")

    other = svc.create_server("Movie Club")
    check(other["name"] == "Movie Club", "a different name still succeeds")
    check(len(svc.active) == 2, "two distinct servers coexist", str(len(svc.active)))
    check(other["id"] != first["id"], "ids are distinct")


def test_unique_server_id_avoids_collision() -> None:
    print("\n-- service: _unique_server_id never returns an id already active --")
    account = make_account("HOSTY")
    svc = ServerService(account, lambda cmd: None)

    from finet.network.protocols import server as srv_proto

    real_gen = srv_proto.generate_server_id
    draw = {"n": 0}
    seq = ["AAA", "AAA", "BBB"]  # first two collide, third is fresh

    def fake_gen():
        draw["n"] += 1
        return seq[min(draw["n"] - 1, len(seq) - 1)]

    srv_proto.generate_server_id = fake_gen
    try:
        svc.active = {"AAA": {"id": "AAA"}}
        sid = svc._unique_server_id()
        check(sid == "BBB", "the redraw skipped the colliding id", sid)
    finally:
        srv_proto.generate_server_id = real_gen

    # Exhausted draws -> duplicate-id.
    srv_proto.generate_server_id = lambda: "SAME"
    try:
        svc.active = {"SAME": {"id": "SAME"}}
        try:
            svc._unique_server_id()
            exhausted_ok = False
        except DuplicateServerError as exc:
            exhausted_ok = exc.reason == "duplicate-id"
        check(exhausted_ok, "32 straight collisions raise duplicate-id")
    finally:
        srv_proto.generate_server_id = real_gen


def test_join_server_rejects_already_joined() -> None:
    print("\n-- service: joining an already-active room raises already-joined --")
    account = make_account("JOINER")
    svc = ServerService(account, lambda cmd: None)

    from finet.network.protocols import server as srv_proto

    sid = "JOINSID"
    host_peer = account.peer_pub[:32]
    room_key = srv_proto.generate_room_key()
    code = srv_proto.make_join_code(sid, host_peer, room_key, "", "10.0.0.5", 19720)

    svc.join_server(code)
    check(sid in svc.active, "the first join registers the room")

    try:
        svc.join_server(code)
        ok = False
    except DuplicateServerError as exc:
        ok = exc.reason == "already-joined" and exc.value == sid
    check(ok, "the second join raises already-joined with the room id")


def test_ui_translates_duplicate_reasons() -> None:
    print("\n-- ui: every DuplicateServerError reason has a translation key --")
    key_map = ServersView._duplicate_key
    reasons = ["duplicate-name", "empty-name", "already-joined", "duplicate-id", "weird-unknown"]
    i18n.set_lang("EN")
    en_ok = True
    for reason in reasons:
        key = key_map(reason)
        text = i18n.T(key)
        # T() returns the key itself when a translation is missing.
        if not text or text == key:
            en_ok = False
            print(f"   missing EN translation for {reason} -> {key}")
    check(en_ok, "all reasons resolve to a real EN string")

    i18n.set_lang("RU")
    ru_ok = True
    for reason in reasons:
        key = key_map(reason)
        text = i18n.T(key)
        if not text or text == key:
            ru_ok = False
            print(f"   missing RU translation for {reason} -> {key}")
    check(ru_ok, "all reasons resolve to a real RU string")
    i18n.set_lang("EN")


def main() -> int:
    test_prune_dead_peer_fires_callback()
    test_prune_skips_replaced_connection()
    test_forget_schedules_server_cleanup_on_loop()
    test_forget_swallows_errors()
    test_host_gone_now_is_idempotent_and_stops_timer()
    test_check_connection_kicks_after_cap()
    test_check_connection_ignores_host_and_recent_events()
    test_on_packet_resets_rejoin_attempts()
    test_on_peer_lost_kicks_matching_rooms()
    test_on_peer_lost_without_window_kicks_directly()
    test_kick_room_closes_and_forgets()
    test_kick_room_ignores_unknown_and_empty()
    test_hub_wires_peer_lost()
    test_create_server_rejects_duplicates()
    test_unique_server_id_avoids_collision()
    test_join_server_rejects_already_joined()
    test_ui_translates_duplicate_reasons()

    print("\n" + "=" * 60)
    if failed:
        print(f"FAILED: {failed} check(s)")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
