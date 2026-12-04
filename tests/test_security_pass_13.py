"""Regression tests for the 1.3 security pass (network, DoS, large files).

Every check here is something a peer or a host on the LAN could do on purpose:

1. an unauthenticated socket could make the node buffer a 64 MiB line;
2. the handshake gate was per address only, so many addresses held every slot;
3. a captured, validly signed hello could be replayed or carry a stale clock;
4. the flood strike counter was reset by every allowed packet;
5. every accepted file chunk refunded a whole burst of the flood budget;
6. a relay host could grow a staged file without limit, or fill the disk;
7. a relay accepted ``register``/``forward`` under somebody else's nID;
8. a LAN announce could carry a huge datagram or invent unlimited peers;
9. a t2t file transfer was not bound to the peer that started it;
10. a DHT record was believed whoever sent it, so anyone could point
    ``/finet/relay/<victim>`` or ``/finet/nid/<victim>`` at their own machine;
11. an unsigned hello was still accepted.

No sockets are opened; handlers are driven directly, like the other suites.
"""
from __future__ import annotations

import asyncio
import os
import sys
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core import transport_crypto as tcrypto  # noqa: E402
from finet.core.config import MAX_PACKET_BYTES, PACKET_BURST  # noqa: E402
from finet.network import node as node_mod  # noqa: E402
from finet.network.dht import DHTStore, key_owner  # noqa: E402
from finet.network.lan import LANDiscovery  # noqa: E402
from finet.network.protocols import HELLO_MAX_BYTES, lift_read_limit  # noqa: E402
from finet.network.relay import _conn_nid  # noqa: E402


def check(label: str, passed: bool, detail: str = "") -> None:
    print(f"{'PASS' if passed else 'FAIL'} - {label}" + (f" :: {detail}" if detail else ""))
    if not passed:
        check.failed += 1


check.failed = 0


def test_pre_auth_read_limit() -> None:
    check("the pre-handshake line limit is far below a full packet",
          0 < HELLO_MAX_BYTES < MAX_PACKET_BYTES)

    async def run() -> int:
        reader = asyncio.StreamReader(limit=HELLO_MAX_BYTES)
        lift_read_limit(reader)
        return reader._limit

    check("an admitted peer gets the full packet limit",
          asyncio.run(run()) == MAX_PACKET_BYTES)


def test_handshake_and_hello_constants() -> None:
    check("handshakes are capped globally as well as per address",
          node_mod.MAX_HANDSHAKES_TOTAL > node_mod.MAX_HANDSHAKES_PER_IP)
    check("a hello must be fresh but tolerate normal clock skew",
          60.0 <= node_mod.HELLO_MAX_SKEW <= 3600.0)


def test_strike_counter_survives_allowed_packets() -> None:
    node = node_mod.FinetNode.__new__(node_mod.FinetNode)
    closed = []
    conn = types.SimpleNamespace(
        peer_id="p", close=lambda: closed.append(True),
        _rate_tokens=0.0, _rate_last=time.monotonic(), _rate_strikes=2,
    )
    # One packet slips through on the refill; the strikes must not be wiped.
    conn._rate_last = time.monotonic() - 0.05
    allowed = node._rate_allow(conn)
    check("a trickle packet is allowed", allowed is True)
    check("…but an almost-empty bucket does not forgive the strikes",
          getattr(conn, "_rate_strikes", 0) >= 2)

    calm = types.SimpleNamespace(
        peer_id="q", close=lambda: None,
        _rate_tokens=float(PACKET_BURST), _rate_last=time.monotonic(), _rate_strikes=2,
    )
    node._rate_allow(calm)
    check("a calm peer is forgiven", getattr(calm, "_rate_strikes", 1) == 0)


def test_chunk_credit_is_one_packet() -> None:
    conn = types.SimpleNamespace(_rate_tokens=0.0, _rate_strikes=1)
    node_mod.FinetNode._rate_credit(conn, 1.0)
    check("a chunk refunds one token, not a whole burst", conn._rate_tokens == 1.0)


def test_disk_guard() -> None:
    check("an absurd reserve is refused", node_mod.FinetNode._disk_has_room(1, reserve=1 << 62) is False)
    check("a zero reserve is accepted", node_mod.FinetNode._disk_has_room(1, reserve=0) is True)


def test_relay_identity_helper() -> None:
    conn = types.SimpleNamespace(profile={"nid": "abc"})
    check("the relay reads the nID the link proved", _conn_nid(conn) == "abc")
    check("a link with no profile proves nothing", _conn_nid(types.SimpleNamespace()) == "")


def test_lan_announce_bounds() -> None:
    lan = LANDiscovery("self-ll", "self-nid", "Self", port=9400)
    addr = ("10.0.0.5", 9401)
    lan._handle_udp(b"x" * (LANDiscovery.MAX_DATAGRAM + 1), addr)
    check("an oversized datagram is ignored", not lan.peers)

    import json

    for i in range(LANDiscovery.MAX_LAN_PEERS + 20):
        packet = {"type": "FINET_ANNOUNCE", "linklocal": f"ll{i}", "nid": "n",
                  "name": "N", "port": 9400, "instance": f"i{i}"}
        lan._handle_udp(json.dumps(packet).encode(), addr)
    check("the LAN peer table is bounded", len(lan.peers) <= LANDiscovery.MAX_LAN_PEERS,
          str(len(lan.peers)))

    lan2 = LANDiscovery("self-ll", "self-nid", "Self", port=9400)
    lan2._handle_udp(json.dumps({"type": "FINET_ANNOUNCE", "linklocal": "a" * 200}).encode(), addr)
    check("an over-long identifier is refused", not lan2.peers)


def _bare_node(nid: str):
    """A node with just enough state to sign and verify DHT records."""
    n = node_mod.FinetNode.__new__(node_mod.FinetNode)
    n._nid_sign_pins = {}
    n.peer_id = "me"
    n.account = types.SimpleNamespace(nid=nid)
    n._sign_private, n._sign_public = tcrypto.signing_keypair(os.urandom(32))
    n.dht = DHTStore(signer=n._dht_sign, verifier=n._dht_verify)
    return n


def test_dht_key_owner() -> None:
    check("/finet/nid/<n> belongs to n", key_owner("/finet/nid/AA") == "AA")
    check("/finet/relay/<n> belongs to n", key_owner("/finet/relay/AA") == "AA")
    check("/finet/relay-path/<n> belongs to n", key_owner("/finet/relay-path/AA") == "AA")
    check("a bootstrap presence belongs to its nID", key_owner("/finet/bs/fp/AA") == "AA")
    check("a network member belongs to its nID", key_owner("/finet/net/id/AA") == "AA")
    check("a field heartbeat belongs to its nID", key_owner("/finet/field/f/m/AA") == "AA")
    check("a network meta record is open", key_owner("/finet/net/id") == "")
    check("a field head is open", key_owner("/finet/field/f") == "")
    check("a malformed owned key matches nobody", key_owner("/finet/nid/a/b") not in ("a", "b", ""))


def test_dht_records_are_signed() -> None:
    a, b, mallory = _bare_node("AA"), _bare_node("BB"), _bare_node("MM")
    a.dht.put_nid("AA", {"addrs": ["1.2.3.4:9400"]})
    dump = a.dht.dump_for_gossip()
    check("a published record carries a signature", bool(dump) and "auth" in dump[0])
    check("a signed record is accepted", b.dht.merge_gossip(dump) == 1)
    check("…and readable", (b.dht.get_nid("AA") or {}).get("addrs") == ["1.2.3.4:9400"])

    forged = [dict(dump[0], value={"addrs": ["6.6.6.6:9400"]})]
    c = _bare_node("CC")
    check("an edited record fails its signature", c.dht.merge_gossip(forged) == 0)

    unsigned = [{"key": "/finet/nid/ZZ", "value": {"a": 1}, "ts": time.time()}]
    check("an unsigned record is refused", _bare_node("DD").dht.merge_gossip(unsigned) == 0)

    mallory.dht.put("/finet/relay/AA", {"nid": "AA", "addrs": ["6.6.6.6:9400"]})
    victim = _bare_node("EE")
    check("a node cannot publish somebody else's relay record",
          victim.dht.merge_gossip(mallory.dht.dump_for_gossip()) == 0)
    mallory.dht.put("/finet/pub-srv/s1", {"host_nid": "AA", "server_id": "s1"})
    check("a public-room record must name its publisher as host",
          _bare_node("FF").dht.merge_gossip(mallory.dht.dump_for_gossip()) == 0)

    pinned = _bare_node("GG")
    pinned._nid_sign_pins["AA"] = "someone-elses-key"
    check("a record signed under a key that contradicts the pin is refused",
          pinned.dht.merge_gossip(dump) == 0)


def test_dht_replay_cannot_roll_back() -> None:
    a, b = _bare_node("AA"), _bare_node("BB")
    a.dht.put_nid("AA", {"v": 1})
    old = a.dht.dump_for_gossip()
    time.sleep(0.05)
    a.dht.put_nid("AA", {"v": 2})
    new = a.dht.dump_for_gossip()
    b.dht.merge_gossip(new)
    # The relaying peer claims the old record is brand new; the signed time wins.
    replay = [dict(old[0], ts=time.time() + 100)]
    b.dht.merge_gossip(replay)
    check("an old signed record does not replace a newer one",
          (b.dht.get_nid("AA") or {}).get("v") == 2)


def test_unsigned_hello_refused() -> None:
    n = _bare_node("AA")
    hello = {"action": "hello", "protocol": "finet/control",
             "payload": {"peer_id": "x", "profile": {"nid": "n"}}}
    check("an unsigned hello is refused", n._connection_from_hello(hello, None, None) is None)


def test_database_seals_metadata_and_survives_locked_reads() -> None:
    """At-rest sealing must cover metadata and never erase rows it cannot open."""
    import json
    import sqlite3
    import tempfile

    from finet.storage.db import AT_REST_PREFIX, Database

    async def run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "finet.db"

            db = Database(path, secret=b"correct horse")
            await db.open()
            await db.upsert_server({
                "id": "s1", "name": "Room", "room_key": "room-secret",
                "join_code": "FMS-room-code", "is_host": True,
                "config": {"channels": [{"id": "general", "kind": "text"}]},
                "field": {"creator": {"nid": "AA"}},
            })
            await db.add_message(
                "m1", "c1", "in", "enc1:user text", meta={"path": "C:\\secret.txt"}
            )
            await db.add_server_message(
                "sm1", "s1", "alice", "hello", meta={"path": "C:\\room.txt"}
            )
            await db.outbox_enqueue(
                "o1", "c1", "enet", "peer", "queued", meta={"path": "C:\\out.txt"}
            )
            await db.set_chat_state("c1", draft="draft-secret")
            await db.close()

            raw = sqlite3.connect(path)
            body = raw.execute("SELECT body FROM messages WHERE id='m1'").fetchone()[0]
            meta = raw.execute("SELECT meta_json FROM messages WHERE id='m1'").fetchone()[0]
            room_meta = raw.execute(
                "SELECT meta_json FROM server_messages WHERE id='sm1'"
            ).fetchone()[0]
            out_meta = raw.execute(
                "SELECT meta_json FROM outbox WHERE id='o1'"
            ).fetchone()[0]
            raw.close()
            check("a body that looks like a marker survives sealing",
                  body != "enc1:user text" and "user text" not in body)
            check("message metadata is sealed at rest",
                  meta.startswith(AT_REST_PREFIX) and "secret.txt" not in meta)
            check("room message metadata is sealed at rest",
                  room_meta.startswith(AT_REST_PREFIX) and "room.txt" not in room_meta)
            check("outbox metadata is sealed at rest",
                  out_meta.startswith(AT_REST_PREFIX) and "out.txt" not in out_meta)

            db = Database(path, secret=b"correct horse")
            await db.open()
            messages = await db.get_messages("c1")
            room_messages = await db.get_server_messages("s1")
            queued = await db.outbox_list()
            check("user prose starting with enc1: comes back verbatim",
                  messages[0]["body"] == "enc1:user text", messages[0]["body"])
            check("message metadata comes back after unsealing",
                  messages[0]["meta"].get("path") == "C:\\secret.txt")
            check("room metadata comes back after unsealing",
                  room_messages[0]["meta"].get("path") == "C:\\room.txt")
            check("outbox metadata comes back after unsealing",
                  queued[0]["meta"].get("path") == "C:\\out.txt")
            await db.close()

            # A locked session (no at-rest key) cannot read sealed values.  Saving
            # the room or the chat state must not overwrite them with blanks.
            locked = Database(path, secret=b"")
            await locked.open()
            locked_room = (await locked.list_servers())[0]
            check("a locked session cannot read the room key",
                  locked_room["room_key"] == "")
            await locked.upsert_server({
                "id": "s1", "name": "Room", "room_key": "", "join_code": "",
                "config": {}, "field": {},
            })
            await locked.set_chat_state("c1", unread=4)
            await locked.close()

            db = Database(path, secret=b"correct horse")
            await db.open()
            room = (await db.list_servers())[0]
            state = await db.get_chat_state("c1")
            await db.close()
            check("a locked save keeps the sealed room key",
                  room["room_key"] == "room-secret", room["room_key"])
            check("a locked save keeps the sealed join code",
                  room["join_code"] == "FMS-room-code", room["join_code"])
            check("a locked save keeps the room config",
                  bool(room["config"].get("channels")), str(room["config"]))
            check("a locked unread bump keeps the sealed draft",
                  state["draft"] == "draft-secret", state["draft"])

    asyncio.run(run())


def main() -> int:
    test_dht_key_owner()
    test_dht_records_are_signed()
    test_dht_replay_cannot_roll_back()
    test_unsigned_hello_refused()
    test_pre_auth_read_limit()
    test_handshake_and_hello_constants()
    test_strike_counter_survives_allowed_packets()
    test_chunk_credit_is_one_packet()
    test_disk_guard()
    test_relay_identity_helper()
    test_lan_announce_bounds()
    test_database_seals_metadata_and_survives_locked_reads()
    if check.failed:
        print(f"\nRESULT: FAIL ({check.failed} failed)")
        return 1
    print("\nRESULT: PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
