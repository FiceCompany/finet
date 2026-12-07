"""Temporary WAN reachability probe used by the ``WAN test`` workflow.

Starts a real :class:`FinetNode` on the public Mainline DHT, prints its status
while it stays online, and exits non-zero when no peer was reached.  Run the
same script on a second network at the same time to exercise discovery, NAT
traversal and the hello exchange across the internet.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from finet.core.account import Account
from finet.core.config import TRANSPORT_DHT
from finet.core.e2ee import public_key_b64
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
    salt_hex = salt.hex()
    return Account(
        name=name,
        password_hash="x",
        password_salt=salt_hex,
        color="#ffffff",
        n_font="Verdana",
        m_font="Verdana",
        nid=generate_nid(seed),
        linklocal=generate_linklocal(seed),
        identity_salt=salt_hex,
        peer_pub=pub.hex(),
        peer_priv_enc=priv.hex(),
        snpid=generate_snpid(seed),
        ecdh_pub=public_key_b64(priv),
        transport_mode=TRANSPORT_DHT,
        nat_enabled=True,
        relay_enabled=True,
    )


def snapshot(node: FinetNode, label: str) -> dict:
    status = node.network_status()
    return {
        "t": int(time.time()),
        "label": label,
        "public_ip": status.get("public_ip", ""),
        "nat": status.get("nat", {}).get("state", ""),
        "dht": status.get("dht", {}).get("state", ""),
        "responding": status.get("dht", {}).get("responding_nodes", 0),
        "finet_peers": status.get("dht", {}).get("finet_peers", 0),
        "recent": sorted(node._recent_dht_peers),
        "peers": status.get("peers", 0),
        "outbound": status.get("peers_outbound", 0),
        "inbound": status.get("peers_inbound", 0),
        "punch_targets": status.get("punch_targets", 0),
        "udp_punched": status.get("udp_punched", 0),
        "dial_errors": {
            f"{host}:{port}": reason for (host, port), reason in node._dial_error.items()
        },
    }


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=int, default=600)
    parser.add_argument("--label", default="node")
    args = parser.parse_args()

    node = FinetNode(make_account(f"wan-{args.label}-{time.time_ns()}"), port=0)
    await node.start()
    reached = False
    try:
        deadline = time.monotonic() + max(30, args.seconds)
        while time.monotonic() < deadline:
            snap = snapshot(node, args.label)
            print(json.dumps(snap, ensure_ascii=False), flush=True)
            if snap["peers"] > 0:
                reached = True
                print("PEER REACHED", flush=True)
                break
            await asyncio.sleep(10)
    finally:
        await node.stop()
    print("FINAL " + json.dumps({"label": args.label, "reached": reached}), flush=True)
    return 0 if reached else 2


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
