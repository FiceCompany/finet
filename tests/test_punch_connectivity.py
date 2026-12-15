"""Guaranteed-connectivity engine: UDP hole punching over DHT-discovered endpoints.

Covers the parts that must not regress silently:

* a ``punch`` knock is answered with exactly one ``punch_ack`` and records the
  hole on both ends;
* a punched endpoint counts as a "known" UDP peer, so its gossip/t2t is
  accepted and relayed like a connected peer's;
* promotion needs a *verifiable* knock: an unsigned one still opens the hole and
  earns the bounded TCP retry, but it must not make the endpoint a relay target
  (see ``test_punch_connectivity.test_unsigned_knock_opens_no_hole_trust``);
* our own punch echoes (hairpin) and our own endpoints are never recorded;
* the status snapshot exposes punch counters for the Settings panel;
* the whole handshake works over real UDP datagrams between two live nodes.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
from typing import Any, Dict

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("FINET_DATA_DIR", os.path.join(os.path.dirname(__file__), "..", "temp", "testdata_punch"))

from finet.core.account import Account  # noqa: E402
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_peer_keypair_material,
)
from finet.network.node import FinetNode, PeerConnection  # noqa: E402


def _secret(name: str) -> bytes:
    """The identity material a node signs its handshake with."""
    seed, _salt = generate_identity_seed(name, "#fff", "Verdana", "Verdana", "x")
    return generate_peer_keypair_material(seed)[1]


def _make(nid: str, port: int) -> FinetNode:
    acc = Account(
        name=nid, password_hash="x", password_salt="y", color="#fff",
        n_font="Verdana", m_font="Verdana", nid=nid, linklocal="LL",
        identity_salt="s", peer_pub="pub-" + nid, peer_priv_enc="e",
    )
    # A node with an unlocked identity signs its knock.  Which is the only kind
    # of knock a peer will now promote to a known UDP endpoint.
    return FinetNode(acc, port=port, identity_secret=_secret(nid))


def test_punch_handshake_records_hole_and_cooldowns() -> None:
    node = _make("NID_PUNCH_A", 59881)
    knocker = _make("NID_PUNCH_KNOCKER", 59886)
    addr = ("203.0.113.7", 9400)

    # A signed knock from another node opens the hole and arms the reply state.
    node._on_punch_datagram(addr, "punch", knocker._punch_packet("punch")["payload"])
    assert addr in node._udp_punched
    assert node._punch_state[addr].get("ack_seen")
    # …and the key exchange it carries, which is what makes the hole usable.
    assert node._udp_sessions[addr]["nid"] == knocker.account.nid

    # A repeat knock inside the cooldown is ignored (no reply flood).
    node._on_punch_datagram(addr, "punch", knocker._punch_packet("punch")["payload"])
    assert len(node._punch_reply) == 1

    # An ack from a stranger opens the hole too.
    acker = _make("NID_PUNCH_ACKER", 59887)
    node._on_punch_datagram(
        ("198.51.100.9", 9401), "punch_ack", acker._punch_packet("punch_ack")["payload"])
    assert ("198.51.100.9", 9401) in node._udp_punched

    # A punched endpoint is a known UDP peer.
    assert node._udp_known(addr) is True


def test_unsigned_knock_opens_no_hole_trust() -> None:
    """A knock that proves nothing is answered, never believed.

    The hole is real either way, so the bounded TCP retry still fires — but
    "known UDP peer" is the status that lets a sender make us re-transmit one
    datagram to everybody we know, and an anonymous knock cannot buy it.
    """
    node = _make("NID_PUNCH_ANON", 59888)
    addr = ("203.0.113.17", 9400)
    node._on_punch_datagram(addr, "punch", {"peer_id": "whoever", "nid": "NID_ANY"})
    assert addr not in node._udp_punched
    assert addr not in node._udp_sessions
    assert node._udp_known(addr) is False
    # The hole itself is recorded, for the TCP retry that depends on it.
    assert node._punch_state[addr].get("ack_seen")

    # An unsigned ack is treated the same way: nothing verified, nothing trusted.
    ack = ("203.0.113.17", 9401)
    node._on_punch_datagram(ack, "punch_ack", {"peer_id": "whoever", "nid": "NID_ANY"})
    assert ack not in node._udp_punched
    assert ack not in node._udp_sessions


def test_punch_ignores_own_echoes_and_endpoints() -> None:
    node = _make("NID_PUNCH_B", 59882)
    before = dict(node._udp_punched)
    # Our own peer_id (hairpin echo of our own knock) must be ignored.
    node._on_punch_datagram(("93.184.216.34", 1234), "punch", {"peer_id": node.peer_id})
    assert ("93.184.216.34", 1234) not in node._udp_punched
    # Our own advertised endpoints are refused even with a foreign peer_id.
    for host, port in node._own_endpoints():
        node._on_punch_datagram((host, port), "punch", {"peer_id": "other"})
        assert (host, port) not in node._udp_punched
    assert node._udp_punched == before


def test_status_snapshot_carries_punch_counters() -> None:
    node = _make("NID_PUNCH_C", 59883)
    node._udp_punched[("203.0.113.8", 9400)] = time.monotonic()
    node._recent_dht_peers[("203.0.113.8", 9400)] = time.monotonic()
    node._recent_dht_peers[("203.0.113.9", 9400)] = time.monotonic()
    status: Dict[str, Any] = node.network_status()
    assert status["udp_punched"] == 1
    assert status["punch_targets"] == 2


def test_punch_wire_handshake_between_live_nodes() -> None:
    """Two real nodes on real UDP sockets complete the handshake."""
    async def scenario() -> None:
        a = _make("NID_PUNCH_WA", 59884)
        b = _make("NID_PUNCH_WB", 59885)
        assert a.peer_id != b.peer_id
        for node in (a, b):
            node._running = True
            node._loop = asyncio.get_running_loop()  # start() sets this in production
            await node._start_udp_transport()
        try:
            # A discovers B through the DHT and knocks on its endpoint.
            a._recent_dht_peers[("127.0.0.1", 59885)] = time.monotonic()
            punch = a._punch_packet("punch")
            assert "sig" in punch["payload"], "a live knock has to be signed to count"
            assert a._send_udp_datagram(("127.0.0.1", 59885), punch)
            await asyncio.sleep(0.5)
            # B replied (hole open on A's side) and recorded the knock itself.
            assert ("127.0.0.1", 59885) in a._udp_punched, f"A saw no ack: {a._udp_punched}"
            assert ("127.0.0.1", 59884) in b._udp_punched, f"B saw no knock: {b._udp_punched}"
            # Both ends derived the datagram keys the knock offered.
            assert a._udp_sessions[("127.0.0.1", 59885)]["nid"] == b.account.nid
            assert b._udp_sessions[("127.0.0.1", 59884)]["nid"] == a.account.nid
            # Each is a known UDP peer for the other.
            assert a._udp_known(("127.0.0.1", 59885))
            assert b._udp_known(("127.0.0.1", 59884))
        finally:
            for node in (a, b):
                node._running = False
                node._udp_transport.close()

    asyncio.run(scenario())


def test_lan_inbound_does_not_confirm_wan_reachability() -> None:
    """An inbound socket from LAN/CGNAT must not promote a node to direct/relay."""
    node = _make("NID_LAN_CHECK", 59886)
    node._track_read_loop = lambda _conn: None
    assert node.inbound_confirmed is False

    class _FakeWriter:
        def __init__(self, ip: str):
            self._ip = ip

        def get_extra_info(self, key: str, default=None):
            return (self._ip, 44444) if key == "peername" else default

        def close(self) -> None:
            pass

    lan_conn = PeerConnection("peer-lan", None, _FakeWriter("192.168.1.5"), {"nid": "N_LAN"})
    node._adopt_connection(lan_conn)
    assert node.inbound_confirmed is False

    cgnat_conn = PeerConnection("peer-cgnat", None, _FakeWriter("100.64.1.5"), {"nid": "N_CGNAT"})
    node._adopt_connection(cgnat_conn)
    assert node.inbound_confirmed is False

    pub_conn = PeerConnection("peer-pub", None, _FakeWriter("1.1.1.1"), {"nid": "N_PUB"})
    node._adopt_connection(pub_conn)
    assert node.inbound_confirmed is True


def test_gossip_replay_capped_and_presence_deduped() -> None:
    """Caching presence beats deduplicates by sender and initial replay avoids burst kick."""
    node = _make("NID_GOSSIP_CAP", 59887)
    for i in range(300):
        env = {"msg_id": f"p-{i}", "sender": "peer-1", "payload": {"type": "presence", "n": i}}
        node._cache_gossip(env)
    assert len(node._recent_gossip) == 1
    assert node._recent_gossip[0]["msg_id"] == "p-299"

    for i in range(120):
        node._cache_gossip({"msg_id": f"m-{i}", "sender": f"u-{i}", "payload": {"type": "chat"}})

    sent_packets = []

    class _FakeConn:
        alive = True

        async def send(self, pkt):
            sent_packets.append(pkt)
            return True

    asyncio.run(node._send_recent_gossip(_FakeConn()))
    assert len(sent_packets) == 60


def test_punched_udp_carries_broadcast_and_t2t() -> None:
    """Open UDP sessions/punched endpoints receive BayEvery broadcasts and T2T by nid."""
    async def scenario() -> None:
        a = _make("NID_UDP_A", 59889)
        b = _make("NID_UDP_B", 59890)
        for n in (a, b):
            n._running = True
            n._loop = asyncio.get_running_loop()
            await n._start_udp_transport()
        try:
            a._send_udp_datagram(("127.0.0.1", 59890), a._punch_packet("punch"))
            await asyncio.sleep(0.4)
            assert ("127.0.0.1", 59890) in a._udp_sessions
            delivered = await a.send_to_nid(b.account.nid, {"action": "ping", "protocol": "finet/t2t", "payload": {"to_nid": b.account.nid}})
            assert delivered is True
            b_got = []

            async def _fake_send_addr(addr: str, pkt: dict) -> bool:
                b_got.append((addr, pkt))
                return True

            a._send_udp_addr = _fake_send_addr  # type: ignore[method-assign]
            await a._broadcast_udp_known({"action": "gossip", "protocol": "finet/gossip", "payload": {"msg_id": "x"}})
            assert any(addr == "udp://127.0.0.1:59890" for addr, _ in b_got)
        finally:
            for n in (a, b):
                n._running = False
                n._udp_transport.close()

    asyncio.run(scenario())


def test_dial_backoff_grows_then_success_clears_it() -> None:
    node = _make("NID_DIAL_BACKOFF", 59889)
    key = ("203.0.113.55", 60859)
    assert node._dial_ready(*key)
    node._remember_dial_error(key, "timed out")
    assert not node._dial_ready(*key)
    first = node._dial_backoff[key] - time.monotonic()
    node._remember_dial_error(key, "timed out")
    second = node._dial_backoff[key] - time.monotonic()
    assert node._dial_failures[key] == 2
    assert first > 0 and second > first * 1.5, (first, second)

    # Success clears the failure and the cooldown, so the next loop may dial.
    node._note_dial_success(*key)
    assert node._dial_ready(*key)
    assert key not in node._dial_failures and key not in node._dial_error

    # An inbound connection from that endpoint also clears a stale failure.
    node._remember_dial_error(key, "timed out")

    class _FakeWriter:
        def get_extra_info(self, name, default=None):
            return (key[0], key[1]) if name == "peername" else default

        def close(self) -> None:
            pass

    node._track_read_loop = lambda _conn: None
    conn = PeerConnection("peer-dial-ok", None, _FakeWriter(), {"nid": "N_DIAL_OK"})
    node._adopt_connection(conn)
    assert node._dial_ready(*key) and key not in node._dial_error


def test_dial_targets_prefer_fresh_and_skip_backoff() -> None:
    node = _make("NID_DIAL_TARGETS", 59890)
    now = time.monotonic()
    targets = [(f"198.51.100.{i}", 9000 + i) for i in range(1, 41)]
    for index, key in enumerate(targets):
        node._remember_punch_targets([key], now=now + index)

    picked = node._recent_dial_targets(8)
    assert picked == list(reversed(targets))[:8], picked
    newest = targets[-1]
    node._remember_dial_error(newest, "timed out")
    picked = node._recent_dial_targets(8)
    assert newest not in picked
    assert len(picked) == 8 and picked[0] == targets[-2]
    # A manual refresh ignores the cooldown on purpose.
    assert node._recent_dial_targets(1, ignore_backoff=True) == [newest]

    # Re-discovering an old endpoint moves it back to the front of the queue.
    oldest = targets[0]
    node._remember_punch_targets([oldest], now=now + 100)
    assert node._recent_dial_targets(1)[0] == oldest


def test_dial_target_and_error_tables_are_bounded() -> None:
    node = _make("NID_DIAL_BOUNDS", 59891)
    now = time.monotonic()
    many = [(f"192.0.2.{i % 250}", 10000 + i)
            for i in range(node.MAX_PUNCH_TARGETS + 25)]
    node._remember_punch_targets(many, now=now)
    assert len(node._recent_dht_peers) == node.MAX_PUNCH_TARGETS
    assert many[0] not in node._recent_dht_peers
    assert many[-1] in node._recent_dht_peers
    node._prune_punch_targets(now + node.PUNCH_TARGET_TTL + 1.0)
    assert not node._recent_dht_peers

    for index in range(node.MAX_DIAL_STATE + 10):
        key = (f"192.0.2.{index % 250}", 20000 + index)
        node._dial_error[key] = "timed out"
        node._dial_failures[key] = 1
        node._dial_backoff[key] = 0.0
    node._cap_dial_state()
    assert len(node._dial_error) == node.MAX_DIAL_STATE
    assert len(node._dial_failures) == node.MAX_DIAL_STATE
    assert len(node._dial_backoff) == node.MAX_DIAL_STATE


def test_mesh_expand_skips_known_dead_records() -> None:
    node = _make("NID_MESH_CANDIDATES", 59892)
    dead = ("203.0.113.70", 9400)
    node._remember_dial_error(dead, "timed out")
    node.dht.dump_for_gossip = lambda limit=200: [
        {"value": {"peer_id": "dead-peer", "addrs": [f"tcp://{dead[0]}:{dead[1]}"]}},
        {"value": {"peer_id": "live-peer", "addrs": ["tcp://198.51.100.8:9400"]}},
        {"value": {"peer_id": "bad-host-peer", "addrs": ["tcp://0.0.0.0:9400"]}},
    ]
    assert node._mesh_dial_candidates(5) == [("198.51.100.8", 9400)]


def test_status_snapshot_lists_failed_dials() -> None:
    node = _make("NID_DIAL_SNAPSHOT", 59893)
    key = ("203.0.113.55", 60859)
    node._remember_dial_error(key, "not a Fi.Net peer")
    rows = node.network_status().get("dial_failures") or []
    assert rows and rows[0]["host"] == key[0] and rows[0]["port"] == key[1]
    assert rows[0]["reason"] == "not a Fi.Net peer"
    assert rows[0]["failures"] == 1
    assert rows[0]["retry_in"] > 0


def test_relay_hints_prioritize_9400_and_evict_non_finet() -> None:
    node = _make("NID_RELAY_HINTS_9400", 59894)
    bt_crawlers = [(f"100.0.{i}.1", 6881) for i in range(1, 14)]
    real_relay = ("198.51.100.99", 9400)
    node._note_relay_hints(bt_crawlers + [real_relay])
    assert node._relay_hints[0] == real_relay, node._relay_hints
    assert len(node._relay_hints) <= 32

    bad_crawler = bt_crawlers[0]
    node._remember_punch_targets([bad_crawler, real_relay], now=time.monotonic())
    node._remember_dial_error(bad_crawler, "not a Fi.Net peer")
    assert bad_crawler not in node._relay_hints
    assert bad_crawler not in node._recent_dht_peers
    # Even if re-advertised before NON_FINET_TTL expires, it stays skipped.
    node._note_relay_hints([bad_crawler])
    assert bad_crawler not in node._relay_hints


def test_dial_relay_hints_rotates_failed_candidates() -> None:
    async def scenario() -> None:
        node = _make("NID_RELAY_ROTATE", 59895)
        node.role = "relayed"
        hints = [(f"198.51.100.{i}", 9400) for i in range(1, 10)]
        node._relay_hints = list(hints)
        dialed: list[tuple[str, int]] = []

        async def _fake_dial(host: str, port: int):
            dialed.append((host, port))
            return None

        node.dial = _fake_dial  # type: ignore[method-assign]
        ok = await node._dial_relay_hints(force=True)
        assert ok is False
        assert dialed == hints[:6]
        # The failed 6 candidates rotated to the back; hints[6:] moved to the front.
        assert node._relay_hints[:3] == hints[6:]
        assert node._relay_hints[3:] == hints[:6]
        dialed.clear()
        ok2 = await node._dial_relay_hints(force=True)
        assert ok2 is False
        assert dialed == hints[6:]

    asyncio.run(scenario())


def test_rendezvous_and_recent_targets_prioritize_9400_and_skip_non_finet() -> None:
    node = _make("NID_PRIO_9400", 59896)
    now = time.monotonic()
    bad_peer = ("198.51.100.10", 6881)
    bt_peer = ("198.51.100.11", 6881)
    custom_peer = ("198.51.100.12", 45036)
    default_peer = ("198.51.100.13", 9400)

    node._remember_dial_error(bad_peer, "not a Fi.Net peer")
    node._remember_punch_targets([bt_peer, custom_peer, default_peer], now=now)
    # Port 9400 comes first, then other non-BT port, then BT noise port.
    assert node._recent_dial_targets(5, now=now) == [default_peer, custom_peer, bt_peer]

    dialed: list[tuple[str, int]] = []

    async def _fake_dial(host: str, port: int):
        dialed.append((host, port))
        return None

    async def scenario() -> None:
        node._running = True
        node._loop = asyncio.get_running_loop()
        node.dial = _fake_dial  # type: ignore[method-assign]
        node._on_rendezvous_peers([bad_peer, bt_peer, custom_peer, default_peer])
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert bad_peer not in dialed
    assert dialed and dialed[0] == default_peer


if __name__ == "__main__":
    # The suite is real-assert based, but until now it had no entry point:
    # `python tests/test_punch_connectivity.py` executed nothing at all.
    _tests = [
        test_punch_handshake_records_hole_and_cooldowns,
        test_unsigned_knock_opens_no_hole_trust,
        test_punch_ignores_own_echoes_and_endpoints,
        test_status_snapshot_carries_punch_counters,
        test_punch_wire_handshake_between_live_nodes,
        test_lan_inbound_does_not_confirm_wan_reachability,
        test_gossip_replay_capped_and_presence_deduped,
        test_punched_udp_carries_broadcast_and_t2t,
        test_dial_backoff_grows_then_success_clears_it,
        test_dial_targets_prefer_fresh_and_skip_backoff,
        test_dial_target_and_error_tables_are_bounded,
        test_mesh_expand_skips_known_dead_records,
        test_status_snapshot_lists_failed_dials,
        test_relay_hints_prioritize_9400_and_evict_non_finet,
        test_dial_relay_hints_rotates_failed_candidates,
        test_rendezvous_and_recent_targets_prioritize_9400_and_skip_non_finet,
    ]
    _failed = 0
    for _fn in _tests:
        try:
            _fn()
            print(f"PASS {_fn.__name__}")
        except Exception as _exc:  # noqa: BLE001 - report every failure
            _failed += 1
            print(f"FAIL {_fn.__name__}: {_exc}")
    print(f"RESULT: {'FAIL' if _failed else 'PASS'} ({len(_tests) - _failed}/{len(_tests)})")
    raise SystemExit(1 if _failed else 0)
