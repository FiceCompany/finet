"""Integration test: server voice-room roster + signaling relay over real nodes.

Builds one host node and two joiner nodes over real TCP, joins them to a
hosted Fi.Server, and verifies:
  1. every member appears in the host's member snapshot,
  2. voice "state" from a joiner reaches the other joiner,
  3. voice "signal" addressed to a peer reaches that peer,
  4. the host's own voice state reaches both joiners.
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
from finet.network.protocols import server as srv_proto


def make_account(name: str) -> Account:
    seed, salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    return Account(
        name=name,
        password_hash="x",
        password_salt=salt,
        color="#ffffff",
        n_font="Verdana",
        m_font="Verdana",
        nid=generate_nid(seed),
        linklocal=generate_linklocal(seed),
        identity_salt=salt,
        peer_pub=pub.hex(),
        peer_priv_enc=priv.hex(),
        snpid=generate_snpid(seed),
    )


async def main() -> int:
    accounts = {n: make_account(n) for n in ("HOST", "AAA", "BBB")}
    nodes: dict[str, FinetNode] = {}
    received: dict[str, list] = {n: [] for n in accounts}

    for idx, (name, account) in enumerate(accounts.items()):
        node = FinetNode(account, port=19400 + idx)
        node.on_packet = (lambda n: (lambda pid, pkt: received[n].append(pkt)))(name)
        await node.start()
        nodes[name] = node
        print(f"{name} listening on {node.port} as {node.peer_id}")

    host = nodes["HOST"]
    host_port = host.port

    # Register the hosted server (mirrors ServerService.create_server).
    sid = srv_proto.generate_server_id()
    room_key = srv_proto.generate_room_key()
    host_peer = host.peer_id
    server = {
        "id": sid,
        "name": "Test",
        "host_peer": host_peer,
        "room_key": room_key,
        "config": srv_proto.default_server_config(),
        "history": [],
        "members": {},
        "boards": {},
    }
    host.register_hosted_server(server)
    print("host peer_id:", host_peer, "| server:", sid)
    print("voice_enabled:", server["config"].get("voice_enabled"))

    # Join both clients.
    for name in ("AAA", "BBB"):
        node = nodes[name]
        # A member holds the room key (ServerService submits it on join), and
        # the voice/signal channel is sealed with it.
        node.remember_server_room_key(sid, room_key)
        conn = await node.dial("127.0.0.1", host_port)
        await asyncio.sleep(0.3)
        print(f"{name} dial result: {conn is not None} | peers: {list(node.peers.keys())} "
              f"(host is {host_peer})")
        pkt = srv_proto.make_server_packet(
            "join",
            {"server_id": sid, "room_key": room_key, "profile": accounts[name].public_profile()},
        )
        sent = await node.send_to_peer(host_peer, pkt)
        print(f"{name} joined via direct peer send: {sent}")

    await asyncio.sleep(0.6)

    print("\nhost server_members:", host.server_members.get(sid))
    print("host member profiles:", sorted(
        p.get("name", "?") for p in host.server_member_profiles.get(sid, {}).values()
    ))

    join_ok = [p for p in received["AAA"] if p.get("action") == "join_ok"]
    print("AAA join_ok:", len(join_ok))
    if join_ok:
        members = join_ok[0]["payload"].get("members") or {}
        print("AAA sees members:", sorted(p.get("name", "?") for p in members.values()))

    # --- 2. joiner state -> other joiner ---
    received["BBB"].clear()
    state = {
        "sub": "state", "nid": accounts["AAA"].nid, "name": "AAA", "snpid": accounts["AAA"].snpid,
        "speaking": True, "muted": False, "deafened": False,
    }
    await nodes["AAA"].send_to_peer(
        host_peer, srv_proto.make_server_packet("voice", {"server_id": sid, **state})
    )
    await asyncio.sleep(0.5)
    got_state = [p for p in received["BBB"]
                 if p.get("action") == "voice" and (p.get("payload") or {}).get("sub") == "state"]
    print("\nBBB received AAA voice state:", len(got_state),
          "->", (got_state[0]["payload"].get("speaking") if got_state else None))

    # --- 3. targeted signal -> specific peer ---
    received["BBB"].clear()
    signal = {
        "sub": "signal", "nid": accounts["AAA"].nid, "to_nid": accounts["BBB"].nid,
        "call_id": "room:test:1", "kind": "call_offer", "sdp": "v=0\r\n",
    }
    await nodes["AAA"].send_to_peer(
        host_peer, srv_proto.make_server_packet("voice", {"server_id": sid, **signal})
    )
    await asyncio.sleep(0.5)
    got_sig = [p for p in received["BBB"]
               if p.get("action") == "voice" and (p.get("payload") or {}).get("sub") == "signal"]
    print("BBB received targeted signal:", len(got_sig),
          "->", (got_sig[0]["payload"].get("kind") if got_sig else None))

    # --- 4. host's own voice state -> joiners ---
    received["AAA"].clear()
    host_state = {
        "sub": "state", "nid": accounts["HOST"].nid, "name": "HOST",
        "snpid": accounts["HOST"].snpid, "speaking": True, "muted": False, "deafened": False,
    }
    pkt = srv_proto.make_server_packet("voice", {"server_id": sid, **host_state})
    await host.relay_server(sid, pkt)
    await asyncio.sleep(0.5)
    got_host = [p for p in received["AAA"]
                if p.get("action") == "voice" and (p.get("payload") or {}).get("sub") == "state"]
    print("AAA received HOST voice state:", len(got_host))

    # --- 5. late joiner learns the existing roster ---
    print("\nvoice_members roster on host:", list(host.hosted_servers[sid].get("voice_members", {})))

    for node in nodes.values():
        await node.stop()

    ok = True
    checks = [
        ("host sees both members", len(host.server_members.get(sid, set())) == 2),
        ("AAA got join_ok", len(join_ok) == 1),
        ("joiner state relayed", len(got_state) == 1),
        ("targeted signal relayed", len(got_sig) == 1),
        ("host state relayed", len(got_host) == 1),
    ]
    print()
    for label, passed in checks:
        print(f"  [{'ok' if passed else 'FAIL'}] {label}")
        ok = ok and passed
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
