"""Integration test for bootstrap auto-connect and Fi.Connections overlay networks.

Verifies:
  1. a node configured with a bootstrap peer connects automatically,
  2. a network created on one node becomes visible on another that joins by ID,
  3. both members see each other in the network roster,
  4. the active network scopes send_to_nid routing,
  5. rename / ownership transfer propagate,
  6. leaving removes the network and clears the active selection.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time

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


async def wait_for(predicate, timeout: float = 4.0, interval: float = 0.1) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


async def main() -> int:
    checks: list[tuple[str, bool]] = []

    node_a = FinetNode(make_account("ALPHA"), port=19600)
    await node_a.start()

    # 1. Bootstrap auto-connect: B is told about A at startup.
    node_b = FinetNode(make_account("BRAVO"), port=19601,
                       bootstrap=[f"127.0.0.1:{node_a.port}"])
    await node_b.start()

    connected = await wait_for(lambda: node_a.peer_id in node_b.peers and node_b.peer_id in node_a.peers)
    checks.append(("bootstrap auto-connect", connected))
    print(f"bootstrap: A peers={len(node_a.peers)} B peers={len(node_b.peers)}")

    # 2/3. Fi.Connections network create + join.
    net = node_a.create_network("Test LAN")
    net_id = net["id"]
    print(f"created network: {net_id} owner={net['owner_nid'][:12]}")

    # The joiner must adopt the name and owner the creator published.  An
    # earlier build defaulted the owner to the joiner and the name to the
    # network id, and then gossiped that lie back to everyone.
    await node_a.broadcast(node_a._hello())
    meta_seen = await wait_for(
        lambda: bool(node_b.dht.get(node_a._net_meta_key(net_id))), timeout=8.0
    )
    joined = node_b.join_network(net_id) or {}  # deliberately no name
    checks.append(("joiner sees the gossiped network meta", meta_seen))
    checks.append(("joiner adopts the gossiped name", joined.get("name") == "Test LAN"))
    checks.append(("joiner adopts the gossiped owner",
                   joined.get("owner_nid") == node_a.account.nid))
    # Push the member records across the live connection.
    await node_b.dial("127.0.0.1", node_a.port)

    def a_sees_b() -> bool:
        return any(m["nid"] == node_b.account.nid for m in node_a.network_peers(net_id))

    def b_sees_a() -> bool:
        return any(m["nid"] == node_a.account.nid for m in node_b.network_peers(net_id))

    seen = await wait_for(lambda: a_sees_b() and b_sees_a(), timeout=12.0)
    checks.append(("members visible both ways", seen))
    a_members = [m["name"] for m in node_a.network_peers(net_id)]
    b_members = [m["name"] for m in node_b.network_peers(net_id)]
    print(f"A sees: {a_members}")
    print(f"B sees: {b_members}")

    # Ghost records used to sit in the roster for the DHT's whole hour: one
    # left behind by a member who stopped announcing, one dated far in the
    # future so it could never age out.
    now_wall = time.time()
    stale_nid = "f" * 87
    future_nid = "e" * 87
    for nid, seen_at in (
        (stale_nid, now_wall - node_a.NET_SEEN_TTL - 60),
        (future_nid, now_wall + node_a.MEMBER_CLOCK_SKEW + 3600),
    ):
        node_a.dht.put(node_a._net_member_key(net_id, nid), {
            "peer_id": f"ghost-{nid[0]}",
            "addrs": [],
            "profile": {"nid": nid, "name": f"Ghost {nid[0]}"},
            "last_seen": seen_at,
        })
    visible_nids = {m["nid"] for m in node_a.network_peers(net_id)}
    checks.append(("a member record older than the roster TTL is not shown",
                   stale_nid not in visible_nids))
    checks.append(("a member record dated far in the future is not shown",
                   future_nid not in visible_nids))
    checks.append(("the live member stays visible next to the ghosts",
                   node_b.account.nid in visible_nids))

    # 4. Active network scoping.
    node_b.set_active_network(net_id)
    scoped_ok = node_b.active_network_id == net_id
    routed = await node_b.send_to_nid(
        node_a.account.nid, {"action": "ping", "protocol": "finet/control", "payload": {}}
    )
    checks.append(("active network set", scoped_ok))
    checks.append(("routed through active network", routed))
    print(f"active on B: {node_b.active_network_id} | routed: {routed}")

    # Invalid active selection must be rejected.
    node_b.set_active_network("FNC-DOESNOTEXIST")
    checks.append(("invalid active rejected", node_b.active_network_id == net_id))

    # 5. Rename + ownership transfer.
    node_a.rename_network(net_id, "Renamed LAN")
    await asyncio.sleep(0.4)
    renamed = any(n["name"] == "Renamed LAN" for n in node_a.list_networks())
    checks.append(("rename applied", renamed))

    transferred = node_a.transfer_network(net_id, node_b.account.nid)
    not_owner_can_transfer = node_a.transfer_network(net_id, node_a.account.nid)
    checks.append(("owner can transfer", transferred))
    checks.append(("non-owner cannot transfer", not not_owner_can_transfer))
    print(f"rename={renamed} transfer={transferred}")

    # 6. Refresh runs every discovery path immediately.
    refresh = await node_a.refresh_discovery()
    checks.append(("refresh_discovery reports the overlay", refresh.get("networks", 0) >= 1))
    checks.append(
        ("refresh_discovery returns dial counters", isinstance(refresh.get("member_dials"), int))
    )

    # 7. A member sighted through the overlay's rendezvous is online even
    #    before their membership record has gossiped this far.
    ghost_id = "FNC-0123456789ABCDEF"
    node_a.networks[ghost_id] = {
        "id": ghost_id, "name": "Ghost", "owner_nid": node_a.account.nid,
    }
    # The sighting has to name the endpoint the live link actually reports:
    # dialling loopback can still surface a different local interface in the
    # peername, and production never records 127.0.0.1 sightings anyway.
    sighted: set = set()
    for peer in node_a.peers.values():
        sighted |= node_a._peer_endpoints(peer)
    node_a._net_seen[ghost_id] = {ep: time.monotonic() for ep in sighted}
    checks.append(("the live peer has a recordable endpoint", bool(sighted)))
    ghost_seen = await wait_for(
        lambda: any(
            m["nid"] == node_b.account.nid and m["online"]
            for m in node_a.network_peers(ghost_id)
        ),
        timeout=3.0,
    )
    checks.append(
        ("a live peer sighted by the overlay appears without a gossip record", ghost_seen)
    )
    node_a._net_seen[ghost_id] = {
        ("127.0.0.1", node_b.port): time.monotonic() - node_a.NET_SEEN_TTL - 1
    }
    expired = node_a.network_peers(ghost_id)
    checks.append(
        (
            "stale overlay sightings expire",
            all(m["nid"] != node_b.account.nid for m in expired),
        )
    )
    node_a.networks.pop(ghost_id, None)

    # 8. Leave.
    node_b.leave_network(net_id)
    left = net_id not in node_b.networks and node_b.active_network_id is None
    checks.append(("leave clears network and active", left))
    print(f"after leave B networks={list(node_b.networks)} active={node_b.active_network_id}")

    await node_a.stop()
    await node_b.stop()

    print()
    ok = True
    for label, passed in checks:
        print(f"  [{'ok' if passed else 'FAIL'}] {label}")
        ok = ok and passed
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
