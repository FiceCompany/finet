"""Two-node integration test (no GUI)."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from finet.core.account import account_path, register_account, unlock_peer_private
from finet.core.config import ensure_runtime_dirs
from finet.network.node import FinetNode
from finet.network.protocols import t2t as t2t_proto
from finet.network.protocols import server as srv_proto
from finet.services.bayevery_service import BayEveryService
from finet.services.server_service import ServerService


async def run_integration() -> None:
    ensure_runtime_dirs()
    for name in ("_int_a", "_int_b"):
        p = account_path(name)
        if p.exists():
            p.unlink()

    a = register_account("_int_a", "pass", "#00aa00", "Arial", "Consolas")
    b = register_account("_int_b", "pass", "#aa0000", "Arial", "Consolas")

    received_t2t = []
    received_bay = []
    received_server = []

    # The node signs its gossip/hello with a key derived from the account
    # secret; a node without it publishes entries that other nodes now drop.
    n1 = FinetNode(a, port=19500, identity_secret=unlock_peer_private(a, "pass"))
    n2 = FinetNode(b, port=19501, identity_secret=unlock_peer_private(b, "pass"))

    def on_pkt_a(peer_id, pkt):
        if pkt.get("protocol") == "/finet/t2t/1.0.0":
            received_t2t.append(("a", pkt))
        if pkt.get("action") == "bayevery":
            received_bay.append(("a", pkt))
        if pkt.get("protocol") == "/finet/server/1.0.0":
            received_server.append(("a", pkt))

    def on_pkt_b(peer_id, pkt):
        if pkt.get("protocol") == "/finet/t2t/1.0.0":
            received_t2t.append(("b", pkt))
        if pkt.get("action") == "bayevery":
            received_bay.append(("b", pkt))
        if pkt.get("protocol") == "/finet/server/1.0.0":
            received_server.append(("b", pkt))

    n1.on_packet = on_pkt_a
    n2.on_packet = on_pkt_b

    await n1.start()
    await n2.start()
    port1 = n1.port
    await n2.dial("127.0.0.1", port1)
    await asyncio.sleep(0.8)
    assert len(n1.peers) >= 1, f"n1 should have peer, port={port1}"
    assert len(n2.peers) >= 1, "n2 should have peer"

    # BayEvery gossip
    env = await n1.publish_bayevery("integration hello")
    await asyncio.sleep(0.5)
    assert env["payload"]["text"] == "integration hello"

    # t2t message
    pkt = t2t_proto.make_msg("ping from A", a.public_profile())
    ok = await n1.send_to_nid(b.nid, pkt)
    assert ok, "send_to_nid failed"
    await asyncio.sleep(0.3)
    assert any(r[0] == "b" for r in received_t2t), "B did not receive t2t"

    # Server host + join flow (local)
    submits = []

    def submit(cmd):
        submits.append(cmd)

    srv_svc = ServerService(a, submit)
    server = srv_svc.create_server("TestRoom")
    n1.register_hosted_server(server)

    join_pkt = {
        "action": "join",
        "protocol": "/finet/server/1.0.0",
        "payload": {
            "server_id": server["id"],
            "room_key": server["room_key"],
            "profile": b.public_profile(),
        },
    }
    # Send through B's connection to the host; using n1's writer here would
    # accidentally exercise the reverse direction and hide join/relay bugs.
    # B holds the room key out-of-band (the join code carries it): content
    # packets are sealed with it, so a member without it cannot read them.
    n2.remember_server_room_key(server["id"], server["room_key"])
    peer = list(n2.peers.values())[0]
    await peer.send(join_pkt)
    await asyncio.sleep(0.2)
    assert n2.peer_id in n1.server_members[server["id"]], "host did not register B as a server member"

    # Voice state is authorised by the host, added to its roster, and relayed
    # exactly over the TCP server path (never the unauthenticated broadcast).
    voice_state = srv_proto.make_server_packet(
        "voice",
        {"server_id": server["id"], "sub": "state", "nid": b.nid, "speaking": False},
    )
    await peer.send(voice_state)
    await asyncio.sleep(0.2)
    assert b.nid in n1.hosted_servers[server["id"]].get("voice_members", {}), "voice roster was not updated"
    assert any(side == "a" and pkt.get("action") == "voice" for side, pkt in received_server), "host did not receive voice state"

    host_state = srv_proto.make_server_packet(
        "voice",
        {"server_id": server["id"], "sub": "state", "nid": a.nid, "speaking": True},
    )
    await n1.relay_server(server["id"], host_state)
    await asyncio.sleep(0.2)
    assert any(side == "b" and pkt.get("action") == "voice" for side, pkt in received_server), "voice state did not reach member"

    # The same authenticated path carries WebRTC offer/answer/ICE signaling;
    # this is deliberately small JSON, never a PCM/base64 media frame.
    host_offer = srv_proto.make_server_packet(
        "voice",
        {
            "server_id": server["id"], "sub": "signal", "nid": a.nid,
            "to_nid": b.nid, "call_id": "room-test", "kind": "call_offer", "sdp": "v=0\r\n",
        },
    )
    await n1.relay_server(server["id"], host_offer)
    await asyncio.sleep(0.2)
    assert any(
        side == "b" and pkt.get("payload", {}).get("call_id") == "room-test"
        for side, pkt in received_server
    ), "WebRTC signal did not reach its member"

    # DHT records
    assert n1.dht.get_nid(a.nid) is not None
    assert n1.dht.get_server(server["id"]) is not None

    await n1.stop()
    await n2.stop()
    account_path("_int_a").unlink()
    account_path("_int_b").unlink()
    print("INTEGRATION OK", len(received_t2t), len(received_bay), server["join_code"][:16])


if __name__ == "__main__":
    asyncio.run(run_integration())
