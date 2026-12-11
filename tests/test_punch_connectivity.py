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
