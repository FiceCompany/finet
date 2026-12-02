"""Minimal two-node TCP connection test: does dial register the peer?"""
from __future__ import annotations

import asyncio
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core.account import Account
from finet.core.identity import (
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network.node import FinetNode

logging.basicConfig(level=logging.DEBUG, format="%(name)s: %(message)s")
logging.getLogger("finet.dht").setLevel(logging.INFO)
logging.getLogger("finet.mainline").setLevel(logging.INFO)


def make_account(name: str) -> Account:
    seed, salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    return Account(
        name=name, password_hash="x", password_salt=salt, color="#ffffff",
        n_font="Verdana", m_font="Verdana", nid=generate_nid(seed),
        linklocal=generate_linklocal(seed), identity_salt=salt,
        peer_pub=pub.hex(), peer_priv_enc=priv.hex(), snpid=generate_snpid(seed),
    )


async def main() -> int:
    a = FinetNode(make_account("HOST"), port=19500)
    b = FinetNode(make_account("PEER"), port=19501)
    a_events: list = []
    b_events: list = []
    a.on_packet = lambda pid, pkt: a_events.append((pid, pkt))
    b.on_packet = lambda pid, pkt: b_events.append((pid, pkt))
    await a.start()
    await b.start()
    print(f"HOST peer_id={a.peer_id} port={a.port}")
    print(f"PEER peer_id={b.peer_id} port={b.port}")

    conn = await b.dial("127.0.0.1", a.port)
    print(f"dial -> {conn}")
    await asyncio.sleep(0.4)
    print(f"PEER peers after dial: {list(b.peers.keys())}")
    print(f"HOST peers after dial: {list(a.peers.keys())}")

    sent = await b.send_to_peer(a.peer_id, {"action": "ping", "protocol": "finet/control",
                                            "payload": {"hello": 1}})
    print(f"send_to_peer(HOST) -> {sent}")
    await asyncio.sleep(0.4)
    print(f"HOST received: {[p.get('action') for _, p in a_events]}")
    print(f"PEER received: {[p.get('action') for _, p in b_events]}")

    received = [p.get("action") for _, p in a_events]
    ok = bool(b.peers) and bool(a.peers) and sent and "ping" in received

    await a.stop()
    await b.stop()
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
