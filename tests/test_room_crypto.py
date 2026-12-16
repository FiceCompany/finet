"""Room and transport encryption regression tests.

Covers the guarantees added for Fi.Net 1.3:

* room content (``msg``/``file_chunk``/``board_op``) is sealed with a key
  derived from the room key and bound to action, room, sender, id and ts;
* the join code (which embeds that key) is never published in the DHT;
* the hello handshake is signed, pinned per peer and refuses silent downgrades;
* a member's UI receives the *decrypted* payload, while the wire carries only
  the sealed envelope.
"""
from __future__ import annotations

import asyncio
import base64
import copy
import json
import os
import sys
import time
from typing import List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core.account import Account
from finet.core.e2ee import public_key_b64
from finet.core.identity import (
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.core.transport_crypto import (
    generate_keypair as transport_keypair,
    sign_hello,
)
from finet.network.mainline_dht import MainlineRendezvous
from finet.network.node import FinetNode, PeerConnection
from finet.network.protocols import server as srv_proto
from finet.ui.i18n import LANG_DICT

checks: List[tuple[str, bool]] = []
PROTOCOL_SERVER = "/finet/server/1.0.0"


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


async def wait_for(predicate, timeout: float = 8.0, interval: float = 0.1) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


# ── room payload crypto ─────────────────────────────────────────────────────
def test_room_payload_crypto() -> None:
    print("\n-- room payload sealing --")
    key = srv_proto.generate_room_key()
    other = srv_proto.generate_room_key()
    check("room key is 64 hex chars", len(key) == 64 and all(c in "0123456789abcdef" for c in key))
    check("room keys are unique", key != other)
    check("derived key is 32 bytes", len(srv_proto.room_key_bytes(key)) == 32)
    check("different room keys derive different AES keys",
          srv_proto.room_key_bytes(key) != srv_proto.room_key_bytes(other))

    sid = srv_proto.generate_server_id()
    payload = {
        "server_id": sid,
        "kind": "text",
        "body": "the secret words",
        "sender": "ALICE",
        "sender_nid": "nid-alice",
        "id": "msg-1",
        "ts": 1700000000.25,
    }
    env = srv_proto.seal_room_payload(key, "msg", payload)
    check("payload seals", isinstance(env, dict) and env.get("enc") == srv_proto.ROOM_ENVELOPE)
    raw_blob = base64.b64decode(env.get("blob", ""))
    check("plaintext body is absent from ciphertext bytes", b"the secret words" not in raw_blob)
    check("plaintext body is absent from the envelope", "the secret words" not in json.dumps(env))
    check("routing header kept out of the ciphertext but present",
          env.get("server_id") == sid and env.get("sender") == "nid-alice" and env.get("id") == "msg-1")

    plain = srv_proto.open_room_payload(key, "msg", env)
    check("payload round-trips", plain == payload)
    check("wrong room key cannot open", srv_proto.open_room_payload(other, "msg", env) is None)
    check("wrong action cannot open", srv_proto.open_room_payload(key, "board_op", env) is None)

    def tampered(field: str, value) -> bool:
        bad = copy.deepcopy(env)
        bad[field] = value
        return srv_proto.open_room_payload(key, "msg", bad) is None

    check("tampered server_id rejected", tampered("server_id", "another-room"))
    check("tampered sender rejected", tampered("sender", "MALLORY"))
    check("tampered id rejected", tampered("id", "msg-2"))
    check("tampered ts rejected", tampered("ts", 1700000001.25))
    check("tampered ciphertext rejected",
          tampered("blob", base64.b64encode(bytes(len(raw_blob))).decode()))

    board_payload = {
        "server_id": sid,
        "sub": "create",
        "board": {"id": "b1", "title": "Board"},
    }
    board_env = srv_proto.seal_room_payload(key, "board_op", board_payload)
    check("board op seals", isinstance(board_env, dict) and board_env.get("enc") == srv_proto.ROOM_ENVELOPE)
    check("board op round-trips without id/ts",
          srv_proto.open_room_payload(key, "board_op", board_env) == board_payload)


# ── DHT records ─────────────────────────────────────────────────────────────
def test_dht_does_not_leak_room_key() -> None:
    print("\n-- DHT records --")
    account, priv = make_account("OWNER")
    node = FinetNode(account, port=19510, identity_secret=priv)
    sid = srv_proto.generate_server_id()
    key = srv_proto.generate_room_key()
    server = {
        "id": sid,
        "name": "Secret room",
        "room_key": key,
        "config": srv_proto.default_server_config(),
        "history": [],
        "members": {},
        "boards": {},
    }
    node.register_hosted_server(server)

    rec = node.dht.get(f"/finet/server/{sid}") or {}
    check("server record exists", rec.get("host_peer") == node.peer_id)
    check("server record has no join_code", "join_code" not in rec)
    check("server record has no room_key", "room_key" not in rec)
    check("server record text does not contain the key", key not in json.dumps(rec))

    node.announce_public_server(server)
    pub = node.dht.get(f"/finet/pub-srv/{sid}") or {}
    check("public listing says invite is required", pub.get("invite_required") is True)
    check("public listing has no join_code", "join_code" not in pub)
    check("public listing text does not contain the key", key not in json.dumps(pub))

    check("host remembers its own room key", node.server_room_keys.get(sid) == key)
    check("node resolves the room key by server id", node._room_key(sid) == key)
    check("join code still carries the key locally",
          srv_proto.parse_join_code(server["join_code"])[2] == key)


# ── signed hello / downgrade refusal ────────────────────────────────────────
def test_signed_hello_and_downgrade() -> None:
    print("\n-- signed hello --")
    acc_a, priv_a = make_account("NODE-A")
    acc_b, priv_b = make_account("NODE-B")
    acc_c, priv_c = make_account("NODE-C")
    node_a = FinetNode(acc_a, port=19511, identity_secret=priv_a)
    node_b = FinetNode(acc_b, port=19512, identity_secret=priv_b)
    node_c = FinetNode(acc_c, port=19513, identity_secret=priv_c)

    hello = node_b._hello()
    payload = hello.get("payload") or {}
    check("hello carries a signing key", bool(payload.get("sign_pub")))
    check("hello carries a signature", bool(payload.get("sig")))
    check("hello has a timestamp and nonce", payload.get("ts") and payload.get("nonce"))

    conn = node_a._connection_from_hello(hello, None, None)
    check("signed hello accepted", conn is not None)
    check("signing key pinned per peer",
          node_a._peer_sign_keys.get(node_b.peer_id) == payload.get("sign_pub"))

    tampered = copy.deepcopy(hello)
    _priv, other_pub = transport_keypair()
    tampered["payload"]["enc"] = other_pub
    check("tampered enc rejected", node_a._connection_from_hello(tampered, None, None) is None)

    bad_sig = copy.deepcopy(hello)
    bad_sig["payload"]["sig"] = base64.b64encode(b"x" * 64).decode("ascii")
    check("bad signature rejected", node_a._connection_from_hello(bad_sig, None, None) is None)

    unsigned = copy.deepcopy(hello)
    unsigned["payload"].pop("sig", None)
    unsigned["payload"].pop("sign_pub", None)
    check("unsigned reconnect from pinned peer rejected",
          node_a._connection_from_hello(unsigned, None, None) is None)

    forged = copy.deepcopy(hello)
    forged["payload"]["sign_pub"] = node_c._sign_public
    forged["payload"]["sig"] = sign_hello(node_c._sign_private, forged["payload"])
    check("changed signing key rejected",
          node_a._connection_from_hello(forged, None, None) is None)

    legacy = copy.deepcopy(hello)
    legacy["payload"]["peer_id"] = "legacy-unseen-peer"
    legacy["payload"].pop("sig", None)
    legacy["payload"].pop("sign_pub", None)
    # The security pass rejects every unsigned hello, including an unseen
    # "legacy" peer: a peer that cannot prove its nID must not be admitted.
    check("unsigned hello from an unseen legacy peer rejected",
          node_a._connection_from_hello(legacy, None, None) is None)

    # ── transport admission ──
    plain = PeerConnection("plain-peer", None, None, {"nid": "plain"})
    node_a._enc_peers.add("plain-peer")
    check("downgrade refused for a peer seen encrypted",
          node_a._admit_transport(plain, {"payload": {}}, initiator=True) is False)

    advertised = PeerConnection("advertised-peer", None, None, {"nid": "adv"})
    check("advertised but underivable encryption refused",
          node_a._admit_transport(advertised, {"payload": {"enc": "not-a-key"}},
                                  initiator=True) is False)

    unseen_plain = PeerConnection("unseen-plain-peer", None, None, {"nid": "unseen"})
    check("plaintext hello refused even from an unseen peer",
          node_a._admit_transport(unseen_plain, {"payload": {}}, initiator=True) is False)

    enc_conn = PeerConnection(node_b.peer_id, None, None, {"nid": acc_b.nid})
    check("valid X25519 exchange establishes keys",
          node_a._admit_transport(enc_conn, hello, initiator=True) and enc_conn.encrypted)


# ── end to end: sealed room on the wire, plaintext in the UI ───────────────
class PlainConn:
    """A server connection that never negotiated encryption."""

    def __init__(self) -> None:
        self.peer_id = "plaintext-peer"
        self.profile = {"nid": "plaintext-nid"}
        self.enc_send_key = b""
        self.enc_recv_key = b""
        self.sent: List[dict] = []

    @property
    def encrypted(self) -> bool:
        return False

    async def send(self, pkt) -> bool:
        self.sent.append(pkt)
        return True


class FakePeer:
    """A peer entry without session keys; ``send_to_peer`` must refuse joins."""

    alive = True
    encrypted = False

    async def send(self, pkt) -> bool:
        return True


async def test_end_to_end() -> None:
    print("\n-- end to end over real nodes --")
    acc_a, priv_a = make_account("HOST")
    acc_b, priv_b = make_account("MEMBER")
    node_a = FinetNode(acc_a, port=19520, identity_secret=priv_a)
    node_b = FinetNode(acc_b, port=19521, bootstrap=["127.0.0.1:19520"], identity_secret=priv_b)
    await node_a.start()
    await node_b.start()
    try:
        connected = await wait_for(
            lambda: node_b.peer_id in node_a.peers and node_a.peer_id in node_b.peers
        )
        check("nodes connected", connected)
        if not connected:
            return
        check("both sides negotiated transport encryption",
              node_a.peers[node_b.peer_id].encrypted and node_b.peers[node_a.peer_id].encrypted)

        sid = srv_proto.generate_server_id()
        room_key = srv_proto.generate_room_key()
        server = {
            "id": sid,
            "name": "Crypto room",
            "room_key": room_key,
            "config": srv_proto.default_server_config(),
            "history": [],
            "members": {},
            "boards": {},
        }
        node_a.register_hosted_server(server)
        node_b.remember_server_room_key(sid, room_key)

        join_pkt = srv_proto.make_server_packet(
            "join",
            {"server_id": sid, "room_key": room_key, "profile": acc_b.public_profile()},
        )
        check("join over plaintext PeerConnection refused by send_to_peer",
              await node_b.send_to_peer("missing-peer", join_pkt) is False)
        node_b.peers["plain-peer"] = FakePeer()
        try:
            check("join refused over an unencrypted direct peer",
                  await node_b.send_to_peer("plain-peer", join_pkt) is False)
        finally:
            node_b.peers.pop("plain-peer", None)

        fake = PlainConn()
        consumed = await node_a._handle_server(fake, copy.deepcopy(join_pkt))
        denied = [p for p in fake.sent if p.get("action") == "join_denied"]
        check("host refuses a join on a plaintext link",
              consumed is True and bool(denied)
              and denied[0]["payload"].get("reason") == "encryption required")

        sent = await node_b.send_to_peer(node_a.peer_id, join_pkt)
        joined = await wait_for(
            lambda: node_b.peer_id in node_a.server_members.get(sid, set())
        )
        check("join delivered over the encrypted link", sent)
        check("host records the member", joined)

        outgoing = {
            "action": "msg",
            "protocol": PROTOCOL_SERVER,
            "payload": {
                "server_id": sid,
                "kind": "text",
                "body": "member secret",
                "sender": acc_b.name,
                "sender_nid": acc_b.nid,
                "id": "member-msg",
                "ts": time.time(),
            },
        }
        sealed = node_b._seal_server_packet(sid, outgoing)
        check("client seals room content before it leaves",
              sealed["payload"].get("enc") == srv_proto.ROOM_ENVELOPE)
        check("wire packet carries no plaintext body",
              "member secret" not in json.dumps(sealed))
        check("sealing is idempotent",
              node_b._seal_server_packet(sid, sealed) is sealed)

        delivered = await node_b.send_to_peer(node_a.peer_id, outgoing)
        host_has = await wait_for(
            lambda: any(m.get("body") == "member secret"
                        for m in node_a.hosted_servers[sid].get("history", []))
        )
        check("host decrypts and stores member message", delivered and host_has)

        received: List[dict] = []
        node_b.on_packet = lambda pid, pkt: received.append(pkt)
        await node_a.relay_server(sid, {
            "action": "msg",
            "protocol": PROTOCOL_SERVER,
            "payload": {
                "server_id": sid,
                "kind": "text",
                "body": "host secret",
                "sender": acc_a.name,
                "sender_nid": acc_a.nid,
                "id": "host-msg",
                "ts": time.time(),
            },
        })
        got = await wait_for(
            lambda: any((p.get("payload") or {}).get("body") == "host secret" for p in received)
        )
        check("member receives the host message decrypted", got)
        check("member UI never sees a sealed envelope",
              not any((p.get("payload") or {}).get("enc") for p in received))
    finally:
        await node_a.stop()
        await node_b.stop()


def test_dht_ids_and_i18n() -> None:
    print("\n-- DHT ids and strings --")
    first = MainlineRendezvous(lambda *_args: None)
    second = MainlineRendezvous(lambda *_args: None)
    check("DHT node id is 20 random bytes", len(first.node_id) == 20)
    check("DHT node ids differ between instances", first.node_id != second.node_id)

    for lang in ("RU", "EN"):
        text = LANG_DICT.get(lang, {}).get("server_invite_required", "")
        check(f"server_invite_required present in {lang}", bool(text))


async def main() -> int:
    test_room_payload_crypto()
    test_dht_does_not_leak_room_key()
    test_signed_hello_and_downgrade()
    await test_end_to_end()
    test_dht_ids_and_i18n()

    print()
    ok_all = True
    for label, passed in checks:
        ok_all = ok_all and passed
    print(f"{sum(1 for _l, p in checks if p)}/{len(checks)} checks passed")
    print("RESULT:", "PASS" if ok_all else "FAIL")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
