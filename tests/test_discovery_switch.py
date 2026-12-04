"""Regression tests for the three discovery modes and the links they ride on.

Each check guards a failure that made Fi.Net look "broken" to a user rather
than raise an error:

  1. switching into bootstrap mode at runtime actually dials the addresses
     (the probe loop used to exist only when ``start()`` ran, so a live switch
     left the configured bootstrap permanently un-contacted);
  2. editing the bootstrap list re-announces the *new* group fingerprint, so
     the user joins the group their addresses describe -- and nothing else:
     bootstrap mode must stay out of the public mesh;
  3. ``resolve_nid`` announces a stranger's ``nid_infohash`` in lookup-only
     mode and withdraws it afterwards;
  4. concurrent ``send()`` on an encrypted link puts frames on the wire in
     sequence order -- out-of-order frames used to trip the receiver's replay
     guard and silence a healthy link forever;
  5. a chunked GIF keeps its ``is_gif`` flag and stable id through the host's
     reassembly (it used to arrive as a plain, frozen file attachment);
  6. when the only keyed GIF catalogue fails, ``discover()`` falls back to the
     keyless archives instead of showing an error line in the picker.
"""
from __future__ import annotations

import asyncio
import base64
import os
import sys
import time
import types
from typing import Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.core import transport_crypto as tcrypto  # noqa: E402
from finet.core.account import Account  # noqa: E402
from finet.core.config import (  # noqa: E402
    TRANSPORT_BOOTSTRAP,
    TRANSPORT_CONNECTIONS,
    TRANSPORT_DHT,
)
from finet.core.identity import (  # noqa: E402
    generate_identity_seed,
    generate_linklocal,
    generate_nid,
    generate_peer_keypair_material,
    generate_snpid,
)
from finet.network import node as node_mod  # noqa: E402
from finet.network.mainline_dht import (  # noqa: E402
    bootstrap_infohash,
    mesh_infohash,
    network_infohash,
    nid_infohash,
    relay_infohash,
)
from finet.network.node import FinetNode, PeerConnection  # noqa: E402
from finet.network.protocols import read_packet  # noqa: E402
from finet.services import gif_service as gsvc  # noqa: E402

PORT_A = 19620
PORT_B = 19621
PORT_RAW = 19622

failed = 0


def check(cond: bool, msg: str) -> None:
    global failed
    print(("PASS" if cond else "FAIL"), "-", msg)
    if not cond:
        failed += 1


def make_account(name: str, **fields) -> Account:
    seed, salt = generate_identity_seed(name, "#ffffff", "Verdana", "Verdana", "x")
    pub, priv = generate_peer_keypair_material(seed)
    account = Account(
        name=name, password_hash="x", password_salt=salt, color="#ffffff",
        n_font="Verdana", m_font="Verdana", nid=generate_nid(seed),
        linklocal=generate_linklocal(seed), identity_salt=salt,
        peer_pub=pub.hex(), peer_priv_enc=priv.hex(), snpid=generate_snpid(seed),
    )
    for key, value in fields.items():
        setattr(account, key, value)
    return account


async def wait_for(predicate, timeout: float = 12.0, interval: float = 0.1) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return bool(predicate())


# ---------------------------------------------------------------------------
# A DHT stand-in: the node's own scoping logic is under test, not the wire
# client.  Every method the node calls exists with the same signature, so the
# real ``_start_rendezvous`` runs -- replacing that method would test the test.
# ---------------------------------------------------------------------------
class FakeRendezvous:
    instances: list = []

    def __init__(self, on_peers=None, own_endpoints=None, **_kwargs):
        self.on_peers = on_peers
        self.own_endpoints = own_endpoints
        self.registered: dict = {}
        self.unregistered: list = []
        self.routers: list = []
        self.network = ""
        self.started = False
        self.stopped = False
        #: Called by ``force_lookup()``: simulates the DHT answering a lookup
        #: with the record the node then acts on.
        self.after_lookup = None
        FakeRendezvous.instances.append(self)

    def set_routers(self, routers=None, network="") -> None:
        self.routers = list(routers or [])
        self.network = network or ""

    def register(self, infohash, tcp_port: int = 0) -> None:
        self.registered[bytes(infohash).hex()] = int(tcp_port)

    def unregister(self, infohash) -> None:
        key = bytes(infohash).hex()
        self.unregistered.append(key)
        self.registered.pop(key, None)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def force_lookup(self) -> None:
        if self.after_lookup is not None:
            self.after_lookup()


def install_fake_rendezvous() -> None:
    FakeRendezvous.instances = []
    node_mod.MainlineRendezvous = FakeRendezvous


def node_not_listening(name: str, port: int) -> FinetNode:
    """A constructed node with no sockets, for rendezvous-scope checks."""
    node = FinetNode(make_account(name), port=port)
    node._running = True

    async def _idle_loop():
        await asyncio.sleep(3600)

    # The probe loop is exercised for real by check 1; here it would only dial
    # addresses that nothing answers inside this process.
    node._bootstrap_loop = _idle_loop
    return node


def forget_node(node: FinetNode) -> None:
    node._running = False
    for task in list(node._tasks):
        task.cancel()
    node._tasks.clear()
    node._rendezvous = None


# ---------------------------------------------------------------------------
# 1. live switch into bootstrap mode
# ---------------------------------------------------------------------------
async def test_live_bootstrap_switch() -> None:
    print("\n-- 1. live switch into bootstrap mode --")
    node_a = FinetNode(make_account("BOOT-HOST"), port=PORT_A)
    await node_a.start()
    node_b = FinetNode(make_account("BOOT-CLIENT"), port=PORT_B)
    await node_b.start()
    try:
        check(node_b.transport_mode == TRANSPORT_DHT,
              f"Mainline DHT is the default (mode={node_b.transport_mode})")

        addr = f"127.0.0.1:{node_a.port}"
        # The group is a fingerprint of the *list*, so both ends have to hold
        # the same one for the user count to mean anything.  The host keeps its
        # own mode: only the client switches, which is the live path under test.
        node_a.apply_bootstrap_peers([addr])
        node_b.apply_bootstrap_peers([addr])
        check(node_a._bootstrap_fingerprint() == node_b._bootstrap_fingerprint(),
              "both ends derive the same bootstrap group fingerprint")

        mode = node_b.set_transport_mode(TRANSPORT_BOOTSTRAP)

        dialed = await wait_for(lambda: node_a.peer_id in node_b.peers, timeout=12.0)
        # The two nodes also meet through the mesh, so a live link alone does
        # not prove the probe loop ran: wait for *it* to publish an outcome.
        settled = await wait_for(
            lambda: node_b.bootstrap_status.get(addr, {}).get("state")
            in ("connected", "failed", "invalid"),
            timeout=12.0,
        )
        snapshot = node_b.bootstrap_status_snapshot()
        states = {entry["address"]: entry["state"] for entry in snapshot.get("addresses", [])}
        check(mode == TRANSPORT_BOOTSTRAP, "set_transport_mode reports bootstrap")
        check(dialed, "a runtime switch to bootstrap connects to the configured address")
        check(settled, "the probe loop reports per-address state after a live switch")
        check(states.get(addr) == "connected",
              f"per-address status reads connected (got {states})")
        entry = node_b.bootstrap_status.get(addr) or {}
        check(entry.get("peer_id") == node_a.peer_id,
              f"the bootstrap peer is the host we configured (got {entry.get('peer_id')})")
        check(bool(entry.get("name")),
              f"the status names the peer (got {entry.get('name')!r})")
        check(snapshot.get("connected", 0) >= 1,
              f"the snapshot counts connected bootstraps (got {snapshot.get('connected')})")
        check(snapshot.get("state") == "connected",
              f"the overall bootstrap state is connected (got {snapshot.get('state')})")

        # The "how many people use this bootstrap" readout: the client
        # publishes itself under the shared fingerprint and the record reaches
        # the host by gossip.
        counted = await wait_for(lambda: node_a.bootstrap_users_count() >= 1, timeout=12.0)
        check(counted, "the host counts the client as a user of this bootstrap")
        check(node_b.account.nid in node_a.bootstrap_users,
              f"and counts the right node (have {list(node_a.bootstrap_users)})")
        reverse = await wait_for(lambda: node_b.bootstrap_users_count() >= 1, timeout=12.0)
        check(reverse, "the client counts the host too -- presence is gossiped both ways")
        check(node_a.account.nid not in node_a.bootstrap_users,
              "a node never counts itself as another bootstrap user")

        # A bootstrap that does not answer must be reported as such: the user
        # has to be able to tell "no connection" from "still trying".
        dead = "127.0.0.1:19699"
        node_b.set_bootstrap([dead])
        reported = await wait_for(
            lambda: node_b.bootstrap_status.get(dead, {}).get("state")
            in ("connected", "failed", "invalid"),
            timeout=15.0,
        )
        check(reported, "an unresponsive bootstrap address gets a state")
        dead_entry = node_b.bootstrap_status.get(dead) or {}
        check(dead_entry.get("state") == "failed",
              f"it reads failed, not silently idle (got {dead_entry.get('state')})")
        check(bool(dead_entry.get("error")),
              f"and says why (got {dead_entry.get('error')!r})")

        # Switching back must not leave the loop running.
        node_b.set_transport_mode(TRANSPORT_DHT)
        check(node_b._bootstrap_task is None or node_b._bootstrap_task.done(),
              "switching out of bootstrap mode stops the probe loop")
    finally:
        await node_a.stop()
        await node_b.stop()


# ---------------------------------------------------------------------------
# 2. discovery scope per transport mode
# ---------------------------------------------------------------------------
async def test_bootstrap_group_scoping() -> None:
    print("\n-- 2. bootstrap announces its own group only --")
    install_fake_rendezvous()
    node = node_not_listening("SCOPE-1", PORT_A + 20)
    node.transport_mode = TRANSPORT_BOOTSTRAP
    node.bootstrap = ["10.0.0.1:9000"]
    node._start_rendezvous()
    check(node._rendezvous is not None, "rendezvous built for bootstrap mode")
    if node._rendezvous is None:
        return

    first = FakeRendezvous.instances[0]
    fp_key = bootstrap_infohash("10.0.0.1:9000").hex()
    check(first.started, "rendezvous started for bootstrap mode")
    check(first.registered.get(fp_key) == node.announced_port(),
          f"bootstrap fingerprint announced with a dialable port (got {first.registered})")
    check(mesh_infohash().hex() not in first.registered,
          "bootstrap mode stays out of the global mesh")
    check(relay_infohash().hex() not in first.registered,
          "bootstrap mode does not advertise itself as a public relay")

    # Changing the address list changes the group: old announce torn down,
    # new fingerprint announced.
    node.set_bootstrap(["10.0.0.2:9000"])
    check(len(FakeRendezvous.instances) == 2,
          f"a fingerprint change restarts the rendezvous (instances={len(FakeRendezvous.instances)})")
    if len(FakeRendezvous.instances) < 2:
        forget_node(node)
        return
    check(first.stopped, "the previous rendezvous was stopped")
    second = FakeRendezvous.instances[-1]
    check(bootstrap_infohash("10.0.0.2:9000").hex() in second.registered,
          f"the new fingerprint is announced (got {list(second.registered)})")
    check(bootstrap_infohash("10.0.0.1:9000").hex() not in second.registered,
          "the old fingerprint is not announced any more")

    # Same addresses, different order: same group, so no restart.
    before = len(FakeRendezvous.instances)
    node.set_bootstrap(["10.0.0.2:9000"])
    check(len(FakeRendezvous.instances) == before,
          "an unchanged bootstrap list does not restart the rendezvous")
    forget_node(node)


async def test_other_mode_scoping() -> None:
    print("\n-- 2b. dht and Fi.Connections announce what they should --")
    install_fake_rendezvous()
    node = node_not_listening("SCOPE-2", PORT_A + 21)
    node.transport_mode = TRANSPORT_DHT
    node.bootstrap = ["10.0.0.9:9000"]
    node._start_rendezvous()
    if node._rendezvous is None:
        check(False, "rendezvous built for dht mode")
        return
    inst = FakeRendezvous.instances[-1]
    hexes = set(inst.registered)
    check(mesh_infohash().hex() in hexes, "dht mode joins the global mesh")
    check(nid_infohash(node.account.nid).hex() in hexes,
          "dht mode announces its own Fi.nID so strangers can find it")
    check(inst.registered.get(nid_infohash(node.account.nid).hex()) == node.announced_port(),
          "the Fi.nID announce carries a dialable port")
    check(bootstrap_infohash("10.0.0.9:9000").hex() not in hexes,
          "dht mode does not join a bootstrap group it is not using")
    forget_node(node)

    node = node_not_listening("SCOPE-3", PORT_A + 22)
    node.transport_mode = TRANSPORT_CONNECTIONS
    net = node.create_network("Scoped LAN")
    node._start_rendezvous()
    if node._rendezvous is None:
        check(False, "rendezvous built for connections mode")
        return
    inst = FakeRendezvous.instances[-1]
    hexes = set(inst.registered)
    check(network_infohash(net["id"]).hex() in hexes, "Fi.Connections announces its overlay")
    check(mesh_infohash().hex() not in hexes, "Fi.Connections stays out of the global mesh")
    forget_node(node)


# ---------------------------------------------------------------------------
# 3. worldwide Fi.nID resolve
# ---------------------------------------------------------------------------
async def test_resolve_nid() -> None:
    print("\n-- 3. resolve_nid through the rendezvous --")
    install_fake_rendezvous()
    node = node_not_listening("RESOLVE", PORT_A + 30)
    fake = FakeRendezvous()
    node._rendezvous = fake

    target = make_account("FAR-AWAY-FRIEND")
    rec = {"nid": target.nid, "peer_id": "PID-FAR", "addrs": ["203.0.113.7:9400"]}
    check(node.find_peer_by_nid(target.nid) is None, "the stranger is unknown locally")

    # The DHT answers after registration, as a real rendezvous callback would.
    fake.after_lookup = lambda: node.dht.put_nid(target.nid, rec)
    found = await node.resolve_nid(target.nid, timeout=5.0)
    key = nid_infohash(target.nid).hex()
    check(bool(found) and found.get("nid") == target.nid, f"resolve_nid returns the record (got {found})")
    check(key in fake.unregistered, "the lookup-only registration is withdrawn")
    check(fake.registered.get(key, 0) == 0,
          "no port is advertised for a lookup (0 = we are not their entry point)")

    fake2 = FakeRendezvous()
    node._rendezvous = fake2
    check(await node.resolve_nid(node.account.nid, timeout=1.0) is None,
          "our own nID is not resolved through the DHT")
    check(not fake2.registered, "our own nID registers nothing")

    fake2.after_lookup = None
    missing = "FN-NONEXISTENT"
    check(await node.resolve_nid(missing, timeout=1.0) is None,
          "an offline nID resolves to None instead of hanging for the full timeout")
    check(nid_infohash(missing).hex() in fake2.unregistered,
          "a failed lookup still withdraws its registration")

    # A stopped node never reaches for the DHT, but a record it already has
    # still resolves from the local store.
    node._running = False
    fake3 = FakeRendezvous()
    node._rendezvous = fake3
    cached = await node.resolve_nid(target.nid, timeout=1.0)
    check(bool(cached) and cached.get("nid") == target.nid,
          "a known record resolves without the DHT")
    check(not fake3.registered, "a resolve from the local store registers nothing")
    fake4 = FakeRendezvous()
    node._rendezvous = fake4
    check(await node.resolve_nid("FN-STOPPED-NODE", timeout=1.0) is None,
          "a stopped node does not start lookups")
    check(not fake4.registered, "a stopped node registers nothing")


# ---------------------------------------------------------------------------
# 4. concurrent encrypted sends keep frame order
# ---------------------------------------------------------------------------
async def test_concurrent_encrypted_send() -> None:
    print("\n-- 4. concurrent sends on an encrypted link --")
    if not tcrypto.AVAILABLE:
        check(False, "transport crypto is available (cryptography is installed)")
        return

    received: list = []
    handoff: dict = {}
    client: Optional[PeerConnection] = None

    priv_b, pub_b = tcrypto.generate_keypair()

    async def _server(reader, writer):
        priv_a, pub_a = tcrypto.generate_keypair()
        keys = tcrypto.derive_session_keys(priv_a, pub_b, initiator=False)
        conn = PeerConnection("SERVER", reader, writer)
        conn.enc_send_key, conn.enc_recv_key = keys
        conn.enc_recv_seq = 0
        handoff["pub_a"] = pub_a
        handoff["ready"] = True
        while True:
            packet = await read_packet(reader, timeout=10.0)
            if packet is None:
                break
            plain = conn.decrypt_packet(packet)
            if plain is None:
                received.append(None)
                continue
            blob = packet.get(tcrypto.ENVELOPE_KEY)
            seq = int.from_bytes(base64.b64decode(blob)[:tcrypto.NONCE_LEN], "big")
            received.append((seq, plain))
        writer.close()

    server = await asyncio.start_server(_server, "127.0.0.1", PORT_RAW)
    reader, writer = await asyncio.open_connection("127.0.0.1", PORT_RAW)
    try:
        ready = await wait_for(lambda: handoff.get("ready") is True, timeout=5.0)
        check(ready, "the peer side completed its key exchange")
        if not ready:
            return

        # The mirror image of the node's handshake: the initiator sends on tx,
        # the responder on rx, over the one shared secret.
        keys_b = tcrypto.derive_session_keys(priv_b, handoff["pub_a"], initiator=True)
        check(keys_b is not None, "client session keys derived")
        client = PeerConnection("CLIENT", reader, writer)
        client.enc_send_key, client.enc_recv_key = keys_b

        count = 30
        body = "x" * 40000  # large enough that drain() has to yield mid-frame
        # The sequence starts at a random value per connection (a restart at 0
        # would reuse the nonce of the previous connection), so what matters is
        # that it advanced exactly once per frame, not where it began.
        base_seq = client.enc_send_seq

        async def _send(index: int):
            return await client.send({
                "action": "ping", "protocol": "finet/control",
                "seq_hint": index, "payload": {"body": body},
            })

        results = await asyncio.gather(*(_send(i) for i in range(count)))
        check(all(results), f"all {count} concurrent sends succeeded")
        check(client.enc_send_seq - base_seq == count,
              f"the sequence advanced exactly once per frame (got {client.enc_send_seq - base_seq})")

        complete = await wait_for(lambda: len(received) >= count, timeout=20.0)
        check(complete, f"the receiver framed all {count} packets (got {len(received)})")
        check(not any(r is None for r in received[:count]),
              "no frame was dropped as stale or undecryptable")
        seqs = [r[0] for r in received if r]
        check(seqs == sorted(seqs) and len(set(seqs)) == len(seqs),
              f"sequence numbers arrive strictly increasing (got {seqs[:6]}...)")
        hints = sorted(r[1]["seq_hint"] for r in received if r)
        check(hints == list(range(count)), "every distinct packet arrived exactly once")
    finally:
        if client is not None:
            client.close()
        try:
            writer.close()
        except Exception:
            pass
        server.close()
        await server.wait_closed()


# ---------------------------------------------------------------------------
# 5. chunked GIF keeps its flags and id
# ---------------------------------------------------------------------------
class _Helpers:
    """Borrow real ``FinetNode`` helpers so the double cannot skip a call site."""

    def __getattr__(self, name):
        raw = FinetNode.__dict__.get(name)
        if raw is None:
            raise AttributeError(name)
        if isinstance(raw, staticmethod):
            return raw.__func__
        if not callable(raw):
            return raw
        return types.MethodType(raw, self)


class _HostDouble(_Helpers):
    def __init__(self):
        self.hosted_servers = {"S": {"id": "S", "config": {"max_file_bytes": 0}, "history": []}}
        self.server_members = {"S": {"PID1"}}
        self._chunk_buffers = {}
        self.packets: list = []
        # Receiver-side state, for feeding the host's relayed chunks back in.
        self._relay_buffers = {}
        self.peer_id = "CLIENTPID"
        self.server_hosts = {"S": "HOSTPID"}
        self.delivered: list = []
        self.on_packet = lambda pid, pkt: self.delivered.append((pid, pkt))

    async def relay_server(self, server_id, pkt, exclude=None):
        self.packets.append((server_id, pkt))

    def _rate_credit(self, conn, packets: float = 0.0):
        return None


async def test_chunked_gif_keeps_flags() -> None:
    print("\n-- 5. chunked attachment keeps is_gif/id --")
    from finet.core.config import SERVER_CHUNK_BYTES

    host = _HostDouble()
    ingest = types.MethodType(FinetNode.ingest_file_chunk, host)
    data = b"GIF89a" + os.urandom(SERVER_CHUNK_BYTES + 1234)
    total = (len(data) + SERVER_CHUNK_BYTES - 1) // SERVER_CHUNK_BYTES
    # The ingest path authenticates a chunk against the sender's profile, so
    # the connection double has to carry one whose nid matches ``sender_nid``.
    conn = types.SimpleNamespace(peer_id="PID1", profile={"nid": "N1", "snpid": ""})
    meta = {
        "name": "cat.gif", "is_photo": False, "is_video": False, "is_gif": True,
        "sender": "Alice", "sender_nid": "N1", "sender_snpid": "", "body": "",
        "color": "#fff", "n_font": "Verdana", "m_font": "Verdana",
        "duration": None, "width": 0, "height": 0, "id": "ATT-GIF-1", "ts": 1.0,
    }
    for index in range(total):
        chunk = data[index * SERVER_CHUNK_BYTES:(index + 1) * SERVER_CHUNK_BYTES]
        await ingest("S", {
            "server_id": "S", "file_id": "FID1", "index": index, "total": total,
            "data_b64": base64.b64encode(chunk).decode("ascii"), **meta,
        }, conn)

    # The host streams the transfer to the room; it does not inject one
    # reassembled copy.  Every chunk must therefore carry the description
    # (GIF flag, stable id, name) that the receiver turns into its message.
    chunks = [pkt for _, pkt in host.packets if pkt.get("action") == "file_chunk"]
    check(len(chunks) == total, f"every chunk is relayed (got {len(chunks)} of {total})")
    relay_ids = {pkt["payload"].get("file_id") for pkt in chunks}
    check(len(relay_ids) == 1, f"all chunks share one relay id (got {relay_ids})")
    check(all(pkt["payload"].get("is_gif") is True for pkt in chunks),
          "the GIF flag survives into every chunk")
    check(all(pkt["payload"].get("id") == "ATT-GIF-1" for pkt in chunks),
          "the stable attachment id survives into every chunk")
    check(all(pkt["payload"].get("name") == "cat.gif" for pkt in chunks),
          "the file name survives into every chunk")
    check(not host._chunk_buffers, "the host's reassembly buffer is released")

    # The host keeps one stripped history entry, so a late joiner sees that a
    # file was posted without the history carrying its bytes.
    history = host.hosted_servers["S"]["history"]
    check(len(history) == 1, f"one history entry is recorded (got {len(history)})")
    if history:
        att = (history[0].get("attachment") or {})
        check(att.get("is_gif") is True, "the history entry keeps the GIF flag")
        check(att.get("id") == "ATT-GIF-1", "the history entry keeps the stable id")
        check(att.get("unavailable") is True, "the history entry does not carry the bytes")

    # A member receives the same chunks and reassembles them into one message.
    receiver = _HostDouble()
    receive = types.MethodType(FinetNode._ingest_relayed_chunk, receiver)
    host_conn = types.SimpleNamespace(peer_id="HOSTPID")
    for pkt in chunks:
        await receive(host_conn, "S", pkt["payload"])

    check(len(receiver.delivered) == 1,
          f"the member gets exactly one message (got {len(receiver.delivered)})")
    check(not receiver._relay_buffers, "the member's reassembly buffer is released")
    if receiver.delivered:
        origin, msg_pkt = receiver.delivered[0]
        check(origin == "HOSTPID", f"the message is attributed to the host (got {origin})")
        msg = msg_pkt.get("payload") or {}
        att = msg.get("attachment") or {}
        check(att.get("is_gif") is True, f"the GIF flag survives reassembly (got {att.get('is_gif')})")
        check(att.get("is_photo") is False, "a GIF is not delivered as a photo")
        check(att.get("id") == "ATT-GIF-1", f"the stable attachment id survives (got {att.get('id')})")
        check(att.get("name") == "cat.gif", "the file name survives")
        local = att.get("local_path")
        check(bool(local), "the assembled file is on disk")
        if local:
            try:
                with open(local, "rb") as fh:
                    check(fh.read() == data, "the bytes reassemble exactly")
            finally:
                try:
                    os.unlink(local)
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# 6. GIF fallback to the keyless archives
# ---------------------------------------------------------------------------
async def test_gif_keyless_fallback() -> None:
    print("\n-- 6. GIF fallback when the keyed catalogue fails --")
    env_vars = ("FINET_GIF_PROVIDER", "FINET_GIPHY_KEY", "FINET_KLIPY_KEY")
    env_saved = {v: os.environ.pop(v, None) for v in env_vars}
    keys_saved = dict(gsvc._RUNTIME_KEYS)
    pref_saved = gsvc._PREFERRED_PROVIDER
    chain_saved = gsvc._PROVIDER_CHAIN
    gsvc._RUNTIME_KEYS.clear()
    try:
        service = gsvc.GifService()
        gsvc._RUNTIME_KEYS["giphy"] = "test-key"
        gsvc._PREFERRED_PROVIDER = "giphy"
        check(gsvc.provider_chain() == ["giphy"],
              f"a configured keyed catalogue owns the chain (got {gsvc.provider_chain()})")

        attempted: list = []

        def _fake_candidates(query, want, page, seen, *, factor=1.0, max_pages=1, provider=""):
            # discover() now pins the catalogue per call via ``provider``
            # instead of mutating FINET_GIF_PROVIDER for the whole process.
            name = provider or os.environ.get("FINET_GIF_PROVIDER", "")
            attempted.append(name)
            if gsvc.provider_needs_key(name):
                raise RuntimeError("GIF service returned HTTP 404")
            return [gsvc.GifResult(id=f"{name}-1", title="t", url=f"https://x/{name}.gif")]

        service._candidates = _fake_candidates
        results = service.discover("cats", want=4)
        check("giphy" in attempted, "the keyed catalogue was tried first")
        check(any(a in chain_saved for a in attempted),
              f"the keyless archives were consulted after it failed (tried {attempted})")
        check(bool(results) and results[0].url.endswith("commons.gif"),
              f"the picker shows GIFs instead of an error (got {[r.url for r in results]})")

        # With no keyless escape the failure has to stay visible.
        attempted.clear()
        gsvc._PROVIDER_CHAIN = ()
        raised = None
        try:
            service.discover("cats", want=4)
        except Exception as exc:
            raised = exc
        check(raised is not None, "with no fallback available the error is raised, not hidden")
    finally:
        gsvc._PROVIDER_CHAIN = chain_saved
        gsvc._RUNTIME_KEYS.clear()
        gsvc._RUNTIME_KEYS.update(keys_saved)
        gsvc._PREFERRED_PROVIDER = pref_saved
        for var, value in env_saved.items():
            if value is not None:
                os.environ[var] = value


# ---------------------------------------------------------------------------
# 7. the caches behind the status readouts are bounded
# ---------------------------------------------------------------------------
async def test_presence_caches_are_bounded() -> None:
    print("\n-- 7. UDP endpoint index and bootstrap user cache stay bounded --")
    install_fake_rendezvous()
    node = node_not_listening("CACHE", PORT_A + 40)

    node.dht.put_nid("FN-REMOTE", {"peer_id": "PID-R", "udp_addrs": ["udp://1.2.3.4:7777"]})
    check(node._udp_known(("1.2.3.4", 7777)), "a recorded UDP endpoint is trusted")
    first_ts = node._udp_endpoints_ts
    check(node._udp_known(("1.2.3.4", 7777)), "and stays trusted on the next packet")
    check(node._udp_endpoints_ts == first_ts,
          "the endpoint index is reused, not rebuilt for every datagram")
    check(("8.8.8.8", 5555) not in node._udp_endpoints, "an unknown endpoint is still untrusted")

    # Bootstrap presence is republished on every heartbeat, so a cache entry
    # nobody refreshed describes a node that left the group.
    node.bootstrap = ["10.9.9.9:9000"]
    fp = node._bootstrap_fingerprint()
    here = f"/finet/bs/{fp}/FN-HERE"
    now = time.time()
    node.dht.put(here, {"nid": "FN-HERE", "ts": now})
    check(node.bootstrap_users_count() == 1, "a live presence is counted")
    check("FN-HERE" in node.bootstrap_users, "and cached")

    # Its record leaves the store (expiry), the cache entry goes stale with it.
    node.dht.delete(here)
    node.bootstrap_users["FN-HERE"]["ts"] = now - 4000
    node.bootstrap_users["FN-PHANTOM"] = {"nid": "FN-PHANTOM", "ts": now - 4000}
    count = node.bootstrap_users_count()
    check(count == 0, f"a node that left is no longer counted (got {count})")
    check("FN-HERE" not in node.bootstrap_users,
          "and its cache entry is pruned instead of kept forever")
    check("FN-PHANTOM" not in node.bootstrap_users,
          "an entry with no record behind it is pruned too")
    forget_node(node)


async def main() -> int:
    for fn in (
        test_live_bootstrap_switch,
        test_bootstrap_group_scoping,
        test_other_mode_scoping,
        test_resolve_nid,
        test_concurrent_encrypted_send,
        test_chunked_gif_keeps_flags,
        test_gif_keyless_fallback,
        test_presence_caches_are_bounded,
    ):
        await fn()
    print()
    print("RESULT:", "PASS" if failed == 0 else f"FAIL ({failed} checks)")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
