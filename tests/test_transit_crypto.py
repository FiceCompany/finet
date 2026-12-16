"""Encryption of everything that leaves the node.

The mesh had three private paths (t2t end to end, room content, TCP transport)
and one that was not: the punched UDP hole, which carried gossip and routed t2t
traffic as readable JSON.  BayEvery entries were also unsigned, so any relay
could rewrite a nickname, a status or a picture.  These are the guarantees added
for Fi.Net 1.3:

* the UDP hole punch carries a *signed* X25519 key exchange, pinned per nID, so
  a datagram session cannot be established by an on-path attacker;
* UDP data packets are sealed with directional AES-256-GCM keys derived in a
  different domain than the TCP ones, replayed frames are refused, and a
  plaintext frame on a negotiated session is a downgrade and is dropped;
* a gossip envelope is signed by its publisher and pinned per nID, so a tampered
  or forged presence entry is dropped before it reaches the UI or gets relayed;
* the voice and signalling channel of a room is sealed with the room key, so a
  call setup (SDP/ICE, i.e. the members' addresses) is not readable in the clear.
"""
from __future__ import annotations

import json
import os
import sys
from typing import List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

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
from finet.network.gossip import GossipHub, canonical_bytes, sign_envelope, verify_envelope  # noqa: E402
from finet.network.node import FinetNode  # noqa: E402
from finet.network.protocols import server as srv_proto  # noqa: E402

checks: List[tuple[str, bool]] = []


def check(label: str, passed: bool, detail: str = "") -> None:
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


def make_account(name: str):
    seed, salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    account = Account(
        name=name, password_hash="x", password_salt=salt, color="#ffffff",
        n_font="Verdana", m_font="Verdana", nid=generate_nid(seed),
        linklocal=generate_linklocal(seed), identity_salt=salt,
        peer_pub=pub.hex(), peer_priv_enc=priv.hex(), snpid=generate_snpid(seed),
        ecdh_pub=public_key_b64(priv),
    )
    return account, priv


def make_pair(port: int):
    acc_a, priv_a = make_account("Alice")
    acc_b, priv_b = make_account("Bob")
    a = FinetNode(acc_a, port=port, identity_secret=priv_a)
    b = FinetNode(acc_b, port=port + 1, identity_secret=priv_b)
    return a, b


# ── the punch carries the key exchange ──────────────────────────────────────

def test_punch_handshake() -> None:
    print("\n-- punch handshake: signed, pinned, no nickname --")
    if not tcrypto.AVAILABLE:
        check("cryptography is available", False)
        return
    a, b = make_pair(20510)
    knock = a._punch_packet("punch")
    payload = knock["payload"]
    check("the knock carries a datagram key", bool(payload.get("enc")))
    check("the knock carries a signing key", bool(payload.get("sign_pub")))
    check("the knock is signed", bool(payload.get("sig")))
    check("the knock does not announce the nickname", "name" not in payload,
          str(sorted(payload)))
    check("the signature covers the key",
          tcrypto.verify_bytes(tcrypto.punch_canonical(payload), payload["sig"], payload["sign_pub"]))

    tampered = dict(payload, enc=tcrypto.generate_keypair()[1])
    check("an attacker cannot swap the datagram key",
          not tcrypto.verify_bytes(tcrypto.punch_canonical(tampered), tampered["sig"], tampered["sign_pub"]))

    endpoint_a = ("203.0.113.1", 40001)
    endpoint_b = ("203.0.113.2", 40002)
    check("the peer accepts a signed knock", b._open_udp_session(endpoint_b, payload))
    ack = b._punch_packet("punch_ack")["payload"]
    check("the knock and the ack derive the same keys",
          a._open_udp_session(endpoint_a, ack))
    sa = a._udp_sessions[endpoint_a]
    sb = b._udp_sessions[endpoint_b]
    check("the two directions mirror each other",
          sa["send_key"] == sb["recv_key"] and sa["recv_key"] == sb["send_key"])
    check("both ends bind the envelope the same way", a._udp_aad(sa) == b._udp_aad(sb))
    check("a datagram key is not the TCP key of the same pair",
          sa["send_key"] != tcrypto.derive_session_keys(
              a._enc_private, sb["enc"], initiator=True)[0])

    forged = dict(ack)
    forged["sign_pub"] = tcrypto.signing_keypair(b"attacker-material")[1]
    forged["sig"] = ""
    check("an unsigned handshake is refused", not a._open_udp_session(("203.0.113.9", 40009), forged))

    # A nID already met is pinned; a second key under it is refused.
    c = FinetNode(make_account("Carol")[0], port=20513)
    impostor = c._punch_packet("punch")["payload"]
    impostor["nid"] = b.account.nid
    impostor["sig"] = tcrypto.sign_bytes(c._sign_private, tcrypto.punch_canonical(impostor))
    check("a known nID cannot present a new signing key",
          not a._open_udp_session(("203.0.113.7", 40007), impostor))


# ── datagram traffic is sealed ──────────────────────────────────────────────

def test_udp_sealing() -> None:
    print("\n-- UDP data: sealed, replay-checked, no downgrade --")
    if not tcrypto.AVAILABLE:
        check("cryptography is available", False)
        return
    a, b = make_pair(20520)
    endpoint_a = ("198.51.100.1", 50001)
    endpoint_b = ("198.51.100.2", 50002)
    b._open_udp_session(endpoint_b, a._punch_packet("punch")["payload"])
    a._open_udp_session(endpoint_a, b._punch_packet("punch_ack")["payload"])

    packet = {"action": "gossip", "protocol": "finet/gossip",
              "payload": {"topic": "finet.bayevery.global", "payload": {"display": "Alice"}}}
    wire = a._seal_udp(endpoint_a, packet)
    check("a sealed datagram is produced", isinstance(wire, bytes))
    check("the nickname is not on the wire",
          isinstance(wire, bytes) and b"Alice" not in wire)
    envelope = json.loads(wire.decode("utf-8"))
    check("the frame is an envelope", list(envelope) == [tcrypto.ENVELOPE_KEY])
    check("the peer reads it back unchanged", b._open_udp(endpoint_b, envelope) == packet)
    check("a replayed datagram is refused", b._open_udp(endpoint_b, envelope) is None)
    check("a plaintext frame on a sealed session is refused",
          b._open_udp(endpoint_b, packet) is None)
    check("an envelope for another peer does not decrypt",
          a._open_udp(endpoint_a, envelope) is None)

    # A frame to an endpoint we have no keys with is never sent in the clear.
    stranger = ("198.51.100.9", 50009)
    import asyncio
    sent = asyncio.run(a._send_udp_addr(f"udp://{stranger[0]}:{stranger[1]}", packet))
    check("sending without a transport is a no-op, not a crash", sent is False)

    # Even with a live UDP transport, plaintext is never sent without a session.
    sent_frames = []

    class _FakeUDPTransport:
        def sendto(self, data, target):
            sent_frames.append((data, target))

    a._udp_transport = _FakeUDPTransport()
    a._running = True
    try:
        sent_plain = asyncio.run(a._send_udp_addr(f"udp://{stranger[0]}:{stranger[1]}", packet))
        check("plaintext UDP send is refused when no session exists", sent_plain is False)
        check(
            "only key-exchange punch knocks may go out before a UDP session exists",
            all('"punch"' in raw.decode("utf-8", "ignore") for raw, _t in sent_frames),
        )
    finally:
        a._udp_transport = None
        a._running = False

    # A node with no datagram session refuses plaintext frames and initiates a knock.
    c = FinetNode(make_account("Carol")[0], port=20530)
    plain = c._open_udp(("198.51.100.3", 50003), packet)
    check("a plaintext frame from an unknown endpoint is refused", plain is None)


# ── gossip entries are authored, not merely forwarded ───────────────────────

def test_gossip_signatures() -> None:
    print("\n-- BayEvery: signed presence --")
    if not tcrypto.AVAILABLE:
        check("cryptography is available", False)
        return
    a, b = make_pair(20540)
    env = a.gossip.make_envelope(
        "finet.bayevery.global",
        {"kind": "presence", "sender_nid": a.account.nid, "display": "Alice", "status": "here"},
        a.peer_id,
    )
    check("every envelope this node makes is signed",
          bool(env.get("sig")) and env.get("sign_pub") == a._sign_public)
    check("the publisher identity is part of the signature",
          env.get("sender_nid") == a.account.nid)
    check("the peer accepts the entry", b._accept_gossip(json.loads(json.dumps(env))))

    relayed = json.loads(json.dumps(env))
    relayed["payload"]["display"] = "Mallory"
    check("a relay cannot rewrite a nickname", not b._accept_gossip(relayed))
    relayed2 = json.loads(json.dumps(env))
    relayed2["payload"]["status"] = "click this"
    check("a relay cannot rewrite a status", not b._accept_gossip(relayed2))
    relayed3 = json.loads(json.dumps(env))
    relayed3["sender_nid"] = b.account.nid
    check("a relay cannot republish under another nID", not b._accept_gossip(relayed3))

    unsigned = json.loads(json.dumps(env))
    unsigned.pop("sig")
    check("an unsigned entry is dropped", not b._accept_gossip(unsigned))

    hub = GossipHub()
    legacy = hub.make_envelope("finet.bayevery.global", {"kind": "presence"}, "peer-x")
    check("a node without a signing key publishes nothing signed", not legacy.get("sig"))
    check("and a receiver drops it rather than trusting it", not b._accept_gossip(legacy))

    # The canonical form must cover the payload, not just the header.
    other = json.loads(json.dumps(env))
    other["payload"] = dict(other["payload"], avatar="aHR0cDovL2V2aWw=")
    check("a picture swapped in flight breaks the signature",
          canonical_bytes(env) != canonical_bytes(other))
    signed = sign_envelope(a._sign_private, a._sign_public, other, sender_nid=a.account.nid)
    check("re-signing by the owner is accepted", verify_envelope(signed))


# ── the room's call channel is private ──────────────────────────────────────

def test_room_voice_sealed() -> None:
    print("\n-- rooms: voice and signalling sealed --")
    a, b = make_pair(20550)
    check("voice is a sealed action", "voice" in srv_proto.ROOM_ENCRYPTED_ACTIONS)
    check("signal is a sealed action", "signal" in srv_proto.ROOM_ENCRYPTED_ACTIONS)

    sid = srv_proto.generate_server_id()
    key = srv_proto.generate_room_key()
    a.server_room_keys[sid] = key
    b.server_room_keys[sid] = key
    offer = {
        "server_id": sid,
        "sub": "signal",
        "kind": "call_offer",
        "from_nid": a.account.nid,
        "sdp": "v=0\r\no=- 1 IN IP6 2001:db8::1\r\n",
    }
    pkt = a._seal_server_packet(sid, {"action": "signal", "protocol": "/finet/server/1.0.0",
                                      "payload": offer})
    check("a call setup is sealed before it leaves the node",
          (pkt.get("payload") or {}).get("enc") == srv_proto.ROOM_ENVELOPE)
    check("the SDP address is not on the wire",
          b"2001:db8::1" not in json.dumps(pkt).encode("utf-8"))
    opened = b._open_server_packet(
        _Conn(b.peer_id), "signal", pkt["payload"])
    check("the room member decrypts it", opened == offer, str(opened))

    swapped = json.loads(json.dumps(pkt["payload"]))
    swapped["sender"] = "somebody-else"
    check("the sender is bound into the tag",
          b._open_server_packet(_Conn(b.peer_id), "signal", swapped) is None)

    voice = {"server_id": sid, "sub": "state", "nid": a.account.nid, "name": "Alice",
             "speaking": True}
    sealed_voice = a._seal_server_packet(sid, {"action": "voice", "protocol": "/finet/server/1.0.0",
                                               "payload": voice})
    check("the voice roster is sealed too",
          (sealed_voice.get("payload") or {}).get("enc") == srv_proto.ROOM_ENVELOPE)
    check("and readable by the room",
          b._open_server_packet(_Conn(b.peer_id), "voice", sealed_voice["payload"]) == voice)


def test_presence_heartbeat() -> None:
    print("\n-- BayEvery: the heartbeat signs last --")
    if not tcrypto.AVAILABLE:
        check("cryptography is available", False)
        return
    a, b = make_pair(20560)
    first = a._presence_heartbeat_env()
    second = a._presence_heartbeat_env()
    check("the beat is signed", verify_envelope(first))
    check("the peer accepts the beat", b._accept_gossip(json.loads(json.dumps(first))))
    check("two beats do not collide in dedup", first["msg_id"] != second["msg_id"])
    check("the beat keeps the unique id it was signed with",
          first["payload"]["msg_id"] == first["msg_id"])
    # The bug this guards: the id was reassigned after signing, so the
    # signature no longer covered the envelope and every peer dropped it.
    late = json.loads(json.dumps(first))
    late["msg_id"] = f"hb-{a.peer_id}-deadbeefdeadbeef"
    check("an id rewritten after signing breaks the signature",
          not verify_envelope(late))


class _Conn:
    """A connection stand-in: only ``peer_id`` is used when opening a room packet."""

    def __init__(self, peer_id: str):
        self.peer_id = peer_id
        self.encrypted = True


def main() -> int:
    test_punch_handshake()
    test_udp_sealing()
    test_gossip_signatures()
    test_presence_heartbeat()
    test_room_voice_sealed()
    passed = sum(1 for _l, ok in checks if ok)
    total = len(checks)
    print(f"\n{passed}/{total} checks passed")
    if passed != total:
        print("RESULT: FAIL")
        return 1
    print("RESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
