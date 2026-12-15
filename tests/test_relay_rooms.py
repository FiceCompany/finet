"""Relayed rooms: people behind hard NAT can join and talk in a room.

The relay carries opaque packets, so a room cannot rely on transport
encryption for confidentiality or identity on that hop.  This test builds the
4G case on purpose — a host and a member that can each only dial out, plus a
third node that relays — and checks that:

* the invite code names the host's nID, so a member with no direct route can
  address it through a relay;
* ``join``/``join_ok`` and every later room packet cross the relay *sealed with
  the room key*, so the relay never sees the key, the roster or a message;
* the join is signed by the member's identity key and tied to the nID the relay
  authenticated, so another member cannot copy a profile and join under it;
* messages travel both ways and arrive decrypted at the UI;
* a plaintext room packet on a relayed link is still refused.
"""
from __future__ import annotations

import asyncio
import copy
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core.account import Account, _attach_ecdh_signature  # noqa: E402
from finet.core.config import DHT_NETWORK_CUSTOM, PROTOCOL_SERVER  # noqa: E402
from finet.core.e2ee import public_key_b64  # noqa: E402
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.core import transport_crypto as tcrypto  # noqa: E402
from finet.network.node import FinetNode  # noqa: E402
from finet.network.protocols import server as srv_proto  # noqa: E402
from finet.network.relay import ROLE_DIRECT, ROLE_RELAYED  # noqa: E402

checks = []


def check(label, passed, detail=""):
    checks.append((label, bool(passed)))
    print(f"  [{'ok' if passed else 'FAIL'}] {label}" + (f"  ({detail})" if detail else ""))


def make_account(name):
    seed, salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    account = Account(
        name=name,
        password_hash="x",
        password_salt=salt.hex(),
        color="#ffffff",
        n_font="Verdana",
        m_font="Verdana",
        nid=generate_nid(seed),
        linklocal=generate_linklocal(seed),
        identity_salt=salt.hex(),
        peer_pub=pub.hex(),
        peer_priv_enc=priv.hex(),
        snpid=generate_snpid(seed),
        ecdh_pub=public_key_b64(priv),
    )
    # The room join signs with the same identity key the transport hello uses.
    _attach_ecdh_signature(account, priv)
    return account, priv


async def wait_for(predicate, timeout=8.0, interval=0.1):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


def force_role(node, role):
    node.role = role
    node.refresh_role = lambda: role


def make_hard_nat(node):
    """A 4G-style node: it can only open the one connection to its relay."""
    node._real_dial = node.dial

    async def dial_blocked(host, port):
        return None

    async def no_udp(*_args, **_kwargs):
        return False

    async def bind_nothing():
        node.port = FinetNode._pick_free_port()
        node._server = None

    node.dial = dial_blocked
    node._send_udp_addr = no_udp
    node._advertised_addresses = lambda public_ip="": []
    node._advertised_udp_addresses = lambda: []
    node._bind_server = bind_nothing


def test_join_code_carries_host_nid() -> None:
    print("\n-- invite code: host nID for the relay path --")
    sid = srv_proto.generate_server_id()
    key = srv_proto.generate_room_key()
    code = srv_proto.make_join_code(sid, "PEER", key, "", "10.0.0.5", 19720, host_nid="NID-HOST")
    check("the host nID is appended",
          srv_proto.parse_join_code_host_nid(code) == "NID-HOST")
    parts = srv_proto.parse_join_code(code)
    check("older fields still parse unchanged",
          parts[:6] == (sid, "PEER", key, "", "10.0.0.5", 19720), str(parts))
    old = srv_proto.make_join_code(sid, "PEER", key, "", "10.0.0.5", 19720)
    check("a 1.3 code simply has no host nID",
          srv_proto.parse_join_code_host_nid(old) == "")


async def test_relayed_room() -> None:
    print("\n-- a room behind hard NAT, carried by a relay --")
    offline = dict(dht_network=DHT_NETWORK_CUSTOM, dht_routers=["127.0.0.1:1"], nat_enabled=False)
    relay_account, relay_priv = make_account("relaynode")
    host_account, host_priv = make_account("hostnode")
    member_account, member_priv = make_account("membernode")
    for acc in (relay_account, host_account, member_account):
        acc.nat_enabled = False

    node_r = FinetNode(relay_account, port=0, identity_secret=relay_priv)
    node_h = FinetNode(host_account, port=0, identity_secret=host_priv)
    node_m = FinetNode(member_account, port=0, identity_secret=member_priv)
    for node in (node_h, node_m):
        make_hard_nat(node)
    for node in (node_r, node_h, node_m):
        await node.start()
    try:
        for node in (node_r, node_h, node_m):
            if node._rendezvous:
                node._rendezvous.stop()
                node._rendezvous = None
            if node._lan:
                node._lan.stop()
                node._lan = None

        force_role(node_r, ROLE_DIRECT)
        force_role(node_h, ROLE_RELAYED)
        force_role(node_m, ROLE_RELAYED)
        node_r.announce_relay_presence()

        conn_h = await node_h._real_dial("127.0.0.1", node_r.port)
        conn_m = await node_m._real_dial("127.0.0.1", node_r.port)
        check("both hard-NAT nodes dial the relay", bool(conn_h and conn_m))
        check("both register for relay traffic",
              await node_h.ensure_relay() and await node_m.ensure_relay())

        sid = srv_proto.generate_server_id()
        room_key = srv_proto.generate_room_key()
        node_h.register_hosted_server(
            {
                "id": sid,
                "name": "Relay room",
                "room_key": room_key,
                "config": srv_proto.default_server_config(),
                "history": [],
                "members": {},
                "boards": {},
            }
        )
        check("the published code names the host",
              srv_proto.parse_join_code_host_nid(node_h.hosted_servers[sid]["join_code"])
              == host_account.nid)

        forwarded = []
        original_deliver = node_r.relay_service.deliver

        async def spy(to_nid, from_nid, inner, via_conn=None, hops=0, **kwargs):
            forwarded.append(copy.deepcopy(inner))
            return await original_deliver(to_nid, from_nid, inner, via_conn, hops, **kwargs)

        node_r.relay_service.deliver = spy
        received = []
        node_m.on_packet = lambda pid, pkt: received.append(pkt)

        join_pkt = srv_proto.make_server_packet(
            "join",
            {
                "server_id": sid,
                "room_key": room_key,
                "host_nid": host_account.nid,
                "profile": member_account.public_profile(include_media=True),
            },
        )
        check("a join without the room key is not put on the relay",
              await node_m.send_to_peer(
                  node_h.peer_id,
                  srv_proto.make_server_packet(
                      "join",
                      {"server_id": sid, "host_nid": host_account.nid,
                       "profile": member_account.public_profile()},
                  ),
              ) is False)
        node_m.remember_server_room_key(sid, room_key)

        signed_join = node_m._sign_relay_join(sid, copy.deepcopy(join_pkt))
        verified_join = node_h._verify_relay_join(signed_join) if signed_join else None
        check("the member's own join signature verifies",
              bool(verified_join) and verified_join.get("nid") == member_account.nid)

        sent = await node_m.send_to_peer(node_h.peer_id, join_pkt)
        joined = await wait_for(
            lambda: node_m.peer_id in node_h.server_members.get(sid, set())
        )
        check("the join travels through the relay", sent, f"peer={node_h.peer_id[:12]}")
        check("the host records the relayed member", joined)

        member_link = node_h._relay_peers.get(member_account.nid)
        check("the join marks the relayed identity as verified",
              bool(member_link and member_link.identity_verified))
        if member_link is not None:
            node_h._relay_peer_for(
                member_account.nid,
                {
                    "from_peer": member_link.peer_id,
                    "from_profile": {"nid": host_account.nid, "name": "host"},
                },
            )
            check("a later relayed profile patch cannot rewrite the joined nID",
                  str(member_link.profile.get("nid") or "") == member_account.nid,
                  str(member_link.profile.get("nid")))

        got_join_ok = await wait_for(
            lambda: any(p.get("action") == "join_ok" for p in received)
        )
        check("the member receives join_ok decrypted", got_join_ok,
              str([p.get("action") for p in received]))
        check("the member UI never sees a sealed envelope",
              not any((p.get("payload") or {}).get("enc") for p in received))

        if not (sent and joined and got_join_ok):
            return

        member_msg = {
            "action": "msg",
            "protocol": PROTOCOL_SERVER,
            "payload": {
                "server_id": sid,
                "kind": "text",
                "body": "member secret",
                "sender": member_account.name,
                "sender_nid": member_account.nid,
                "id": "member-1",
                "ts": time.time(),
            },
        }
        check("the member's message is sent", await node_m.send_to_peer(node_h.peer_id, member_msg))
        stored = await wait_for(
            lambda: any(m.get("body") == "member secret"
                        for m in node_h.hosted_servers[sid].get("history", []))
        )
        check("the host decrypts and stores it", stored)

        received.clear()
        host_msg = {
            "action": "msg",
            "protocol": PROTOCOL_SERVER,
            "payload": {
                "server_id": sid,
                "kind": "text",
                "body": "host secret",
                "sender": host_account.name,
                "sender_nid": host_account.nid,
                "id": "host-1",
                "ts": time.time(),
            },
        }
        await node_h.relay_server(sid, host_msg)
        got_host = await wait_for(
            lambda: any((p.get("payload") or {}).get("body") == "host secret"
                        for p in received)
        )
        check("the member receives the host's message decrypted", got_host)

        server_packets = [
            p for p in forwarded
            if p.get("protocol") == PROTOCOL_SERVER
        ]
        check("the relay carried the room traffic", bool(server_packets),
              str(sorted({p.get("action") for p in server_packets})))
        check("every relayed room packet is sealed",
              all((p.get("payload") or {}).get("enc") == srv_proto.ROOM_ENVELOPE
                  for p in server_packets),
              str([(p.get("action"), (p.get("payload") or {}).get("enc"))
                   for p in server_packets]))
        check("the relay never sees the room key", room_key not in repr(server_packets))
        check("the relay never sees a message body",
              "member secret" not in repr(server_packets)
              and "host secret" not in repr(server_packets))

        # A plaintext join on the relayed link must not reach the room.
        plain = srv_proto.make_server_packet(
            "join",
            {
                "server_id": sid,
                "room_key": room_key,
                "profile": member_account.public_profile(),
            },
        )
        peer = node_h._relay_peers.get(member_account.nid)
        check("a plaintext relayed join is refused",
              await node_h._handle_server(peer, plain) is True)

        # The join signature is tied to the nID the relay authenticated.  A
        # member cannot simply copy another profile: the profile's own pinned
        # key and the key that signed the join must agree.
        impostor_account, impostor_priv = make_account("impostor")
        impostor = FinetNode(impostor_account, port=0, identity_secret=impostor_priv)
        forged = copy.deepcopy(join_pkt)
        forged["payload"] = {
            "server_id": sid,
            "sender_nid": host_account.nid,
            "join_pub": impostor._sign_public,
            "join_id": str(forged.get("id") or ""),
            "join_ts": float(forged.get("ts") or time.time()),
            "profile": dict(host_account.public_profile(include_media=True)),
        }
        forged["payload"]["join_sig"] = tcrypto.sign_bytes(
            impostor._sign_private,
            node_h._relay_join_canonical(sid, forged["payload"]),
        )
        check("a copied profile cannot be signed by another identity",
              bool(forged["payload"]["join_sig"])
              and node_h._verify_relay_join(forged) is None,
              "signed with the impostor's key")
    finally:
        await node_m.stop()
        await node_h.stop()
        await node_r.stop()


def test_cgnat_classify_role() -> None:
    print("\n-- Reachability role under CGNAT & double-NAT --")
    from finet.network.relay import ROLE_DIRECT, ROLE_RELAYED, classify_role

    check(
        "UPnP mapped on CGNAT 100.96.x.x classifies as ROLE_RELAYED",
        classify_role(
            nat_state="mapped",
            nat_external_ip="100.96.193.247",
            public_ip="85.121.148.189",
            local_ip="172.18.0.1",
            inbound_confirmed=False,
        ) == ROLE_RELAYED,
    )
    check(
        "UPnP mapped on private WAN 192.168.x.x classifies as ROLE_RELAYED",
        classify_role(
            nat_state="mapped",
            nat_external_ip="192.168.1.50",
            public_ip="85.121.148.189",
            local_ip="192.168.0.10",
            inbound_confirmed=False,
        ) == ROLE_RELAYED,
    )
    check(
        "UPnP mapped with matching public IP classifies as ROLE_DIRECT",
        classify_role(
            nat_state="mapped",
            nat_external_ip="85.121.148.189",
            public_ip="85.121.148.189",
            local_ip="192.168.0.10",
            inbound_confirmed=False,
        ) == ROLE_DIRECT,
    )
    check(
        "Confirmed inbound overrides inferred CGNAT to ROLE_DIRECT",
        classify_role(
            nat_state="mapped",
            nat_external_ip="100.96.193.247",
            public_ip="85.121.148.189",
            local_ip="172.18.0.1",
            inbound_confirmed=True,
        ) == ROLE_DIRECT,
    )
    relayed_acc, relayed_sec = make_account("stun_relayed")
    relayed_node = FinetNode(relayed_acc, port=9400, identity_secret=relayed_sec)
    relayed_node.role = ROLE_RELAYED
    relayed_node.stun_mapping = {"address": "85.121.148.189", "port": 54516}
    check(
        "ROLE_RELAYED announces STUN external UDP port on Mainline DHT",
        relayed_node.dht_announce_port() == 54516,
    )
    direct_acc, direct_sec = make_account("stun_direct")
    direct_node = FinetNode(direct_acc, port=9400, identity_secret=direct_sec)
    direct_node.role = ROLE_DIRECT
    direct_node.stun_mapping = {"address": "85.121.148.189", "port": 54516}
    check(
        "ROLE_DIRECT announces TCP port on Mainline DHT",
        direct_node.dht_announce_port() == direct_node.announced_port(),
    )
    relayed_node._udp_sessions[("1.2.3.4", 9400)] = {"nid": "UDP_PEER_1", "last": time.monotonic()}
    relayed_node._udp_sessions[("1.2.3.4", 9401)] = {"nid": "UDP_PEER_1", "last": time.monotonic()}
    check(
        "network_status counts unique fresh authenticated UDP sessions in finet_nodes",
        relayed_node.network_status()["finet_nodes"] == 1,
    )


async def main() -> int:
    test_join_code_carries_host_nid()
    test_cgnat_classify_role()
    await test_relayed_room()

    print()
    passed = sum(1 for _label, ok in checks if ok)
    print(f"{passed}/{len(checks)} checks passed")
    ok_all = passed == len(checks)
    print("RESULT:", "PASS" if ok_all else "FAIL")
    return 0 if ok_all else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
