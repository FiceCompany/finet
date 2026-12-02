"""Verify a bootstrap-configured node connects to the bootstrap peer.

Both endpoints must end up with each other in ``peers``; a regression here used
to leave one side silently disconnected.
"""
from __future__ import annotations

import asyncio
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
    a = FinetNode(make_account("ALPHA"), port=19700)
    await a.start()
    print(f"A peer_id={a.peer_id} port={a.port}")

    b = FinetNode(make_account("BRAVO"), port=19701, bootstrap=[f"127.0.0.1:{a.port}"])
    await b.start()
    print(f"B peer_id={b.peer_id} port={b.port}")

    def a_ready() -> bool:
        return b.peer_id in a.peers

    def b_ready() -> bool:
        return a.peer_id in b.peers

    for step in range(6):
        await asyncio.sleep(0.5)
        if a_ready() and b_ready():
            break

    a_has_b = b.peer_id in a.peers
    b_has_a = a.peer_id in b.peers
    print(f"A peers={list(a.peers.keys())}  B peers={list(b.peers.keys())}")
    print(f"A has B: {a_has_b} | B has A: {b_has_a}")

    await a.stop()
    await b.stop()
    ok = a_has_b and b_has_a
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
