"""UDP hardening: an open datagram port must not become a DDoS amplifier.

TCP is rate-limited per connection and can be closed, but UDP is connectionless:
anybody who can reach the port can make us re-transmit one packet to every peer
we know.  Two defences, both tested here:

* a per-source token bucket, so a flooder is simply not listened to;
* "known sender" gating on *relay* — an unknown remote address is still heard
  (that is how new peers are discovered) but cannot make us amplify.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core.account import Account
from finet.core.config import UDP_PACKET_BURST
from finet.core.e2ee import public_key_b64
from finet.core.identity import (
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network.node import FinetNode


def check(cond: bool, msg: str) -> None:
    print(("PASS" if cond else "FAIL"), "-", msg)
    if not cond:
        check.failed += 1


check.failed = 0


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


class _FakeDHT:
    """Stands in for the DHT store: only its gossip dump is consulted."""

    def __init__(self, records=None):
        self._records = list(records or [])

    def dump_for_gossip(self, n=200):
        return self._records[:n]


def make_node(udp_addrs=(), name: str = "tester"):
    # A node with an unlocked identity: gossip dispatch now authenticates every
    # envelope, so the fixture has to be able to sign one.
    seed, _salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    _pub, priv = generate_peer_keypair_material(seed)
    node = FinetNode(make_account(name), port=0, identity_secret=priv)
    records = []
    for addr in udp_addrs:
        records.append({"value": {"peer_id": "P", "udp_addrs": [addr]}})
    node.dht = _FakeDHT(records)
    # The TCP half of the relay picks its targets out of ``peers`` and returns
    # when the table is empty, so without at least one peer this file would
    # quietly stop covering the hop it claims to gate.
    node.peers = {"tcp-peer": types.SimpleNamespace(alive=True)}
    return node


def test_token_bucket_drops_a_flood() -> None:
    """A source that spends its budget stops being answered."""
    print("\n-- UDP: per-source rate limit --")
    node = make_node()
    allow = types.MethodType(FinetNode._udp_allow, node)
    addr = ("203.0.113.7", 12345)

    allowed = sum(1 for _ in range(UDP_PACKET_BURST + 50) if allow(addr))
    check(allowed == UDP_PACKET_BURST, f"burst is capped at {UDP_PACKET_BURST} (got {allowed})")
    check(not allow(addr), "a flooder is refused once the budget is spent")

    # A *different* source is unaffected — the throttle is per address.
    check(allow(("203.0.113.8", 12345)), "another source keeps its own budget")

    # The budget refills, so a peer is not banned forever.
    node._udp_rate["203.0.113.7"]["tokens"] = float(UDP_PACKET_BURST)
    check(allow(addr), "the bucket refills over time")


def test_rate_table_is_bounded() -> None:
    """Rotating source addresses must not grow the table without limit."""
    print("\n-- UDP: rate table bounds --")
    node = make_node()
    allow = types.MethodType(FinetNode._udp_allow, node)
    for i in range(5000):
        allow((f"198.51.100.{i % 250}", 9000 + (i // 250)))
    check(len(node._udp_rate) <= 4096, f"table stays bounded ({len(node._udp_rate)} entries)")


def test_unknown_remote_is_not_amplified() -> None:
    """An off-mesh sender must not make us relay to everybody."""
    print("\n-- UDP: relay gating --")
    # NOTE: use genuinely routable addresses.  The documentation ranges
    # (192.0.2/24, 198.51.100/24, 203.0.113/24) are *not* global per
    # ``ipaddress``, so using them here silently tested nothing.
    node = make_node(udp_addrs=["udp://1.2.3.4:7777"])
    known = types.MethodType(FinetNode._udp_known, node)
    check(not known(("8.8.8.8", 12345)), "unknown remote address is not trusted")
    check(known(("1.2.3.4", 7777)), "an address we have a record for is trusted")
    # LAN is local by definition and cannot be amplified off-network.
    check(known(("192.168.1.50", 5555)), "LAN address is trusted")
    check(known(("10.1.2.3", 5555)), "10/8 is trusted")
    check(known(("127.0.0.1", 5555)), "loopback is trusted")
    check(known(("fe80::1", 5555)), "IPv6 link-local is trusted")
    # Carrier-grade NAT is *not* our LAN: an attacker can sit behind it.
    check(not known(("100.64.1.1", 5555)), "CGNAT is not treated as LAN")
    check(not known(("192.0.2.5", 5555)), "a documentation range is not LAN")
    check(not known(()), "a missing address is never trusted")
    check(not known(("not-an-ip", 1)), "a malformed address is never trusted")


def test_unknown_sender_is_heard_but_not_relayed() -> None:
    """Discovery still works, amplification does not.

    Being heard is what lets a new peer's record reach us; relaying is what
    turns one datagram into N.  Only the second half is dangerous.
    """
    print("\n-- UDP: dispatch gating --")
    node = make_node(udp_addrs=["udp://1.2.3.4:7777"])
    relayed = []
    calls = {}

    async def fake_broadcast(pkt, exclude=None):
        relayed.append(("tcp", pkt))

    async def fake_broadcast_udp(pkt, exclude_addr=None, limit=None):
        relayed.append(("udp", pkt))
        calls["limit"] = limit

    node.broadcast = fake_broadcast
    node._broadcast_udp_known = fake_broadcast_udp
    dispatch = types.MethodType(FinetNode._dispatch_udp, node)

    def envelope(topic="t", msg_id="m1", signed=True):
        env = node.gossip.make_envelope(topic, {"msg_id": msg_id}, "S")
        if not signed:
            env = dict(env)
            env.pop("sig", None)
            env.pop("sign_pub", None)
        return {"action": "gossip", "protocol": "finet/gossip", "payload": env}

    sender = make_node(name="remote-sender")
    for addr in (("8.8.8.8", 12345), ("1.2.3.4", 7777)):
        node._open_udp_session(addr, sender._punch_packet("punch")["payload"])
        sender._open_udp_session(addr, node._punch_packet("punch")["payload"])

    def seal_for(addr, pkt):
        raw = sender._seal_udp(addr, pkt)
        assert raw is not None
        return json.loads(raw.decode("utf-8"))

    # Plaintext datagrams from any sender are dropped outright.
    loop = asyncio.new_event_loop()
    loop.run_until_complete(dispatch(("1.2.3.4", 7777), envelope(msg_id="m0-plain")))
    check(relayed == [], "plaintext datagram from a known sender is dropped")

    # Unknown remote: sealed gossip is ingested (so we learn), never relayed.
    loop.run_until_complete(
        dispatch(("8.8.8.8", 12345), seal_for(("8.8.8.8", 12345), envelope()))
    )
    check(relayed == [], "an unknown sender does not trigger any relay")

    # Same envelope id from a *known* sender: relayed to TCP peers and UDP.
    loop.run_until_complete(
        dispatch(("1.2.3.4", 7777), seal_for(("1.2.3.4", 7777), envelope(msg_id="m2")))
    )
    check(len(relayed) == 2, f"a known sender is relayed ({len(relayed)} hops)")
    check({k for k, _ in relayed} == {"tcp", "udp"}, "relay covers both transports")

    # Presence is authored by its publisher alone: an unsigned entry from an
    # address we trust is still not believed.
    before = len(relayed)
    loop.run_until_complete(
        dispatch(
            ("1.2.3.4", 7777),
            seal_for(("1.2.3.4", 7777), envelope(msg_id="m3", signed=False)),
        )
    )
    check(len(relayed) == before, "an unsigned gossip entry is neither ingested nor relayed")
    loop.close()


def main() -> int:
    test_token_bucket_drops_a_flood()
    test_rate_table_is_bounded()
    test_unknown_remote_is_not_amplified()
    test_unknown_sender_is_heard_but_not_relayed()
    print(f"\nUDP hardening checks: {'ALL PASS' if check.failed == 0 else str(check.failed) + ' FAILED'}")
    return 1 if check.failed else 0


if __name__ == "__main__":
    sys.exit(main())
