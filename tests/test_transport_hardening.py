"""The transport audit, closed: every finding gets a regression test.

Produced by the adversarial review of the mesh transport
(``finet/network/node.py``).  Each finding here is something a peer could do *on
purpose*, not a mistake a good node makes by accident:

1. a gossip entry pinned an nID by *naming* it inside itself — the pin was
   written by the payload being validated, so one poisoned entry blackholed a
   real account;
2. an unsigned hole-punch knock promoted an endpoint to a "known" UDP peer,
   which is the status that lets a sender make us amplify;
3. a node with no unlocked identity could not punch at all;
4. room content and the room key could ride a cleartext link — and a packet the
   host refused still fell through to the host's own UI, which is how "rejected"
   ended up displayed anyway;
5. an inbound gossip entry was unbounded in size, cached without a byte budget
   and re-relayed to every peer we know;
6. the session, punch-state, reply and knock maps grew without a cap or expiry;
7. a punch under a different nID silently replaced a live session and reset its
   replay counters;
8. a board stroke was attributed to whoever the packet said, not to the member
   the encrypted link identifies.

No sockets are opened here: the punch paths are driven by calling the handlers
with an address, which is what the dispatcher itself does.
"""
from __future__ import annotations

import asyncio
import secrets
import sys
import time
import types
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core import transport_crypto as tcrypto  # noqa: E402
from finet.core.account import Account  # noqa: E402
from finet.core.e2ee import public_key_b64  # noqa: E402
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network import gossip as gossip_mod  # noqa: E402
from finet.network.node import PROTOCOL_SERVER, FinetNode, PeerConnection  # noqa: E402


def check(label: str, passed: bool, detail: str = "") -> None:
    """``(label, passed)`` — the convention used by the media/UI suites.

    Getting it backwards prints ``PASS - True``, which reads like a pass.
    """
    suffix = f"  ({detail})" if detail else ""
    print(("PASS" if passed else "FAIL"), "-", label + suffix)
    if not passed:
        check.failed += 1


check.failed = 0  # type: ignore[attr-defined]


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


_SEQ = 0


def make_node(signed: bool = True) -> FinetNode:
    """A node with its own identity and no I/O.

    Distinct identities matter: two fixtures sharing a key would make the pin
    tests pass for the wrong reason.  ``signed=False`` is the dedicated server
    node — it has an ephemeral X25519 key but nothing to sign with.
    """
    global _SEQ
    _SEQ += 1
    name = f"transport{_SEQ}"
    seed, _salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    _pub, priv = generate_peer_keypair_material(seed)
    node = FinetNode(
        make_account(name), port=0, identity_secret=(priv if signed else b""))
    if not signed:
        # ``FinetNode`` falls back to a 64-hex ``peer_priv_enc`` as the signing
        # seed, so an empty ``identity_secret`` alone is not enough to model a
        # node with no identity.  Clear the derived key explicitly.
        node._sign_private = None
        node._sign_public = ""
    node._running = False
    node._udp_transport = None
    node.dht = types.SimpleNamespace(dump_for_gossip=lambda n=200: [])
    # Never punch ourselves through the real advertised addresses: that depends
    # on this machine's network, and the endpoints below are synthetic.
    node._own_endpoints = lambda: set()  # type: ignore[assignment]
    node._udp_endpoints_ts = time.monotonic()
    return node


REMOTE = ("1.2.3.4", 51000)


def run(coro):
    return asyncio.run(coro)


def punch_of(node: FinetNode, action: str = "punch") -> dict:
    return node._punch_packet(action)["payload"]


def sign_as(node: FinetNode, payload: dict) -> dict:
    """Re-sign a punch payload under ``node``'s identity (a re-key, a retry…)."""
    fresh = dict(payload)
    fresh.pop("sig", None)
    fresh["ts"] = time.time()
    fresh["nonce"] = secrets.token_hex(8)
    fresh["sign_pub"] = node._sign_public
    fresh["sig"] = tcrypto.sign_bytes(node._sign_private, tcrypto.punch_canonical(fresh))
    return fresh


# ── finding 1 ────────────────────────────────────────────────────────────────

def test_gossip_pin_is_not_self_asserted() -> None:
    """An entry cannot pin the nID it merely names.

    The pin is trust-on-first-use and never expires, so writing it from inside
    the validated payload would let anybody blackhole any account: one signed
    envelope naming the victim, and every later honest entry from the victim is
    refused as a key swap.
    """
    print("\n-- gossip: the pin is claimed by the transport, not by the payload --")
    node, victim, attacker = make_node(), make_node(), make_node()

    forged = attacker.gossip.make_envelope(
        "presence", {"msg_id": "f1", "sender_nid": victim.account.nid}, "S")
    check("the forged entry does carry a valid signature",
          gossip_mod.verify_envelope(forged),
          "it is honestly signed — by the wrong nID's key")
    check("a relayed entry naming another identity is accepted",
          node._accept_gossip(forged) is True,
          "relaying is not authoring; the signature is what authenticates it")
    check("…and pinning nothing", victim.account.nid not in node._nid_sign_pins,
          f"pins: {sorted(node._nid_sign_pins)}")

    # The header nID alone is not a voucher either.
    check("an entry cannot pin a nID through the transport it did not arrive on",
          node._accept_gossip(forged, claimed_nid=attacker.account.nid) is True
          and victim.account.nid not in node._nid_sign_pins)

    honest = victim.gossip.make_envelope(
        "presence", {"msg_id": "f2", "sender_nid": victim.account.nid}, "S")
    check("the genuine entry is accepted", node._accept_gossip(honest) is True)
    check("…and the genuine entry is not pinned without a voucher either",
          victim.account.nid not in node._nid_sign_pins)
    check("the transport that proved the identity claims the pin",
          node._accept_gossip(honest, claimed_nid=victim.account.nid) is True
          and node._nid_sign_pins.get(victim.account.nid) == victim._sign_public)

    # Now the poisoned pin cannot be written, and the impostor is refused.
    check("a later forged entry is refused by the pin",
          node._accept_gossip(forged) is False,
          "the signature is fine; the key is not the pinned one")

    # A header rewritten in flight fails long before the pin check.
    tampered = dict(honest)
    tampered["sender_nid"] = attacker.account.nid
    check("a rewritten header nID is dropped", node._accept_gossip(tampered) is False)
    check("…by the signature, since the header is one of the signed fields",
          gossip_mod.verify_envelope(tampered) is False)
    check("a non-dict entry is dropped", node._accept_gossip(None) is False)  # type: ignore[arg-type]


def test_pin_table_is_bounded() -> None:
    """Rotating identities must not grow the pin table forever."""
    print("\n-- gossip: pin table bounds --")
    node = make_node()
    node.MAX_SIGN_PINS = 8  # type: ignore[misc]
    for i in range(20):
        node._claim_sign_pin(f"nid-{i}", f"key-{i}")
    check("the table stops at the cap", len(node._nid_sign_pins) == 8,
          f"{len(node._nid_sign_pins)} entries")
    check("a pinned nID still refuses a different key",
          node._check_sign_pin("nid-0", "other") is False)
    check("an unpinned nID is believed on its signature alone",
          node._check_sign_pin("nid-19", "whatever") is True)
    check("a claim against an existing pin does not overwrite it",
          (node._claim_sign_pin("nid-0", "other"),
           node._nid_sign_pins["nid-0"] == "key-0")[1])
    check("an empty nID or key is never checked out",
          node._check_sign_pin("", "k") is False
          and node._check_sign_pin("n", "") is False)


# ── findings 2 and 3 ─────────────────────────────────────────────────────────

def test_unsigned_punch_does_not_promote() -> None:
    """Only a verified handshake makes an endpoint worth relaying to.

    ``_udp_punched`` is what :meth:`_udp_known` trusts, and being "known" is
    precisely the status that lets a sender make us re-transmit one packet to
    everybody we know.  A hole is a hole either way, so the TCP retry is still
    allowed — but amplification has to wait for an identity.
    """
    print("\n-- udp: punch promotion requires a verified identity --")
    node, legacy, peer = make_node(), make_node(signed=False), make_node()

    addr = ("198.51.100.9", 40001)
    node._on_punch_datagram(addr, "punch", punch_of(legacy))
    check("an unsigned knock opens no datagram session", addr not in node._udp_sessions)
    check("…and does not make the endpoint a known relay target",
          addr not in node._udp_punched and node._udp_known(addr) is False)
    check("…but the hole itself is still recorded for the bounded TCP retry",
          bool(node._punch_state.get(addr, {}).get("ack_seen")))

    addr2 = ("198.51.100.9", 40002)
    node._on_punch_datagram(addr2, "punch", punch_of(peer))
    check("a signed knock derives keys", addr2 in node._udp_sessions)
    check("…and the endpoint becomes a known relay target",
          addr2 in node._udp_punched and node._udp_known(addr2) is True)

    # One reply per cooldown, whatever the payload looked like.
    replies_before = len(node._punch_reply)
    node._on_punch_datagram(addr2, "punch", punch_of(peer))
    check("a re-knock inside the cooldown is not answered twice",
          len(node._punch_reply) == replies_before)

    addr3 = ("198.51.100.9", 40003)
    node._on_punch_datagram(addr3, "punch_ack", punch_of(legacy))
    check("an unsigned ack promotes nothing",
          addr3 not in node._udp_punched and addr3 not in node._udp_sessions)
    addr4 = ("198.51.100.9", 40004)
    node._on_punch_datagram(addr4, "punch_ack", punch_of(peer))
    check("a signed ack both opens the hole and seals it",
          addr4 in node._udp_punched and addr4 in node._udp_sessions)


def test_unsigned_node_still_punches() -> None:
    """A node that cannot sign must still be able to open a hole.

    The dedicated server node has an ephemeral X25519 key but no unlocked
    identity.  Refusing to knock at all would take it off the mesh; knocking
    with the legacy fields keeps it reachable while its peers keep refusing to
    *trust* it.
    """
    print("\n-- udp: an unsigned node still punches --")
    legacy = make_node(signed=False)
    check("it really has no signing identity", legacy._sign_private is None)
    packet = legacy._punch_packet("punch")
    payload = packet["payload"]
    check("the knock is still a well-formed punch",
          packet["action"] == "punch" and packet["protocol"] == "finet/control")
    check("…carrying the identity fields only",
          payload.get("nid") == legacy.account.nid and payload.get("peer_id"))
    check("…with no signature and no transport key to fake",
          "sig" not in payload and "enc" not in payload,
          "a key it cannot vouch for would be worse than no key")

    # The peer hears it and answers, but learns nothing.
    other = make_node()
    addr = ("198.51.100.9", 40010)
    other._on_punch_datagram(addr, "punch", payload)
    check("the peer does not derive a session from it", addr not in other._udp_sessions)
    check("the peer does not trust it as a relay target", addr not in other._udp_punched)

    # And the legacy node can still read a modern peer, since it holds a key.
    peer = make_node()
    addr2 = ("198.51.100.9", 40011)
    legacy._on_punch_datagram(addr2, "punch", punch_of(peer))
    check("it derives keys from a signed knock it can verify",
          addr2 in legacy._udp_sessions
          and legacy._udp_sessions[addr2]["nid"] == peer.account.nid)


# ── findings 6 and 7 ─────────────────────────────────────────────────────────

def test_session_identity_and_counters() -> None:
    """An endpoint belongs to one identity, and its replay counters survive.

    Silently replacing a session is the interesting attack: the victim's known
    endpoint is handed to the attacker, and the counters reset to zero make
    every frame the attacker captured earlier look fresh again.
    """
    print("\n-- udp: session identity and replay counters --")
    alice, bob, carol = make_node(), make_node(), make_node()
    key = ("203.0.113.20", 41000)

    check("bob opens a session", alice._open_udp_session(key, punch_of(bob)) is True)
    session = alice._udp_sessions[key]
    check("…pinned to bob's nID", session["nid"] == bob.account.nid)
    check("…and to bob's key", session["sign_pub"] == bob._sign_public)

    check("carol cannot take the endpoint over",
          alice._open_udp_session(key, punch_of(carol)) is False)
    check("…the live session is untouched",
          alice._udp_sessions[key]["nid"] == bob.account.nid)

    # Replay counters are per endpoint, not per key material.
    session["recv_seq"] = 77
    session["send_seq"] = 41
    fresh = sign_as(bob, {**punch_of(bob), "enc": tcrypto.generate_keypair()[1]})
    check("bob may re-key the same endpoint",
          alice._open_udp_session(key, fresh) is True)
    kept = alice._udp_sessions[key]
    check("…and the counters keep running",
          kept["recv_seq"] == 77 and kept["send_seq"] == 41,
          f"{kept['recv_seq']}/{kept['send_seq']}")
    check("…on the new keys", kept["enc"] == fresh["enc"])

    before = dict(alice._udp_sessions[key])
    check("re-offering the same keys is idempotent",
          alice._open_udp_session(key, fresh) is True
          and alice._udp_sessions[key]["send_seq"] == before["send_seq"])

    check("an empty payload is refused", alice._open_udp_session(key, {}) is False)
    broken = dict(punch_of(bob))
    broken["sig"] = "AAAA"
    check("a broken signature is refused",
          alice._open_udp_session(("203.0.113.21", 41000), broken) is False)
    swapped = dict(punch_of(bob))
    swapped["enc"] = carol._enc_public
    check("a swapped transport key is refused",
          alice._open_udp_session(("203.0.113.22", 41000), swapped) is False)
    self_knock = dict(punch_of(bob))
    self_knock["peer_id"] = alice.peer_id
    self_knock["sig"] = tcrypto.sign_bytes(
        bob._sign_private, tcrypto.punch_canonical(self_knock))
    check("a knock claiming our own peer id is refused",
          alice._open_udp_session(("203.0.113.23", 41000), self_knock) is False)
    check("a pinned nID presenting another key is refused",
          alice._open_udp_session(
              ("203.0.113.24", 41000),
              sign_as(carol, {**punch_of(carol), "nid": bob.account.nid})) is False)


def test_punch_maps_are_bounded() -> None:
    """Every punch table is keyed by an endpoint — an endpoint is cheap to rotate."""
    print("\n-- udp: punch bookkeeping bounds --")
    node = make_node()
    now = time.monotonic()
    for i in range(3000):
        addr = (f"198.51.100.{i % 250}", 20000 + i)
        node._udp_knock[addr] = now - 10_000.0
        node._punch_reply[addr] = now - 10_000.0
        node._punch_state[addr] = {"ack_seen": now - 10_000.0}
    node._prune_udp_state(now)
    check("expired knocks are gone", node._udp_knock == {}, f"{len(node._udp_knock)} left")
    check("expired replies are gone", node._punch_reply == {})
    check("expired punch state is gone", node._punch_state == {})

    node._udp_knock[REMOTE] = now
    node._punch_reply[REMOTE] = now
    node._punch_state[REMOTE] = {"ack_seen": now, "tcp_retries": 3}
    node._punch_state[("198.51.100.77", 1)] = {"tcp_retries": 5}
    node._prune_udp_state(now)
    check("a fresh entry survives", REMOTE in node._udp_knock and REMOTE in node._punch_state)
    check("the retry counter is not mistaken for a timestamp",
          ("198.51.100.77", 1) not in node._punch_state,
          "a state whose only stamp is a retry count holds nothing to age by")

    node.PUNCH_TTL = 100.0  # type: ignore[misc]
    node._udp_sessions[("203.0.113.99", 1)] = {"last": now - 500.0, "nid": "x"}
    node._udp_sessions[("203.0.113.98", 1)] = {"last": now, "nid": "y"}
    node._prune_udp_state(now)
    check("an idle session expires", ("203.0.113.99", 1) not in node._udp_sessions)
    check("a live session does not", ("203.0.113.98", 1) in node._udp_sessions)

    node.MAX_UDP_SESSIONS = 4  # type: ignore[misc]
    node._udp_sessions = {}
    for i in range(10):
        node._udp_sessions[(f"198.51.100.{i}", 9000)] = {"last": now + i}
    node._cap_udp_sessions()
    check("the session table is capped", len(node._udp_sessions) == 4,
          f"{len(node._udp_sessions)} kept")
    check("…keeping the warmest", sorted(k[0] for k in node._udp_sessions)
          == ["198.51.100.6", "198.51.100.7", "198.51.100.8", "198.51.100.9"])

    empty = make_node()
    empty._prune_udp_state(now)
    check("an untouched node prunes cleanly", True)


# ── finding 5 ────────────────────────────────────────────────────────────────

def test_gossip_size_and_fanout() -> None:
    """One entry must not cost a node its memory and its whole uplink."""
    print("\n-- gossip: size cap, cache budget and bounded fan-out --")
    node = make_node()

    check("_byte_size measures the contents", node._byte_size({"a": "b" * 100}) >= 101)
    big = {"payload": {"blob": "x" * (node.GOSSIP_MAX_BYTES + 10)}}
    check("…and stops early once the limit is passed",
          node._byte_size(big, node.GOSSIP_MAX_BYTES) > node.GOSSIP_MAX_BYTES)
    check("a non-container is not a crash", node._byte_size(7) == 1)

    huge = node.gossip.make_envelope(
        "presence", {"msg_id": "big", "blob": "x" * (node.GOSSIP_MAX_BYTES + 1)}, "S")
    check("an oversized entry is dropped even when it is honestly signed",
          gossip_mod.verify_envelope(huge) is True
          and node._accept_gossip(huge) is False)

    node.GOSSIP_CACHE_MAX_BYTES = 4096  # type: ignore[misc]
    node._recent_gossip = deque(maxlen=300)
    node._recent_gossip_bytes = 0
    for i in range(60):
        node._cache_gossip(node.gossip.make_envelope(
            "presence", {"msg_id": f"c{i}", "blob": "y" * 400}, "S"))
    kept = list(node._recent_gossip)
    check("the cache stays inside its byte budget",
          node._recent_gossip_bytes <= 4096, f"{node._recent_gossip_bytes} bytes")
    check("…and the budget matches what is actually stored",
          node._recent_gossip_bytes == sum(node._byte_size(e) for e in kept),
          f"book={node._recent_gossip_bytes} actual={sum(node._byte_size(e) for e in kept)}")
    check("…so nothing older than the budget is handed to a new peer",
          len(kept) < 60, f"{len(kept)} entries kept")

    node._recent_gossip = deque(maxlen=4)
    node._recent_gossip_bytes = 0
    for i in range(10):
        node._cache_gossip(node.gossip.make_envelope(
            "presence", {"msg_id": f"d{i}", "blob": "z" * 50}, "S"))
    check("the deque's own overflow is subtracted from the budget",
          node._recent_gossip_bytes == sum(node._byte_size(e) for e in node._recent_gossip)
          and len(node._recent_gossip) == 4)

    check("a duplicate msg_id is not cached twice",
          (node._cache_gossip(node._recent_gossip[0]),
           len(node._recent_gossip))[1] == 4)

    # Fan-out: an accepted entry goes to a bounded, stable handful of peers.
    fan = make_node()
    fan.peers = {f"p{i:02d}": types.SimpleNamespace(alive=True) for i in range(40)}
    sent: list = []

    async def fake_broadcast(packet, exclude=None):
        sent.append((packet, exclude))

    fan.broadcast = fake_broadcast  # type: ignore[assignment]
    env = fan.gossip.make_envelope("presence", {"msg_id": "relay"}, "S")
    run(fan._relay_gossip(env))
    check("one entry is relayed once", len(sent) == 1)
    _packet, exclude = sent[0]
    chosen = {pid for pid in fan.peers if pid not in (exclude or set())}
    check("…to at most the fan-out", len(chosen) == fan.GOSSIP_FANOUT,
          f"{len(chosen)} of {len(fan.peers)} peers")
    check("…the chosen set is deterministic",
          chosen == {"p00", "p01", "p02", "p03", "p04", "p05", "p06", "p07", "p08",
                     "p09", "p10", "p11", "p12", "p13", "p14", "p15"},
          f"{sorted(chosen)[:4]}…")
    run(fan._relay_gossip(env, exclude={"p00"}))
    _packet2, exclude2 = sent[1]
    chosen2 = {pid for pid in fan.peers if pid not in exclude2}
    check("…and the source is never sent back its own entry",
          "p00" not in chosen2 and len(chosen2) == fan.GOSSIP_FANOUT)

    quiet = make_node()
    quiet.peers = {f"p{i:02d}": types.SimpleNamespace(alive=(i % 3 != 0))
                   for i in range(30)}
    hits: list = []

    async def counting_broadcast(packet, exclude=None):
        hits.append({pid for pid in quiet.peers if pid not in (exclude or set())})

    quiet.broadcast = counting_broadcast  # type: ignore[assignment]
    run(quiet._relay_gossip(env))
    check("a fan-out's worth of peers is still picked",
          len(hits) == 1 and len(hits[0]) == quiet.GOSSIP_FANOUT,
          f"{len(hits[0]) if hits else 0} targets")
    check("dead peers are never picked",
          all(quiet.peers[pid].alive for pid in hits[0]),
          str(sorted(hits[0])[:4]))

    lonely = make_node()
    lonely.peers = {}
    lonely.broadcast = counting_broadcast  # type: ignore[assignment]
    before = len(hits)
    run(lonely._relay_gossip(env))
    check("with no peers nothing is broadcast at all", len(hits) == before)


# ── finding 4 ────────────────────────────────────────────────────────────────

class _Recording(PeerConnection):
    """A real :class:`PeerConnection` that keeps what it was asked to send.

    Subclassing rather than stubbing matters here: ``encrypted`` is a property
    on the class, and a duck-typed stand-in would let an attribute that nobody
    sets back in.
    """

    def __init__(self, peer_id: str, profile=None):
        super().__init__(peer_id, None, None, profile)
        self.sent: list = []

    async def send(self, packet):
        self.sent.append(packet)
        return True


def test_relay_link_requires_encryption() -> None:
    """Room content and the room key never ride a cleartext link."""
    print("\n-- rooms: the link must be encrypted --")
    plain = _Recording("plain")
    keyed = _Recording("keyed")
    keyed.enc_send_key = keyed.enc_recv_key = b"\x01" * 32
    check("a link with no keys reports itself as plaintext", plain.encrypted is False)
    check("a link with keys reports itself as encrypted", keyed.encrypted is True)

    node = make_node()
    join = {"action": "join", "protocol": PROTOCOL_SERVER,
            "payload": {"server_id": "S", "room_key": "secret"}}
    check("a plaintext join is consumed, not served",
          run(node._handle_server(plain, join)) is True)
    check("…and answered with a refusal that says why",
          len(plain.sent) == 1 and plain.sent[0]["action"] == "join_denied"
          and "encryption" in str(plain.sent[0]["payload"].get("reason", "")),
          str(plain.sent[0]))
    check("…and the room key is not echoed back",
          "secret" not in str(plain.sent))

    plain.sent.clear()
    run(node._handle_server(plain, {"action": "msg", "protocol": PROTOCOL_SERVER,
                                    "payload": {"server_id": "S", "text": "hi"}}))
    check("room traffic on a plaintext link is dropped in silence", plain.sent == [])

    node.hosted_servers["S"] = {"config": {}, "room_key": "k"}
    node.peers[plain.peer_id] = plain
    check("a room key is never handed to an unencrypted peer",
          run(node.send_to_peer(
              plain.peer_id, {"action": "join", "protocol": PROTOCOL_SERVER,
                              "payload": {"server_id": "S", "room_key": "k"}})) is False)

    keyed.sent.clear()
    node.hosted_servers["S"] = {"config": {}, "room_key": "k"}
    check("an encrypted join with the wrong key is refused",
          run(node._handle_server(keyed, {
              "action": "join", "protocol": PROTOCOL_SERVER,
              "payload": {"server_id": "S", "room_key": "wrong"}})) is True
          and keyed.sent and keyed.sent[-1]["action"] == "join_denied")


# ── finding 4, second half ───────────────────────────────────────────────────

def test_refused_room_traffic_stops_at_the_host() -> None:
    """A refusal has to stop the packet, not just decline to relay it.

    The host answers room traffic two ways: it relays to the other members, and
    it hands the packet to its own UI through ``on_packet``.  A rejection that
    only skips the relay still shows the refused content on the host's screen —
    attributed to whoever the packet claimed, which is the exact impersonation
    the check was there to prevent.
    """
    print("\n-- rooms: a refusal is not a delivery --")
    node = make_node()
    member = _Recording("member", profile={"nid": "NID-A", "snpid": "SN-A", "name": "A"})
    member.enc_send_key = member.enc_recv_key = b"\x02" * 32
    stranger = _Recording("stranger", profile={"nid": "NID-B", "snpid": "SN-B", "name": "B"})
    stranger.enc_send_key = stranger.enc_recv_key = b"\x03" * 32

    node.hosted_servers["S"] = {
        "config": {"max_msg_len": 50}, "room_key": "k", "history": [],
    }
    node.server_members["S"] = {member.peer_id}
    node.peers.update({c.peer_id: c for c in (member, stranger)})

    shown: list = []
    node.on_packet = lambda peer_id, packet: shown.append((peer_id, packet))
    relayed: list = []

    async def fake_relay(server_id, packet, exclude=None):
        relayed.append((server_id, packet, exclude))

    node.relay_server = fake_relay  # type: ignore[assignment]

    _n = [0]

    def msg(**over) -> dict:
        _n[0] += 1
        payload = {"server_id": "S", "body": "hello", "sender_nid": "NID-A",
                   "id": f"m{_n[0]}"}
        payload.update(over)
        return {"action": "msg", "protocol": PROTOCOL_SERVER, "payload": payload}

    def cleared():
        shown.clear()
        relayed.clear()

    run(node._dispatch(stranger, msg(body="from a non-member")))
    check("a non-member's message is not shown on the host", shown == [], str(shown))
    check("…and not relayed either", relayed == [])

    cleared()
    run(node._dispatch(member, msg(sender_nid="NID-VICTIM")))
    check("a message claiming another nID is not shown", shown == [])
    check("…and not relayed", relayed == [])

    cleared()
    run(node._dispatch(member, msg(body="x" * 51)))
    check("an over-length body is not shown", shown == [])

    cleared()
    node.hosted_servers["S"]["config"]["chat_mode"] = "staff_only"
    run(node._dispatch(member, msg(body="staff only room")))
    check("a non-staff message in a staff-only room is not shown", shown == [])
    node.hosted_servers["S"]["config"]["moderators"] = {"SN-A": {}}
    cleared()
    honest = msg(body="staff speaking")
    run(node._dispatch(member, honest))
    check("…and the staff member's is", shown and shown[0][1] is honest)
    node.hosted_servers["S"]["config"]["chat_mode"] = "open"

    cleared()
    run(node._dispatch(member, {"action": "admin", "protocol": PROTOCOL_SERVER,
                                "payload": {"server_id": "S", "config": {}}}))
    check("a remote admin action is dropped without reaching the UI", shown == [])

    cleared()
    run(node._dispatch(member, {"action": "board_op", "protocol": PROTOCOL_SERVER,
                                "payload": {"server_id": "S", "sub": "op",
                                            "op": {"op_id": "z", "author_nid": "other"}}}))
    check("a rejected board op is not shown", shown == [])
    check("…and never relayed", relayed == [])

    cleared()
    good = msg(body="plain member message")
    run(node._dispatch(member, good))
    check("an honest member message is relayed once",
          len(relayed) == 1 and relayed[0][0] == "S"
          and relayed[0][2] == {member.peer_id},
          str(relayed and relayed[0][2]))
    check("…and shown on the host", shown and shown[0][1] is good)
    check("…and stored in the room history",
          any(h.get("id") == good["payload"]["id"]
              for h in node.hosted_servers["S"].get("history") or []))


# ── finding 8 ────────────────────────────────────────────────────────────────
class _Conn:
    """The minimum a board handler needs from a link: who it says it is."""

    def __init__(self, profile):
        self.peer_id = "member-1"
        self.profile = profile


def test_board_authorship() -> None:
    """A stroke belongs to the member the encrypted link identifies.

    The host relays every op to the room, so whatever it stamps is what the
    other members see.  Trusting the packet instead lets anybody draw in
    somebody else's name — and a board's creator field is a claim about who
    opened it.
    """
    print("\n-- boards: authorship comes from the link --")
    me = make_node()
    nid = me.account.nid
    conn = _Conn({"nid": nid, "name": "Real Member", "color": "#123456", "snpid": "SN"})
    node = make_node()
    node.hosted_servers["S"] = {"config": {"boards_enabled": True}, "boards": {}}

    board = {"id": "b1", "title": "T", "creator_nid": "victim-nid", "creator_name": "victim"}
    check("a create is accepted",
          node._apply_hosted_board_packet(conn, "S", {"sub": "create", "board": board}) is True)
    stored = node.hosted_servers["S"]["boards"]["b1"]
    check("…with the creator taken from the link",
          stored["creator_nid"] == nid and stored["creator_name"] == "Real Member",
          f"{stored['creator_nid'][:12]}…")
    check("…not from the packet", "victim" not in str(stored))

    forged = {"tool": "pen", "op_id": "o1", "author_nid": "victim-nid", "board_id": "b1"}
    check("a stroke signed as somebody else is refused",
          node._apply_hosted_board_packet(conn, "S",
                                          {"sub": "op", "op": forged, "board_id": "b1"}) is False)
    board_ops = lambda: node.hosted_servers["S"]["boards"]["b1"].get("ops", [])  # noqa: E731
    check("…and nothing is stored", board_ops() == [])

    honest = {"tool": "pen", "op_id": "o2", "board_id": "b1"}
    payload = {"sub": "op", "op": honest, "board_id": "b1"}
    check("an honest stroke is accepted",
          node._apply_hosted_board_packet(conn, "S", payload) is True)
    ops = board_ops()
    check("…stamped with the link's identity",
          ops and ops[0]["author_nid"] == nid and ops[0]["author_name"] == "Real Member"
          and ops[0]["author_color"] == "#123456" and ops[0]["author_snpid"] == "SN")
    check("…and the relayed packet carries that same dict", ops and honest["op_id"] == "o2"
          and payload["op"] is ops[0])

    dup = {"tool": "pen", "op_id": "o2", "board_id": "b1"}
    node._apply_hosted_board_packet(conn, "S", {"sub": "op", "op": dup, "board_id": "b1"})
    check("a replayed op_id is stored once", len(board_ops()) == 1)

    cursor = {"tool": "cursor", "op_id": "o3", "x": 1}
    check("a cursor move is passed on but never stored",
          node._apply_hosted_board_packet(conn, "S", {"sub": "op", "op": cursor}) is True
          and len(board_ops()) == 1)

    check("an unknown room has no board to draw on",
          node._apply_hosted_board_packet(conn, "NOPE",
                                          {"sub": "op", "op": {"op_id": "x"}}) is False)
    check("a non-dict op is refused",
          node._apply_hosted_board_packet(conn, "S", {"sub": "op", "op": "not-a-dict"}) is False)
    check("a create without a board is refused",
          node._apply_hosted_board_packet(conn, "S", {"sub": "create"}) is False)

    closed = make_node()
    closed.hosted_servers["S"] = {"config": {"boards_enabled": False}, "boards": {}}
    check("a room with boards off refuses everything",
          closed._apply_hosted_board_packet(conn, "S",
                                           {"sub": "op", "op": {"op_id": "z"}}) is False)

    admin_only = make_node()
    admin_only.hosted_servers["S"] = {
        "config": {"boards_enabled": True, "boards_admin_only": True, "moderators": {}},
        "boards": {},
    }
    check("admin-only boards refuse a non-moderator",
          admin_only._apply_hosted_board_packet(
              conn, "S", {"sub": "create", "board": {"id": "b9"}}) is False)
    mod = _Conn({"nid": "m", "name": "Mod", "snpid": "SN"})
    admin_only.hosted_servers["S"]["config"]["moderators"] = {"SN": {}}
    check("…and accept the moderator",
          admin_only._apply_hosted_board_packet(
              mod, "S", {"sub": "create", "board": {"id": "b9"}}) is True)


def main() -> int:
    test_gossip_pin_is_not_self_asserted()
    test_pin_table_is_bounded()
    test_unsigned_punch_does_not_promote()
    test_unsigned_node_still_punches()
    test_session_identity_and_counters()
    test_punch_maps_are_bounded()
    test_gossip_size_and_fanout()
    test_relay_link_requires_encryption()
    test_refused_room_traffic_stops_at_the_host()
    test_board_authorship()
    if check.failed:
        print(f"\nRESULT: FAIL ({check.failed} failed)")
        return 1
    print("\nRESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
