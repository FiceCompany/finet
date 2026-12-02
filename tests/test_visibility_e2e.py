"""Users see each other: the whole visibility chain, end to end.

"When using Fi.Net users must see each other" is the point of connecting at
all.  Three real causes made the list stay empty in the field — the Windows
firewall dropped the discovery and node ports (locked by
test_firewall_ports), the DHT node id broke BEP 42 so nobody was ever
discovered globally (locked by test_dht_id), and the advertised address was a
tunnel or VM endpoint no phone could reach (locked by test_netif).  This file
locks the last mile: the peer is *there*, and its presence beat really lands
in the list the user looks at — in both directions, over the real node code.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_visibility_e2e.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import List

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core.account import Account  # noqa: E402
from finet.core.config import MESH_TOPIC_BAYEVERY  # noqa: E402
from finet.core.e2ee import public_key_b64  # noqa: E402
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network.gossip import verify_envelope  # noqa: E402
from finet.network.node import FinetNode  # noqa: E402
from finet.network.presence import live_node_ids, presence_counts  # noqa: E402
from finet.services.bayevery_service import BayEveryService  # noqa: E402

cond = True


def check(ok: bool, message: str, detail: object = "") -> None:
    global cond
    print(("  ok   " if ok else "  FAIL ") + message + (f"  [{detail}]" if detail and not ok else ""))
    if not ok:
        cond = False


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


class Roster:
    """The receiving side exactly as the hub wires it: node packet -> service."""

    def __init__(self, account: Account) -> None:
        self.service = BayEveryService(account, lambda packet: None)
        self.packets: List[dict] = []

    def on_packet(self, sender: str, packet: dict) -> None:
        self.packets.append(packet)
        if str(packet.get("action") or "") == "bayevery":
            self.service.on_envelope(packet.get("payload") or {})


def deliver(target: FinetNode, env: dict) -> bool:
    """The wire's gossip branch exactly: authenticate, then ingest.

    ``_dispatch`` does ``_accept_gossip`` and only on success ``gossip.ingest``,
    which dedups and calls the topic handlers — the path a real packet takes.
    """
    copy = json.loads(json.dumps(env))
    if not target._accept_gossip(copy):
        return False
    return bool(target.gossip.ingest(json.loads(json.dumps(env))))


def test_presence_flows_both_ways() -> None:
    print("presence reaches the roster, in both directions")
    acc_a, priv_a = make_account("Alice")
    acc_b, priv_b = make_account("Bob")
    a = FinetNode(acc_a, port=0, identity_secret=priv_a)
    b = FinetNode(acc_b, port=0, identity_secret=priv_b)
    roster_a = Roster(acc_a)
    roster_b = Roster(acc_b)
    a.on_packet = roster_a.on_packet
    b.on_packet = roster_b.on_packet
    # Exactly what node.start() wires: the BayEvery topic feeds on_packet.
    a.gossip.subscribe(MESH_TOPIC_BAYEVERY, a._on_bayevery_envelope)
    b.gossip.subscribe(MESH_TOPIC_BAYEVERY, b._on_bayevery_envelope)

    # What the heartbeat loop broadcasts every five seconds on the wire.
    beat_from_a = a._presence_heartbeat_env()
    beat_from_b = b._presence_heartbeat_env()
    check(verify_envelope(json.loads(json.dumps(beat_from_a))),
          "the beat on the wire is signed", "")
    check(deliver(b, beat_from_a),
          "the receiving node accepts the beat", "")
    check(deliver(a, beat_from_b),
          "and the same works in the other direction", "")

    check(acc_a.nid in roster_b.service.active_users,
          "Bob's roster lists Alice", str(list(roster_b.service.active_users)))
    check(acc_b.nid in roster_a.service.active_users,
          "Alice's roster lists Bob", str(list(roster_a.service.active_users)))
    entry = roster_b.service.active_users.get(acc_a.nid) or {}
    check(entry.get("display") == "Alice", "her name shows correctly", entry.get("display"))

    # The rich start-up beat carries the media; the lean repeats keep it.
    rich = json.loads(json.dumps(a._bayevery_presence_payload(include_media=True)))
    rich["msg_id"] = f"rich-{os.urandom(6).hex()}"
    env = a.gossip.make_envelope(MESH_TOPIC_BAYEVERY, rich, a.peer_id)
    deliver(b, env)
    lean = json.loads(json.dumps(a._bayevery_presence_payload(include_media=False)))
    lean["msg_id"] = f"lean-{os.urandom(6).hex()}"
    env = a.gossip.make_envelope(MESH_TOPIC_BAYEVERY, lean, a.peer_id)
    deliver(b, env)
    after = roster_b.service.active_users.get(acc_a.nid) or {}
    check(after.get("display") == "Alice",
          "lean repeats refresh the beat without losing the person", str(sorted(after)))
    check("avatar" in after or "banner" in after,
          "and the rich beat's media survives the lean ones", str(sorted(after)))

    # Forged beats die before the roster: a rewritten profile is signature-checked.
    forged = json.loads(json.dumps(beat_from_a))
    forged["payload"] = dict(forged["payload"], display="Mallory")
    check(not deliver(b, forged),
          "a rewritten beat is refused before the roster", "")

    # Silence really removes: three missed beats, not one late one.
    roster_b.service.active_users[acc_a.nid]["ts"] = time.time() - 40
    roster_b.service.prune_inactive()
    check(acc_a.nid in roster_b.service.active_users,
          "one late beat is jitter, not absence", "")
    roster_b.service.active_users[acc_a.nid]["ts"] = time.time() - 120
    roster_b.service.prune_inactive()
    check(acc_a.nid not in roster_b.service.active_users,
          "three missed beats really remove the peer", "")


class Conn:
    """What FinetNode.peers really holds: a connection with nID and liveness."""

    def __init__(self, nid: str, alive: bool = True) -> None:
        self.nid = nid
        self.alive = alive


def test_counter_counts_real_people() -> None:
    print("the node counter counts real people")
    acc_a, priv_a = make_account("Cara")
    acc_b, priv_b = make_account("Dan")
    a = FinetNode(acc_a, port=0, identity_secret=priv_a)
    b = FinetNode(acc_b, port=0, identity_secret=priv_b)
    peers = {"conn-1": Conn(acc_a.nid), "conn-2": Conn(acc_b.nid)}
    check(live_node_ids(peers, acc_a.nid) == [acc_b.nid],
          "the live list names exactly the other person", str(live_node_ids(peers, acc_a.nid)))
    counts = presence_counts(peers, {}, acc_a.nid)
    check(counts["nodes"] == 1, "and the count matches", counts)
    dead = {"conn-2": Conn(acc_b.nid, alive=False)}
    counts = presence_counts(dead, {}, acc_a.nid)
    check(counts["nodes"] == 0, "a connection noticed as dead is not online", counts)
    duplicate = {"c1": Conn(acc_b.nid), "c2": Conn(acc_b.nid)}
    counts = presence_counts(duplicate, {}, acc_a.nid)
    check(counts["nodes"] == 1, "the same person on two links counts once", counts)
    self_entry = {"c1": Conn(acc_a.nid)}
    counts = presence_counts(self_entry, {}, acc_a.nid)
    check(counts["nodes"] == 0, "we never count ourselves", counts)
    mapped = {"c1": {"nid": acc_b.nid}, "c2": {"nid": acc_b.nid}}
    counts = presence_counts(mapped, {}, acc_a.nid)
    check(counts["nodes"] == 1, "mapping entries dedup by nID too", counts)


def main() -> None:
    test_presence_flows_both_ways()
    test_counter_counts_real_people()
    print()
    print("RESULT: " + ("PASS" if cond else "FAIL"))
    if not cond:
        sys.exit(1)


if __name__ == "__main__":
    main()
