"""Cross-service integration test over real nodes.

Exercises Fi.t2t (text by nID), Fi.BayEvery (gossip) and Fi.Servers chat relay,
which are the modules Fi.Connections and the voice room ride on.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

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
from finet.network.node import FinetNode
from finet.network.protocols import server as srv_proto
from finet.services.bayevery_service import BayEveryService
from finet.services.t2t_service import T2TService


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


async def wait_for(predicate, timeout: float = 5.0, interval: float = 0.1) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


async def main() -> int:
    checks: list[tuple[str, bool]] = []

    acc_a, priv_a = make_account("ALPHA")
    acc_b, priv_b = make_account("BRAVO")

    node_a = FinetNode(acc_a, port=19300)
    node_b = FinetNode(acc_b, port=19301, bootstrap=["127.0.0.1:19300"])

    # Queues capture submitted commands so services can be driven without Qt.
    out_a: list = []
    out_b: list = []

    def submit_a(cmd):
        out_a.append(cmd)

    def submit_b(cmd):
        out_b.append(cmd)

    pins_dir = tempfile.TemporaryDirectory()
    t2t_a = T2TService(acc_a, submit_a, None, private_material=priv_a,
                       key_pins_path=Path(pins_dir.name) / "a.json")
    t2t_b = T2TService(acc_b, submit_b, None, private_material=priv_b,
                       key_pins_path=Path(pins_dir.name) / "b.json")
    bay_a = BayEveryService(acc_a, submit_a)
    bay_b = BayEveryService(acc_b, submit_b)

    received_b: list = []

    def on_a(pid, pkt):
        t2t_a.handle_packet(pid, pkt)

    def on_b(pid, pkt):
        t2t_b.handle_packet(pid, pkt)
        received_b.append(pkt)

    node_a.on_packet = on_a
    node_b.on_packet = on_b

    await node_a.start()
    await node_b.start()
    await wait_for(lambda: node_a.peer_id in node_b.peers and node_b.peer_id in node_a.peers)
    checks.append(("nodes connected", node_a.peer_id in node_b.peers))
    print(f"peers: A={len(node_a.peers)} B={len(node_b.peers)}")

    # --- Fi.t2t: A sends an E2EE text message to B by nID ---
    # Profiles normally arrive over the peer handshake; seed them explicitly.
    t2t_a.remember_profile(acc_b.public_profile())
    t2t_b.remember_profile(acc_a.public_profile())
    pkt = t2t_a.send_text("nid", acc_b.nid, "hello over t2t")
    sent = await node_a.send_to_nid(acc_b.nid, pkt)
    got_t2t = await wait_for(
        lambda: any(p.get("protocol") == "/finet/t2t/1.0.0" for p in received_b)
    )
    checks.append(("t2t send_to_nid routed", sent))
    checks.append(("t2t message delivered", got_t2t))
    print(f"t2t sent={sent} delivered={got_t2t}")

    # --- Fi.BayEvery: A publishes, B ingests through gossip ---
    ok, msg = bay_a.send("bayevery hello")
    env = None
    for cmd in out_a:
        if cmd.get("op") == "bayevery" and cmd.get("text"):
            env = cmd
    checks.append(("bayevery accepts publish", ok))
    print(f"bayevery send ok={ok} msg={msg!r}")

    # --- Fi.Servers: host + join + chat relay ---
    sid = srv_proto.generate_server_id()
    room_key = srv_proto.generate_room_key()
    server = {
        "id": sid, "name": "SvcTest", "host_peer": node_a.peer_id, "room_key": room_key,
        "config": srv_proto.default_server_config(), "history": [], "members": {}, "boards": {},
    }
    node_a.register_hosted_server(server)
    b_msgs: list = []

    def on_b2(pid, pkt):
        t2t_b.handle_packet(pid, pkt)
        received_b.append(pkt)
        if (pkt.get("payload") or {}).get("server_id") == sid:
            b_msgs.append(pkt)

    node_b.on_packet = on_b2

    await node_b.send_to_peer(
        node_a.peer_id,
        srv_proto.make_server_packet(
            "join",
            {"server_id": sid, "room_key": room_key, "profile": acc_b.public_profile()},
        ),
    )
    joined = await wait_for(lambda: any(p.get("action") == "join_ok" for p in b_msgs))
    checks.append(("server join", joined))

    chat = srv_proto.make_server_packet(
        "msg",
        {"server_id": sid, "kind": "text", "body": "hello room", "sender": acc_b.name,
         "sender_nid": acc_b.nid, "sender_snpid": acc_b.snpid, "id": "m1"},
    )
    await node_b.send_to_peer(node_a.peer_id, chat)
    relayed = await wait_for(
        lambda: any(p.get("body") == "hello room"
                    for p in node_a.hosted_servers[sid].get("history", []))
    )
    checks.append(("server chat relayed to host", relayed))
    print(f"server joined={joined} chat_relayed={relayed} "
          f"history={len(node_a.hosted_servers[sid].get('history', []))} "
          f"members={node_a.server_members.get(sid)}")

    # --- Fi.Connections overlay riding on the same mesh ---
    net = node_a.create_network("Overlay")
    node_b.join_network(net["id"], "Overlay")
    await node_b.dial("127.0.0.1", node_a.port)
    visible = await wait_for(
        lambda: any(m["nid"] == acc_b.nid for m in node_a.network_peers(net["id"]))
    )
    checks.append(("overlay members visible", visible))

    await node_a.stop()
    await node_b.stop()

    print()
    ok_all = True
    for label, passed in checks:
        print(f"  [{'ok' if passed else 'FAIL'}] {label}")
        ok_all = ok_all and passed
    print("RESULT:", "PASS" if ok_all else "FAIL")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
